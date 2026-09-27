"""Kết nối ổ mạng SMB / NAS bằng quyền user thường.

* Kết nối bằng ``WNetAddConnection2W`` (mpr.dll) KHÔNG gán ký tự ổ — dùng thẳng
  đường dẫn UNC ``\\\\server\\share`` để index không phụ thuộc ký tự ổ (khác nhau
  giữa các phiên / lúc chạy tự khởi động).
* Mật khẩu lưu trong Windows Credential Manager của user (``CredWriteW``, kiểu
  ``CRED_TYPE_DOMAIN_PASSWORD``, target = tên server) — đúng chỗ Windows tự tìm khi
  kết nối lại, không bao giờ nằm trong INI. Kết nối lại chỉ cần gọi
  ``connect(share)`` không kèm mật khẩu.
* Ổ đã map (``Z:``) được đổi ra UNC gốc bằng ``WNetGetUniversalNameW``.

Không có API nào ở đây cần quyền Administrator. Trên hệ điều hành khác Windows
các hàm trả về lỗi / giá trị rỗng để phần còn lại của app vẫn chạy.
"""

from __future__ import annotations

import os
import re
from typing import List, Optional, Tuple

from .drives import canonical_drive, unc_server_share

IS_WINDOWS = os.name == "nt"

# Lỗi Win32 thường gặp -> thông báo dễ hiểu.
_MESSAGES = {
    5: "Bị từ chối truy cập (tài khoản không có quyền với share này).",
    53: "Không tìm thấy máy chủ trên mạng (kiểm tra tên/IP, máy NAS đã bật chưa).",
    64: "Kết nối mạng bị ngắt.",
    67: "Không tìm thấy tên share trên máy chủ.",
    86: "Sai mật khẩu.",
    1219: "Đã có kết nối tới máy chủ này bằng tài khoản khác. Ngắt kết nối cũ "
          "(hoặc dùng cùng tài khoản) rồi thử lại.",
    1231: "Không tới được máy chủ (mạng không truy cập được).",
    1326: "Sai tên đăng nhập hoặc mật khẩu.",
    1327: "Tài khoản bị giới hạn đăng nhập.",
    1909: "Tài khoản đã bị khoá.",
    2202: "Tên đăng nhập không hợp lệ.",
}
# Lỗi Win32 cho biết mất kết nối mạng (đáng thử lại), không phải file hỏng.
NETWORK_ERRORS = {51, 53, 54, 55, 59, 64, 65, 67, 121, 1222, 1231, 1232, 1236, 1311}

_UNC_RE = re.compile(r"^\\\\[^\\/]+\\[^\\/]+")


class NetError(OSError):
    def __init__(self, code: int, msg: str = ""):
        self.code = code
        super().__init__(code, msg or _MESSAGES.get(code) or f"Lỗi Windows {code}")

    def __str__(self) -> str:
        return self.strerror or f"Lỗi Windows {self.code}"


def normalize_share(text: str) -> str:
    """'nas/photos', '//nas/photos/', 'smb://nas/photos' -> '\\\\nas\\photos'."""
    s = (text or "").strip().strip('"')
    if not s:
        return ""
    if s.lower().startswith("smb://"):
        s = "\\\\" + s[6:]
    s = s.replace("/", "\\")
    if not s.startswith("\\\\"):
        s = "\\\\" + s.lstrip("\\")
    return s.rstrip("\\")


def share_root(path: str) -> Optional[str]:
    """'\\\\srv\\share\\a\\b' -> '\\\\srv\\share'; None nếu không phải UNC có share."""
    d = canonical_drive(path)
    srv, shr = unc_server_share(d)
    return d if srv and shr else None


def server_of(share: str) -> str:
    srv, _ = unc_server_share(normalize_share(share))
    return srv or ""


def valid_share(share: str) -> bool:
    return bool(_UNC_RE.match(normalize_share(share)))


def is_network_error(e: BaseException) -> bool:
    return isinstance(e, OSError) and getattr(e, "winerror", None) in NETWORK_ERRORS


# ---------------------------------------------------------------------------
# Win32
# ---------------------------------------------------------------------------
if IS_WINDOWS:  # pragma: no cover - chỉ chạy trên Windows
    import ctypes
    from ctypes import wintypes

    _mpr = ctypes.WinDLL("mpr", use_last_error=True)
    _advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    RESOURCETYPE_DISK = 1
    UNIVERSAL_NAME_INFO_LEVEL = 1
    ERROR_MORE_DATA = 234
    ERROR_NOT_CONNECTED = 2250
    CRED_TYPE_DOMAIN_PASSWORD = 2
    CRED_PERSIST_LOCAL_MACHINE = 2
    DRIVE_REMOTE = 4

    class NETRESOURCEW(ctypes.Structure):
        _fields_ = [("dwScope", wintypes.DWORD), ("dwType", wintypes.DWORD),
                    ("dwDisplayType", wintypes.DWORD), ("dwUsage", wintypes.DWORD),
                    ("lpLocalName", wintypes.LPWSTR), ("lpRemoteName", wintypes.LPWSTR),
                    ("lpComment", wintypes.LPWSTR), ("lpProvider", wintypes.LPWSTR)]

    class CREDENTIALW(ctypes.Structure):
        _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD),
                    ("TargetName", wintypes.LPWSTR), ("Comment", wintypes.LPWSTR),
                    ("LastWritten", wintypes.FILETIME), ("CredentialBlobSize", wintypes.DWORD),
                    ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)), ("Persist", wintypes.DWORD),
                    ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
                    ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR)]

    class UNIVERSAL_NAME_INFOW(ctypes.Structure):
        _fields_ = [("lpUniversalName", wintypes.LPWSTR)]

    _mpr.WNetAddConnection2W.argtypes = [ctypes.POINTER(NETRESOURCEW), wintypes.LPCWSTR,
                                         wintypes.LPCWSTR, wintypes.DWORD]
    _mpr.WNetAddConnection2W.restype = wintypes.DWORD
    _mpr.WNetCancelConnection2W.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.BOOL]
    _mpr.WNetCancelConnection2W.restype = wintypes.DWORD
    _mpr.WNetGetUniversalNameW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p,
                                           ctypes.POINTER(wintypes.DWORD)]
    _mpr.WNetGetUniversalNameW.restype = wintypes.DWORD
    _mpr.WNetGetConnectionW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    _mpr.WNetGetConnectionW.restype = wintypes.DWORD
    _advapi.CredWriteW.argtypes = [ctypes.POINTER(CREDENTIALW), wintypes.DWORD]
    _advapi.CredWriteW.restype = wintypes.BOOL
    _advapi.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  ctypes.POINTER(ctypes.POINTER(CREDENTIALW))]
    _advapi.CredReadW.restype = wintypes.BOOL
    _advapi.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    _advapi.CredDeleteW.restype = wintypes.BOOL
    _advapi.CredFree.argtypes = [ctypes.c_void_p]
    _kernel32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    _kernel32.GetDriveTypeW.restype = wintypes.UINT
    _kernel32.GetLogicalDrives.restype = wintypes.DWORD


def _require_windows() -> None:
    if not IS_WINDOWS:
        raise NetError(50, "Chỉ hỗ trợ trên Windows.")


def connect(share: str, user: Optional[str] = None, password: Optional[str] = None) -> None:
    """Kết nối tới \\\\server\\share (không gán ký tự ổ). user/password None ->
    Windows dùng thông tin đã lưu trong Credential Manager / phiên đăng nhập."""
    _require_windows()
    share = normalize_share(share)
    nr = NETRESOURCEW()
    nr.dwType = RESOURCETYPE_DISK
    nr.lpRemoteName = share
    rc = _mpr.WNetAddConnection2W(ctypes.byref(nr), password or None, user or None, 0)
    if rc == 1219 and not user and os.path.isdir(share + "\\"):
        return  # đã có kết nối (khác tài khoản) nhưng share vẫn đọc được
    if rc:
        raise NetError(rc)


def disconnect(share: str) -> None:
    if IS_WINDOWS:
        _mpr.WNetCancelConnection2W(normalize_share(share), 0, False)


def save_credential(server: str, user: str, password: str) -> None:
    """Lưu mật khẩu vào Credential Manager của user (target = tên server)."""
    _require_windows()
    blob = (password or "").encode("utf-16-le")
    buf = (ctypes.c_ubyte * max(1, len(blob))).from_buffer_copy(blob or b"\0")
    cred = CREDENTIALW()
    cred.Type = CRED_TYPE_DOMAIN_PASSWORD
    cred.TargetName = server
    cred.CredentialBlobSize = len(blob)
    cred.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
    cred.Persist = CRED_PERSIST_LOCAL_MACHINE
    cred.UserName = user
    if not _advapi.CredWriteW(ctypes.byref(cred), 0):
        raise NetError(ctypes.get_last_error(), "Không lưu được mật khẩu vào Credential Manager.")


def credential_user(server: str) -> Optional[str]:
    """Tên đăng nhập đã lưu cho server (không đọc mật khẩu), None nếu chưa có."""
    if not IS_WINDOWS or not server:
        return None
    p = ctypes.POINTER(CREDENTIALW)()
    if not _advapi.CredReadW(server, CRED_TYPE_DOMAIN_PASSWORD, 0, ctypes.byref(p)):
        return None
    try:
        return p.contents.UserName or ""
    finally:
        _advapi.CredFree(p)


def delete_credential(server: str) -> None:
    if IS_WINDOWS and server:
        _advapi.CredDeleteW(server, CRED_TYPE_DOMAIN_PASSWORD, 0)


def is_remote_letter(path: str) -> bool:
    """'Z:\\...' là ổ mạng đã map?"""
    if not IS_WINDOWS:
        return False
    m = re.match(r"^([A-Za-z]):", str(path or ""))
    return bool(m) and _kernel32.GetDriveTypeW(m.group(1).upper() + ":\\") == DRIVE_REMOTE


def _connection_of(letter: str) -> Optional[str]:
    size = wintypes.DWORD(1024)
    buf = ctypes.create_unicode_buffer(size.value)
    rc = _mpr.WNetGetConnectionW(letter, buf, ctypes.byref(size))
    return buf.value if rc == 0 and buf.value else None


def to_unc(path: str) -> Optional[str]:
    """Đường dẫn trên ổ map ('Z:\\Anh') -> UNC ('\\\\nas\\photos\\Anh'); None nếu không phải."""
    if not is_remote_letter(path):
        return None
    size = wintypes.DWORD(0)
    rc = _mpr.WNetGetUniversalNameW(path, UNIVERSAL_NAME_INFO_LEVEL, None, ctypes.byref(size))
    if rc == ERROR_MORE_DATA and size.value:
        buf = ctypes.create_string_buffer(size.value)
        rc = _mpr.WNetGetUniversalNameW(path, UNIVERSAL_NAME_INFO_LEVEL, buf, ctypes.byref(size))
        if rc == 0:
            return ctypes.cast(buf, ctypes.POINTER(UNIVERSAL_NAME_INFOW)).contents.lpUniversalName
    remote = _connection_of(path[:2].upper())  # ổ mất kết nối: vẫn đọc được từ registry của user
    if remote:
        rest = str(path)[2:].lstrip("\\/")
        return remote.rstrip("\\") + ("\\" + rest.replace("/", "\\") if rest else "")
    return None


def mapped_drives() -> List[Tuple[str, str]]:
    """[(‘Z:’, ‘\\\\nas\\photos’), ...] — các ổ mạng user đã map."""
    if not IS_WINDOWS:
        return []
    out = []
    mask = _kernel32.GetLogicalDrives()
    for i in range(26):
        if mask & (1 << i):
            letter = f"{chr(65 + i)}:"
            if _kernel32.GetDriveTypeW(letter + "\\") == DRIVE_REMOTE:
                remote = _connection_of(letter)
                if remote:
                    out.append((letter, remote))
    return out


def reconnect(shares: List[str]) -> List[Tuple[str, Optional[str]]]:
    """Kết nối lại các share đã lưu. Trả về [(share, lỗi|None)]."""
    out = []
    for s in shares:
        try:
            connect(s)
            out.append((s, None))
        except OSError as e:
            out.append((s, str(e)))
    return out
