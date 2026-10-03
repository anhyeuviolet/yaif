"""Đăng nhập OAuth 2.0 kiểu ứng dụng desktop (loopback + PKCE), làm mới token.

Luồng ``authorize_interactive``: mở server HTTP tạm trên 127.0.0.1 (cổng ngẫu nhiên,
không cần quyền Admin / không mở firewall vì chỉ nghe loopback), mở trình duyệt tới
trang đăng nhập của Google / Microsoft, nhận ``code`` qua redirect rồi đổi lấy token.
"""

from __future__ import annotations

import base64
import hashlib
import html
import http.server
import logging
import re
import secrets
import select
import socket
import threading
import time
import urllib.parse
import webbrowser
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

from . import CloudAuthError, CloudError, CloudOffline
from . import http as _http
from . import tokens

log = logging.getLogger(__name__)

EXPIRED_MSG = "Phiên đăng nhập đã hết hạn hoặc bị thu hồi — hãy đăng nhập lại."
LOGGED_OUT_MSG = "Tài khoản đã đăng xuất — hãy đăng nhập lại."


@dataclass
class OAuthClient:
    name: str                      # "google" / "microsoft"
    auth_url: str
    token_url: str
    client_id: str
    client_secret: str = ""
    scopes: List[str] = field(default_factory=list)
    revoke_url: str = ""
    extra_auth_params: Dict[str, str] = field(default_factory=dict)
    redirect_host: str = "127.0.0.1"   # Microsoft: "localhost"
    send_scope_on_refresh: bool = False


# ---------------------------------------------------------------------------
# Thông báo lỗi dễ hiểu (mã AADSTS của Microsoft Entra)
# ---------------------------------------------------------------------------
_AADSTS = {
    ("65001", "65004"): "Bạn chưa đồng ý (hoặc đã từ chối) cấp quyền cho ImageFinder.",
    ("90094", "90095"): "Tổ chức của bạn yêu cầu quản trị viên phê duyệt ứng dụng này "
                        "trước khi dùng — hãy liên hệ bộ phận IT.",
    ("50105",): "Tài khoản của bạn chưa được cấp quyền dùng ứng dụng này.",
    ("53003",): "Đăng nhập bị chính sách truy cập có điều kiện của tổ chức chặn.",
    ("50076", "50079"): "Tài khoản cần xác thực đa yếu tố (MFA) — hãy hoàn tất rồi thử lại.",
    ("700016", "50194"): "Ứng dụng chưa được đăng ký đúng hoặc Client ID sai.",
    ("7000218",): "Ứng dụng chưa bật 'Allow public client flows' trong Azure / Entra.",
    ("70008", "700082"): EXPIRED_MSG,
}
_OAUTH_ERRORS = {
    "access_denied": "Bạn đã huỷ hoặc từ chối đăng nhập / cấp quyền.",
    "invalid_grant": EXPIRED_MSG,
    "invalid_client": "Client ID / Client secret không đúng.",
    "unauthorized_client": "Ứng dụng (client) không được phép dùng kiểu đăng nhập này.",
    "consent_required": "Cần đồng ý cấp quyền cho ImageFinder.",
    "interaction_required": "Cần đăng nhập lại trong trình duyệt.",
    "admin_policy_enforced": "Quản trị viên tổ chức đã chặn quyền truy cập này.",
}


def friendly_error(description: str, error: str = "") -> str:
    """Thông báo tiếng Việt cho lỗi OAuth (ưu tiên mã AADSTS trong description)."""
    desc = (description or "").strip()
    m = re.search(r"AADSTS(\d+)", desc)
    if m:
        for codes, msg in _AADSTS.items():
            if m.group(1) in codes:
                return f"{msg} (AADSTS{m.group(1)})"
    if error in _OAUTH_ERRORS:
        return _OAUTH_ERRORS[error]
    first = desc.splitlines()[0] if desc else ""
    return first or error or "Đăng nhập thất bại."


# ---------------------------------------------------------------------------
# Server loopback
# ---------------------------------------------------------------------------
_PAGE = """<!doctype html><html lang="vi"><head><meta charset="utf-8">
<title>ImageFinder</title><style>body{{font-family:Segoe UI,Arial,sans-serif;
margin:15vh auto;max-width:34em;text-align:center;color:#222}}h2{{color:{color}}}</style>
</head><body><h2>{title}</h2><p>{body}</p></body></html>"""


class _Handler(http.server.BaseHTTPRequestHandler):
    timeout = 5  # trình duyệt mở kết nối trước (preconnect) mà không gửi gì

    def do_GET(self):  # noqa: N802
        u = urllib.parse.urlsplit(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        if u.path != "/" or not ("code" in q or "error" in q):
            self.send_response(404)
            self.end_headers()
            return
        srv = self.server
        if q.get("state") != srv.expected_state:
            q = {"error": "state_mismatch",
                 "error_description": "Tham số state không khớp (yêu cầu không hợp lệ)."}
        if "error" in q:
            msg = friendly_error(q.get("error_description", ""), q["error"])
            page = _PAGE.format(color="#b00020", title="Đăng nhập thất bại",
                                body=html.escape(msg) + "<br>Có thể đóng tab này.")
        else:
            page = _PAGE.format(color="#1b7f3b", title="Đăng nhập thành công",
                                body="Đăng nhập thành công, có thể đóng tab này và quay lại ImageFinder.")
        data = page.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except OSError:
            pass
        if srv.result is None:
            srv.result = q

    def log_message(self, *args):  # không ghi URL (chứa code) ra log
        pass


class _Server(http.server.HTTPServer):
    expected_state = ""
    result: Optional[Dict[str, str]] = None


class _Server6(_Server):
    address_family = socket.AF_INET6


def _listen_ipv6(port: int, state: str) -> Optional[_Server]:
    """Nghe thêm [::1]:port (cố gắng): trình duyệt phân giải 'localhost' ra ::1 trước thì
    kết nối được ngay thay vì chờ thử lại 127.0.0.1. Lỗi (không có IPv6, cổng bận) -> None."""
    try:
        s = _Server6(("::1", port), _Handler)
    except (OSError, ValueError):
        return None
    s.expected_state = state
    s.timeout = 0.25
    return s


def _pkce() -> tuple:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _with_expiry(tok: Dict) -> Dict:
    tok = dict(tok)
    try:
        exp = float(tok.get("expires_in") or 3600)
    except (TypeError, ValueError):
        exp = 3600.0
    tok["expires_at"] = time.time() + exp - 60
    return tok


def _token_post(client: OAuthClient, data: Dict[str, str], refreshing: bool) -> Dict:
    data = dict(data, client_id=client.client_id)
    if client.client_secret:
        data["client_secret"] = client.client_secret
    try:
        tok = _http.request("POST", client.token_url, data=data, retries=3)
    except CloudOffline:
        raise
    except CloudError as e:
        status, reason = getattr(e, "status", 0), getattr(e, "reason", "")
        if isinstance(e, CloudAuthError) or status in (400, 401) or reason == "invalid_grant":
            if refreshing and reason in ("invalid_grant", "", "interaction_required") \
                    and "AADSTS" not in str(e):
                raise CloudAuthError(EXPIRED_MSG) from None
            raise CloudAuthError(friendly_error(str(e), reason)) from None
        raise
    if not isinstance(tok, dict) or not tok.get("access_token"):
        raise CloudAuthError("Máy chủ đăng nhập không trả về access token.")
    return _with_expiry(tok)


def authorize_interactive(client: OAuthClient, open_browser: Optional[Callable[[str], object]] = None,
                          timeout: float = 300, login_hint: Optional[str] = None,
                          cancel: Optional[threading.Event] = None) -> Dict:
    """Đăng nhập qua trình duyệt; trả JSON token (thêm ``expires_at``)."""
    open_browser = open_browser or webbrowser.open
    verifier, challenge = _pkce()
    state = secrets.token_urlsafe(24)
    srv = _Server(("127.0.0.1", 0), _Handler)
    srv.expected_state = state
    srv.timeout = 0.25
    servers = [srv]
    if client.redirect_host == "localhost":
        srv6 = _listen_ipv6(srv.server_address[1], state)
        if srv6 is not None:
            servers.append(srv6)
    try:
        redirect_uri = f"http://{client.redirect_host}:{srv.server_address[1]}/"
        params = {
            "client_id": client.client_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "scope": " ".join(client.scopes),
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        params.update(client.extra_auth_params or {})
        if login_hint:
            params["login_hint"] = login_hint
        url = client.auth_url + ("&" if "?" in client.auth_url else "?") + \
            urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
        log.info("Mở trình duyệt đăng nhập %s", client.name)
        open_browser(url)
        deadline = time.monotonic() + timeout
        while all(s.result is None for s in servers):
            if cancel is not None and cancel.is_set():
                raise CloudAuthError("Đã huỷ đăng nhập.")
            if time.monotonic() > deadline:
                raise CloudAuthError("Hết thời gian chờ đăng nhập trong trình duyệt.")
            ready, _, _ = select.select(servers, [], [], 0.25)
            for s in ready:
                s.handle_request()
        q = next(s.result for s in servers if s.result is not None)
    finally:
        for s in servers:
            s.server_close()
    if "error" in q:
        if q["error"] == "state_mismatch":
            raise CloudAuthError(q["error_description"])
        raise CloudAuthError(friendly_error(q.get("error_description", ""), q["error"]))
    return _token_post(client, {"grant_type": "authorization_code", "code": q["code"],
                                "code_verifier": verifier, "redirect_uri": redirect_uri},
                       refreshing=False)


def refresh(client: OAuthClient, refresh_token: str) -> Dict:
    """Làm mới access token. Nếu máy chủ không trả refresh token mới thì giữ cái cũ."""
    data = {"grant_type": "refresh_token", "refresh_token": refresh_token}
    if client.send_scope_on_refresh or client.name == "microsoft":
        data["scope"] = " ".join(client.scopes)
    tok = _token_post(client, data, refreshing=True)
    tok.setdefault("refresh_token", refresh_token)
    return tok


def revoke(client: OAuthClient, token: str) -> None:
    """Thu hồi token (best-effort, không ném lỗi). Microsoft không có endpoint thu hồi."""
    if not client.revoke_url or not token:
        return
    try:
        _http.request("POST", client.revoke_url, data={"token": token}, retries=1, timeout=10)
    except Exception as e:  # noqa: BLE001
        log.info("Không thu hồi được token %s: %s", client.name, type(e).__name__)


# ---------------------------------------------------------------------------
# Phiên token (callable cho http.request)
# ---------------------------------------------------------------------------
class TokenSession:
    """Cấp access token còn hạn, tự làm mới và lưu lại (an toàn đa luồng)."""

    MIN_REFRESH_INTERVAL = 5.0  # nhiều luồng cùng gặp 401 -> chỉ làm mới 1 lần

    def __init__(self, client: OAuthClient, scheme: str, account: str, data: Dict):
        self.client = client
        self.scheme = scheme
        self.account = account
        self.data = dict(data)
        self._lock = threading.Lock()
        self._refreshed_at = 0.0

    def _valid(self) -> bool:
        return bool(self.data.get("access_token")) and \
            float(self.data.get("expires_at") or 0) > time.time()

    def _stored(self) -> Dict:
        """Token trên đĩa (tiến trình khác có thể đã làm mới / đăng xuất)."""
        d = tokens.load(self.scheme, self.account)
        if d is None:
            raise CloudAuthError(LOGGED_OUT_MSG)
        return d

    def _adopt(self, stored: Dict) -> bool:
        """Dùng token trên đĩa nếu refresh token khác bản trong bộ nhớ (tiến trình khác đã
        làm mới — Microsoft xoay vòng refresh token, bản cũ sẽ không dùng được)."""
        rt = stored.get("refresh_token")
        if not rt or rt == self.data.get("refresh_token"):
            return False
        self.data = dict(stored)
        return True

    def __call__(self, force_refresh: bool = False) -> str:
        with self._lock:
            tok = self.data.get("access_token")
            fresh = time.monotonic() - self._refreshed_at < self.MIN_REFRESH_INTERVAL
            if self._valid() and (not force_refresh or (fresh and self._refreshed_at)):
                return tok
            if self._adopt(self._stored()) and self._valid() \
                    and self.data.get("access_token") != tok:
                self._refreshed_at = time.monotonic()
                return self.data["access_token"]
            rt = self.data.get("refresh_token")
            if not rt:
                raise CloudAuthError(EXPIRED_MSG)
            try:
                new = refresh(self.client, rt)
            except CloudAuthError:
                # Có thể tiến trình khác vừa làm mới (refresh token cũ bị thu hồi).
                if not self._adopt(self._stored()):
                    raise
                if self._valid() and self.data.get("access_token") != tok:
                    self._refreshed_at = time.monotonic()
                    return self.data["access_token"]
                new = refresh(self.client, self.data["refresh_token"])
            self.data.update(new)
            self.data.pop("id_token", None)
            self._refreshed_at = time.monotonic()
            if not tokens.exists(self.scheme, self.account):
                raise CloudAuthError(LOGGED_OUT_MSG)  # đăng xuất trong lúc làm mới: không lưu
            try:
                tokens.save(self.scheme, self.account, self.data)
            except OSError as e:
                log.warning("Không lưu được token %s: %s", self.scheme, e)
            return self.data["access_token"]
