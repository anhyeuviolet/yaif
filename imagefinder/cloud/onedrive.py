"""OneDrive qua Microsoft Graph v1.0 (chỉ thư viện chuẩn, đi qua ``cloud.http``).

* Đăng nhập OAuth loopback (``cloud.oauth``, PKCE, public client), scope
  ``offline_access openid profile User.Read Files.Read``; token lưu bằng
  ``cloud.tokens`` theo mail / userPrincipalName (chữ thường). Refresh token xoay vòng
  mỗi lần dùng — ``oauth.TokenSession`` tự lưu bản mới.
* Ref của thư mục / file: ``<driveId>~<itemId>`` (drive id công ty bắt đầu bằng ``b!``,
  item id cá nhân chứa ``!`` nên dùng ``~`` làm dấu phân cách; cả hai không chứa ``~``).
* ``root_folders``: chỉ OneDrive của chính tài khoản. Thư viện SharePoint / Teams và
  "Được chia sẻ với tôi" KHÔNG hỗ trợ (scope ``Files.Read`` không đọc được site khác,
  ``sharedWithMe`` sắp bị bỏ). Thư mục người khác chia sẻ mà user đã "Thêm lối tắt vào
  My files" (``remoteItem``) thì được duyệt theo drive của chủ sở hữu.
* ``list_images``: duyệt BFS theo từng tầng, mỗi tầng đọc song song tối đa
  ``LIST_WORKERS`` thư mục (``children`` + ``@odata.nextLink``). Delta query chưa dùng
  (chỉ ổn định ở gốc drive).
* Chỉ nhận ảnh PIL đọc được (đuôi trong ``imaging.ALLOWED_EXTS``); HEIC / RAW bị bỏ qua.
* ``fetch_image`` dùng thumbnail cỡ ``c<N>x<N>`` (Graph trả ảnh đã xoay đúng chiều);
  không có thumbnail (404) -> tải bản gốc. Nội dung đi qua redirect tới URL ký sẵn ở
  host khác — ``http.download`` không gửi token sang đó.
"""

from __future__ import annotations

import re
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple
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
from . import clients as _clients
from . import http as _http
from . import oauth as _oauth
from . import registry as _registry
from . import tokens as _tokens

SCHEME = "onedrive"
GRAPH = "https://graph.microsoft.com/v1.0"
SEP = "~"
PAGE_SIZE = 200
LIST_WORKERS = 4
CHILD_SELECT = ("id,name,size,file,image,folder,remoteItem,lastModifiedDateTime,webUrl,"
                "parentReference,deleted,fileSystemInfo")
SUBFOLDER_SELECT = "id,name,folder,remoteItem,parentReference"
BUSINESS_SUFFIX = " (công ty/trường học)"
STOPPED = "Đã dừng"

_TIME_RE = re.compile(r"(\d{4})-(\d\d)-(\d\d)[Tt ](\d\d):(\d\d):(\d\d)(?:\.\d+)?"
                      r"(?:([Zz])|([+-])(\d\d):?(\d\d))?$")


def _allowed_exts():
    try:
        from ..imaging import ALLOWED_EXTS
        return ALLOWED_EXTS
    except Exception:  # pragma: no cover - imaging luôn có
        return {".jpg", ".jpeg", ".jpe", ".jfif", ".png", ".bmp", ".webp", ".tif", ".tiff", ".gif"}


def is_supported_image(name: str) -> bool:
    n = (name or "").lower()
    dot = n.rfind(".")
    return dot >= 0 and n[dot:] in _allowed_exts()


def parse_time(s: str) -> int:
    """RFC3339 ('2024-05-01T10:20:30.1234567Z', có/không phần lẻ giây, múi giờ) -> epoch
    giây. Lỗi -> 0. Không dùng ``fromisoformat`` vì Graph trả tới 7 chữ số lẻ."""
    m = _TIME_RE.match((s or "").strip())
    if not m:
        return 0
    y, mo, d, h, mi, se = (int(x) for x in m.groups()[:6])
    try:
        ts = datetime(y, mo, d, h, mi, se, tzinfo=timezone.utc).timestamp()
    except ValueError:
        return 0
    if m.group(8):  # độ lệch múi giờ: giờ địa phương = UTC + offset
        off = int(m.group(9)) * 3600 + int(m.group(10)) * 60
        ts -= off if m.group(8) == "+" else -off
    return int(ts)


def make_ref(drive_id: str, item_id: str) -> str:
    return f"{drive_id}{SEP}{item_id}"


def split_ref(ref: str) -> Tuple[str, str]:
    """'<driveId>~<itemId>' -> (driveId, itemId). Sai dạng -> ValueError."""
    d, sep, i = str(ref or "").partition(SEP)
    if not sep or not d or not i or SEP in i:
        raise ValueError(f"Ref OneDrive không hợp lệ: {ref!r}")
    return d, i


def _item_url(drive_id: str, item_id: str) -> str:
    return f"{GRAPH}/drives/{quote(drive_id, safe='')}/items/{quote(item_id, safe='')}"


def _display_path(parent_path: str) -> str:
    """parentReference.path ('/drive/root:/Ảnh/2024') -> 'OneDrive/Ảnh/2024'."""
    p = parent_path or ""
    if ":" in p:
        p = p.split(":", 1)[1]
    else:
        return ""
    p = p.strip("/")
    return "OneDrive" + ("/" + p if p else "")


def _sort_key(name: str):
    """Khoá sắp xếp không phân biệt dấu / hoa thường ('Ảnh' cạnh 'Anh')."""
    n = unicodedata.normalize("NFD", (name or "").replace("đ", "d").replace("Đ", "D"))
    base = "".join(c for c in n if not unicodedata.combining(c)).casefold()
    return base, name


def _mtime(src: dict, it: dict) -> int:
    """Ưu tiên fileSystemInfo.lastModifiedDateTime (client đồng bộ OneDrive đặt làm mtime
    của file trên máy -> nhận ra bản đồng bộ trùng); thiếu thì dùng lastModifiedDateTime."""
    for d in (src, it):
        t = parse_time((d.get("fileSystemInfo") or {}).get("lastModifiedDateTime") or "")
        if t:
            return t
    return parse_time(src.get("lastModifiedDateTime") or it.get("lastModifiedDateTime") or "")


def normalize_account(account: str) -> str:
    """Chuỗi tài khoản dùng trong URI / INI: chữ thường, mã hoá phần trăm các ký tự
    '#', '/', '|'... (UPN khách dạng ``x_gmail.com#EXT#@tenant``)."""
    a = (account or "").strip().lower()
    if any(c in a for c in "#/|"):
        a = quote(a, safe="@._-+").lower()  # mọi nơi khác so khớp account chữ thường
    return a


def _status(e: Exception) -> int:
    try:
        return int(getattr(e, "status", 0) or 0)
    except (TypeError, ValueError):
        return 0


class OneDriveProvider(Provider):
    scheme = SCHEME
    label = "OneDrive"

    def __init__(self, account: str, token=None):
        super().__init__(account)
        self._token = token  # callable(force_refresh=False) -> str
        self._lock = threading.Lock()
        self._web_urls: Dict[str, str] = {}

    # ------------------------------------------------------------------ API
    def _get(self, url: str, params=None, stop=None) -> dict:
        if not url.startswith("http"):
            url = GRAPH + url
        return _http.request("GET", url, token=self._token, params=params, stop=stop) or {}

    def _remember_url(self, ref: str, url: str) -> None:
        if ref and url:
            with self._lock:
                self._web_urls[ref] = url

    def _children(self, drive_id: str, item_id: str, select: str, stop=None) -> List[dict]:
        """Mọi item con (theo @odata.nextLink). Dừng giữa chừng -> CloudOffline('Đã dừng')."""
        out: List[dict] = []
        url = _item_url(drive_id, item_id) + "/children"
        params: Optional[dict] = {"$select": select, "$top": str(PAGE_SIZE)}
        while url:
            if stop is not None and stop.is_set():
                raise _stopped()
            r = self._get(url, params, stop=stop)
            out.extend(r.get("value") or [])
            url = r.get("@odata.nextLink") or ""
            params = None  # nextLink đã chứa sẵn query
        return out

    # --------------------------------------------------------------- duyệt
    def root_folders(self) -> List[CloudFolder]:
        drive = self._get("/me/drive", {"$select": "id,driveType,name"})
        root = self._get("/me/drive/root", {"$select": "id,name"})
        did, rid = drive.get("id") or "", root.get("id") or ""
        if not did or not rid:
            raise CloudError("Không đọc được thông tin OneDrive của tài khoản")
        name = "OneDrive"
        if (drive.get("driveType") or "").lower() == "business":
            name += BUSINESS_SUFFIX
        return [CloudFolder(make_ref(did, rid), name, "OneDrive")]

    @staticmethod
    def _folder_target(item: dict, drive_id: str) -> Optional[Tuple[str, str, bool]]:
        """(driveId, itemId, là_lối_tắt) nếu item là thư mục (kể cả lối tắt remoteItem)."""
        if item.get("deleted"):
            return None
        if item.get("folder") is not None and item.get("id"):
            return drive_id, item["id"], False
        rem = item.get("remoteItem") or {}
        if rem.get("folder") is not None and rem.get("id"):
            rd = (rem.get("parentReference") or {}).get("driveId") or drive_id
            return rd, rem["id"], True
        return None

    def list_subfolders(self, folder_ref: str) -> List[CloudFolder]:
        d, i = split_ref(folder_ref)
        out: List[CloudFolder] = []
        for it in self._children(d, i, SUBFOLDER_SELECT):
            t = self._folder_target(it, d)
            if t is None:
                continue
            name = it.get("name") or t[1]
            out.append(CloudFolder(make_ref(t[0], t[1]), name))
        out.sort(key=lambda f: _sort_key(f.name))
        return out

    def folder_info(self, folder_ref: str) -> CloudFolder:
        d, i = split_ref(folder_ref)
        r = self._get(_item_url(d, i), {"$select": "id,name,parentReference,webUrl"})
        rid = r.get("id") or i
        ref = make_ref(d, rid)
        self._remember_url(ref, r.get("webUrl") or "")
        pref = r.get("parentReference") or {}
        if not pref.get("id"):  # gốc drive không có thư mục cha
            return CloudFolder(ref, "OneDrive", "OneDrive")
        name = r.get("name") or rid
        base = _display_path(pref.get("path") or "")
        return CloudFolder(ref, name, f"{base}/{name}" if base else "")

    def _to_cloud_file(self, it: dict, drive_id: str, parent_url: str) -> Optional[CloudFile]:
        """Item file (hoặc lối tắt remoteItem tới file) -> CloudFile; không phải ảnh -> None."""
        if it.get("deleted") or not it.get("id"):
            return None
        name = it.get("name") or ""
        src, did = it, drive_id
        if it.get("file") is None:
            rem = it.get("remoteItem") or {}
            if rem.get("file") is None or not rem.get("id"):
                return None
            src = rem
            did = (rem.get("parentReference") or {}).get("driveId") or drive_id
            name = name or rem.get("name") or ""
        if not is_supported_image(name):
            return None
        f = src.get("file") or {}
        hashes = f.get("hashes") or {}
        img = src.get("image") or it.get("image") or {}
        try:
            size = int(src.get("size") or it.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        ref = make_ref(did, src["id"])
        web = src.get("webUrl") or it.get("webUrl") or ""
        self._remember_url(ref, web)
        return CloudFile(
            item_ref=ref,
            name=name or src["id"],
            mtime=_mtime(src, it),
            size=size,
            mime=f.get("mimeType", ""),
            web_url=web,
            parent_url=parent_url,
            hash=hashes.get("sha1Hash") or hashes.get("quickXorHash") or "",
            width=int(img.get("width") or 0),
            height=int(img.get("height") or 0),
        )

    def list_images(self, folder_ref: str, stop=None) -> ListResult:
        d0, i0 = split_ref(folder_ref)
        files: List[CloudFile] = []
        errors: List[str] = []
        complete = True

        def stopped() -> bool:
            return bool(stop is not None and stop.is_set())

        # webUrl của thư mục gốc (để mở thư mục chứa ảnh nằm ngay ở gốc).
        try:
            root = self._get(_item_url(d0, i0), {"$select": "id,name,webUrl"}, stop=stop)
        except (CloudAuthError, CloudOffline):
            if stopped():
                return ListResult(files, False, [STOPPED])
            raise
        except CloudError as e:
            return ListResult(files, False, [f"Lỗi đọc thư mục {folder_ref}: {e}"])

        # (driveId, itemId, webUrl, là_lối_tắt, tên hiển thị)
        level = [(d0, i0, root.get("webUrl") or "", False, root.get("name") or folder_ref)]
        visited = {(d0.lower(), i0.lower())}
        seen_files = set()

        def fetch(node):
            d, i = node[0], node[1]
            try:
                return node, self._children(d, i, CHILD_SELECT, stop=stop), None
            except Exception as e:  # xử lý ở luồng chính
                return node, None, e

        with ThreadPoolExecutor(max_workers=LIST_WORKERS,
                                thread_name_prefix="onedrive-list") as pool:
            while level:
                if stopped():
                    return ListResult(files, False, errors + [STOPPED])
                nxt = []
                for node, items, err in pool.map(fetch, level):
                    d, i, web, remote, label = node
                    if err is not None:
                        if stopped():
                            return ListResult(files, False, errors + [STOPPED])
                        if isinstance(err, (CloudAuthError, CloudOffline)):
                            raise err
                        if not isinstance(err, CloudError):
                            raise err
                        if remote and (isinstance(err, CloudNotFound)
                                       or _status(err) in (403, 404)):
                            # Lối tắt tới thư mục không còn quyền / đã xoá: bỏ qua vĩnh viễn,
                            # không chặn việc dọn index.
                            errors.append(f"Bỏ qua lối tắt không truy cập được {label}: {err}")
                        else:
                            complete = False
                            errors.append(f"Lỗi đọc thư mục {label}: {err}")
                        continue
                    for it in items:
                        t = self._folder_target(it, d)
                        if t is not None:
                            key = (t[0].lower(), t[1].lower())
                            if key in visited:
                                continue
                            visited.add(key)
                            sub_web = it.get("webUrl") or (it.get("remoteItem") or {}).get(
                                "webUrl") or ""
                            self._remember_url(make_ref(t[0], t[1]), sub_web)
                            nxt.append((t[0], t[1], sub_web, t[2], it.get("name") or t[1]))
                            continue
                        cf = self._to_cloud_file(it, d, web)
                        if cf is None:
                            continue
                        k = cf.item_ref.lower()
                        if k in seen_files:
                            continue
                        seen_files.add(k)
                        files.append(cf)
                level = nxt
        return ListResult(files, complete, errors)

    # ------------------------------------------------------------- nội dung
    def fetch_image(self, item_ref: str, max_side: int) -> bytes:
        d, i = split_ref(item_ref)
        n = max(1, int(max_side))
        url = f"{_item_url(d, i)}/thumbnails/0/c{n}x{n}/content"
        try:
            return _http.download(url, token=self._token)
        except (CloudAuthError, CloudOffline):
            raise
        except CloudError:
            # 404: không có thumbnail (định dạng lạ, file mới tải lên...) -> bản gốc.
            return self.fetch_original(item_ref)

    def fetch_original(self, item_ref: str) -> bytes:
        d, i = split_ref(item_ref)
        return _http.download(f"{_item_url(d, i)}/content", token=self._token)

    def web_url(self, item_ref: str) -> str:
        with self._lock:
            url = self._web_urls.get(item_ref)
        if url:
            return url
        d, i = split_ref(item_ref)
        r = self._get(_item_url(d, i), {"$select": "webUrl"})
        url = r.get("webUrl") or ""
        self._remember_url(item_ref, url)
        return url

    # ------------------------------------------------------------ tài khoản
    @classmethod
    def configured(cls) -> bool:
        try:
            return _clients.microsoft_client() is not None
        except Exception:
            return False

    @classmethod
    def for_account(cls, account: str) -> Optional["OneDriveProvider"]:
        account = (account or "").lower()
        data = _tokens.load(SCHEME, account)
        if not data:
            return None
        client = _clients.microsoft_client()
        if client is None:
            return None
        session = _oauth.TokenSession(client, SCHEME, account, data)
        return cls(account, session)

    @classmethod
    def login(cls, open_browser=None, cancel=None) -> str:
        client = _clients.microsoft_client()
        if client is None:
            raise CloudAuthError("Chưa cấu hình OAuth client cho OneDrive")
        tok = _oauth.authorize_interactive(client, open_browser=open_browser, cancel=cancel)
        if not tok or not tok.get("refresh_token"):
            raise CloudAuthError("Microsoft không trả về refresh token — hãy đăng nhập lại")
        access = tok.get("access_token", "")
        me = _http.request("GET", GRAPH + "/me", token=lambda force_refresh=False: access,
                           params={"$select": "displayName,mail,userPrincipalName"}) or {}
        account = normalize_account(me.get("mail") or me.get("userPrincipalName") or "")
        if not account:
            raise CloudAuthError("Không đọc được email tài khoản Microsoft")
        _tokens.save(SCHEME, account, {
            "refresh_token": tok["refresh_token"],
            "access_token": access,
            "expires_at": tok.get("expires_at", 0),
        })
        try:
            _registry.clear()
        except Exception:
            pass
        return account

    @classmethod
    def logout(cls, account: str) -> None:
        # Microsoft identity v2 không có endpoint thu hồi refresh token đơn giản cho
        # public client -> chỉ xoá token cục bộ (user có thể gỡ quyền ứng dụng tại
        # https://account.live.com/consent/Manage hoặc myapps.microsoft.com).
        _tokens.delete(SCHEME, (account or "").lower())
        _registry.clear()

    @classmethod
    def accounts(cls) -> List[str]:
        try:
            return list(_tokens.list_accounts(SCHEME))
        except Exception:
            return []


def _stopped() -> CloudOffline:
    e = CloudOffline(STOPPED)
    e.status = 0
    e.reason = ""
    return e
