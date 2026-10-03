"""Gọi REST API (Google Drive / Microsoft Graph / OAuth) chỉ bằng thư viện chuẩn.

* Tự thử lại (lùi theo cấp số nhân + jitter, tối đa 32 giây, tôn trọng ``Retry-After``)
  khi mất mạng, 429, 5xx, 403 vượt hạn mức (Google ``rateLimitExceeded``).
* Map lỗi: mạng / 5xx / 429 / hạn mức -> ``CloudOffline``; 404 -> ``CloudNotFound``;
  401 -> ``CloudAuthError`` (sau khi đã thử làm mới token 1 lần); 4xx khác -> ``CloudError``.
  Mọi lỗi có thuộc tính ``status`` (mã HTTP, 0 nếu lỗi mạng) và ``reason`` (mã lỗi API).
* Proxy hệ thống (biến môi trường / cài đặt Windows) được urllib dùng tự động.
* Không bao giờ ghi token hay query string (có thể chứa chữ ký) vào log.

``_sleep`` / ``_urlopen`` là biến module để test thay thế.
"""

from __future__ import annotations

import email.utils
import http.client
import json
import logging
import random
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Optional, Tuple

from .. import __version__
from . import CloudAuthError, CloudError, CloudNotFound, CloudOffline

log = logging.getLogger(__name__)

USER_AGENT = f"ImageFinder/{__version__}"
MAX_BACKOFF = 32.0
MAX_RETRY_AFTER = 300.0
RETRY_STATUS = {429, 500, 502, 503, 504}
RATE_REASONS = {"userRateLimitExceeded", "rateLimitExceeded", "activityRateLimitExceeded"}
# Mã lỗi trong body cho biết token không hợp lệ (kể cả khi status không phải 401).
AUTH_REASONS = {"authError", "InvalidAuthenticationToken", "unauthenticated", "invalid_token"}
NETWORK_ERRORS = (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError,
                  ssl.SSLError, http.client.HTTPException, OSError)

TokenFunc = Callable[..., str]


class _RedirectHandler(urllib.request.HTTPRedirectHandler):
    """Theo redirect; chỉ giữ header Authorization khi vẫn cùng host
    (OneDrive chuyển hướng tới URL đã ký sẵn ở host khác — không được gửi token)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not getattr(req, "allow_redirects", True):
            return None
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is None:
            return None
        auth = req.unredirected_hdrs.get("Authorization")
        if auth and urllib.parse.urlsplit(newurl).netloc.lower() == \
                urllib.parse.urlsplit(req.full_url).netloc.lower():
            new.add_unredirected_header("Authorization", auth)
        new.allow_redirects = True
        return new


_opener = urllib.request.build_opener(_RedirectHandler)


def _default_urlopen(req, timeout=None):
    return _opener.open(req, timeout=timeout)


_sleep = time.sleep
_urlopen = _default_urlopen


# ---------------------------------------------------------------------------
# Lỗi
# ---------------------------------------------------------------------------
def error_info(body: bytes) -> Tuple[str, str]:
    """(reason, message) từ body lỗi kiểu Google, Microsoft Graph hoặc OAuth."""
    try:
        d = json.loads(body.decode("utf-8", "replace")) if body else {}
    except ValueError:
        return "", (body or b"").decode("utf-8", "replace").strip()[:300]
    if not isinstance(d, dict):
        return "", ""
    err = d.get("error")
    if isinstance(err, dict):
        reason = ""
        errs = err.get("errors")
        if isinstance(errs, list) and errs and isinstance(errs[0], dict):
            reason = str(errs[0].get("reason") or "")
        code = err.get("code")
        if not reason and isinstance(code, str):
            reason = code  # Microsoft: {"error": {"code": "itemNotFound", ...}}
        if not reason and isinstance(err.get("status"), str):
            reason = err["status"]
        return reason, str(err.get("message") or reason)
    if isinstance(err, str):  # OAuth: {"error": "invalid_grant", "error_description": ...}
        return err, str(d.get("error_description") or err)
    return "", str(d.get("message") or "")


def _make(cls, msg: str, status: int = 0, reason: str = "") -> CloudError:
    e = cls(msg)
    e.status = status
    e.reason = reason
    return e


def _retry_after(headers) -> Optional[float]:
    v = (headers or {}).get("Retry-After") if headers is not None else None
    if not v:
        return None
    try:
        return max(0.0, min(MAX_RETRY_AFTER, float(v)))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(v)
        return max(0.0, min(MAX_RETRY_AFTER, dt.timestamp() - time.time()))
    except (TypeError, ValueError, IndexError):
        return None


def _backoff(attempt: int) -> float:
    return min(MAX_BACKOFF, 2.0 ** attempt) + random.uniform(0, 1)


def _wait(delay: float, stop: Optional[threading.Event]) -> None:
    if stop is None:
        _sleep(delay)
    elif stop.wait(delay):
        raise _make(CloudOffline, "Đã dừng")


def _safe_url(url: str) -> str:
    p = urllib.parse.urlsplit(url)
    return f"{p.scheme}://{p.netloc}{p.path}"


# ---------------------------------------------------------------------------
# Gọi API
# ---------------------------------------------------------------------------
def request(method: str, url: str, *, token: Optional[TokenFunc] = None,
            params: Optional[Dict[str, Any]] = None, data: Optional[Dict[str, Any]] = None,
            json_body: Any = None, headers: Optional[Dict[str, str]] = None,
            timeout: float = 30.0, retries: int = 5, stop: Optional[threading.Event] = None,
            raw: bool = False, allow_redirects: bool = True,
            max_bytes: Optional[int] = None) -> Any:
    """Gọi HTTP; trả dict JSON (rỗng nếu body rỗng) hoặc bytes khi ``raw=True``.

    ``token(force_refresh=False) -> str`` cấp access token; gặp 401 thì làm mới 1 lần.
    """
    if params:
        q = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        url += ("&" if "?" in url else "?") + q
    body: Optional[bytes] = None
    hdrs = {"User-Agent": USER_AGENT, "Accept": "*/*" if raw else "application/json"}
    if data is not None:
        body = urllib.parse.urlencode(data).encode("utf-8")
        hdrs["Content-Type"] = "application/x-www-form-urlencoded"
    elif json_body is not None:
        body = json.dumps(json_body).encode("utf-8")
        hdrs["Content-Type"] = "application/json; charset=utf-8"
    hdrs.update(headers or {})

    refreshed = force = False
    attempt = 0
    while True:
        if stop is not None and stop.is_set():
            raise _make(CloudOffline, "Đã dừng")
        req = urllib.request.Request(url, data=body, headers=hdrs, method=method.upper())
        req.allow_redirects = allow_redirects
        if token is not None:
            req.add_unredirected_header("Authorization", "Bearer " + token(force_refresh=force))
            force = False
        delay: Optional[float] = None
        try:
            with _urlopen(req, timeout=timeout) as resp:
                content = resp.read() if max_bytes is None else resp.read(max_bytes + 1)
            if max_bytes is not None and len(content) > max_bytes:
                raise _make(CloudError, f"File quá lớn (> {max_bytes} byte)")
            if raw:
                return content
            if not content.strip():
                return {}
            try:
                return json.loads(content.decode("utf-8"))
            except ValueError:
                raise _make(CloudError, "Phản hồi từ máy chủ không phải JSON hợp lệ")
        except urllib.error.HTTPError as e:
            status = e.code
            try:
                err_body = e.read() or b""
            except Exception:
                err_body = b""
            reason, msg = error_info(err_body)
            msg = msg or f"HTTP {status}"
            if status == 401 or reason in AUTH_REASONS:
                if token is not None and not refreshed:
                    refreshed = force = True
                    log.debug("401 từ %s, làm mới token", _safe_url(url))
                    continue
                raise _make(CloudAuthError, f"Cần đăng nhập lại: {msg}", status, reason)
            if status == 404:
                raise _make(CloudNotFound, msg, status, reason)
            retryable = status in RETRY_STATUS or (status == 403 and reason in RATE_REASONS)
            if not retryable:
                raise _make(CloudError, msg, status, reason)
            if attempt >= retries:
                raise _make(CloudOffline, f"Máy chủ bận hoặc vượt hạn mức ({status}): {msg}",
                            status, reason)
            delay = _retry_after(e.headers)
            log.debug("HTTP %s từ %s, thử lại", status, _safe_url(url))
        except CloudError:
            raise
        except NETWORK_ERRORS as e:
            if attempt >= retries:
                raise _make(CloudOffline, f"Lỗi mạng: {e}")
            log.debug("Lỗi mạng %s khi gọi %s, thử lại", type(e).__name__, _safe_url(url))
        _wait(delay if delay is not None else _backoff(attempt), stop)
        attempt += 1


def download(url: str, token: Optional[TokenFunc] = None, max_bytes: Optional[int] = None,
             stop: Optional[threading.Event] = None, timeout: float = 60.0) -> bytes:
    """GET nội dung thô, theo redirect (không gửi token sang host khác)."""
    return request("GET", url, token=token, raw=True, stop=stop,
                   max_bytes=max_bytes, timeout=timeout)
