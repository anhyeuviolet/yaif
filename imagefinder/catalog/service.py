"""Tiến trình con ``catalog``: quét, nghe thay đổi, đối soát định kỳ.

Nói chuyện với server giống indexer: stdout in các dòng ``@@SỰ_KIỆN``, stdin nhận lệnh:

  STOP                      dừng êm
  {"cmd": "config", ...}    đổi nguồn / nhóm tệp (xem ``Settings``)
  {"cmd": "rescan"}         quét lại mọi nguồn, hoặc một nguồn với "root"
  {"cmd": "touch"}          app vừa đổi các mục trong "paths": đọc lại thư mục chứa chúng ngay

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

from .exclude import DEFAULT_EXCLUDES, Excluder
from .filetypes import DEFAULT_GROUPS, Classifier
from .scan import Scanner, ScanStats, Throttle, split_rel
from .store import Store, root_key
from .usn import Gone, Journal, Mark, open_journal
from .watch import ADDED, MODIFIED, RENAMED_NEW, RENAMED_OLD, Event, Watcher

EXIT_CORRUPT = 5
EXIT_BUSY = 6
QUIET_SECONDS = 1.0  # gộp thay đổi: chờ yên chừng này rồi mới xử lý
MAX_WAIT_SECONDS = 4.0  # nhưng không để chờ quá lâu khi thay đổi liên tục
RETRY_FIRST, RETRY_MAX = 30.0, 1800.0  # đọc lại thư mục bị lỗi nhất thời
MOVED_CHECK = 300.0  # bao lâu xem lại một lần gốc nguồn có bị thay bằng thư mục khác không
MAX_DIRTY = 5000  # quá nhiều thư mục đổi cùng lúc thì quét lại cả nguồn nhanh hơn
MARK_SECONDS = 30.0  # bao lâu ghi lại mốc nhật ký NTFS một lần
MARK_LAG = 10.0  # chỉ ghi mốc cũ hơn chừng này, để chắc là mọi sự kiện trước nó đã tới và đã xử lý
JOURNAL_RECONCILE = 7 * 86400.0  # ổ có nhật ký thì không cần đối soát dày
SLOW_LIST, SLOW_FACTOR = 0.2, 30.0  # thư mục khổng lồ bị ghi liên tục: nghỉ gấp 30 lần thời gian đọc nó
HOT_AGAIN, HOT_MAX = 5.0, 10.0  # thư mục đổi lại trong vòng 5 giây thì giãn dần lần đọc kế, tối đa 10 giây
LOST_AGAIN = 60.0  # ổ không có nhật ký mà tràn ngay trong lúc quét: chờ rồi mới quét lại


@dataclass
class Settings:
    roots: List[str] = field(default_factory=list)
    groups: List[str] = field(default_factory=lambda: list(DEFAULT_GROUPS))
    custom_exts: List[str] = field(default_factory=list)
    workers: int = 16
    reconcile_hours: float = 6.0
    excludes: List[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDES))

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
        if d.get("excludes") is not None:
            s.excludes = [str(e) for e in d["excludes"]]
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
        self.journal: Optional[Journal] = open_journal(path)
        self.mark: Optional[Mark] = None  # mọi thay đổi trước mốc này đã nằm trong kho
        self.probe: Optional[Tuple[float, Mark]] = None  # mốc đang chờ đủ lâu để ghi
        self.saved_at = 0.0
        self.need_catch_up = False
        self.reads: Dict[str, Tuple[float, float]] = {}  # rel -> (lần đọc gần nhất, phải cách bao lâu mới đọc lại)
        self.later: Dict[str, Tuple[float, float]] = {}  # đã đổi nhưng chưa tới lượt: rel -> (lúc được đọc, lúc bắt đầu đổi)
        self.in_scan = False  # đang quét cả nguồn
        self.lost_in_scan = False
        self.scanned_at = 0.0  # lúc quét xong cả nguồn gần nhất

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
        self.ex = Excluder(settings.excludes)
        self.full_scans = self.catch_ups = 0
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
        now, ex = time.monotonic(), self.ex
        if ex:
            keep, pair = [], False
            for action, rel in events:
                out = ex.covers(r.path, rel if action == MODIFIED else split_rel(rel)[0])
                # Đổi tên từ / sang chỗ bị bỏ qua thì chỉ còn một vế: không được ghép nhầm với vế khác.
                if action == RENAMED_OLD:
                    pair = not out
                elif action == RENAMED_NEW and not out and not pair:
                    action = ADDED
                if not out:
                    keep.append((action, rel))
            events = keep
            if not events:
                return
        with self.wake:
            old: Optional[str] = None
            for action, rel in events:
                if action != RENAMED_NEW:
                    old = None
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
                self._missed(r)
            self.wake.notify_all()

    @staticmethod
    def _missed(r: Root) -> None:
        """Đã sót sự kiện: hỏi nhật ký NTFS nếu có, không thì quét lại cả nguồn."""
        r.dirty, r.deep, r.renames, r.first_dirty = set(), set(), [], 0.0
        if r.in_scan:  # quét xong rồi tính, nếu không thì nguồn bận có thể bị quét lại mãi
            r.lost_in_scan = True
            return
        r.probe = None
        if r.need_full:
            return  # đã hẹn quét lại: giữ nguyên giờ hẹn, kẻo nguồn bận bị quét nối đuôi nhau
        if r.journal and r.mark:
            r.need_catch_up = True
        else:
            r.need_full = True
            r.next_try = 0.0 if r.journal or not r.scanned_at else r.scanned_at + LOST_AGAIN

    def _touch(self, paths: List[str]) -> None:
        now = time.monotonic()
        with self.wake:
            for p in paths:
                k = root_key(p)
                for rk, r in self.roots.items():
                    if k.startswith(rk + "\\"):
                        rel = os.path.normpath(p)[len(rk) + 1:]
                        if not self.ex.covers(r.path, split_rel(rel)[0]):
                            r.dirty.add(split_rel(rel)[0])
                            r.reads.pop(split_rel(rel)[0], None)
                            r.deep.add(rel)
                            r.first_dirty = min(r.first_dirty or now, now - MAX_WAIT_SECONDS)
                            r.last_dirty = r.last_dirty or now

    def _on_lost(self, r: Root) -> None:
        with self.wake:
            self._missed(r)
            self.wake.notify_all()

    def _on_watch_state(self, r: Root, state: str) -> None:
        with self.wake:
            r.watch_state = state
            if state == "watching":
                r.online = True
            elif state == "offline":
                r.online = False
            if state != "watching":
                r.probe = None
            self.wake.notify_all()
        self._status(force=True)

    # ------------------------------------------------------------ cấu hình
    def _apply(self, s: Settings, first: bool = False) -> None:
        cls = Classifier(s.groups, s.custom_exts)
        ex, was = Excluder(s.excludes), self.ex
        freed = set(map(str.lower, was.rules)) - set(map(str.lower, ex.rules))
        grown = (cls.groups - self.cls.groups) or (cls.custom - self.cls.custom) or freed
        before = self._signature()
        self.settings, self.cls, self.ex = s, cls, ex
        if not first and self._signature() != before:
            if set(map(str.lower, ex.rules)) - set(map(str.lower, was.rules)):
                self._changed |= self.store.drop_excluded(ex) > 0
            for r in self.roots.values():
                info = self.store.root_info(r.root_id)
                r.files, r.dirs = info["files"], info["dirs"]
                if not grown and not r.need_full and r.last_full:  # chỉ bớt đi: dữ liệu đang có vẫn đủ
                    self.store.finish_full(r.root_id, self._signature(), r.skipped, r.last_full)
        want = {root_key(p): p for p in s.roots}
        for k in [k for k in self.roots if k not in want]:
            gone = self.roots.pop(k)
            if gone.watcher:
                gone.watcher.stop()
            if gone.journal:
                gone.journal.close()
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
                if r.journal and info["mark"] and r.last_full and info["signature"] == self._signature():
                    r.mark, r.need_catch_up, r.need_full = info["mark"], True, False
                    r.retry = {str(x): (time.monotonic(), RETRY_FIRST) for x in info["retry"]}
                r.watcher = Watcher(p, lambda ev, r=r: self._on_events(r, ev), lambda r=r: self._on_lost(r),
                                    lambda st, r=r: self._on_watch_state(r, st))
                r.watcher.start()
            elif grown and not first:
                r.need_full = True
                r.next_try = 0.0

    def _signature(self) -> str:
        return self.cls.signature() + "#" + self.ex.signature()

    # ------------------------------------------------------------ nhật ký NTFS
    def _catch_up(self, r: Root) -> None:
        """Hỏi nhật ký xem thư mục nào đã đổi từ mốc cũ. Không đủ dữ liệu thì quét lại cả nguồn."""
        r.need_catch_up = False
        if r.watcher:
            r.watcher.ensure_current()  # nghe trước, hỏi sau
        try:
            if r.journal is None or r.mark is None:
                raise Gone()
            flat, deep, mark = r.journal.since(r.mark, skip=lambda rel: self.ex.covers(r.path, rel))
        except (Gone, OSError):
            r.need_full, r.next_try, r.mark = True, 0.0, None
            return
        self.catch_ups += 1
        print(f"Danh mục {r.path}: {len(flat)} thư mục đã đổi, cập nhật theo nhật ký của ổ đĩa.", flush=True)
        now = time.monotonic()
        with self.wake:
            r.dirty.update(flat)
            r.deep.update(deep)
            if r.dirty:
                r.first_dirty = r.first_dirty or now - MAX_WAIT_SECONDS  # xử lý ngay
                r.last_dirty = r.last_dirty or now
            r.probe = (now, mark)

    def _save_mark(self, r: Root) -> None:
        """Ghi mốc đã đủ cũ, rồi lấy mốc mới. Mốc chỉ được ghi khi mọi thay đổi trước nó đã vào kho."""
        now = time.monotonic()
        with self.wake:  # luồng nghe có thể xoá mốc bất cứ lúc nào (tràn bộ đệm)
            if r.journal is None or r.need_full or r.need_catch_up:
                return
            if r.watch_state != "watching":  # không nghe được thì không biết có gì đổi: giữ nguyên mốc cũ
                r.probe = None
                return
            probe = r.probe
            waiting = [at for _, at in r.later.values()] + ([r.first_dirty] if r.first_dirty else [])
            if probe and waiting and min(waiting) <= probe[0] + MARK_LAG:  # còn thay đổi có thể đã xảy ra trước mốc
                if now - r.saved_at > MARK_SECONDS * 10:  # đừng để một thư mục bị ghi liên tục chặn việc ghi mốc mãi
                    r.later = {rel: (0.0, at) for rel, (_, at) in r.later.items()}
                    r.reads.clear()
                return
            if probe and now - probe[0] < MARK_LAG:
                return
            retry = sorted(r.retry)[:10_000]
        try:
            fresh = r.journal.now()
        except OSError:
            fresh = None
        with self.wake:
            if r.probe is not probe or r.need_full or r.need_catch_up:
                return
            known = probe[1] if probe else r.mark
            if fresh and known and fresh[0] != known[0]:
                # Đường dẫn nay trỏ tới thư mục khác (bị tráo tên), hoặc nhật ký vừa được tạo lại: mốc mới
                # không nói gì về dữ liệu đang có trong kho.
                r.need_full, r.next_try, r.probe = True, 0.0, None
                return
            r.probe = (now, fresh) if fresh else None
        if probe:
            if probe[1] != r.mark or retry:
                self.store.set_mark(r.root_id, probe[1], retry)
                r.mark = probe[1]
            r.saved_at = now

    # ------------------------------------------------------------ quét
    def _full_scan(self, r: Root) -> None:
        if self._scan_stop.is_set():
            return
        self.full_scans += 1
        if r.watcher:
            r.watcher.ensure_current()  # nghe trước, quét sau: thay đổi trong lúc quét không bị sót
        r.need_full = False
        # Chỉ cho đúng lượt này: NAS đang tắt mà giữ lại thì lần tự thử sau có thể gặp gốc trống tạm thời.
        accept_empty, r.accept_empty = r.accept_empty, False
        with self.wake:
            r.need_catch_up, r.probe, r.mark = False, None, None
            r.in_scan, r.lost_in_scan = True, False
            r.later.clear()
            r.reads.clear()
        try:
            start = r.journal.now() if r.journal else None
        except OSError:
            start = None
        self.store.set_mark(r.root_id, None)  # bị tắt giữa chừng thì lần sau phải quét lại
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

        st = Scanner(self.store, cls, self.settings.workers, self.ex).scan_tree(
            r.path, r.dir_id, stop=self._scan_stop, progress=progress, accept_empty=accept_empty)
        r.scanning = False
        with self.wake:
            lost, r.in_scan, r.lost_in_scan = r.lost_in_scan, False, False
        if st.offline:
            r.online = False
            r.need_full = True
            r.next_try = time.monotonic() + 30.0
        elif not st.complete:  # bị ngắt giữa chừng
            r.need_full = True
        else:
            r.online = True
            r.scanned_at = time.monotonic()
            r.last_full = time.time()
            r.skipped = dict(st.skipped)
            old, r.retry = r.retry, {}
            self._retry_later(r, st.retry, old)
            self.store.finish_full(r.root_id, self._signature(), r.skipped)
            if start:
                r.mark = start
                self.store.set_mark(r.root_id, start, sorted(r.retry)[:10_000])
            if lost and start:
                r.need_catch_up = True
            elif lost:
                r.need_full, r.next_try = True, time.monotonic() + LOST_AGAIN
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
        if r.need_full and not r.last_full:
            return wait  # chưa quét lần nào: đọc lại gốc lúc này là quét cả nguồn, rồi lượt quét đầu lại làm lần nữa
        if r.dirty:
            wait = min(r.last_dirty + QUIET_SECONDS - now, r.first_dirty + MAX_WAIT_SECONDS - now)
        for at, _ in r.retry.values():
            wait = min(wait, at - now)
        for at, _ in r.later.values():
            wait = min(wait, at - now)
        return wait

    def _serve_others(self, busy: Root) -> None:
        """Một nguồn lớn đang quét thì các nguồn khác vẫn được cập nhật (không lồng quá một tầng)."""
        if self._serving or not self._others_gate.ready():
            return
        self._serving = True
        try:
            for r in list(self.roots.values()):
                if r is busy or self._scan_stop.is_set() or (r.need_full and not r.last_full):
                    continue
                if r.need_catch_up and not r.need_full:
                    self._catch_up(r)
                if self._dirty_due(r) <= 0:
                    self._process_dirty(r)
                self._save_mark(r)  # quét ổ khác có thể mất nhiều phút, đủ để nhật ký của ổ này bị ghi đè
        finally:
            self._serving = False

    def _process_dirty(self, r: Root) -> None:
        now = time.monotonic()
        with self.wake:
            dirty, deep, renames, since = r.dirty, r.deep, r.renames, r.first_dirty or now
            r.dirty, r.deep, r.renames, r.first_dirty = set(), set(), [], 0.0
        due = {rel: v for rel, v in r.retry.items() if v[0] <= now}
        for rel in due:
            del r.retry[rel]
        for rel in [rel for rel, (at, _) in r.later.items() if at <= now]:
            since = min(since, r.later.pop(rel)[1])
            dirty.add(rel)
        if len(r.reads) > 5000:
            r.reads = {rel: v for rel, v in r.reads.items() if v[0] + v[1] + HOT_AGAIN > now}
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

        sc = Scanner(self.store, self.cls, self.settings.workers, self.ex)
        done: Set[int] = set()
        fresh: Set[str] = set()
        for rel in sorted(dirty, key=lambda x: (x.count("\\"), x)):
            if self._scan_stop.is_set():
                complete = False
                break
            if covered(rel):
                continue
            last, gap = r.reads.get(rel, (0.0, 0.0))
            if last + gap > now:
                r.later[rel] = (last + gap, min(since, r.later.get(rel, (0.0, since))[1]))
                continue
            # Thư mục chưa có trong kho: liệt kê thư mục cha gần nhất đã biết.
            did = self.store.find_dir(r.root_id, rel)
            while did is None and rel:
                rel = split_rel(rel)[0]
                did = self.store.find_dir(r.root_id, rel)
            if did is None or did in done:
                continue
            done.add(did)
            t0 = time.monotonic()
            st, scanned = sc.refresh_dir(r.path, did, rel, stop=self._scan_stop, progress=progress)
            end = time.monotonic()
            gap = min(HOT_MAX, max(1.0, gap * 2)) if last and t0 - last - gap < HOT_AGAIN else 0.0
            if end - t0 > SLOW_LIST and not scanned:
                gap = max(gap, (end - t0) * SLOW_FACTOR)
            r.reads[rel] = (end, gap)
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
                r.first_dirty = since
                r.last_dirty = r.last_dirty or now
                if not r.dirty:
                    r.dirty.add("")
        self.store.commit()
        self.store.trim_log_if_due()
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
            elif r.need_catch_up:
                wait = 0.0
            elif self._reconcile(r):
                wait = min(wait, r.last_full + self._reconcile(r) - time.time())
            if r.journal and not r.need_full:
                wait = min(wait, MARK_SECONDS)
        return max(0.0, wait)

    def _reconcile(self, r: Root) -> float:
        """Giây giữa hai lần đối soát đầy đủ; 0 = không đối soát."""
        s = self.settings.reconcile_hours * 3600
        return max(s, JOURNAL_RECONCILE) if s and r.journal and r.watch_state == "watching" else s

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
                elif c.get("cmd") == "touch":
                    self._touch([str(p) for p in c.get("paths") or []])
                elif c.get("cmd") == "rescan":
                    k = root_key(c["root"]) if c.get("root") else None
                    for rk, r in self.roots.items():
                        if k is None or rk == k:
                            r.need_full, r.next_try, r.accept_empty = True, 0.0, True
            for r in list(self.roots.values()):
                if self.stop.is_set() or self._pending:
                    break
                if r.need_catch_up and not r.need_full:
                    self._catch_up(r)
                if self._dirty_due(r) <= 0:
                    self._process_dirty(r)
                if r.watch_state == "watching" and time.monotonic() >= r.next_moved_check:
                    r.next_moved_check = time.monotonic() + MOVED_CHECK
                    if r.watcher and r.watcher.moved():
                        r.need_full, r.next_try = True, 0.0
                due = self._reconcile(r) > 0 and not r.need_full and time.time() - r.last_full >= self._reconcile(r)
                if due or (r.need_full and r.next_try <= time.monotonic()):
                    # Thay đổi đến trong lúc quét vẫn nằm trong r.dirty / r.deep và được đọc lại
                    # sau khi quét xong, nên kết quả cũ của lượt quét không đè lên cái mới.
                    self._full_scan(r)
                    if r.need_catch_up and not r.need_full:  # ngay bây giờ, trước khi quét nguồn kế tiếp
                        self._catch_up(r)
                        if self._dirty_due(r) <= 0:
                            self._process_dirty(r)
                self._save_mark(r)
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
    ap.add_argument("--excludes", default=None, help="Các thư mục bỏ qua, cách nhau bằng |")
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--reconcile-hours", type=float, default=6.0)
    ap.add_argument("--stdin-config", action="store_true", help="Đọc cấu hình từ dòng đầu của stdin (app chính dùng)")
    ap.add_argument("--once", action="store_true", help="Quét một lượt rồi thoát, không nghe thay đổi")
    a = ap.parse_args(argv)
    from . import catalog_db_path

    db = Path(a.db) if a.db else catalog_db_path()
    s = Settings.from_json({"roots": a.root, "groups": a.groups.split(","), "custom_exts": [a.custom_exts],
                            "workers": a.workers, "reconcile_hours": a.reconcile_hours,
                            "excludes": None if a.excludes is None else a.excludes.split("|")})
    if a.stdin_config:
        try:
            s = Settings.from_json(json.loads(sys.stdin.buffer.readline().decode("utf-8")))
        except (ValueError, TypeError, AttributeError):
            print("Không nhận được cấu hình từ app chính.", flush=True)
            return 2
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
    cls, ex = Classifier(s.groups, s.custom_exts), Excluder(s.excludes)
    rc = 0
    for p in s.roots:
        rid, did = store.ensure_root(p)
        t = time.perf_counter()
        st = Scanner(store, cls, s.workers, ex).scan_tree(p, did)
        if st.complete:
            store.finish_full(rid, cls.signature() + "#" + ex.signature(), dict(st.skipped))
        else:
            rc = 1
        print(f"{p}: {st.files} tệp, {st.dirs} thư mục, {st.failed} lỗi, "
              f"{time.perf_counter() - t:.1f}s{'' if st.complete else ' (chưa trọn)'}", flush=True)
    return rc


if __name__ == "__main__":
    sys.exit(main())
