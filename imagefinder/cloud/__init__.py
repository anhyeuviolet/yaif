"""Nguồn ảnh trên mây đọc thẳng qua API (Google Drive, OneDrive / Microsoft Graph).

Không cần client đồng bộ, không gắn ổ đĩa, chạy bằng tài khoản User thường.

Đường dẫn trong index (URI) — KHÔNG đi qua ``os.path.normpath`` (xem
``imaging.norm_path`` / ``imaging.path_key``)::

    gdrive://<account>/<rootFolderId>/<fileId>/<tên file>
    onedrive://<account>/<rootRef>/<driveId>~<itemId>/<tên file>

* ``<account>``: email tài khoản (chữ thường) — cũng là "ổ" trong bộ lọc phân vùng
  (``canonical_drive`` -> ``gdrive://<account>``).
* ``<rootFolderId>`` / ``<rootRef>``: thư mục gốc user đã chọn (đúng chuỗi trong
  ``image_roots``), nên ``ScanResult.prunable`` dùng lại logic tiền tố như thư mục
  thường: ``gdrive://acct/<rootFolderId>`` là "root" của mọi file bên dưới.
* Tên file ở cuối để ``Path(path).name`` vẫn ra tên hiển thị. Đổi tên file -> URI
  khác -> index lại đúng ảnh đó (rẻ).

Thư mục gốc trong ``image_roots``::

    gdrive://<account>/<folderId>#<tên hiển thị>
    onedrive://<account>/<driveId>~<itemId>#<tên hiển thị>

(phần ``#...`` chỉ để hiển thị, bị bỏ khi so khớp.)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Iterator, List, Optional, Tuple

SCHEMES = ("gdrive", "onedrive")
PROVIDER_LABELS = {"gdrive": "Google Drive", "onedrive": "OneDrive"}


def is_cloud(p) -> bool:
    s = str(p or "")
    return any(s.startswith(sc + "://") for sc in SCHEMES)


def strip_label(uri: str) -> str:
    """Bỏ phần ``#tên hiển thị`` của một root."""
    return str(uri).split("#", 1)[0].rstrip("/")


def root_label(uri: str) -> str:
    s = str(uri)
    return s.split("#", 1)[1] if "#" in s else ""


@dataclass(frozen=True)
class CloudURI:
    scheme: str
    account: str
    parts: Tuple[str, ...]  # các đoạn sau account

    @classmethod
    def parse(cls, uri: str) -> "CloudURI":
        s = strip_label(uri)
        scheme, sep, rest = s.partition("://")
        if not sep or scheme not in SCHEMES:
            raise ValueError(f"Không phải URI đám mây: {uri}")
        segs = rest.split("/")
        if not segs or not segs[0]:
            raise ValueError(f"Thiếu tài khoản trong URI: {uri}")
        return cls(scheme, segs[0], tuple(segs[1:]))

    @property
    def drive(self) -> str:
        return f"{self.scheme}://{self.account}"

    @property
    def root_ref(self) -> str:
        return self.parts[0] if self.parts else ""

    @property
    def item_ref(self) -> str:
        """Id file (với file trong index)."""
        return self.parts[1] if len(self.parts) > 1 else ""

    @property
    def name(self) -> str:
        return self.parts[-1] if len(self.parts) > 2 else ""


def cloud_drive(p) -> str:
    """'gdrive://a@b.com/x/y/z.jpg' -> 'gdrive://a@b.com'."""
    try:
        return CloudURI.parse(str(p)).drive
    except ValueError:
        return str(p)


def safe_name(name: str) -> str:
    """Tên file an toàn để nằm trong URI / INI (bỏ '/', '\\', '|', '#', xuống dòng)."""
    out = "".join("_" if c in "/\\|#\r\n\t" else c for c in (name or "").strip())
    return out or "image"


def file_uri(scheme: str, account: str, root_ref: str, item_ref: str, name: str) -> str:
    return f"{scheme}://{account}/{root_ref}/{item_ref}/{safe_name(name)}"


def root_uri(scheme: str, account: str, root_ref: str, label: str = "") -> str:
    u = f"{scheme}://{account}/{root_ref}"
    return u + ("#" + safe_name(label) if label else "")


def drive_label(drive: str) -> str:
    """'gdrive://a@b.com' -> 'Google Drive · a@b.com' (hiển thị)."""
    try:
        u = CloudURI.parse(drive)
    except ValueError:
        return drive
    return f"{PROVIDER_LABELS[u.scheme]} · {u.account}"


# ---------------------------------------------------------------------------
# Lỗi
# ---------------------------------------------------------------------------
class CloudError(Exception):
    """Lỗi chung khi gọi API."""


class CloudOffline(CloudError):
    """Mất mạng / máy chủ lỗi tạm thời / hết lượt gọi API: KHÔNG prune, để lần sau."""


class CloudAuthError(CloudError):
    """Token hết hạn hoặc bị thu hồi -> cần đăng nhập lại. Không prune."""


class CloudNotFound(CloudError):
    """File / thư mục không còn (404)."""


# ---------------------------------------------------------------------------
# Dữ liệu
# ---------------------------------------------------------------------------
@dataclass
class CloudFile:
    item_ref: str          # Google: fileId; OneDrive: '<driveId>~<itemId>'
    name: str
    mtime: int             # epoch giây
    size: int
    mime: str = ""
    web_url: str = ""      # mở ảnh gốc trong trình duyệt
    parent_url: str = ""   # mở thư mục chứa trong trình duyệt (nếu có)
    hash: str = ""         # md5 (Google) / sha1 hoặc quickXor (OneDrive)
    width: int = 0
    height: int = 0
    extra: Dict[str, str] = field(default_factory=dict)


@dataclass
class CloudFolder:
    ref: str               # Google: folderId; OneDrive: '<driveId>~<itemId>'
    name: str
    path: str = ""         # đường dẫn hiển thị ('My Drive/Ảnh/2024')


@dataclass
class ListResult:
    files: List[CloudFile]
    complete: bool         # False -> có thư mục con lỗi: không được prune
    errors: List[str] = field(default_factory=list)


class Provider:
    """Giao diện chung cho mỗi dịch vụ. Một đối tượng = một tài khoản đã đăng nhập.

    Mọi phương thức có thể ném CloudOffline / CloudAuthError / CloudNotFound / CloudError.
    Đối tượng phải an toàn khi gọi từ nhiều luồng (indexer đọc ảnh song song).
    """

    scheme: str = ""
    label: str = ""

    def __init__(self, account: str):
        self.account = account

    # --- duyệt ---
    def root_folders(self) -> List[CloudFolder]:
        """Các điểm bắt đầu để chọn thư mục (My Drive, Shared drives / OneDrive gốc...)."""
        raise NotImplementedError

    def list_subfolders(self, folder_ref: str) -> List[CloudFolder]:
        raise NotImplementedError

    def folder_info(self, folder_ref: str) -> CloudFolder:
        raise NotImplementedError

    def list_images(self, folder_ref: str, stop=None) -> ListResult:
        """Mọi ảnh (đệ quy) dưới thư mục. Chỉ metadata, không tải nội dung."""
        raise NotImplementedError

    # --- nội dung ---
    def fetch_image(self, item_ref: str, max_side: int) -> bytes:
        """Ảnh đã thu nhỏ (thumbnail cạnh dài ~max_side, đã xoay đúng) nếu dịch vụ cho;
        không có thumbnail -> bản gốc. Trả bytes của một file ảnh PIL đọc được."""
        raise NotImplementedError

    def fetch_original(self, item_ref: str) -> bytes:
        raise NotImplementedError

    def web_url(self, item_ref: str) -> str:
        raise NotImplementedError

    # --- tài khoản (classmethod, cài đặt ở từng dịch vụ) ---
    @classmethod
    def for_account(cls, account: str) -> Optional["Provider"]:
        """Provider từ token đã lưu; None nếu chưa đăng nhập tài khoản này."""
        raise NotImplementedError

    @classmethod
    def configured(cls) -> bool:
        """Đã có OAuth client (client id...) để đăng nhập chưa."""
        raise NotImplementedError

    @classmethod
    def login(cls, open_browser=None, cancel=None) -> str:
        """Mở trình duyệt đăng nhập (loopback 127.0.0.1), lưu token, trả về account."""
        raise NotImplementedError

    @classmethod
    def logout(cls, account: str) -> None:
        """Thu hồi token (nếu được) và xoá token đã lưu."""
        raise NotImplementedError

    @classmethod
    def accounts(cls) -> List[str]:
        """Các tài khoản đã đăng nhập (có token lưu)."""
        raise NotImplementedError
