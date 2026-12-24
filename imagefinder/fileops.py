"""Thao tác trên tệp trong kết quả tìm: chép / cắt vào khay nhớ tạm, đổi tên, xoá, thuộc tính, mở bằng.

Chỉ chạy khi người dùng tự bấm. Không bao giờ ghi đè tệp có sẵn. Xoá luôn vào Thùng rác; ổ mạng không có
Thùng rác nên chỉ xoá được từng tệp, và phải có xác nhận riêng là xoá hẳn.
"""

from __future__ import annotations

import ctypes
import os
import re
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, List, Sequence

from .catalog.scan import raw_path

MAX_ITEMS = 2000
_RESERVED = re.compile(r"(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])(\..*)?", re.IGNORECASE)


class OpError(Exception):
    """Nội dung hiển thị thẳng cho người dùng."""


def explain(e: OSError, path: str) -> str:
    name = os.path.basename(path)
    we = getattr(e, "winerror", None)
    if we in (32, 33):
        return f"“{name}” đang được một phần mềm khác mở."
    if we == 5 or isinstance(e, PermissionError):
        return f"Không có quyền với “{name}”."
    if we in (2, 3) or isinstance(e, FileNotFoundError):
        return f"“{name}” không còn ở đó."
    if we in (80, 183) or isinstance(e, FileExistsError):
        return "Đã có tệp hoặc thư mục trùng tên ở đó."
    return f"“{name}”: {e.strerror or e}"


def is_odd(path: str) -> bool:
    """Có thành phần kết thúc bằng dấu chấm / khoảng trắng: Windows tự cắt chúng đi, nên các hàm shell sẽ tác
    động lên một tệp KHÁC ("a.pdf " thành "a.pdf"). Chỉ các hàm nhận tiền tố \\\\?\\ mới dùng được."""
    return any(p[-1:] in (".", " ") for p in re.split(r"[\\/]", path))


def refuse_odd(paths: Sequence[str]) -> None:
    bad = next((p for p in paths if is_odd(p)), None)
    if bad is not None:
        raise OpError(f"“{os.path.basename(bad)}” có tên hoặc thư mục cha kết thúc bằng dấu chấm / khoảng trắng, "
                      "Windows dễ hiểu nhầm sang tệp khác. Hãy đổi tên trước.")


# ---------------------------------------------------------------- đổi tên
def check_name(name: str) -> str:
    n = str(name or "").strip()
    if not n or n in (".", ".."):
        raise OpError("Tên đang trống.")
    if re.search(r'[\\/:*?"<>|\x00-\x1f]', n):
        raise OpError('Tên không được chứa các ký tự \\ / : * ? " < > |')
    if n.endswith("."):
        raise OpError("Tên không được kết thúc bằng dấu chấm.")
    if _RESERVED.fullmatch(n):
        raise OpError(f"“{n}” là tên Windows dành riêng.")
    if len(n) > 255:
        raise OpError("Tên quá dài.")
    return n


def rename(path: str, name: str) -> str:
    """Trả về đường dẫn mới."""
    new = os.path.join(os.path.dirname(path), check_name(name))
    if new == path:
        return path
    try:
        if os.name != "nt" and os.path.exists(new):  # os.rename trên Windows tự từ chối ghi đè
            raise FileExistsError(new)
        os.rename(raw_path(path), raw_path(new))
    except OSError as e:
        raise OpError(explain(e, path)) from None
    return new


# ---------------------------------------------------------------- xoá
def has_recycle_bin(path: str) -> bool:
    if os.name != "nt" or path.startswith("\\\\"):
        return False
    return ctypes.windll.kernel32.GetDriveTypeW(path[:2] + "\\") == 3


def _in_sta(fn: Callable[[], object]) -> object:
    """Các hàm shell cần một luồng COM riêng."""
    out: list = [None, None]

    def run() -> None:
        ctypes.windll.ole32.CoInitialize(None)
        try:
            out[0] = fn()
        except Exception as e:
            out[1] = e
        finally:
            ctypes.windll.ole32.CoUninitialize()

    t = threading.Thread(target=run, daemon=True, name="shell-op")
    t.start()
    t.join()
    if out[1] is not None:
        raise out[1]
    return out[0]


class _FILEOP(ctypes.Structure):
    _fields_ = [("hwnd", ctypes.c_void_p), ("func", ctypes.c_uint), ("src", ctypes.c_void_p), ("dst", ctypes.c_void_p),
                ("flags", ctypes.c_ushort), ("aborted", ctypes.c_int), ("maps", ctypes.c_void_p), ("title", ctypes.c_wchar_p)]


def _recycle(paths: Sequence[str]) -> None:
    buf = ctypes.create_unicode_buffer("\0".join(paths) + "\0\0")
    # Vào Thùng rác, không hỏi lại (app đã hỏi). Tệp quá lớn so với Thùng rác thì Windows vẫn tự hỏi.
    op = _FILEOP(None, 3, ctypes.addressof(buf), None, 0x40 | 0x10 | 0x4 | 0x400 | 0x4000, 0, None, None)
    rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if rc or op.aborted:
        raise OpError("Không xoá được: tệp đang mở, không có quyền, hoặc bạn đã huỷ.")


def without_bin(paths: Sequence[str]) -> List[str]:
    """Các mục sẽ bị xoá hẳn, để giao diện hỏi cho đúng."""
    return [p for p in paths if not has_recycle_bin(p)]


def delete(paths: Sequence[str], permanent: Sequence[str] = ()) -> str:
    """``permanent``: đúng những đường dẫn mà người dùng đã được hỏi và đồng ý xoá hẳn (ổ không có Thùng rác)."""
    if not paths:
        raise OpError("Chưa chọn tệp nào.")
    for p in paths:
        if not os.path.lexists(raw_path(p)):
            raise OpError(f"“{os.path.basename(p)}” không còn ở đó.")
    gone = without_bin(paths)
    bin_ = [p for p in paths if p not in set(gone)]
    refuse_odd(bin_)
    if any(len(p) >= 259 for p in bin_):
        raise OpError("Có đường dẫn quá dài, Thùng rác không nhận. Hãy xoá trong Explorer.")
    if gone:
        if any(os.path.isdir(raw_path(p)) for p in gone):
            raise OpError("Không xoá thư mục trên ổ mạng hay ổ rời từ app, vì ở đó không có Thùng rác. Hãy xoá trong Explorer.")
        if not set(gone) <= set(permanent):
            raise OpError("Ổ này không có Thùng rác, cần xác nhận xoá hẳn.")
    if bin_:
        _in_sta(lambda: _recycle(bin_))
        left = [p for p in bin_ if os.path.lexists(raw_path(p))]
        if left:
            raise OpError(f"Còn {len(left)} mục chưa xoá được, ví dụ “{os.path.basename(left[0])}”.")
    for i, p in enumerate(gone):
        try:
            os.remove(raw_path(p))
        except OSError as e:
            raise OpError(explain(e, p) + (f" Đã xoá {i} tệp trước đó." if i else "")) from None
    return f"Đã xoá hẳn {len(gone)} tệp." if gone and not bin_ else \
        f"Đã chuyển {len(bin_)} mục vào Thùng rác." + (f" Đã xoá hẳn {len(gone)} tệp." if gone else "")


# ---------------------------------------------------------------- khay nhớ tạm
def drop_files(paths: Sequence[str]) -> bytes:
    """Khối CF_HDROP: dán được vào Explorer, email, phần mềm chat."""
    return struct.pack("<IiiII", 20, 0, 0, 0, 1) + ("\0".join(paths) + "\0\0").encode("utf-16-le", "surrogatepass")


def copy_files(paths: Sequence[str], cut: bool = False) -> str:
    if not paths:
        raise OpError("Chưa chọn tệp nào.")
    if os.name != "nt":
        raise OpError("Chỉ có trên Windows.")
    refuse_odd(paths)
    k, u = ctypes.WinDLL("kernel32", use_last_error=True), ctypes.WinDLL("user32", use_last_error=True)
    k.GlobalAlloc.restype = k.GlobalLock.restype = ctypes.c_void_p
    k.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    k.GlobalLock.argtypes = k.GlobalUnlock.argtypes = k.GlobalFree.argtypes = [ctypes.c_void_p]
    u.SetClipboardData.restype = ctypes.c_void_p
    u.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    u.OpenClipboard.argtypes = [ctypes.c_void_p]

    def put(fmt: int, data: bytes) -> None:
        h = k.GlobalAlloc(0x42, len(data))  # MOVEABLE | ZEROINIT
        p = k.GlobalLock(h) if h else None
        if not p:
            raise OpError("Không đủ bộ nhớ.")
        ctypes.memmove(p, data, len(data))
        k.GlobalUnlock(h)
        if not u.SetClipboardData(fmt, h):
            k.GlobalFree(h)
            raise OpError("Không ghi được vào khay nhớ tạm.")

    for _ in range(20):  # phần mềm khác có thể đang giữ khay nhớ tạm trong chốc lát
        if u.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        raise OpError("Khay nhớ tạm đang bận, thử lại sau giây lát.")
    try:
        u.EmptyClipboard()
        put(15, drop_files(paths))
        put(u.RegisterClipboardFormatW("Preferred DropEffect"), struct.pack("<I", 2 if cut else 5))
    finally:
        u.CloseClipboard()
    return f"Đã {'cắt' if cut else 'chép'} {len(paths)} mục. Dán vào nơi cần bằng Ctrl+V."


# ---------------------------------------------------------------- hộp thoại của Windows
class _EXEC(ctypes.Structure):
    _fields_ = [("size", ctypes.c_ulong), ("mask", ctypes.c_ulong), ("hwnd", ctypes.c_void_p), ("verb", ctypes.c_wchar_p),
                ("file", ctypes.c_wchar_p), ("params", ctypes.c_wchar_p), ("dir", ctypes.c_wchar_p), ("show", ctypes.c_int),
                ("inst", ctypes.c_void_p), ("idlist", ctypes.c_void_p), ("cls", ctypes.c_wchar_p), ("key", ctypes.c_void_p),
                ("hot", ctypes.c_ulong), ("icon", ctypes.c_void_p), ("proc", ctypes.c_void_p)]


def properties(path: str) -> str:
    if os.name != "nt":
        raise OpError("Chỉ có trên Windows.")

    refuse_odd([path])

    def show() -> bool:
        i = _EXEC(size=ctypes.sizeof(_EXEC), mask=0xC | 0x400, verb="properties", file=path, show=1)
        ok = bool(ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(i)))
        msg = (ctypes.c_byte * 64)()
        end = time.monotonic() + 1.0  # cho cửa sổ kịp hiện; sau đó nó chạy trên luồng riêng của shell
        while time.monotonic() < end:
            while ctypes.windll.user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                ctypes.windll.user32.TranslateMessage(ctypes.byref(msg))
                ctypes.windll.user32.DispatchMessageW(ctypes.byref(msg))
            time.sleep(0.02)
        return ok

    if not _in_sta(show):
        raise OpError("Không mở được hộp Thuộc tính.")
    return "Đã mở Thuộc tính."


def open_with(path: str) -> str:
    if os.name != "nt":
        raise OpError("Chỉ có trên Windows.")
    refuse_odd([path])
    exe = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "rundll32.exe"
    # rundll32 lấy nguyên phần còn lại của dòng lệnh làm đường dẫn: không thêm dấu ngoặc kép.
    subprocess.Popen(f'"{exe}" shell32.dll,OpenAs_RunDLL {path}')
    return "Chọn phần mềm để mở."


def clean_paths(raw: object) -> List[str]:
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list) or not raw:
        raise OpError("Chưa chọn tệp nào.")
    if len(raw) > MAX_ITEMS:
        raise OpError(f"Chỉ làm được tối đa {MAX_ITEMS} mục một lần.")
    out = list(dict.fromkeys(os.path.normpath(str(p)) for p in raw if str(p or "").strip()))
    # Đã chọn cả thư mục thì bỏ các mục nằm bên trong nó.
    low = {p.lower() for p in out}

    def nested(p: str) -> bool:
        d = os.path.dirname(p.lower())
        while d and d != os.path.dirname(d):
            if d in low:
                return True
            d = os.path.dirname(d)
        return False

    return [p for p in out if not nested(p)]
