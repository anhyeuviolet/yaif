"""Tiến trình con ``catalog``: quét, nghe thay đổi, đối soát định kỳ.

Nói chuyện với server giống indexer: stdout in các dòng ``@@SỰ_KIỆN``, stdin nhận lệnh:

  STOP                      dừng êm
  {"cmd": "config", ...}    đổi nguồn / nhóm tệp (xem ``Settings``)
  {"cmd": "rescan"}         quét lại mọi nguồn, hoặc một nguồn với "root"

stdin đóng (app chính đã thoát) thì tự dừng.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from .filetypes import DEFAULT_GROUPS, Classifier
from .scan import Scanner, ScanStats, Throttle, split_rel
from .store import Store, root_key
from .watch import MODIFIED, RENAMED_NEW, RENAMED_OLD, Event, Watcher

EXIT_CORRUPT = 5
EXIT_BUSY = 6
QUIET_SECONDS = 1.0  # gộp thay đổi: chờ yên chừng này rồi mới xử lý
MAX_WAIT_SECONDS = 4.0  # nhưng không để chờ quá lâu khi thay đổi liên tục
RETRY_FIRST, RETRY_MAX = 30.0, 1800.0  # đọc lại thư mục bị lỗi nhất thời
MOVED_CHECK = 300.0  # bao lâu xem lại một lần gốc nguồn có bị thay bằng thư mục khác không
MAX_DIRTY = 5000  # quá nhiều thư mục đổi cùng lúc thì quét lại cả nguồn nhanh hơn


@dataclass
class Settings:
    roots: List[str] = field(default_factory=list)
    groups: List[str] = field(default_factory=lambda: list(DEFAULT_GROUPS))
    custom_exts: List[str] = field(default_factory=list)
    workers: int = 16
    reconcile_hours: float = 6.0

    @classmethod
    def from_json(cls, d: dict) -> "Settings":
        s = cls()
        seen: Set[str] = set()
        for r in d.get("roots") or []:
            k = root_key(r)
            if k and k not in seen:
                seen.add(k)
                s.roots.append(os.path.normpath(str(r)))
        s.groups = [str(g) for g in d.get("groups", s.groups)]
        s.custom_exts = [str(e) for e in d.get("custom_exts", [])]
        s.workers = int(d.get("workers") or s.workers)
        s.reconcile_hours = float(d.get("reconcile_hours") or s.reconcile_hours)
        return s


def emit(event: str, data: dict) -> None:
    try:
        sys.stdout.write(f"@@{event} {json.dumps(data, ensure_ascii=False)}\n")
        sys.stdout.flush()
    except (OSError, ValueError):
        pass


class Root:
    def __init__(self, path: str, root_id: int, dir_id: int):
        self.path, self.root_id, self.dir_id = path, root_id, dir_id
        self.watcher: Optional[Watcher] = None
        self.watch_state = "starting"
        self.online = True
        self.scanning = False
        self.need_full = True
        self.next_try = 0.0
        self.last_full = 0.0
        self.dirty: Set[str] = set()  # liệt kê lại đúng thư mục này
        # Mục vừa được thêm / đổi tên / xoá. Nếu là thư mục còn trên đĩa thì có thể đã là một thư mục
        # khác trùng tên, nên đọc lại cả cây con.
        self.deep: Set[str] = set()
        self.renames: List[Tuple[str, str]] = []  # gợi ý để dời cây con ngay, luôn kèm một mục trong deep
        self.next_moved_check = 0.0
        self.retry: Dict[str, Tuple[float, float]] = {}  # rel -> (lúc thử lại, khoảng chờ)
        self.accept_empty = False  # người dùng bấm "Quét lại": gốc trống là trống thật
        self.first_dirty = 0.0
        self.last_dirty = 0.0
        self.files = self.dirs = 0
        self.skipped: Dict[str, int] = {}

    def state(self) -> str:
        if self.scanning:
            return "scanning"
        if not self.online:
            return "offline"
        return "watching" if self.watch_state == "watching" else "polling"


class Service:
    def __init__(self, store: Store, settings: Settings, out=emit):
        self.store = store
        self.out = out
        self.stop = threading.Event()
        self.wake = threading.Condition()
        self.settings = settings
        self.cls = Classifier(settings.groups, settings.custom_exts)
        self.roots: Dict[str, Root] = {}
        self._pending: List[dict] = []
        self._scan_stop = threading.Event()  # ngắt lượt quét đang chạy khi cấu hình đổi
        self._status_gate = Throttle(1.0)
        self._change_gate = Throttle(2.0)
        self._others_gate = Throttle(0.5)
        self._serving = False
        self._changed = False

    # ------------------------------------------------------------ lệnh từ ngoài
    def request_stop(self) -> None:
        self.stop.set()
        self._scan_stop.set()
        self._notify()

    def command(self, cmd: dict) -> None:
        with self.wake:
            self._pending.append(cmd)
            if cmd.get("cmd") == "config":
                self._scan_stop.set()
            self.wake.notify_all()

    def _notify(self) -> None:
        with self.wake:
            self.wake.notify_all()

    # ------------------------------------------------------------ sự kiện từ watcher
    def _on_events(self, r: Root, events: List[Event]) -> None:
        now = time.monotonic()
        with self.wake:
            old: Optional[str] = None
            for action, rel in events:
                if action == RENAMED_OLD:
                    old = rel
                elif action == RENAMED_NEW and old is not None:
                    r.renames.append((old, rel))
                    old = None
                r.dirty.add(split_rel(rel)[0])
                if action != MODIFIED:
                    r.deep.add(rel)
            if not r.first_dirty:
                r.first_dirty = now
            r.last_dirty = now
            if len(r.dirty) > MAX_DIRTY or len(r.deep) > MAX_DIRTY * 4:
                r.dirty, r.deep, r.renames = set(), set(), []
                r.need_full = True
                r.next_try = 0.0
            self.wake.notify_all()

    def _on_lost(self, r: Root) -> None:
        with self.wake:
            r.need_full = True
            r.next_try = 0.0
            self.wake.notify_all()

    def _on_watch_state(self, r: Root, state: str) -> None:
        with self.wake:
            r.watch_state = state
            if state == "watching":
                r.online = True
            elif state == "offline":
                r.online = False
            self.wake.notify_all()
        self._status(force=True)

    # ------------------------------------------------------------ cấu hình
    def _apply(self, s: Settings, first: bool = False) -> None:
        cls = Classifier(s.groups, s.custom_exts)
        grown = (cls.groups - self.cls.groups) or (cls.custom - self.cls.custom)
        self.settings, self.cls = s, cls
        want = {root_key(p): p for p in s.roots}
        for k in [k for k in self.roots if k not in want]:
            w = self.roots.pop(k).watcher
            if w:
                w.stop()
        for rid, path in self.store.roots():
            if root_key(path) not in want:
                self.store.remove_root(rid)
                self._changed = True
        for k, p in want.items():
            r = self.roots.get(k)
            if r is None:
                rid, did = self.store.ensure_root(p)
                r = self.roots[k] = Root(p, rid, did)
                info = self.store.root_info(rid)
                r.files, r.dirs, r.skipped, r.last_full = info["files"], info["dirs"], info["skipped"], info["last_full"]
                r.watcher = Watcher(p, lambda ev, r=r: self._on_events(r, ev), lambda r=r: self._on_lost(r),
                                    lambda st, r=r: self._on_watch_state(r, st))
                r.watcher.start()
            elif grown and not first:
                r.need_full = True
                r.next_try = 0.0

    # ------------------------------------------------------------ quét
    def _full_scan(self, r: Root) -> None:
        if self._scan_stop.is_set():
            return
        if r.watcher:
            r.watcher.ensure_current()  # nghe trước, quét sau: thay đổi trong lúc quét không bị sót
        r.need_full = False
        # Chỉ cho đúng lượt này: NAS đang tắt mà giữ lại thì lần tự thử sau có thể gặp gốc trống tạm thời.
        accept_empty, r.accept_empty = r.accept_empty, False
        r.scanning = True
        self._status(force=True)
        cls = self.cls

        def progress(st: ScanStats) -> None:
            if st.changed:
                self._changed = True
            r.files, r.dirs = max(r.files, st.files), max(r.dirs, st.dirs)
            self._status(scan={"root": r.path, "dirs": st.dirs, "files": st.files})
            self._flush_changed()
            self._serve_others(r)

        st = Scanner(self.store, cls, self.settings.workers).scan_tree(
            r.path, r.dir_id, stop=self._scan_stop, progress=progress, accept_empty=accept_empty)
        r.scanning = False
        if st.offline:
            r.online = False
            r.need_full = True
            r.next_try = time.monotonic() + 30.0
        elif not st.complete:  # bị ngắt giữa chừng
            r.need_full = True
        else:
            r.online = True
            r.last_full = time.time()
            r.skipped = dict(st.skipped)
            old, r.retry = r.retry, {}
            self._retry_later(r, st.retry, old)
            self.store.finish_full(r.root_id, cls.signature(), r.skipped)
            print(f"Danh mục {r.path}: {st.files} tệp, {st.dirs} thư mục"
                  + (f", {st.failed} thư mục không đọc được" if st.failed else ""), flush=True)
        info = self.store.root_info(r.root_id)
        r.files, r.dirs = info["files"], info["dirs"]
        self._status(force=True)
        self._flush_changed(force=True)

    def _retry_later(self, r: Root, rels: List[str], old: Dict[str, Tuple[float, float]]) -> None:
        for rel in rels:
            wait = min(old[rel][1] * 2, RETRY_MAX) if rel in old else RETRY_FIRST
            r.retry[rel] = (time.monotonic() + wait, wait)

    def _dirty_due(self, r: Root) -> float:
        """Còn bao lâu nữa thì xử lý thay đổi đang gom (<= 0: ngay)."""
        now, wait = time.monotonic(), 3600.0
        if r.dirty:
            wait = min(r.last_dirty + QUIET_SECONDS - now, r.first_dirty + MAX_WAIT_SECONDS - now)
        for at, _ in r.retry.values():
            wait = min(wait, at - now)
        return wait

    def _serve_others(self, busy: Root) -> None:
        """Một nguồn lớn đang quét thì các nguồn khác vẫn được cập nhật (không lồng quá một tầng)."""
        if self._serving or not self._others_gate.ready():
            return
        self._serving = True
        try:
            for r in list(self.roots.values()):
                if r is not busy and self._dirty_due(r) <= 0 and not self._scan_stop.is_set():
                    self._process_dirty(r)
        finally:
            self._serving = False

    def _process_dirty(self, r: Root) -> None:
        now = time.monotonic()
        with self.wake:
            dirty, deep, renames = r.dirty, r.deep, r.renames
            r.dirty, r.deep, r.renames, r.first_dirty = set(), set(), [], 0.0
        due = {rel: v for rel, v in r.retry.items() if v[0] <= now}
        for rel in due:
            del r.retry[rel]
        if due.pop("", None):  # chính gốc đọc lỗi: làm hẳn một lượt quét đầy đủ, có báo trạng thái
            r.need_full, r.next_try = True, 0.0
        changed, complete = 0, True
        for a, b in renames:
            changed += self.store.rename_dir(r.root_id, a, b)

        def progress(st: ScanStats) -> None:
            if not r.scanning:
                r.scanning = True
                self._status(force=True)
            if st.changed:
                self._changed = True
            self._status(scan={"root": r.path, "dirs": st.dirs, "files": st.files})
            self._flush_changed()
            self._serve_others(r)

        def covered(rel: str) -> bool:
            """Thư mục này, hoặc một thư mục chứa nó, vừa được quét trọn trong đợt này."""
            while rel:
                if rel in fresh:
                    return True
                rel = split_rel(rel)[0]
            return False

        sc = Scanner(self.store, self.cls, self.settings.workers)
        done: Set[int] = set()
        fresh: Set[str] = set()
        for rel in sorted(dirty, key=lambda x: (x.count("\\"), x)):
            if self._scan_stop.is_set():
                complete = False
                break
            if covered(rel):
                continue
            # Thư mục chưa có trong kho: liệt kê thư mục cha gần nhất đã biết.
            did = self.store.find_dir(r.root_id, rel)
            while did is None and rel:
                rel = split_rel(rel)[0]
                did = self.store.find_dir(r.root_id, rel)
            if did is None or did in done:
                continue
            done.add(did)
            st, scanned = sc.refresh_dir(r.path, did, rel, stop=self._scan_stop, progress=progress)
            changed += st.changed
            complete &= st.complete
            fresh |= scanned
            self._retry_later(r, st.retry, due)
        for rel in sorted(deep | set(due), key=lambda x: (x.count("\\"), x)):
            if not complete or self._scan_stop.is_set():
                complete = False
                break
            if not rel or covered(rel):
                continue
            did = self.store.find_dir(r.root_id, rel, exact=True)
            if did is None:  # là tệp, hoặc không còn
                continue
            st = sc.scan_tree(r.path, did, rel, stop=self._scan_stop, progress=progress, is_root=False)
            fresh.add(rel)
            changed += st.changed
            complete &= not self._scan_stop.is_set()
            self._retry_later(r, st.retry, due)
        if not complete:  # bị ngắt (đổi cấu hình, đang thoát): làm lại từ đầu ở vòng sau
            with self.wake:
                r.dirty |= dirty
                r.deep |= deep | set(due)
                r.first_dirty = r.first_dirty or now
                r.last_dirty = r.last_dirty or now
                if not r.dirty:
                    r.dirty.add("")
        self.store.commit()
        was_scanning, r.scanning = r.scanning, False
        if was_scanning and not changed:
            self._status(force=True)
        if changed:
            info = self.store.root_info(r.root_id)
            r.files, r.dirs = info["files"], info["dirs"]
            self._changed = True
            self._flush_changed(force=True)
            self._status(force=True)

    # ------------------------------------------------------------ báo ra ngoài
    def _status(self, force: bool = False, scan: Optional[dict] = None) -> None:
        if not (self._status_gate.ready() or force):
            return
        self.out("CATALOG", {
            "groups": sorted(self.cls.groups), "custom_exts": sorted(self.cls.custom), "scan": scan,
            "roots": [{"path": r.path, "state": r.state(), "files": r.files, "dirs": r.dirs,
                       "last_full": int(r.last_full), "skipped": r.skipped} for r in list(self.roots.values())]})

    def _flush_changed(self, force: bool = False) -> None:
        if self._changed and (self._change_gate.ready() or force):
            self._changed = False
            self.out("CATALOG_CHANGED", {})

    # ------------------------------------------------------------ vòng chính
    def _next_wait(self) -> float:
        wait = 3600.0
        for r in self.roots.values():
            wait = min(wait, self._dirty_due(r), 
                       max(1.0, r.next_moved_check - time.monotonic()) if r.watch_state == "watching" else 3600.0)
            if r.need_full:
                wait = min(wait, r.next_try - time.monotonic())
            elif self.settings.reconcile_hours > 0:
                wait = min(wait, r.last_full + self.settings.reconcile_hours * 3600 - time.time())
        return max(0.0, wait)

    def run(self) -> None:
        self._apply(self.settings, first=True)
        self._status(force=True)
        while not self.stop.is_set():
            with self.wake:
                w = self._next_wait()
                if not self._pending and w > 0:
                    self.wake.wait(w)
                cmds, self._pending = self._pending, []
                self._scan_stop.clear()  # chỉ xoá ở đây, cùng lúc với việc nhận hết lệnh đang chờ
            if self.stop.is_set():
                break
            for c in cmds:
                if c.get("cmd") == "config":
                    self._apply(Settings.from_json(c))
                    self._status(force=True)
                    self._flush_changed(force=True)
                elif c.get("cmd") == "rescan":
                    k = root_key(c["root"]) if c.get("root") else None
                    for rk, r in self.roots.items():
                        if k is None or rk == k:
                            r.need_full, r.next_try, r.accept_empty = True, 0.0, True
            for r in list(self.roots.values()):
                if self.stop.is_set() or self._pending:
                    break
                if self._dirty_due(r) <= 0:
                    self._process_dirty(r)
                if r.watch_state == "watching" and time.monotonic() >= r.next_moved_check:
                    r.next_moved_check = time.monotonic() + MOVED_CHECK
                    if r.watcher and r.watcher.moved():
                        r.need_full, r.next_try = True, 0.0
                due = self.settings.reconcile_hours > 0 and not r.need_full \
                    and time.time() - r.last_full >= self.settings.reconcile_hours * 3600
                if due or (r.need_full and r.next_try <= time.monotonic()):
                    # Thay đổi đến trong lúc quét vẫn nằm trong r.dirty / r.deep và được đọc lại
                    # sau khi quét xong, nên kết quả cũ của lượt quét không đè lên cái mới.
                    self._full_scan(r)
        for r in self.roots.values():
            if r.watcher:
                r.watcher.stop()
        self.store.commit()


def lock_db(db: Path):
    """Chỉ một tiến trình được ghi kho. Trả về tệp khoá đang mở, None nếu nơi khác đang giữ."""
    db.parent.mkdir(parents=True, exist_ok=True)
    f = open(f"{db}.lock", "a+b")
    try:
        if os.name == "nt":
            import msvcrt

            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except OSError:
        f.close()
        return None


def _read_stdin(svc: Service) -> None:
    try:
        for raw in iter(sys.stdin.buffer.readline, b""):
            line = raw.decode("utf-8", errors="replace").strip()
            if line == "STOP":
                break
            if line.startswith("{"):
                try:
                    svc.command(json.loads(line))
                except (ValueError, TypeError):
                    print(f"Lệnh không hợp lệ: {line[:120]}", flush=True)
    except (OSError, ValueError):
        pass
    svc.request_stop()


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="imagefinder catalog", description="Danh mục tệp (tìm theo tên)")
    ap.add_argument("--db", default="")
    ap.add_argument("--root", action="append", default=[])
    ap.add_argument("--groups", default=",".join(DEFAULT_GROUPS))
    ap.add_argument("--custom-exts", default="")
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--reconcile-hours", type=float, default=6.0)
    ap.add_argument("--once", action="store_true", help="Quét một lượt rồi thoát, không nghe thay đổi")
    a = ap.parse_args(argv)
    from . import catalog_db_path

    db = Path(a.db) if a.db else catalog_db_path()
    s = Settings.from_json({"roots": a.root, "groups": a.groups.split(","), "custom_exts": [a.custom_exts],
                            "workers": a.workers, "reconcile_hours": a.reconcile_hours})
    if os.name == "nt":
        from ._win32 import lower_priority

        lower_priority()
    lock = lock_db(db)
    if lock is None:
        print("Danh mục tệp đang được một tiến trình khác dùng.", flush=True)
        return EXIT_BUSY
    try:
        store = Store(db)
    except sqlite3.DatabaseError as e:
        print(f"Kho danh mục hỏng: {e}", flush=True)
        emit("CATALOG_FAILED", {"error": str(e), "corrupt": True})
        return EXIT_CORRUPT
    rc = 1
    try:
        if a.once:
            rc = _run_once(store, s)
        else:
            svc = Service(store, s)
            threading.Thread(target=_read_stdin, args=(svc,), daemon=True, name="stdin").start()
            svc.run()
            rc = 0
    except sqlite3.DatabaseError as e:
        print(f"Lỗi kho danh mục: {e}", flush=True)
        bad = "malformed" in str(e) or "not a database" in str(e)
        emit("CATALOG_FAILED", {"error": str(e), "corrupt": bad})
        rc = EXIT_CORRUPT if bad else 1
    except Exception:
        traceback.print_exc()
    try:
        store.close()
    except sqlite3.Error:
        pass
    if not a.once:
        # Luồng stdin còn kẹt trong readline: để Python tự kết thúc thì nó chết với mã lỗi khác,
        # và server sẽ không biết là kho hỏng.
        for f in (sys.stdout, sys.stderr):
            try:
                f.flush()
            except (OSError, ValueError):
                pass
        os._exit(rc)
    return rc


def _run_once(store: Store, s: Settings) -> int:
    cls = Classifier(s.groups, s.custom_exts)
    rc = 0
    for p in s.roots:
        rid, did = store.ensure_root(p)
        t = time.perf_counter()
        st = Scanner(store, cls, s.workers).scan_tree(p, did)
        if st.complete:
            store.finish_full(rid, cls.signature(), dict(st.skipped))
        else:
            rc = 1
        print(f"{p}: {st.files} tệp, {st.dirs} thư mục, {st.failed} lỗi, "
              f"{time.perf_counter() - t:.1f}s{'' if st.complete else ' (chưa trọn)'}", flush=True)
    return rc


if __name__ == "__main__":
    sys.exit(main())
