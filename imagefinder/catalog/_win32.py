"""Phần gọi Win32 cho ``watch.py``."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from typing import Optional

_k = ctypes.WinDLL("kernel32", use_last_error=True)

_INVALID = ctypes.c_void_p(-1).value
_FILE_LIST_DIRECTORY = 0x0001
_SHARE_ALL = 0x7
_OPEN_EXISTING = 3
_BACKUP_SEMANTICS, _OVERLAPPED = 0x02000000, 0x40000000
_NOTIFY = 0x1 | 0x2 | 0x8 | 0x10  # tên tệp, tên thư mục, kích thước, ngày ghi
_ERROR_IO_PENDING = 997
_ERROR_NOTIFY_ENUM_DIR = 1022
_INFINITE = 0xFFFFFFFF
_WAIT_FAILED = 0xFFFFFFFF
BELOW_NORMAL_PRIORITY_CLASS = 0x4000


class OVERLAPPED(ctypes.Structure):
    _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD), ("hEvent", wintypes.HANDLE)]


_k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                           wintypes.DWORD, wintypes.HANDLE]
_k.CreateFileW.restype = wintypes.HANDLE
_k.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
_k.CreateEventW.restype = wintypes.HANDLE
_k.SetEvent.argtypes = [wintypes.HANDLE]
_k.ResetEvent.argtypes = [wintypes.HANDLE]
_k.CloseHandle.argtypes = [wintypes.HANDLE]
_k.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
_k.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(OVERLAPPED)]
_k.GetOverlappedResult.argtypes = [wintypes.HANDLE, ctypes.POINTER(OVERLAPPED), ctypes.POINTER(wintypes.DWORD),
                                   wintypes.BOOL]
_k.GetOverlappedResult.restype = wintypes.BOOL
_k.WaitForMultipleObjects.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE), wintypes.BOOL, wintypes.DWORD]
_k.WaitForMultipleObjects.restype = wintypes.DWORD
_k.ReadDirectoryChangesW.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
                                     ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(OVERLAPPED), ctypes.c_void_p]
_k.ReadDirectoryChangesW.restype = wintypes.BOOL
_k.GetCurrentProcess.restype = wintypes.HANDLE
_k.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]


def _err() -> OSError:
    return ctypes.WinError(ctypes.get_last_error())


def create_event():
    h = _k.CreateEventW(None, True, False, None)
    if not h:
        raise _err()
    return h


def set_event(h) -> None:
    _k.SetEvent(h)


def close(h) -> None:
    _k.CloseHandle(h)


def reset_event(h) -> None:
    _k.ResetEvent(h)


class _INFO(ctypes.Structure):
    _fields_ = [("attrs", wintypes.DWORD), ("t", wintypes.DWORD * 6), ("volume", wintypes.DWORD),
                ("size_hi", wintypes.DWORD), ("size_lo", wintypes.DWORD), ("links", wintypes.DWORD),
                ("index_hi", wintypes.DWORD), ("index_lo", wintypes.DWORD)]


def path_id(path: str) -> Optional[tuple]:
    """Định danh thư mục mà đường dẫn đang trỏ tới; None nếu không hỏi được.

    Luôn dùng handle riêng: hỏi trên handle đang nghe thì qua SMB lệnh nghe kế tiếp hỏng ngay với
    ERROR_MORE_DATA (đo trên NAS thật 2026-12-23; ổ trong máy không bị)."""
    try:
        h = open_dir(path, overlapped=False)
    except OSError:
        return None
    try:
        i = _INFO()
        if not _k.GetFileInformationByHandle(h, ctypes.byref(i)):
            return None
        return i.volume, i.index_hi, i.index_lo
    finally:
        close(h)


def lower_priority() -> None:
    _k.SetPriorityClass(_k.GetCurrentProcess(), BELOW_NORMAL_PRIORITY_CLASS)


def open_dir(path: str, overlapped: bool = True):
    p = path if not path.endswith(":") else path + "\\"
    h = _k.CreateFileW(p, _FILE_LIST_DIRECTORY, _SHARE_ALL, None, _OPEN_EXISTING,
                       _BACKUP_SEMANTICS | (_OVERLAPPED if overlapped else 0), None)
    if h is None or h == _INVALID:
        raise _err()
    return h


class DirectoryChanges:
    """Luôn có đúng một yêu cầu đang chờ. Khi thoát thì huỷ và **đợi huỷ xong** rồi mới
    trả bộ đệm, vì nhân Windows còn có thể ghi vào đó."""

    def __init__(self, handle, size: int, stop_event):
        self.h = handle
        self.buf = ctypes.create_string_buffer(size + 8)
        off = -ctypes.addressof(self.buf) % 8  # bộ đệm phải thẳng hàng DWORD
        self.ptr = ctypes.addressof(self.buf) + off
        self.size = size
        self.stop_event = stop_event
        self.ov = OVERLAPPED()
        self.pending = False

    def __enter__(self) -> "DirectoryChanges":
        self.ov.hEvent = create_event()
        return self

    def __exit__(self, *exc) -> None:
        if self.pending:
            _k.CancelIoEx(self.h, ctypes.byref(self.ov))
            n = wintypes.DWORD()
            _k.GetOverlappedResult(self.h, ctypes.byref(self.ov), ctypes.byref(n), True)
            self.pending = False
        close(self.ov.hEvent)

    def _issue(self) -> None:
        ev = self.ov.hEvent
        ctypes.memset(ctypes.byref(self.ov), 0, ctypes.sizeof(self.ov))
        self.ov.hEvent = ev
        _k.ResetEvent(ev)
        if not _k.ReadDirectoryChangesW(self.h, self.ptr, self.size, True, _NOTIFY, None,
                                        ctypes.byref(self.ov), None):
            raise _err()
        self.pending = True

    def begin(self) -> None:
        if not self.pending:
            self._issue()

    def wait(self) -> Optional[bytes]:
        """Dữ liệu sự kiện; ``b''`` khi tràn; ``None`` khi được yêu cầu dừng."""
        self.begin()
        hs = (wintypes.HANDLE * 2)(self.stop_event, self.ov.hEvent)
        r = _k.WaitForMultipleObjects(2, hs, False, _INFINITE)
        if r == _WAIT_FAILED:
            raise _err()
        if r == 0:
            return None
        n = wintypes.DWORD()
        ok = _k.GetOverlappedResult(self.h, ctypes.byref(self.ov), ctypes.byref(n), False)
        self.pending = False
        if not ok:
            if ctypes.get_last_error() == _ERROR_NOTIFY_ENUM_DIR:
                return b""
            raise _err()
        data = ctypes.string_at(self.ptr, n.value) if n.value else b""
        self._issue()  # xin nghe tiếp ngay, trước khi xử lý
        return data
