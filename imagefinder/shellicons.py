"""Icon của Windows theo đuôi tệp, giống hình hiện trong Explorer trên chính máy này.

Chỉ hỏi theo đuôi (``SHGFI_USEFILEATTRIBUTES``), không mở hay chạm tới tệp thật nên ổ mạng không làm chậm.
Đuôi chưa có phần mềm nào đăng ký thì Windows trả tờ giấy trắng: báo ``None`` để giao diện tự vẽ icon bù.
"""

from __future__ import annotations

import ctypes
import io
import os
import re
import threading
from ctypes import wintypes
from typing import Dict, Iterable, Optional

from PIL import Image, ImageChops, ImageStat

FOLDER = "*folder"  # đuôi tệp thật không chứa được dấu *
MAX_ITEMS = 300
_UNKNOWN = "yaifkhongdangky"

_ATTR_DIR, _ATTR_FILE = 0x10, 0x80
_SYSICONINDEX, _USEFILEATTRIBUTES = 0x4000, 0x10
_LIST_48 = 2  # SHIL_EXTRALARGE
_ILD_TRANSPARENT, _DI_NORMAL = 1, 3
_VT_RELEASE, _VT_GETICON, _VT_GETICONSIZE = 2, 10, 16

_lock = threading.Lock()


class _FileInfo(ctypes.Structure):
    _fields_ = [("hIcon", wintypes.HICON), ("iIcon", ctypes.c_int), ("dwAttributes", wintypes.DWORD),
                ("szDisplayName", wintypes.WCHAR * 260), ("szTypeName", wintypes.WCHAR * 80)]


class _BitmapInfo(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG), ("biYPelsPerMeter", wintypes.LONG),
                ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD), ("colors", wintypes.DWORD * 3)]


def _libs():
    shell, user, gdi = (ctypes.WinDLL(n) for n in ("shell32", "user32", "gdi32"))
    shell.SHGetFileInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(_FileInfo), wintypes.UINT,
                                     wintypes.UINT]
    shell.SHGetFileInfoW.restype = ctypes.c_size_t
    shell.SHGetImageList.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
    shell.SHGetImageList.restype = ctypes.c_long
    gdi.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi.CreateCompatibleDC.restype = wintypes.HDC
    gdi.CreateDIBSection.argtypes = [wintypes.HDC, ctypes.POINTER(_BitmapInfo), wintypes.UINT,
                                     ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD]
    gdi.CreateDIBSection.restype = wintypes.HBITMAP
    gdi.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi.SelectObject.restype = wintypes.HGDIOBJ
    gdi.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi.DeleteDC.argtypes = [wintypes.HDC]
    user.DrawIconEx.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.HICON, ctypes.c_int, ctypes.c_int,
                                wintypes.UINT, wintypes.HBRUSH, wintypes.UINT]
    user.DestroyIcon.argtypes = [wintypes.HICON]
    return shell, user, gdi


class _Reader:
    """Danh sách icon hệ thống cỡ 48. Dùng trong đúng một luồng đã khởi tạo COM."""

    _IID = bytes.fromhex("2659eb462e5817409fdfe8998daa0950")  # IImageList

    def __init__(self):
        self.shell, self.user, self.gdi = _libs()
        self.list = ctypes.c_void_p()
        hr = self.shell.SHGetImageList(_LIST_48, self._IID, ctypes.byref(self.list))
        if hr != 0 or not self.list:
            raise OSError(f"SHGetImageList: {hr & 0xFFFFFFFF:#x}")
        self.vt = ctypes.cast(ctypes.cast(self.list, ctypes.POINTER(ctypes.c_void_p))[0],
                              ctypes.POINTER(ctypes.c_void_p))
        cx, cy = ctypes.c_int(), ctypes.c_int()
        ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int))(
            self.vt[_VT_GETICONSIZE])(self.list, ctypes.byref(cx), ctypes.byref(cy))
        self.size = max(16, min(256, cx.value or 48))

    def close(self) -> None:
        ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(self.vt[_VT_RELEASE])(self.list)

    def index(self, key: str) -> int:
        info = _FileInfo()
        name, attr = ("x", _ATTR_DIR) if key == FOLDER else (f"x.{key}", _ATTR_FILE)
        ok = self.shell.SHGetFileInfoW(name, attr, ctypes.byref(info), ctypes.sizeof(info),
                                       _SYSICONINDEX | _USEFILEATTRIBUTES)
        return info.iIcon if ok else -1

    def image(self, index: int) -> Optional[Image.Image]:
        icon = wintypes.HICON()
        get = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_int, wintypes.UINT,
                                 ctypes.POINTER(wintypes.HICON))(self.vt[_VT_GETICON])
        if index < 0 or get(self.list, index, _ILD_TRANSPARENT, ctypes.byref(icon)) != 0 or not icon:
            return None
        n = self.size
        dc = self.gdi.CreateCompatibleDC(None)
        bmp = old = None
        try:
            info = _BitmapInfo(biSize=40, biWidth=n, biHeight=-n, biPlanes=1, biBitCount=32)
            bits = ctypes.c_void_p()
            bmp = self.gdi.CreateDIBSection(dc, ctypes.byref(info), 0, ctypes.byref(bits), None, 0)
            if not bmp:
                return None
            old = self.gdi.SelectObject(dc, bmp)
            if not self.user.DrawIconEx(dc, 0, 0, icon, n, n, 0, None, _DI_NORMAL):
                return None
            self.gdi.GdiFlush()
            raw = ctypes.string_at(bits, n * n * 4)
        finally:
            if old:
                self.gdi.SelectObject(dc, old)
            if bmp:
                self.gdi.DeleteObject(bmp)
            self.gdi.DeleteDC(dc)
            self.user.DestroyIcon(icon)
        # Windows vẽ ra màu đã nhân sẵn độ trong (premultiplied).
        return Image.frombuffer("RGBa", (n, n), raw, "raw", "BGRa", 0, 1).convert("RGBA")


def _png(im: Image.Image) -> bytes:
    out = io.BytesIO()
    im.save(out, "PNG")
    return out.getvalue()


def _is_blank(im: Image.Image, blank: Optional[Image.Image]) -> bool:
    """Tờ giấy trắng mặc định. So gần đúng: phần mềm đăng ký đuôi mà thiếu icon thì Windows trả bản lệch vài điểm ảnh."""
    if im.getbbox() is None:
        return True
    return blank is not None and max(ImageStat.Stat(ImageChops.difference(im, blank)).mean) < 1.0


def _read(keys: Iterable[str]) -> Dict[str, Optional[bytes]]:
    r = _Reader()
    try:
        blank = r.image(r.index(_UNKNOWN))
        out: Dict[str, Optional[bytes]] = {}
        for k in keys:
            im = r.image(r.index(k))
            out[k] = None if im is None or _is_blank(im, blank) else _png(im)
        return out
    finally:
        r.close()


def icons(keys: Iterable[str]) -> Dict[str, Optional[bytes]]:
    """Đuôi (hoặc ``FOLDER``) -> PNG; ``None`` nếu Windows không có icon riêng cho đuôi đó."""
    want = list(dict.fromkeys(str(k) for k in keys))[:MAX_ITEMS]
    out: Dict[str, Optional[bytes]] = dict.fromkeys(want)
    ask = [k for k in want if k == FOLDER or re.fullmatch(r"[\w\-]{1,16}", k)]
    if os.name != "nt" or not ask:
        return out
    ole = ctypes.WinDLL("ole32")
    ole.CoInitializeEx.restype = ctypes.c_long
    with _lock:
        hr = ole.CoInitializeEx(None, 0x2)  # STA: phần mở rộng của Explorer cần
        try:
            out.update(_read(ask))
        except OSError:
            pass  # không đọc được thì giao diện dùng icon bù
        finally:
            if hr >= 0:
                ole.CoUninitialize()
    return out
