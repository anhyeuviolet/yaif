"""Google Drive qua Drive API v3 (chỉ thư viện chuẩn, đi qua ``cloud.http``).

* Đăng nhập OAuth loopback (``cloud.oauth``), scope ``drive.readonly``; token lưu
  bằng ``cloud.tokens`` theo email tài khoản (chữ thường).
* ``root_folders``: "My Drive" (id thật của ``root`` để URI ổn định) + các Shared
  drive. KHÔNG có mục ảo "Được chia sẻ với tôi" (file chia sẻ không có thư mục cha
  trong cây của mình; muốn quét thì thêm lối tắt vào My Drive — lối tắt tới thư mục
  được đi theo).
* ``list_images``: duyệt BFS, gộp tối đa ``BATCH_PARENTS`` thư mục cha vào một truy
  vấn ``files.list`` để giảm số lượt gọi API.
* Chỉ nhận ảnh PIL đọc được (đuôi trong ``imaging.ALLOWED_EXTS`` hoặc MIME
  jpeg/png/bmp/webp/tiff/gif). HEIC / RAW... bị bỏ qua vì PIL không đọc được.
* ``fetch_image`` dùng thumbnailLink (đã xoay đúng chiều), đổi hậu tố ``=s220`` thành
  ``=s<max_side>``. thumbnailLink chỉ sống vài giờ -> lỗi 403/404 thì lấy lại metadata
  một lần. Không có thumbnail -> tải bản gốc (có thể mang EXIF orientation;
  ``imaging.load_image`` tự xử lý).
"""

from __future__ import annotations

import importlib
import re
import threading
from collections import deque
from datetime import datetime, timezone
from typing import Dict, List, Optional
from urllib.parse import quote

from . import (
    CloudAuthError,
    CloudError,
    CloudFile,
    CloudFolder,
    CloudNotFound,
    CloudOffline,
    ListResult,
    Provider,
)


class _LazyModule:
    """Nạp module con khi dùng lần đầu (để import gdrive không phụ thuộc thứ tự, và
    test có thể ``monkeypatch.setattr(gdrive._http, "request", fake)``)."""

    def __init__(self, name: str):
        self.__dict__["_name"] = name
        self.__dict__["_mod"] = None

    def _load(self):
        mod = self.__dict__["_mod"]
        if mod is None:
            mod = importlib.import_module(self.__dict__["_name"], __package__)
            self.__dict__["_mod"] = mod
        return mod

    def __getattr__(self, item):
        return getattr(self._load(), item)


_http = _LazyModule(".http")
_oauth = _LazyModule(".oauth")
_tokens = _LazyModule(".tokens")
_clients = _LazyModule(".clients")
_registry = _LazyModule(".registry")

SCHEME = "gdrive"
API = "https://www.googleapis.com/drive/v3"
ABOUT_URL = API + "/about"
FOLDER_MIME = "application/vnd.google-apps.folder"
SHORTCUT_MIME = "application/vnd.google-apps.shortcut"
IMAGE_MIMES = {"image/jpeg", "image/pjpeg", "image/png", "image/bmp", "image/x-ms-bmp",
               "image/webp", "image/tiff", "image/gif"}
BATCH_PARENTS = 40
PAGE_SIZE = 1000
LIST_FIELDS = ("nextPageToken,files(id,name,mimeType,md5Checksum,size,modifiedTime,parents,"
               "thumbnailLink,hasThumbnail,webViewLink,imageMediaMetadata(width,height),"
               "shortcutDetails(targetId,targetMimeType))")
FILE_FIELDS = LIST_FIELDS[len("nextPageToken,files("):-1]
_THUMB_SUFFIX = re.compile(r"=s\d+(-[a-z0-9-]+)?$")
_ALL_DRIVES = {"supportsAllDrives": "true", "includeItemsFromAllDrives": "true",
               "corpora": "allDrives"}


def _allowed_exts():
    try:
        from ..imaging import ALLOWED_EXTS
        return ALLOWED_EXTS
    except Exception:  # pragma: no cover - imaging luôn có
        return {".jpg", ".jpeg", ".jpe", ".jfif", ".png", ".bmp", ".webp", ".tif", ".tiff", ".gif"}


def is_supported_image(name: str, mime: str) -> bool:
    n = (name or "").lower()
    dot = n.rfind(".")
    if dot >= 0 and n[dot:] in _allowed_exts():
        return True
    return (mime or "").lower() in IMAGE_MIMES


def parse_time(s: str) -> int:
    """RFC3339 ('2024-05-01T10:20:30.123Z') -> epoch giây (int). Lỗi -> 0."""
    if not s:
        return 0
    try:
        t = s.strip()
        if t.endswith("Z") or t.endswith("z"):
            t = t[:-1] + "+00:00"
        dt = datetime.fromisoformat(t)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        m = re.match(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)", s)
        if not m:
            return 0
        return int(datetime(*map(int, m.groups()), tzinfo=timezone.utc).timestamp())


def thumb_url(link: str, max_side: int) -> str:
    """Đổi hậu tố kích thước của thumbnailLink ('...=s220' -> '...=s1024')."""
    size = f"=s{int(max_side)}"
    if _THUMB_SUFFIX.search(link):
        return _THUMB_SUFFIX.sub(size, link)
    return link + size


def file_view_url(file_id: str) -> str:
    return f"https://drive.google.com/file/d/{file_id}/view"


def folder_view_url(folder_id: str) -> str:
    return f"https://drive.google.com/drive/folders/{folder_id}"


def _q_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace("'", "\\'")


class GoogleDriveProvider(Provider):
    scheme = SCHEME
    label = "Google Drive"

    def __init__(self, account: str, token=None):
        super().__init__(account)
        self._token = token  # callable(force_refresh=False) -> str
        self._lock = threading.Lock()
        self._thumbs: Dict[str, str] = {}
        self._root_id: Optional[str] = None

    # ------------------------------------------------------------------ API
    def _get(self, path_or_url: str, params=None, stop=None):
        url = path_or_url if path_or_url.startswith("http") else API + path_or_url
        return _http.request("GET", url, token=self._token, params=params, stop=stop)

    def _get_file(self, file_id: str, fields: str) -> dict:
        return self._get(f"/files/{quote(file_id, safe='')}",
                         {"fields": fields, "supportsAllDrives": "true"})

    def _remember_thumb(self, f: dict) -> None:
        link = f.get("thumbnailLink")
        if link and f.get("id"):
            with self._lock:
                self._thumbs[f["id"]] = link

    def _list_all(self, q: str, fields: str, order_by: str = "", stop=None) -> List[dict]:
        out: List[dict] = []
        token = None
        while True:
            params = {"q": q, "fields": fields, "pageSize": str(PAGE_SIZE), **_ALL_DRIVES}
            if order_by:
                params["orderBy"] = order_by
            if token:
                params["pageToken"] = token
            r = self._get("/files", params, stop=stop) or {}
            out.extend(r.get("files") or [])
            token = r.get("nextPageToken")
            if not token:
                return out

    # --------------------------------------------------------------- duyệt
    def _my_drive_id(self) -> str:
        with self._lock:
            if self._root_id:
                return self._root_id
        r = self._get_file("root", "id,name") or {}
        rid = r.get("id") or "root"
        with self._lock:
            self._root_id = rid
        return rid

    def root_folders(self) -> List[CloudFolder]:
        out = [CloudFolder(self._my_drive_id(), "My Drive", "My Drive")]
        token = None
        while True:
            params = {"pageSize": "100", "fields": "nextPageToken,drives(id,name)"}
            if token:
                params["pageToken"] = token
            r = self._get("/drives", params) or {}
            for d in r.get("drives") or []:
                name = d.get("name") or d.get("id", "")
                out.append(CloudFolder(d["id"], name, f"Shared drives/{name}"))
            token = r.get("nextPageToken")
            if not token:
                return out

    def list_subfolders(self, folder_ref: str) -> List[CloudFolder]:
        q = (f"'{_q_escape(folder_ref)}' in parents and mimeType='{FOLDER_MIME}' "
             f"and trashed=false")
        files = self._list_all(q, "nextPageToken,files(id,name)", order_by="name")
        return [CloudFolder(f["id"], f.get("name") or f["id"]) for f in files]

    def folder_info(self, folder_ref: str) -> CloudFolder:
        r = self._get_file(folder_ref, "id,name") or {}
        rid = r.get("id") or folder_ref
        name = r.get("name") or rid
        if folder_ref == "root" or rid == self._root_id:
            name = "My Drive"
        return CloudFolder(rid, name)

    def _to_cloud_file(self, f: dict, parent: str = "") -> CloudFile:
        fid = f["id"]
        parents = f.get("parents") or []
        parent = parent or (parents[0] if parents else "")
        meta = f.get("imageMediaMetadata") or {}
        try:
            size = int(f.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        self._remember_thumb(f)
        return CloudFile(
            item_ref=fid,
            name=f.get("name") or fid,
            mtime=parse_time(f.get("modifiedTime", "")),
            size=size,
            mime=f.get("mimeType", ""),
            web_url=f.get("webViewLink") or file_view_url(fid),
            parent_url=folder_view_url(parent) if parent else "",
            hash=f.get("md5Checksum") or "",
            width=int(meta.get("width") or 0),
            height=int(meta.get("height") or 0),
        )

    def list_images(self, folder_ref: str, stop=None) -> ListResult:
        if folder_ref == "root":
            folder_ref = self._my_drive_id()
        files: List[CloudFile] = []
        errors: List[str] = []
        complete = True
        visited = {folder_ref}
        seen_files = set()
        queue = deque([folder_ref])
        cond = (f"(mimeType='{FOLDER_MIME}' or mimeType contains 'image/' "
                f"or mimeType='{SHORTCUT_MIME}')")

        def stopped() -> bool:
            return bool(stop is not None and stop.is_set())

        def enqueue(fid: str) -> None:
            if fid and fid not in visited:
                visited.add(fid)
                queue.append(fid)

        def add_file(f: dict, parent: str = "") -> None:
            if f.get("id") in seen_files:
                return
            if not is_supported_image(f.get("name", ""), f.get("mimeType", "")):
                return
            seen_files.add(f["id"])
            files.append(self._to_cloud_file(f, parent))

        while queue:
            if stopped():
                return ListResult(files, False, errors + ["Đã dừng"])
            batch = [queue.popleft() for _ in range(min(BATCH_PARENTS, len(queue)))]
            parents_q = " or ".join(f"'{_q_escape(b)}' in parents" for b in batch)
            q = f"({parents_q}) and trashed=false and {cond}"
            page = None
            while True:
                if stopped():
                    return ListResult(files, False, errors + ["Đã dừng"])
                params = {"q": q, "fields": LIST_FIELDS, "pageSize": str(PAGE_SIZE),
                          **_ALL_DRIVES}
                if page:
                    params["pageToken"] = page
                try:
                    r = self._get("/files", params, stop=stop) or {}
                except (CloudAuthError, CloudOffline):
                    raise
                except CloudError as e:
                    complete = False
                    errors.append(f"Lỗi đọc thư mục {', '.join(batch)}: {e}")
                    break
                for f in r.get("files") or []:
                    mime = f.get("mimeType", "")
                    if mime == FOLDER_MIME:
                        enqueue(f.get("id", ""))
                    elif mime == SHORTCUT_MIME:
                        sd = f.get("shortcutDetails") or {}
                        tid = sd.get("targetId", "")
                        tmime = sd.get("targetMimeType", "")
                        if not tid:
                            continue
                        if tmime == FOLDER_MIME:
                            enqueue(tid)
                        elif tid not in seen_files and (
                                tmime.startswith("image/") or not tmime):
                            if not is_supported_image(f.get("name", ""), tmime):
                                continue
                            try:
                                tf = self._get_file(tid, FILE_FIELDS) or {}
                            except (CloudAuthError, CloudOffline):
                                raise
                            except CloudNotFound:
                                continue  # lối tắt hỏng
                            except CloudError as e:
                                complete = False
                                errors.append(f"Lỗi đọc lối tắt {f.get('name', tid)}: {e}")
                                continue
                            if tf.get("id") and not tf.get("trashed"):
                                pid = (f.get("parents") or [""])[0]
                                add_file(tf, pid)
                    else:
                        add_file(f)
                page = r.get("nextPageToken")
                if not page:
                    break
        return ListResult(files, complete, errors)

    # ------------------------------------------------------------- nội dung
    def _fetch_thumb_link(self, item_ref: str) -> str:
        r = self._get_file(item_ref, "id,thumbnailLink,hasThumbnail") or {}
        link = r.get("thumbnailLink") or ""
        with self._lock:
            if link:
                self._thumbs[item_ref] = link
            else:
                self._thumbs.pop(item_ref, None)
        return link

    def fetch_image(self, item_ref: str, max_side: int) -> bytes:
        with self._lock:
            link = self._thumbs.get(item_ref)
        fresh = False
        if not link:
            link = self._fetch_thumb_link(item_ref)
            fresh = True
        if not link:
            return self.fetch_original(item_ref)
        try:
            return _http.download(thumb_url(link, max_side), token=self._token)
        except CloudOffline:
            raise
        except CloudError:
            # 403/404: link thumbnail đã hết hạn -> lấy metadata mới một lần.
            if fresh:
                return self.fetch_original(item_ref)
        link = self._fetch_thumb_link(item_ref)
        if not link:
            return self.fetch_original(item_ref)
        try:
            return _http.download(thumb_url(link, max_side), token=self._token)
        except CloudOffline:
            raise
        except CloudError:
            return self.fetch_original(item_ref)

    def fetch_original(self, item_ref: str) -> bytes:
        url = f"{API}/files/{quote(item_ref, safe='')}"
        return _http.request("GET", url, token=self._token,
                             params={"alt": "media", "supportsAllDrives": "true"}, raw=True)

    def web_url(self, item_ref: str) -> str:
        return file_view_url(item_ref)

    # ------------------------------------------------------------ tài khoản
    @classmethod
    def configured(cls) -> bool:
        try:
            return _clients.google_client() is not None
        except Exception:
            return False

    @classmethod
    def for_account(cls, account: str) -> Optional["GoogleDriveProvider"]:
        account = (account or "").lower()
        data = _tokens.load(SCHEME, account)
        if not data:
            return None
        client = _clients.google_client()
        if client is None:
            return None
        session = _oauth.TokenSession(client, SCHEME, account, data)
        return cls(account, session)

    @classmethod
    def login(cls, open_browser=None, cancel=None) -> str:
        client = _clients.google_client()
        if client is None:
            raise CloudAuthError("Chưa cấu hình OAuth client cho Google Drive")
        tok = _oauth.authorize_interactive(client, open_browser=open_browser, cancel=cancel)
        if not tok or not tok.get("refresh_token"):
            raise CloudAuthError("Google không trả về refresh token — hãy đăng nhập lại "
                                 "(gỡ quyền ứng dụng trong tài khoản Google rồi thử lại)")
        access = tok.get("access_token", "")
        about = _http.request("GET", ABOUT_URL, token=lambda force_refresh=False: access,
                              params={"fields": "user(emailAddress,displayName)"}) or {}
        email = ((about.get("user") or {}).get("emailAddress") or "").strip().lower()
        if not email:
            raise CloudAuthError("Không đọc được email tài khoản Google")
        _tokens.save(SCHEME, email, {
            "refresh_token": tok["refresh_token"],
            "access_token": access,
            "expires_at": tok.get("expires_at", 0),
        })
        try:
            _registry.clear()
        except Exception:
            pass
        return email

    @classmethod
    def logout(cls, account: str) -> None:
        account = (account or "").lower()
        try:
            data = _tokens.load(SCHEME, account) or {}
            client = _clients.google_client()
            rt = data.get("refresh_token")
            if client is not None and rt:
                _oauth.revoke(client, rt)
        except Exception:
            pass  # thu hồi là "cố gắng", mất mạng vẫn xoá token cục bộ
        _tokens.delete(SCHEME, account)
        _registry.clear()

    @classmethod
    def accounts(cls) -> List[str]:
        try:
            return list(_tokens.list_accounts(SCHEME))
        except Exception:
            return []
