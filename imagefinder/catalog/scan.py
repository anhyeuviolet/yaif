"""Đọc thư mục và làm cho kho khớp với đĩa.

Quy tắc chống xoá nhầm: chỉ thư mục đọc **trọn vẹn không lỗi** mới được so khớp.
Đọc lỗi (mất mạng, không có quyền) thì giữ nguyên những gì kho đang có.
"""

from __future__ import annotations

import os
import queue
import stat as statmod
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Set, Tuple

from ..netdrive import is_network_error
from .exclude import Excluder
from .filetypes import OTHER, Classifier, ext_of
from .store import FileMap, Store

# Thư mục hệ thống của Windows và của NAS (Synology, QNAP, NetApp).
SKIP_DIRS = {"$recycle.bin", "system volume information", "#recycle", "@eadir", "@recycle", "#snapshot", "~snapshot",
             ".snapshot", "@tmp"}
_LINK_TAGS = {0xA0000003, 0xA000000C}  # junction, symlink


def raw_path(path: str) -> str:
    """Luôn dùng tiền tố \\\\?\\: Windows cắt dấu chấm / khoảng trắng cuối tên nếu không có nó,
    nên "ABC Ltd." sẽ bị đọc thành thư mục "ABC Ltd"."""
    if os.name != "nt" or path.startswith("\\\\?\\"):
        return path
    return "\\\\?\\UNC\\" + path[2:] if path.startswith("\\\\") else "\\\\?\\" + path


def is_denied(e: OSError) -> bool:
    """Không có quyền: thử lại ngay cũng vô ích."""
    we = getattr(e, "winerror", None)
    return we == 5 if we else isinstance(e, PermissionError)


def is_gone(e: OSError) -> bool:
    we = getattr(e, "winerror", None)
    return we in (2, 3, 267) if we else isinstance(e, (FileNotFoundError, NotADirectoryError))


@dataclass
class Listing:
    subdirs: Dict[str, int] = field(default_factory=dict)  # tên -> ngày sửa
    files: FileMap = field(default_factory=dict)
    skipped: Counter = field(default_factory=Counter)  # nhóm đang tắt -> số tệp
    excluded: int = 0  # số thư mục con nằm trong danh sách bỏ qua

    def empty(self) -> bool:
        return not (self.subdirs or self.files or self.skipped or self.excluded)


def list_dir(path: str, cls: Classifier, ex: Optional[Excluder] = None) -> Listing:
    """Ném ``OSError`` nếu không đọc được trọn vẹn."""
    out = Listing()
    with os.scandir(raw_path(path)) as it:
        for e in it:
            name = e.name
            try:
                name.encode("utf-8")
            except UnicodeEncodeError:  # NTFS cho phép tên có nửa ký tự; kho không lưu được
                out.skipped[OTHER] += 1
                continue
            st = e.stat(follow_symlinks=False)  # Windows: có sẵn từ kết quả liệt kê, không tốn I/O
            attrs = getattr(st, "st_file_attributes", 0)
            if e.is_dir(follow_symlinks=False) or attrs & 0x10:
                if name.lower() in ("$recycle.bin", "system volume information") and not path.startswith("\\\\"):
                    out.excluded += 1  # có hai thư mục này tức là ổ đã gắn, chỉ là không còn tệp nào
                    continue
                if name.lower() in SKIP_DIRS or getattr(st, "st_reparse_tag", 0) in _LINK_TAGS:
                    continue
                if ex and ex.hit(path, name):
                    out.excluded += 1
                    continue
                out.subdirs[name] = int(st.st_mtime)
                continue
            if statmod.S_ISLNK(st.st_mode) or name.startswith("~$"):
                continue
            ext = ext_of(name)
            grp = cls.group_of(ext)
            if cls.keep(ext):
                out.files[name] = (ext, grp, int(st.st_size), int(st.st_mtime))
            else:
                out.skipped[grp] += 1
    return out


@dataclass
class ScanStats:
    dirs: int = 0
    files: int = 0
    changed: int = 0
    failed: int = 0
    complete: bool = False
    offline: bool = False
    retry: List[str] = field(default_factory=list)  # thư mục đọc lỗi nhất thời, cần đọc lại sớm
    skipped: Counter = field(default_factory=Counter)


class Scanner:
    def __init__(self, store: Store, cls: Classifier, workers: int = 16, ex: Optional[Excluder] = None):
        self.store = store
        self.cls = cls
        self.ex = ex
        self.workers = max(1, min(64, int(workers)))

    def scan_tree(self, root_path: str, dir_id: int, rel: str = "", stop: Optional[threading.Event] = None,
                  progress: Optional[Callable[[ScanStats], None]] = None, is_root: bool = True,
                  fresh: bool = False, accept_empty: bool = False) -> ScanStats:
        """Quét cả cây từ ``rel``. Luồng gọi là luồng ghi duy nhất của lượt quét này."""
        stop = stop or threading.Event()
        st = ScanStats()
        done: "queue.SimpleQueue[Tuple[int, str, bool, Optional[Listing], Optional[OSError]]]" = queue.SimpleQueue()
        base = root_path.rstrip("\\/") + "\\"
        abort = threading.Event()

        def job(did: int, r: str, new: bool) -> None:
            if stop.is_set() or abort.is_set():
                done.put((did, r, new, None, None))
                return
            try:
                done.put((did, r, new, list_dir(base + r, self.cls, self.ex), None))
            except OSError as e:
                done.put((did, r, new, None, e))
            except Exception as e:  # không để một thư mục lạ làm treo cả lượt quét
                done.put((did, r, new, None, OSError(str(e))))

        net_errors = 0
        with ThreadPoolExecutor(self.workers, thread_name_prefix="catscan") as pool:
            pool.submit(job, dir_id, rel, fresh)
            pending = 1
            while pending:
                did, r, new, lst, err = done.get()
                pending -= 1
                if err is not None:
                    st.failed += 1
                    if not is_denied(err) and not is_gone(err):
                        st.retry.append(r)
                    if did == dir_id:
                        st.offline = True
                    elif is_network_error(err):
                        net_errors += 1
                        if net_errors >= 3 and not os.path.isdir(raw_path(root_path)):
                            st.offline = True
                            abort.set()
                    continue
                if lst is None:
                    continue
                if is_root and did == dir_id and not accept_empty and lst.empty() and not self.store.is_empty(dir_id):
                    # Gốc bỗng trống trơn: thường là share chưa gắn xong, không phải bị xoá hết.
                    st.offline = True
                    st.failed += 1
                    continue
                children, ch = self.store.apply_listing(did, lst.subdirs, lst.files, fresh=new)
                st.dirs += 1
                st.files += len(lst.files)
                st.changed += ch
                st.skipped.update(lst.skipped)
                if not (stop.is_set() or abort.is_set()):
                    for cid, name, cnew in children:
                        pool.submit(job, cid, f"{r}\\{name}" if r else name, cnew)
                        pending += 1
                self.store.commit_if_due()
                if progress:
                    progress(st)
        if abort.is_set():
            st.retry = [rel]  # nhiều thư mục chưa được đọc: làm lại cả cây này
        self.store.commit()
        st.complete = not (stop.is_set() or st.offline)
        return st

    def refresh_dir(self, root_path: str, dir_id: int, rel: str,
                    stop: Optional[threading.Event] = None,
                    progress: Optional[Callable[[ScanStats], None]] = None) -> Tuple[ScanStats, Set[str]]:
        """Liệt kê lại đúng một thư mục; thư mục con mới thì quét hết bên trong.
        Trả về (kết quả, đường dẫn các thư mục con vừa quét trọn). ``complete=False``: bị ngắt giữa chừng."""
        st = ScanStats(complete=True)
        try:
            path = root_path.rstrip("\\/") + "\\" + rel
            lst = list_dir(path, self.cls, self.ex)
            if rel:
                self.store.touch_dir(dir_id, int(os.stat(raw_path(path)).st_mtime))
        except OSError as e:
            # Thư mục vừa mất: lượt liệt kê thư mục cha sẽ gỡ nó.
            if not is_denied(e) and not is_gone(e):
                st.retry.append(rel)
            return st, set()
        if not rel and lst.empty() and not self.store.is_empty(dir_id):
            return st, set()
        children, st.changed = self.store.apply_listing(dir_id, lst.subdirs, lst.files)
        scanned: Set[str] = set()
        for cid, name, new in children:
            crel = f"{rel}\\{name}" if rel else name
            if new and not st.complete:  # đã bị ngắt: để lại cho lượt sau
                st.retry.append(crel)
            elif new:
                sub = self.scan_tree(root_path, cid, crel, stop=stop, progress=progress, is_root=False, fresh=True)
                st.changed += sub.changed
                st.retry += sub.retry
                scanned.add(crel)
                if stop is not None and stop.is_set():
                    st.complete = False
                    st.retry.append(crel)
        return st, scanned


class Throttle:
    """Cho phép gọi tối đa một lần mỗi ``seconds``."""

    def __init__(self, seconds: float):
        self.seconds = seconds
        self._last = 0.0

    def ready(self) -> bool:
        now = time.monotonic()
        if now - self._last >= self.seconds:
            self._last = now
            return True
        return False


def split_rel(rel: str) -> Tuple[str, str]:
    parent, _, name = rel.rpartition("\\")
    return parent, name

