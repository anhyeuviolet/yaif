"""Nhật ký thay đổi của NTFS (USN), đọc bằng tài khoản thường.

Lệnh đọc nhật ký thông thường cần quyền Admin. Windows có thêm lệnh dành cho tài khoản thường
(``FSCTL_READ_UNPRIVILEGED_USN_JOURNAL``): không trả tên tệp, nhưng vẫn trả mã của tệp và của thư mục
chứa nó. Như vậy là đủ, vì app chỉ cần biết thư mục nào đã đổi để liệt kê lại.

Dùng để đuổi kịp phần thay đổi lúc app tắt, hoặc khi bộ đệm theo dõi bị tràn, thay vì quét lại cả ổ.
Nhật ký có dung lượng cố định nên ổ ghi nhiều chỉ giữ được một lúc; thiếu thì ném ``Gone``.
"""

from __future__ import annotations

import ctypes
import os
import struct
from ctypes import wintypes as W
from typing import Callable, Dict, List, Optional, Set, Tuple

if os.name == "nt":
    from ._win32 import path_id

_QUERY, _READ = 0x000900F4, 0x000903AB
_DIR = 0x10
_CREATE, _DELETE, _RENAME_OLD, _RENAME_NEW = 0x100, 0x200, 0x1000, 0x2000
_BUF = 1 << 20
_NOT_FOUND = (2, 3, 87)  # mã không còn ứng với thư mục nào

Mark = Tuple[str, int]  # (mã nhật ký kèm định danh của thư mục nguồn, vị trí)


class Gone(Exception):
    """Nhật ký không còn giữ đủ từ mốc cũ: phải quét lại."""


class _Id(ctypes.Structure):
    _fields_ = [("size", W.DWORD), ("type", ctypes.c_int), ("id", ctypes.c_ubyte * 16)]


def _api():
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.restype = k.OpenFileById.restype = W.HANDLE
    k.CreateFileW.argtypes = [W.LPCWSTR, W.DWORD, W.DWORD, W.LPVOID, W.DWORD, W.DWORD, W.HANDLE]
    k.OpenFileById.argtypes = [W.HANDLE, ctypes.POINTER(_Id), W.DWORD, W.DWORD, W.LPVOID, W.DWORD]
    k.DeviceIoControl.argtypes = [W.HANDLE, W.DWORD, W.LPVOID, W.DWORD, W.LPVOID, W.DWORD, ctypes.POINTER(W.DWORD), W.LPVOID]
    k.CloseHandle.argtypes = [W.HANDLE]
    k.GetFinalPathNameByHandleW.argtypes = [W.HANDLE, W.LPWSTR, W.DWORD, W.DWORD]
    k.GetDriveTypeW.argtypes = [W.LPCWSTR]
    return k


def _error() -> OSError:
    return ctypes.WinError(ctypes.get_last_error())


class Journal:
    """Nhật ký của ổ chứa ``path``. Ném ``OSError`` nếu ổ không có nhật ký đọc được."""

    def __init__(self, path: str):
        if os.name != "nt" or path[1:2] != ":":
            raise OSError("chỉ có trên ổ trong máy")
        self._k = _api()
        self._h = None
        self.path = path
        vol = path[:2] + "\\"
        here, there = self._ident(), path_id(vol)
        if there is None or here[0] != there[0]:
            raise OSError("đường dẫn dẫn sang ổ khác")  # junction, điểm gắn: nhật ký của ổ này không nói gì về nó
        if self._k.GetDriveTypeW(vol) != 3:
            raise OSError("không phải ổ cố định")
        # Mở qua thư mục gốc: mở thẳng \\.\C: thì tài khoản thường bị từ chối lệnh đọc nhật ký.
        self._h = self._open(vol)
        try:
            root = self._open(path if path.endswith("\\") else path + "\\")
            try:
                self.root = self._final(root).rstrip("\\")
            finally:
                self._k.CloseHandle(root)
            self.now()
        except OSError:
            self.close()
            raise

    def _ident(self) -> Tuple[int, int, int]:
        """Thư mục mà đường dẫn nguồn đang trỏ tới. Nguồn (hoặc thư mục cha) bị tráo bằng thư mục khác trùng tên
        thì nhật ký không có mục nào cho các tệp bên trong, nên mốc cũ không dùng được."""
        i = path_id(self.path)
        if i is None:
            raise OSError("không hỏi được thư mục nguồn")
        return i

    def _open(self, p: str):
        h = self._k.CreateFileW(p, 0x100080, 7, None, 3, 0x02000000, None)
        if h in (None, ctypes.c_void_p(-1).value):
            raise _error()
        return h

    def close(self) -> None:
        h, self._h = self._h, None
        if h:
            self._k.CloseHandle(h)

    def _final(self, h) -> str:
        b = ctypes.create_unicode_buffer(32768)
        n = self._k.GetFinalPathNameByHandleW(h, b, 32768, 0)
        if not n or n >= 32768:
            raise _error()
        return b.value

    def _ioctl(self, code: int, inp: Optional[bytes], size: int) -> bytes:
        out, n = ctypes.create_string_buffer(size), W.DWORD()
        if not self._k.DeviceIoControl(self._h, code, inp, len(inp) if inp else 0, out, size, ctypes.byref(n), None):
            raise _error()
        return ctypes.string_at(out, n.value)

    def _query(self) -> Tuple[str, int, int]:
        jid, first, nxt = struct.unpack_from("<Qqq", self._ioctl(_QUERY, None, 80))
        return f"{jid:x}", first, nxt

    def now(self) -> Mark:
        jid, _first, nxt = self._query()
        return f"{jid}:{'-'.join(f'{x:x}' for x in self._ident())}", nxt

    def since(self, mark: Mark, limit: int = 20_000, skip: Callable[[str], bool] = lambda rel: False,
              raw_limit: int = 100_000) -> Tuple[List[str], List[str], Mark]:
        """(thư mục cần liệt kê lại, thư mục cần đọc cả cây, mốc mới); đường dẫn tương đối so với nguồn.
        ``skip``: thư mục bị bỏ qua, không tính vào giới hạn.
        Ném ``Gone`` nếu không đủ dữ liệu hoặc có quá nhiều thư mục đổi."""
        jid, first, nxt = self._query()
        key = self.now()[0]
        if key != mark[0] or not first <= mark[1] <= nxt:
            raise Gone()
        pos, num = mark[1], int(jid, 16)
        parents: Set[bytes] = set()
        deep: Set[bytes] = set()
        while pos < nxt:
            try:
                r = self._ioctl(_READ, struct.pack("<qIIQQQHH4x", pos, 0xFFFFFFFF, 0, 0, 0, num, 2, 3), _BUF)
            except OSError as e:
                if e.winerror in (1181, 1178, 1179):  # phần cũ vừa bị ghi đè, nhật ký vừa bị xoá
                    raise Gone() from None
                raise
            new = struct.unpack_from("<q", r)[0]
            p = 8
            while p + 60 <= len(r):
                ln, major = struct.unpack_from("<IH", r, p)
                if ln < 60:
                    break
                if major == 3:
                    frn, par, _u, _t, why, _s, _i, attr = struct.unpack_from("<16s16sqqIIII", r, p + 8)
                elif major == 2:
                    a, b, _u, _t, why, _s, _i, attr = struct.unpack_from("<8s8sqqIIII", r, p + 8)
                    frn, par = a + b"\0" * 8, b + b"\0" * 8
                else:
                    raise Gone()
                parents.add(par)
                if attr & _DIR and why & (_CREATE | _RENAME_NEW) and not why & _DELETE:
                    deep.add(frn)
                p += ln
            if new <= pos:
                break
            pos = new
            if len(parents) + len(deep) > raw_limit:
                raise Gone()
        seen: Dict[bytes, Optional[str]] = {}
        flat = {x for x in (self._rel(i, seen) for i in parents) if x is not None and not skip(x)}
        tree = {x for x in (self._rel(i, seen) for i in deep) if x and not skip(x)}
        if len(flat) + len(tree) > limit:
            raise Gone()
        return sorted(flat), sorted(tree), (key, max(pos, mark[1]))

    def _rel(self, frn: bytes, seen: Dict[bytes, Optional[str]]) -> Optional[str]:
        """Mã -> đường dẫn tương đối; None nếu đã mất hoặc nằm ngoài nguồn."""
        if frn not in seen:
            seen[frn] = None
            d = _Id(24, 2, (ctypes.c_ubyte * 16)(*frn))
            h = self._k.OpenFileById(self._h, ctypes.byref(d), 0x80, 7, None, 0x02000000)
            if h in (None, ctypes.c_void_p(-1).value):
                # Đã xoá: thư mục cha của nó cũng có mục trong nhật ký. Bị từ chối: app cũng không đọc được nó.
                e = ctypes.get_last_error()
                if e not in _NOT_FOUND and e != 5:
                    raise ctypes.WinError(e)
                return None
            try:
                full = self._final(h)
            except OSError:
                return None
            finally:
                self._k.CloseHandle(h)
            low, base = full.lower().rstrip("\\"), self.root.lower()
            if low == base:
                seen[frn] = ""
            elif low.startswith(base + "\\"):
                seen[frn] = full.rstrip("\\")[len(base) + 1:]
        return seen[frn]


def open_journal(path: str) -> Optional[Journal]:
    try:
        return Journal(path)
    except (OSError, AttributeError):
        return None
