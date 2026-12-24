"""Nghe thay đổi trong một nguồn bằng ``ReadDirectoryChangesW`` (không cần Admin).

Cách làm: chờ thụ động, tràn bộ đệm thì yêu cầu quét lại, lỗi thì
đóng handle, chờ rồi mở lại. Sự kiện chỉ dùng để biết thư mục nào
đã đổi, nội dung luôn lấy bằng cách liệt kê lại thư mục đó.
"""

from __future__ import annotations

import os
import struct
import threading
import time
from typing import Callable, List, Tuple

ADDED, REMOVED, MODIFIED, RENAMED_OLD, RENAMED_NEW = 1, 2, 3, 4, 5
BUFFER = 64 * 1024  # qua mạng, lớn hơn 64 KB sẽ bị từ chối
BUFFER_LOCAL = 1024 * 1024  # theo dõi cả ổ C thì 64 KB hay bị tràn
RETRY_SECONDS = 30.0
RETRY_MAX = 1800.0
# Máy chủ không hỗ trợ báo thay đổi: INVALID_FUNCTION, NOT_SUPPORTED, INVALID_PARAMETER, CALL_NOT_IMPLEMENTED
_UNSUPPORTED = (1, 50, 87, 120)

Event = Tuple[int, str]


def parse_notify(buf: bytes) -> List[Event]:
    """FILE_NOTIFY_INFORMATION -> [(hành động, đường dẫn tương đối)]."""
    out: List[Event] = []
    pos = 0
    while pos + 12 <= len(buf):
        nxt, action, n = struct.unpack_from("<III", buf, pos)
        if pos + 12 + n > len(buf):
            break
        out.append((action, buf[pos + 12:pos + 12 + n].decode("utf-16-le", errors="surrogatepass")))
        if not nxt:
            break
        pos += nxt
    return out


def watchable(path: str) -> bool:
    """Ổ tháo rời thì không giữ handle, kẻo người dùng không rút ổ ra được."""
    if os.name != "nt":
        return False
    if path.startswith("\\\\"):
        return True
    import ctypes

    return ctypes.windll.kernel32.GetDriveTypeW(path[:2] + "\\") in (3, 4, 6)  # cố định, mạng, RAM


def is_remote(path: str) -> bool:
    import ctypes

    return ctypes.windll.kernel32.GetDriveTypeW(path[:2] + "\\") == 4


class Watcher(threading.Thread):
    """``on_events(list)`` khi có thay đổi; ``on_lost()`` khi có thể đã sót (tràn, mất kết nối);
    ``on_state('watching' | 'offline' | 'unsupported')``."""

    def __init__(self, path: str, on_events: Callable[[List[Event]], None], on_lost: Callable[[], None],
                 on_state: Callable[[str], None], retry_seconds: float = RETRY_SECONDS):
        super().__init__(daemon=True, name=f"watch:{path[-24:]}")
        self.path = path
        self.on_events, self.on_lost, self.on_state = on_events, on_lost, on_state
        self.retry_seconds = retry_seconds
        self._halt = threading.Event()
        self._reopen = threading.Event()
        self.settled = threading.Event()  # đã mở được hoặc đã biết là không mở được
        self._id = None
        self._stop_handle = None
        if os.name == "nt":
            from . import _win32 as w

            self._stop_handle = w.create_event()

    def stop(self) -> None:
        self._halt.set()
        if self._stop_handle:
            from . import _win32 as w

            w.set_event(self._stop_handle)

    def moved(self) -> bool:
        """Đường dẫn nay đã trỏ tới thư mục khác với thư mục đang nghe."""
        known = self._id
        if known is None:
            return False
        from . import _win32 as w

        now = w.path_id(self.path)
        return now is not None and now != known and self._id == known

    def ensure_current(self, timeout: float = 5.0) -> None:
        """Gọi trước mỗi lượt quét đầy đủ: chờ handle sẵn sàng, và mở lại nếu đường dẫn nay đã là
        thư mục khác (gốc bị đổi tên rồi tạo lại; handle cũ vẫn đi theo thư mục cũ)."""
        if self._stop_handle is None or not self.is_alive():
            return
        self.settled.wait(timeout)
        if self.moved():
            from . import _win32 as w

            self.settled.clear()
            self._reopen.set()
            w.set_event(self._stop_handle)
            self.settled.wait(timeout)

    def run(self) -> None:
        if not watchable(self.path):
            self.settled.set()
            self.on_state("unsupported")
            return
        from . import _win32 as w

        missed = False  # có khoảng thời gian không nghe được
        delay = self.retry_seconds
        while not self._halt.is_set():
            try:
                h = w.open_dir(self.path)
            except OSError:
                missed, self._id = True, None
                self.settled.set()
                self.on_state("offline")
                self._halt.wait(self.retry_seconds)
                continue
            opened = time.monotonic()
            try:
                self._id = w.path_id(self.path)
                self._loop(w, h, missed)
            except OSError as e:
                missed, self._id = True, None
                if getattr(e, "winerror", 0) in _UNSUPPORTED:
                    self.settled.set()
                    self.on_state("unsupported")
                    return
                self.on_state("offline")
            finally:
                w.close(h)
            if self._reopen.is_set():
                self._reopen.clear()
                w.reset_event(self._stop_handle)
                missed = False  # lượt quét đang chờ ngay sau đây sẽ lấy đủ
                continue
            # Vừa mở đã lỗi thì giãn dần, vì mỗi lần nghe lại được là một lần quét lại cả nguồn.
            delay = self.retry_seconds if time.monotonic() - opened > 60 else min(delay * 2, RETRY_MAX)
            self._halt.wait(delay)

    def _loop(self, w, h, missed: bool) -> None:
        size = BUFFER if self.path.startswith("\\\\") or is_remote(self.path) else BUFFER_LOCAL
        with w.DirectoryChanges(h, size, self._stop_handle) as dc:
            dc.begin()  # lỗi "không hỗ trợ" hiện ra ở đây, trước khi báo là đang theo dõi
            self.on_state("watching")
            if missed:
                self.on_lost()
            self.settled.set()
            while not self._halt.is_set():
                data = dc.wait()
                if data is None:  # được yêu cầu dừng
                    return
                if not data:
                    self.on_lost()
                    continue
                ev = parse_notify(data)
                if ev:
                    self.on_events(ev)
