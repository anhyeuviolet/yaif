"""Kết nối trực tiếp Google Drive API (OAuth 2.0 PKCE + loopback, không cần Drive for desktop).

* Dùng ``httpx`` (đã có sẵn) thay vì SDK Google nặng -> nhẹ bản đóng gói.
* Token lưu mã hoá DPAPI của user Windows (``CryptProtectData``) trong
  ``<data_dir>/gdrive_tokens/`` — không cần Admin, không ghi vào INI.
* URI trong index: ``gdrive://<account>/<file_id>``, root thư mục:
  ``gdrive://<account>/<folder_id>``.
* Hỗ trợ quét cây thư mục, Shared drives, đồng bộ tăng dần qua ``changes.list``
  và tải ``thumbnailLink`` (``=s1024``) để index nhanh, tiết kiệm băng thông.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import re
import secrets
import threading
import time
import urllib.parse
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Set, Tuple

import httpx

from . import paths

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
DRIVE_API = "https://www.googleapis.com/drive/v3"
DRIVE_SCOPES = "https://www.googleapis.com/auth/drive.readonly openid email"
FOLDER_MIME = "application/vnd.google-apps.folder"
SHORTCUT_MIME = "application/vnd.google-apps.shortcut"

Log = Callable[[str], None]


class GDriveError(RuntimeError):
    pass


class GDriveAuthError(GDriveError):
    """Token hết hạn, bị thu hồi hoặc chưa đăng nhập."""


class GDriveNetworkError(GDriveError):
    """Lỗi mạng hoặc API tạm thời."""


# ---------------------------------------------------------------------------
# URI & time helpers
# ---------------------------------------------------------------------------
def make_uri(account: str, file_id: str) -> str:
    return f"gdrive://{account.strip().lower()}/{file_id.strip()}"


def make_root_uri(account: str, folder_id: str) -> str:
    return f"gdrive://{account.strip().lower()}/{folder_id.strip()}"


def parse_uri(uri: str) -> Tuple[str, str]:
    s = (uri or "").strip()
    if not s.lower().startswith("gdrive://"):
        raise ValueError(f"Không phải URI Google Drive: {uri}")
    rest = s[len("gdrive://"):].strip("/")
    parts = rest.split("/", 1)
    account = parts[0].strip().lower()
    item_id = parts[1].strip() if len(parts) > 1 and parts[1].strip() else "root"
    return account, item_id


def web_view_url(file_id: str) -> str:
    return f"https://drive.google.com/file/d/{urllib.parse.quote(file_id)}/view"


def parse_iso_mtime(ts: str) -> int:
    if not ts:
        return 0
    try:
        s = ts.replace("Z", "+00:00")
        return int(datetime.fromisoformat(s).timestamp())
    except ValueError:
        return 0


def parse_client_json(raw: bytes | str) -> Tuple[str, str]:
    """Đọc file client_secret_*.json tải từ Google Cloud Console."""
    text = raw.decode("utf-8-sig") if isinstance(raw, (bytes, bytearray)) else str(raw)
    try:
        data = json.loads(text)
    except ValueError as e:
        raise GDriveError(f"File JSON không hợp lệ: {e}") from e
    if not isinstance(data, dict):
        raise GDriveError("Cấu trúc JSON OAuth client không đúng.")
    section = data.get("installed") or data.get("web") or data
    if not isinstance(section, dict):
        raise GDriveError("Không tìm thấy mục installed/web trong JSON.")
    cid = str(section.get("client_id") or "").strip()
    csec = str(section.get("client_secret") or "").strip()
    if not cid:
        raise GDriveError("Thiếu client_id trong file JSON.")
    return cid, csec


def _resize_thumbnail_link(url: str, size: int = 1024) -> str:
    if not url:
        return url
    if re.search(r"=s\d+(-[a-z]+)?$", url):
        return re.sub(r"=s\d+(-[a-z]+)?$", f"=s{int(size)}", url)
    if "googleusercontent.com" in url and "=" not in url.rsplit("/", 1)[-1]:
        return f"{url}=s{int(size)}"
    return url


# ---------------------------------------------------------------------------
# DPAPI / Token storage
# ---------------------------------------------------------------------------
def _dpapi_protect(data: bytes) -> bytes:
    if os.name != "nt":
        return data
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    buf = (ctypes.c_byte * max(1, len(data))).from_buffer_copy(data or b"\0")
    in_blob = DATA_BLOB(len(data), buf)
    out_blob = DATA_BLOB()
    if not crypt32.CryptProtectData(ctypes.byref(in_blob), "ImageFinderGDrive", None, None, None, 0x01, ctypes.byref(out_blob)):
        raise OSError(ctypes.get_last_error(), "CryptProtectData failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(data: bytes) -> bytes:
    if os.name != "nt":
        return data
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    buf = (ctypes.c_byte * max(1, len(data))).from_buffer_copy(data or b"\0")
    in_blob = DATA_BLOB(len(data), buf)
    out_blob = DATA_BLOB()
    if not crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, 0x01, ctypes.byref(out_blob)):
        raise OSError(ctypes.get_last_error(), "CryptUnprotectData failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _token_file(account: str, tokens_dir: Optional[Path] = None) -> Path:
    d = Path(tokens_dir) if tokens_dir else paths.gdrive_tokens_dir()
    d.mkdir(parents=True, exist_ok=True)
    h = hashlib.sha1(account.strip().lower().encode("utf-8")).hexdigest()[:16]
    safe = re.sub(r"[^a-zA-Z0-9._-]+", "_", account.strip().lower())[:40]
    return d / f"{safe}_{h}.token"


def save_token(account: str, token_data: dict, tokens_dir: Optional[Path] = None) -> Path:
    p = _token_file(account, tokens_dir)
    raw = json.dumps(token_data, ensure_ascii=False).encode("utf-8")
    enc = _dpapi_protect(raw)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_bytes(enc)
    if os.name != "nt":
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
    os.replace(tmp, p)
    return p


def load_token(account: str, tokens_dir: Optional[Path] = None) -> Optional[dict]:
    p = _token_file(account, tokens_dir)
    if not p.exists():
        return None
    try:
        raw = _dpapi_unprotect(p.read_bytes())
        v = json.loads(raw.decode("utf-8"))
        return v if isinstance(v, dict) else None
    except Exception:
        return None


def delete_token(account: str, tokens_dir: Optional[Path] = None) -> None:
    p = _token_file(account, tokens_dir)
    try:
        p.unlink()
    except OSError:
        pass


def list_saved_accounts(tokens_dir: Optional[Path] = None) -> List[dict]:
    d = Path(tokens_dir) if tokens_dir else paths.gdrive_tokens_dir()
    if not d.exists():
        return []
    out = []
    for p in sorted(d.glob("*.token")):
        try:
            raw = _dpapi_unprotect(p.read_bytes())
            v = json.loads(raw.decode("utf-8"))
            if isinstance(v, dict) and v.get("email"):
                out.append({
                    "email": v["email"],
                    "name": v.get("name", ""),
                    "has_refresh": bool(v.get("refresh_token")),
                })
        except Exception:
            continue
    return out


# ---------------------------------------------------------------------------
# OAuth 2.0 PKCE + Loopback
# ---------------------------------------------------------------------------
def _pkce_pair() -> Tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def start_oauth(client_id: str, client_secret: str = "", timeout: float = 180.0,
                tokens_dir: Optional[Path] = None, open_browser: bool = True,
                http_client: Optional[httpx.Client] = None) -> dict:
    """Chạy luồng đăng nhập Google Drive OAuth PKCE qua loopback 127.0.0.1."""
    client_id = (client_id or "").strip()
    client_secret = (client_secret or "").strip()
    if not client_id:
        raise GDriveAuthError("Chưa cấu hình Google OAuth Client ID.")

    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(24)
    result: Dict[str, Optional[str]] = {"code": None, "error": None}
    done = threading.Event()

    class CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            got_state = (qs.get("state") or [""])[0]
            if got_state != state:
                result["error"] = "invalid_state"
                body = "<h2>Xác thực không hợp lệ (state mismatch).</h2>"
            elif "error" in qs:
                result["error"] = qs["error"][0]
                err_txt = html.escape(result["error"] or "access_denied")
                body = f"<h2>Đăng nhập thất bại: {err_txt}</h2><p>Bạn có thể đóng tab này.</p>"
            elif "code" in qs:
                result["code"] = qs["code"][0]
                body = ("<h2>✔ Đã kết nối Google Drive cho Yet Another Image Finder!</h2>"
                        "<p>Bạn có thể đóng cửa sổ trình duyệt này và quay lại ứng dụng.</p>")
            else:
                result["error"] = "missing_code"
                body = "<h2>Thiếu mã xác thực.</h2>"
            page = (f"<!doctype html><html><meta charset='utf-8'>"
                    f"<body style='font-family:Segoe UI,sans-serif;padding:40px;background:#0f141c;color:#e5e7eb'>"
                    f"{body}</body></html>").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)
            done.set()

        def log_message(self, format, *args):  # noqa: A002
            return

    server = HTTPServer(("127.0.0.1", 0), CallbackHandler)
    port = server.server_address[1]
    redirect_uri = f"http://127.0.0.1:{port}/callback"
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": DRIVE_SCOPES,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    }
    auth_url = f"{GOOGLE_AUTH_URL}?{urllib.parse.urlencode(params)}"
    try:
        if open_browser:
            webbrowser.open(auth_url)
        if not done.wait(timeout):
            raise GDriveAuthError("Hết thời gian chờ đăng nhập Google (3 phút).")
    finally:
        server.shutdown()
        server.server_close()

    if result["error"] or not result["code"]:
        raise GDriveAuthError(f"Đăng nhập Google thất bại: {result['error'] or 'không có mã xác thực'}")

    own_client = http_client is None
    client = http_client or httpx.Client(timeout=30.0)
    try:
        token_payload = {
            "client_id": client_id,
            "code": result["code"],
            "code_verifier": verifier,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        }
        if client_secret:
            token_payload["client_secret"] = client_secret
        r = client.post(GOOGLE_TOKEN_URL, data=token_payload)
        if r.status_code >= 400:
            raise GDriveAuthError(f"Đổi token thất bại ({r.status_code}): {r.text}")
        tok = r.json()
        access_token = tok.get("access_token")
        if not access_token:
            raise GDriveAuthError("Google không trả về access_token.")

        about = client.get(
            f"{DRIVE_API}/about",
            params={"fields": "user(emailAddress,displayName)"},
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if about.status_code >= 400:
            raise GDriveAuthError(f"Không lấy được thông tin tài khoản Google: {about.text}")
        user = (about.json() or {}).get("user") or {}
        email = (user.get("emailAddress") or "").strip().lower()
        if not email:
            raise GDriveAuthError("Không đọc được email tài khoản Google.")

        stored = {
            "email": email,
            "name": user.get("displayName") or email,
            "access_token": access_token,
            "refresh_token": tok.get("refresh_token", ""),
            "expires_at": time.time() + float(tok.get("expires_in", 3600)),
            "client_id": client_id,
            "client_secret": client_secret,
        }
        save_token(email, stored, tokens_dir)
        return {"email": email, "name": stored["name"], "auth_url": auth_url}
    finally:
        if own_client:
            client.close()


# ---------------------------------------------------------------------------
# API Client
# ---------------------------------------------------------------------------
class GDriveClient:
    """Client gọi Google Drive API v3 với auto-refresh token và retry/backoff."""

    def __init__(self, account: str, client_id: str = "", client_secret: str = "",
                 tokens_dir: Optional[Path] = None, http_client: Optional[httpx.Client] = None):
        self.account = account.strip().lower()
        self.tokens_dir = tokens_dir
        self._own_client = http_client is None
        self.http = http_client or httpx.Client(timeout=30.0, follow_redirects=True)
        self._lock = threading.Lock()
        tok = load_token(self.account, tokens_dir)
        if not tok:
            raise GDriveAuthError(f"Chưa đăng nhập tài khoản Google Drive: {self.account}")
        if client_id:
            tok.setdefault("client_id", client_id)
        if client_secret:
            tok.setdefault("client_secret", client_secret)
        self.token = tok

    def close(self) -> None:
        if self._own_client:
            self.http.close()

    def __enter__(self) -> "GDriveClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _ensure_access_token(self, force_refresh: bool = False) -> str:
        with self._lock:
            now = time.time()
            if not force_refresh and self.token.get("access_token") and float(self.token.get("expires_at", 0)) - 60 > now:
                return self.token["access_token"]
            refresh_token = self.token.get("refresh_token")
            cid = self.token.get("client_id")
            if not refresh_token or not cid:
                raise GDriveAuthError(f"Phiên đăng nhập Google ({self.account}) đã hết hạn — cần đăng nhập lại.")
            payload = {
                "client_id": cid,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            }
            if self.token.get("client_secret"):
                payload["client_secret"] = self.token["client_secret"]
            try:
                r = self.http.post(GOOGLE_TOKEN_URL, data=payload)
            except httpx.HTTPError as e:
                raise GDriveNetworkError(f"Lỗi mạng khi làm mới token Google: {e}") from e
            if r.status_code >= 400:
                txt = r.text
                if "invalid_grant" in txt or r.status_code in (400, 401):
                    raise GDriveAuthError(f"Token Google ({self.account}) đã hết hạn/bị thu hồi — hãy đăng nhập lại.")
                raise GDriveNetworkError(f"Làm mới token thất bại ({r.status_code}): {txt}")
            data = r.json()
            self.token["access_token"] = data["access_token"]
            self.token["expires_at"] = time.time() + float(data.get("expires_in", 3600))
            if data.get("refresh_token"):
                self.token["refresh_token"] = data["refresh_token"]
            save_token(self.account, self.token, self.tokens_dir)
            return self.token["access_token"]

    def _request(self, method: str, url: str, params: Optional[dict] = None,
                 retries: int = 4, sleep_fn: Callable[[float], None] = time.sleep) -> httpx.Response:
        refreshed = False
        for attempt in range(retries + 1):
            tok = self._ensure_access_token()
            try:
                r = self.http.request(method, url, params=params, headers={"Authorization": f"Bearer {tok}"})
            except httpx.HTTPError as e:
                if attempt < retries:
                    sleep_fn(min(8.0, 0.8 * (2 ** attempt)))
                    continue
                raise GDriveNetworkError(f"Mất kết nối tới Google Drive: {e}") from e

            if r.status_code == 401 and not refreshed:
                refreshed = True
                self._ensure_access_token(force_refresh=True)
                continue

            if r.status_code in (429, 500, 502, 503, 504) or (
                r.status_code == 403 and any(k in r.text for k in ("rateLimitExceeded", "userRateLimitExceeded"))
            ):
                if attempt < retries:
                    ra = r.headers.get("Retry-After")
                    try:
                        wait = float(ra) if ra else min(16.0, 1.0 * (2 ** attempt))
                    except ValueError:
                        wait = min(16.0, 1.0 * (2 ** attempt))
                    sleep_fn(max(0.0, min(wait, 20.0)))
                    continue
                raise GDriveNetworkError(f"Google Drive quá tải ({r.status_code}): {r.text[:200]}")

            if r.status_code == 401:
                raise GDriveAuthError(f"Token Google ({self.account}) không hợp lệ.")
            if r.status_code >= 400:
                raise GDriveError(f"Lỗi Google Drive API ({r.status_code}): {r.text[:300]}")
            return r
        raise GDriveNetworkError("Quá số lần thử lại Google Drive API.")

    def list_folders(self, parent_id: str = "root") -> dict:
        """Liệt kê thư mục con + Shared Drives để user chọn trong UI."""
        folders: List[dict] = []
        shared_drives: List[dict] = []
        if parent_id == "__root_menu__":
            folders.append({"id": "root", "name": "My Drive (Drive của tôi)", "kind": "root"})
            folders.append({"id": "__shared__", "name": "Shared with me (Được chia sẻ với tôi)", "kind": "shared"})
            page_token = None
            while True:
                p = {"pageSize": 100, "fields": "nextPageToken,drives(id,name)"}
                if page_token:
                    p["pageToken"] = page_token
                try:
                    data = self._request("GET", f"{DRIVE_API}/drives", params=p).json()
                except GDriveError:
                    break
                for d in data.get("drives", []):
                    shared_drives.append({"id": d["id"], "name": d.get("name", d["id"]), "kind": "drive"})
                page_token = data.get("nextPageToken")
                if not page_token:
                    break
            return {"folders": folders, "shared_drives": shared_drives}

        if parent_id == "__shared__":
            q = f"sharedWithMe = true and mimeType = '{FOLDER_MIME}' and trashed = false"
        else:
            q = f"'{parent_id}' in parents and mimeType = '{FOLDER_MIME}' and trashed = false"
        page_token = None
        while True:
            p = {
                "q": q,
                "pageSize": 200,
                "fields": "nextPageToken,files(id,name)",
                "orderBy": "name",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if page_token:
                p["pageToken"] = page_token
            data = self._request("GET", f"{DRIVE_API}/files", params=p).json()
            for f in data.get("files", []):
                folders.append({"id": f["id"], "name": f.get("name", f["id"]), "kind": "folder"})
            page_token = data.get("nextPageToken")
            if not page_token:
                break
        return {"folders": folders, "shared_drives": shared_drives}

    def _get_start_page_token(self) -> str:
        data = self._request(
            "GET",
            f"{DRIVE_API}/changes/startPageToken",
            params={"supportsAllDrives": "true"},
        ).json()
        return str(data["startPageToken"])

    def _get_item_name(self, item_id: str) -> str:
        if item_id == "root":
            return "My Drive"
        if item_id == "__shared__":
            return "Shared with me"
        try:
            data = self._request(
                "GET",
                f"{DRIVE_API}/files/{urllib.parse.quote(item_id)}",
                params={"fields": "id,name", "supportsAllDrives": "true"},
            ).json()
            return data.get("name") or item_id
        except GDriveError:
            return item_id

    def scan_folder(self, folder_id: str, stop: threading.Event,
                    state: Optional[dict] = None, log: Log = print) -> Tuple[Dict[str, dict], dict]:
        """Quét cây thư mục Google Drive (có đồng bộ tăng dần bằng changes.list).

        Trả về ``(files_by_id, new_state)``.
        """
        state = dict(state or {})
        page_token = state.get("page_token")
        if page_token and folder_id not in ("__shared__",) and isinstance(state.get("files"), dict):
            try:
                return self._incremental_scan(folder_id, state, stop, log)
            except GDriveError as e:
                log(f"Google Drive ({self.account}): quét lại toàn bộ ({e})")

        new_token = self._get_start_page_token()
        files: Dict[str, dict] = {}
        folders: Dict[str, dict] = {}
        root_name = self._get_item_name(folder_id)

        if folder_id == "__shared__":
            self._list_query(
                "sharedWithMe = true and trashed = false",
                root_name,
                folders,
                files,
                stop,
                recurse_subdirs=True,
            )
        else:
            folders[folder_id] = {"name": root_name, "parent": None, "path": root_name}
            stack: List[Tuple[str, str]] = [(folder_id, root_name)]
            while stack and not stop.is_set():
                fid, fpath = stack.pop()
                q = f"'{fid}' in parents and trashed = false"
                subdirs = self._list_query(q, fpath, folders, files, stop, recurse_subdirs=False)
                for sub_id, sub_path in subdirs:
                    stack.append((sub_id, sub_path))

        new_state = {
            "page_token": new_token,
            "root_name": root_name,
            "folders": folders,
            "files": files,
        }
        return files, new_state

    def _list_query(self, query: str, base_path: str, folders: Dict[str, dict],
                    files: Dict[str, dict], stop: threading.Event,
                    recurse_subdirs: bool) -> List[Tuple[str, str]]:
        subdirs: List[Tuple[str, str]] = []
        pt = None
        while not stop.is_set():
            p = {
                "q": query,
                "pageSize": 1000,
                "fields": ("nextPageToken,files(id,name,mimeType,size,modifiedTime,"
                           "parents,thumbnailLink,webViewLink,shortcutDetails)"),
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if pt:
                p["pageToken"] = pt
            data = self._request("GET", f"{DRIVE_API}/files", params=p).json()
            for item in data.get("files", []):
                iid = item.get("id")
                if not iid:
                    continue
                mime = item.get("mimeType") or ""
                name = item.get("name") or iid
                if mime == FOLDER_MIME:
                    sub_path = f"{base_path}/{name}"
                    if iid not in folders:
                        folders[iid] = {"name": name, "parent": (item.get("parents") or [None])[0], "path": sub_path}
                        subdirs.append((iid, sub_path))
                elif mime.startswith("image/"):
                    files[iid] = {
                        "id": iid,
                        "name": name,
                        "mime": mime,
                        "mtime": parse_iso_mtime(item.get("modifiedTime", "")),
                        "size": int(item.get("size") or 0),
                        "parent_id": (item.get("parents") or [""])[0],
                        "folder_path": base_path,
                        "thumbnail_link": item.get("thumbnailLink") or "",
                        "web_url": item.get("webViewLink") or web_view_url(iid),
                    }
            pt = data.get("nextPageToken")
            if not pt:
                break
        if recurse_subdirs and subdirs:
            stack = list(subdirs)
            while stack and not stop.is_set():
                sid, spath = stack.pop()
                more = self._list_query(
                    f"'{sid}' in parents and trashed = false",
                    spath, folders, files, stop, recurse_subdirs=False,
                )
                stack.extend(more)
        return subdirs

    def _incremental_scan(self, root_id: str, state: dict, stop: threading.Event,
                          log: Log) -> Tuple[Dict[str, dict], dict]:
        folders: Dict[str, dict] = {k: dict(v) for k, v in (state.get("folders") or {}).items()}
        files: Dict[str, dict] = {k: dict(v) for k, v in (state.get("files") or {}).items()}
        pt = state["page_token"]
        new_token = pt
        changes_count = 0

        while pt and not stop.is_set():
            p = {
                "pageToken": pt,
                "pageSize": 1000,
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
                "fields": ("nextPageToken,newStartPageToken,"
                           "changes(fileId,removed,file(id,name,mimeType,trashed,size,"
                           "modifiedTime,parents,thumbnailLink,webViewLink))"),
            }
            data = self._request("GET", f"{DRIVE_API}/changes", params=p).json()
            for ch in data.get("changes", []):
                changes_count += 1
                fid = ch.get("fileId")
                fobj = ch.get("file") or {}
                removed = bool(ch.get("removed") or fobj.get("trashed"))
                mime = fobj.get("mimeType") or ""
                if mime == FOLDER_MIME:
                    if removed:
                        # Thư mục bị xoá/chuyển vào thùng rác -> quét lại để bảo đảm chính xác cây con.
                        raise GDriveError("Cấu trúc thư mục thay đổi")
                    parents = fobj.get("parents") or []
                    in_tree = (fid == root_id) or any(pid in folders for pid in parents)
                    if fid in folders and not in_tree:
                        raise GDriveError("Thư mục di chuyển ra ngoài")
                    if in_tree:
                        parent_path = folders[parents[0]]["path"] if parents and parents[0] in folders else (state.get("root_name") or "Drive")
                        name = fobj.get("name") or fid
                        new_path = parent_path if fid == root_id else f"{parent_path}/{name}"
                        if fid not in folders:
                            # Thư mục mới thêm vào cây -> cần duyệt file bên trong.
                            raise GDriveError("Có thư mục mới trong cây")
                        folders[fid]["name"] = name
                        folders[fid]["path"] = new_path
                    continue

                if removed:
                    files.pop(fid, None)
                    continue

                parents = fobj.get("parents") or []
                parent_in = next((pid for pid in parents if pid in folders), None)
                if parent_in and mime.startswith("image/"):
                    files[fid] = {
                        "id": fid,
                        "name": fobj.get("name") or fid,
                        "mime": mime,
                        "mtime": parse_iso_mtime(fobj.get("modifiedTime", "")),
                        "size": int(fobj.get("size") or 0),
                        "parent_id": parent_in,
                        "folder_path": folders[parent_in]["path"],
                        "thumbnail_link": fobj.get("thumbnailLink") or "",
                        "web_url": fobj.get("webViewLink") or web_view_url(fid),
                    }
                elif fid in files and not parent_in:
                    files.pop(fid, None)

            if data.get("newStartPageToken"):
                new_token = data["newStartPageToken"]
            pt = data.get("nextPageToken")

        if changes_count:
            log(f"Google Drive ({self.account}): đồng bộ tăng dần ({changes_count} thay đổi).")
        new_state = {
            "page_token": new_token,
            "root_name": state.get("root_name", "Drive"),
            "folders": folders,
            "files": files,
        }
        return files, new_state

    def download_image_bytes(self, file_id: str, thumbnail_link: str = "",
                             thumb_size: int = 1024) -> bytes:
        """Tải ảnh (ưu tiên thumbnailLink =s1024, fallback alt=media)."""
        if thumbnail_link:
            url = _resize_thumbnail_link(thumbnail_link, thumb_size)
            try:
                tok = self._ensure_access_token()
                r = self.http.get(url, headers={"Authorization": f"Bearer {tok}"})
                if r.status_code == 200 and r.content:
                    return r.content
            except httpx.HTTPError:
                pass
        r = self._request(
            "GET",
            f"{DRIVE_API}/files/{urllib.parse.quote(file_id)}",
            params={"alt": "media", "supportsAllDrives": "true"},
        )
        return r.content


# ---------------------------------------------------------------------------
# State persistence per index
# ---------------------------------------------------------------------------
def load_gdrive_state(index_dir: Path) -> dict:
    p = Path(index_dir) / "gdrive_state.json"
    try:
        v = json.loads(p.read_text(encoding="utf-8"))
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def save_gdrive_state(index_dir: Path, state: dict) -> None:
    p = Path(index_dir) / "gdrive_state.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name("gdrive_state.json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)
