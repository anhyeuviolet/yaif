"""Tìm trên mảng trong RAM.

Tên (đã bỏ dấu) của mọi tệp nằm liền nhau trong một khối byte; các thuộc tính nằm trong
mảng song song. Một từ được tìm bằng cách quét cả khối: vài mili-giây cho hàng trăm nghìn
tên và không cần chỉ mục riêng cho từng kiểu tìm. Tên thật và đường dẫn chỉ đọc từ kho cho
đúng trang kết quả đang hiện.

Khi kho đổi, ``refresh`` chỉ nạp phần mới: mục bị xoá / sửa được đánh dấu chết, mục mới nối
vào cuối (cả tệp lẫn thư mục). Phần nối thêm lớn tới một ngưỡng thì dồn lại ngay trong RAM.
Với kho lớn, mảng được chép ra ``files.snap`` để lần mở sau khỏi đọc lại hàng triệu dòng SQL.
"""

from __future__ import annotations

import copy
import json
import os
import re
import sqlite3
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

from .filetypes import CUSTOM, GROUPS, OTHER, clean_exts, clean_groups, fold
from .query import Parsed, Term, parse
from .store import LOG_DIR, LOG_DIR_TIME, LOG_FILE, connect, root_key

_GRP = {g.id: i for i, g in enumerate(GROUPS)}
SORTS = ("name", "size", "mtime", "path")
# Dò song song từng đoạn của khối tên: NumPy nhả GIL khi so mảng.
_CHUNK = 3_000_000
_THREADS = min(8, max(1, (os.cpu_count() or 2) - 1))
_chunks = ThreadPoolExecutor(_THREADS, thread_name_prefix="catfind")
_ROWS = 50_000  # số dòng SQL đọc mỗi lần, để không giữ hàng triệu đối tượng Python cùng lúc
SNAP_FORMAT = 1
SAVE_EVERY = 60_000  # đổi chừng này mục thì chép lại bản chụp
FEW = 40  # còn ít hơn 1/40 số dòng thì chỉ làm việc trên các dòng đó, nhanh hơn dò cả khối
SAVE_GAP = 120.0  # hai lần chép cách nhau ít nhất chừng này giây
SNAP_MIN = 200_000  # kho nhỏ thì đọc SQL đã đủ nhanh


def _grown(old: np.ndarray, add: np.ndarray) -> np.ndarray:
    """Nối thêm. Bộ đệm có chỗ trống sẵn nên thường không phải chép lại; các bản cũ vẫn dùng được vì
    chúng chỉ nhìn phần đầu. Chỉ bản mới nhất được nối tiếp (có khoá ở ``refresh``)."""
    n, m = len(old), len(add)
    buf = old.base if isinstance(old.base, np.ndarray) and old.base.dtype == old.dtype else None
    if buf is None or not buf.flags.writeable or buf.ndim != 1 or len(buf) < n + m \
            or buf.__array_interface__["data"][0] != old.__array_interface__["data"][0]:
        buf = np.empty(n + m + max(1024, n // 8), dtype=old.dtype)
        buf[:n] = old
    buf[n:n + m] = add
    return buf[:n + m]


class Blob:
    """Nhiều chuỗi nối bằng xuống dòng, kèm vị trí bắt đầu của từng chuỗi."""

    def __init__(self, data: np.ndarray, off: np.ndarray):
        self.data, self.off = data, off  # off dài n+1
        self._freq: Optional[np.ndarray] = None

    @classmethod
    def build(cls, items: Sequence[str]) -> "Blob":
        # Tên tệp không thể chứa xuống dòng trên Windows; máy khác có thì thay đi.
        enc = [s.encode("utf-8", "surrogatepass").replace(b"\n", b" ") for s in items]
        ln = np.fromiter(map(len, enc), dtype=np.int64, count=len(enc)) + 1
        off = np.zeros(len(enc) + 1, dtype=np.int64)
        np.cumsum(ln, out=off[1:])
        return cls(np.frombuffer(b"\n".join(enc) + (b"\n" if enc else b""), dtype=np.uint8), off)

    def __len__(self) -> int:
        return len(self.off) - 1

    def get(self, i: int) -> bytes:
        return self.data[self.off[i]:self.off[i + 1] - 1].tobytes()

    def extended(self, other: "Blob") -> "Blob":
        b = Blob(_grown(self.data, other.data), _grown(self.off, other.off[1:] + self.off[-1]))
        b._freq = self._freq
        return b

    def kept(self, keep: np.ndarray) -> "Blob":
        """Chỉ giữ các chuỗi được chọn."""
        ln = np.diff(self.off)
        off = np.zeros(int(np.count_nonzero(keep)) + 1, dtype=np.int64)
        np.cumsum(ln[keep], out=off[1:])
        return Blob(self.data[:self.off[-1]][np.repeat(keep, ln)], off)

    def taken(self, rows: np.ndarray) -> "Blob":
        ln = self.off[rows + 1] - self.off[rows]
        off = np.zeros(len(rows) + 1, dtype=np.int64)
        np.cumsum(ln, out=off[1:])
        at = np.arange(int(off[-1])) + np.repeat(self.off[rows] - off[:-1], ln)
        return Blob(self.data[at], off)

    def rarity(self, word: str) -> int:
        """Ước lượng thô: cặp byte hiếm nhất của từ xuất hiện bao nhiêu lần trong phần đầu của khối."""
        pat = word.encode("utf-8", "surrogatepass")
        freq = self._pairs()
        return min((int(freq[pat[i] | (pat[i + 1] << 8)]) for i in range(len(pat) - 1)), default=1 << 40)

    def order(self) -> np.ndarray:
        """Thứ tự sắp xếp theo byte; chuỗi bằng nhau giữ thứ tự cũ.

        So từng cụm 8 byte: cụm đầu phân được phần lớn, chỉ các chuỗi còn bằng nhau mới xét cụm kế."""
        n = len(self)
        if not n:
            return np.zeros(0, dtype=np.int64)
        ln = np.diff(self.off) - 1
        pad = np.concatenate([self.data[:self.off[-1]], np.zeros(8, dtype=np.uint8)])
        win = np.lib.stride_tricks.as_strided(pad, shape=(len(pad) - 7, 8), strides=(1, 1))

        def word(rows: np.ndarray, k: int) -> np.ndarray:
            left = ln[rows] - 8 * k
            v = np.zeros(len(rows), dtype=np.uint64)
            has = left > 0
            r = rows[has]
            w = np.ascontiguousarray(win[self.off[r] + 8 * k]).view(">u8").ravel().astype(np.uint64)
            drop = (8 - np.minimum(left[has], 8)).astype(np.uint64) * np.uint64(8)
            v[has] = (w >> drop) << drop
            return v

        key = word(np.arange(n), 0)
        out = np.argsort(key, kind="stable")
        s = key[out]
        new = np.ones(n, dtype=bool)  # bắt đầu một nhóm bằng nhau
        new[1:] = s[1:] != s[:-1]
        at, k = np.arange(n), 0  # các vị trí còn phải xét
        while True:
            k += 1
            first = np.flatnonzero(new)
            size = np.diff(np.append(first, len(at)))
            more = (size > 1) & (np.maximum.reduceat(ln[out[at]], first) > 8 * k)
            if not more.any():
                return out
            pick = np.repeat(more, size)
            group = np.repeat(np.arange(len(first)), size)[pick]
            at = at[pick]
            rows = out[at]
            key = word(rows, k)
            o = np.lexsort((key, group))
            out[at] = rows[o]
            key, group = key[o], group[o]
            new = np.ones(len(at), dtype=bool)
            new[1:] = (key[1:] != key[:-1]) | (group[1:] != group[:-1])

    def _rows(self, hit: np.ndarray) -> np.ndarray:
        """Vị trí byte -> mặt nạ chuỗi."""
        out = np.zeros(len(self), dtype=bool)
        if hit.size > self.data.size // 40:
            m = np.zeros(self.data.size, dtype=bool)
            m[hit] = True
            return np.logical_or.reduceat(m, self.off[:-1])
        if hit.size:
            out[np.searchsorted(self.off, hit, side="right") - 1] = True
        return out

    def find(self, word: str, cand: Optional[np.ndarray] = None) -> np.ndarray:
        """Mặt nạ các chuỗi có chứa ``word`` (chỉ trong ``cand`` nếu có).

        Dò cặp hai byte hiếm nhất của từ trên cả khối rồi mới so các byte còn lại. Khối được
        nhìn như mảng uint16 ở hai độ lệch 0 và 1, nên không tốn thêm bộ nhớ."""
        out = np.zeros(len(self), dtype=bool)
        pat = word.encode("utf-8", "surrogatepass")
        m, size = len(pat), self.data.size
        if not m or size < m:
            return out
        if cand is not None:
            rows = np.flatnonzero(cand)
            if len(rows) <= 400:
                for i in rows:
                    out[i] = pat in self.get(i)
                return out
            if len(rows) <= len(self) // FEW:  # chép riêng các chuỗi còn lại ra rồi dò trên đó
                part = self.taken(rows)
                part._freq = self._pairs()
                out[rows] = part._find(pat)
                return out
        if size > _CHUNK * 3 // 2 and _THREADS > 1:
            self._pairs()
            n = min(-(-size // _CHUNK), _THREADS * 2)
            cuts = np.unique(np.searchsorted(self.off, np.linspace(0, size, n + 1).astype(np.int64)[1:-1]))
            edges = [0, *(int(c) for c in cuts if 0 < c < len(self)), len(self)]
            jobs = []
            for a, b in zip(edges, edges[1:]):
                part = Blob(self.data[self.off[a]:self.off[b]], self.off[a:b + 1] - self.off[a])
                part._freq = self._freq
                jobs.append((a, b, _chunks.submit(part._find, pat)))
            for a, b, j in jobs:
                out[a:b] = j.result()
            return out
        return self._find(pat)

    def _pairs(self) -> np.ndarray:
        if self._freq is None:
            head = self.data[:2_000_000]
            self._freq = np.bincount(head[:-1].astype(np.uint16) | (head[1:].astype(np.uint16) << 8), minlength=65536)
        return self._freq

    def _find(self, pat: bytes) -> np.ndarray:
        out = np.zeros(len(self), dtype=bool)
        m, size = len(pat), self.data.size
        if size < m:
            return out
        if m == 1:
            return np.logical_or.reduceat(self.data == pat[0], self.off[:-1])
        freq = self._pairs()
        pair = [pat[i] | (pat[i + 1] << 8) for i in range(m - 1)]
        i0 = min(range(m - 1), key=lambda i: freq[pair[i]])
        hits = []
        for shift in (0, 1):
            v = np.frombuffer(self.data, dtype="<u2", count=(size - shift) // 2, offset=shift)
            hits.append(np.flatnonzero(v == pair[i0]) * 2 + shift)
        hit = np.concatenate(hits)
        hit = hit[(hit >= i0) & (hit <= size - m + i0)] - i0
        for i in sorted((i for i in range(m) if i not in (i0, i0 + 1)), key=lambda i: abs(i - i0), reverse=True):
            if not hit.size:
                return out
            hit = hit[self.data[hit + i] == pat[i]]
        return self._rows(hit)

    def starts(self, text: str, cand: Optional[np.ndarray] = None) -> np.ndarray:
        """Mặt nạ các chuỗi bắt đầu bằng ``text``."""
        return self._edge(text.encode("utf-8", "surrogatepass"), self.off[:-1], cand)

    def ends(self, text: str, cand: Optional[np.ndarray] = None) -> np.ndarray:
        pat = text.encode("utf-8", "surrogatepass")
        return self._edge(pat, self.off[1:] - 1 - len(pat), cand)

    def _edge(self, pat: bytes, at: np.ndarray, cand: Optional[np.ndarray] = None) -> np.ndarray:
        ok = (self.off[1:] - 1 - self.off[:-1]) >= len(pat)
        idx = np.flatnonzero(ok if cand is None else ok & cand)
        for i, b in enumerate(pat):
            idx = idx[self.data[at[idx] + i] == b]
        out = np.zeros(len(self), dtype=bool)
        out[idx] = True
        return out

    def equals(self, text: str) -> np.ndarray:
        return self.starts(text) & ((self.off[1:] - 1 - self.off[:-1]) == len(text.encode("utf-8", "surrogatepass")))

    def glob(self, pat: str, cand: Optional[np.ndarray] = None) -> np.ndarray:
        """Ký tự đại diện * và ?, phải khớp cả chuỗi."""
        pat = re.sub(r"\*{2,}", "*", pat)
        out = np.ones(len(self), dtype=bool) if cand is None else cand.copy()
        if pat == "*":
            return out
        lits = [p for p in re.split(r"[*?]", pat) if p]
        if "?" not in pat:
            segs = pat.split("*")
            if len(segs) == 1:
                return out & self.equals(pat)
            if segs[0]:
                out &= self.starts(segs[0], out)
            if segs[-1]:
                out &= self.ends(segs[-1], out)
            if len(segs) == 2:  # đầu*cuối: hai phần không được đè lên nhau
                need = len(segs[0].encode("utf-8", "surrogatepass")) + len(segs[1].encode("utf-8", "surrogatepass"))
                return out & ((self.off[1:] - 1 - self.off[:-1]) >= need)
            if len(segs) == 3 and not segs[0] and not segs[2]:  # *giữa*
                return out & self.find(segs[1], out)
        for lit in sorted(set(lits), key=len, reverse=True):
            out &= self.find(lit, out)
        # Nhóm nguyên tử như fnmatch: mỗi đoạn chỉ khớp ở chỗ sớm nhất, không quay lui theo cấp số nhân.
        one = [re.escape(x).replace(r"\?", "[^\n]") for x in pat.split("*")]
        rx = one[0]
        for x in one[1:-1]:
            rx += f"(?>[^\n]*?{x})"
        if len(one) > 1:
            rx += "[^\n]*" + one[-1]
        match = re.compile(rx).fullmatch
        # Chạy trên chuỗi (không phải byte) để ? khớp đúng một ký tự.
        for i in np.flatnonzero(out):
            if not match(self.get(i).decode("utf-8", "replace")):
                out[i] = False
        return out


class Rank:
    """Thứ hạng theo tên. Mục nối thêm được chèn vào giữa hạng của phần nền mà không sắp lại tất cả."""

    def __init__(self, blob: Blob, order: Optional[np.ndarray] = None):
        self.order = blob.order() if order is None else order
        self.base = len(self.order)
        self.values = np.empty(self.base, dtype=np.float64)
        self.values[self.order] = np.arange(self.base)
        self.tail: List[Tuple[bytes, int, int]] = []  # (tên, vị trí, chỗ chèn trong phần nền), đã xếp

    def extended(self, blob: Blob) -> "Rank":
        """``blob`` đã gồm các mục mới ở cuối."""
        r = object.__new__(Rank)
        r.order, r.base = self.order, self.base
        new = sorted((blob.get(i), i) for i in range(len(self.values), len(blob)))
        add, lo = [], 0
        for name, i in new:
            a, b = lo, self.base
            while a < b:
                mid = (a + b) // 2
                if blob.get(self.order[mid]) <= name:
                    a = mid + 1
                else:
                    b = mid
            lo = a
            add.append((name, i, a))
        r.tail = sorted(self.tail + add)
        v = np.concatenate([self.values, np.zeros(len(new))])  # chép riêng: hạng của phần đuôi sẽ được ghi lại
        if r.tail:
            m = len(r.tail)
            at = np.fromiter((t[1] for t in r.tail), dtype=np.int64, count=m)
            slot = np.fromiter((t[2] for t in r.tail), dtype=np.float64, count=m)
            v[at] = slot - 1 + np.arange(1, m + 1) / (m + 1)
        r.values = v
        return r


@dataclass
class Dirs:
    ids: np.ndarray
    parent: np.ndarray  # id thư mục cha, 0 = gốc nguồn
    parent_ix: np.ndarray  # vị trí thư mục cha; gốc trỏ về chính nó, -1 = không có
    root: np.ndarray
    mtime: np.ndarray
    alive: np.ndarray
    pfold: Blob
    nfold: Blob
    rank: Rank  # theo đường dẫn đã bỏ dấu
    by_id: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=np.int64))
    sorted_ids: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=np.int64))

    def __post_init__(self):
        # id lặp lại (thư mục đổi tên được nối thêm một dòng mới): dòng sau cùng là dòng đúng.
        live = np.flatnonzero(self.alive)
        o = live[np.argsort(self.ids[live], kind="stable")]
        self.by_id, self.sorted_ids = o, self.ids[o]
        self.parent_ix = self.index_of(self.parent)
        top = np.flatnonzero(self.parent == 0)
        self.parent_ix[top] = top

    def index_of(self, dir_ids: np.ndarray) -> np.ndarray:
        """id -> vị trí; -1 nếu không có."""
        if not len(self.sorted_ids):
            return np.full(len(dir_ids), -1, dtype=np.int32)
        p = np.minimum(np.searchsorted(self.sorted_ids, dir_ids), len(self.sorted_ids) - 1)
        return np.where(self.sorted_ids[p] == dir_ids, self.by_id[p], -1).astype(np.int32)

    def subtree(self, i: int) -> np.ndarray:
        """Mặt nạ: thư mục ở vị trí ``i`` và mọi thư mục bên trong."""
        m = np.zeros(len(self.ids), dtype=bool)
        m[i] = True
        if self.parent[i] == 0:  # cả nguồn
            return self.alive & (self.root == self.root[i])
        n = 1
        while True:
            m |= m[self.parent_ix] & self.alive  # thêm một tầng con; vị trí -1 chỉ gặp ở thư mục đã chết
            k = int(np.count_nonzero(m))
            if k == n:
                return m
            n = k


@dataclass
class Files:
    ids: np.ndarray
    names: Blob
    dir_ix: np.ndarray
    size: np.ndarray
    mtime: np.ndarray
    grp: np.ndarray
    ext: np.ndarray
    alive: np.ndarray
    rank: Rank

    @property
    def name_rank(self) -> np.ndarray:
        return self.rank.values


@dataclass
class Snapshot:
    dirs: Dirs
    files: Files
    exts: Dict[str, int]
    roots: Dict[int, str]
    uid: str
    seq: int
    max_file: int
    max_dir: int
    cache: "OrderedDict[Tuple[str, str], np.ndarray]" = field(default_factory=OrderedDict)


def join_path(root: str, rel: str) -> str:
    return root if not rel else root.rstrip("\\/") + "\\" + rel


def crumbs(root: str, rel: str) -> List[dict]:
    root = root.rstrip("\\/")
    out = [{"name": root.rsplit("\\", 1)[-1] or root, "path": root + ("\\" if root.endswith(":") else "")}]
    cur = root
    for part in [x for x in rel.split("\\") if x]:
        cur = f"{cur}\\{part}"
        out.append({"name": part, "path": cur})
    return out


_FCOLS = "id,dir,fold,ext,grp,size,mtime"
_DCOLS = "id,parent,root,mtime,pfold,nfold"


_IN = "(SELECT value FROM json_each(?))"


def _ids(a: np.ndarray) -> str:
    return json.dumps(a.tolist())


def _table(con, sql: str, par: Sequence, kinds: Sequence) -> list:
    """Đọc theo từng khúc thành các cột. ``kinds``: kiểu NumPy, "text" (khối chuỗi) hoặc hàm đổi giá trị."""
    parts: List[list] = [[] for _ in kinds]
    cur = con.execute(sql, par)
    while True:
        rows = cur.fetchmany(_ROWS)
        if not rows:
            break
        for p, k, col in zip(parts, kinds, zip(*rows)):
            if k == "text":
                p.append(Blob.build(col))
            elif isinstance(k, tuple):
                p.append(np.fromiter(map(k[1], col), dtype=k[0], count=len(col)))
            else:
                p.append(np.fromiter(col, dtype=k, count=len(col)))
    out = []
    for p, k in zip(parts, kinds):
        if k == "text":
            off = [np.zeros(1, dtype=np.int64)]
            for b in p:
                off.append(b.off[1:] + off[-1][-1])
            out.append(Blob(np.concatenate([b.data for b in p]) if p else np.zeros(0, dtype=np.uint8), np.concatenate(off)))
        else:
            out.append(np.concatenate(p) if p else np.zeros(0, dtype=k[0] if isinstance(k, tuple) else k))
    return out


class CatalogIndex:
    def __init__(self, db: Path):
        self.db = Path(db)
        self._snap: Optional[Snapshot] = None
        self._load_lock = threading.Lock()  # chỉ một lượt nạp tại một thời điểm
        self._con_lock = threading.Lock()
        self._con: Optional[sqlite3.Connection] = None
        self._cache_lock = threading.Lock()
        self.full_loads = 0
        self._saved_at = 0.0
        self._unsaved = 0  # số mục đổi kể từ lần chép ra đĩa gần nhất
        self._pool = ThreadPoolExecutor(min(6, os.cpu_count() or 2), thread_name_prefix="catfind")

    # ------------------------------------------------------------ kết nối
    def close(self) -> None:
        self._pool.shutdown(wait=False)
        with self._load_lock:
            with self._con_lock:
                if self._con is not None:
                    self._con.close()
                    self._con = None
            self._snap = None

    def _query(self, sql: str, par: Sequence = ()) -> list:
        with self._con_lock:
            if self._con is None:
                self._con = connect(self.db, readonly=True)
            return self._con.execute(sql, par).fetchall()

    # ------------------------------------------------------------ nạp
    def refresh(self) -> bool:
        """Nạp phần thay đổi. True nếu dữ liệu có đổi. Lượt tìm đang chạy vẫn dùng bản cũ."""
        if not self.db.exists():
            return False
        with self._load_lock:
            con = connect(self.db, readonly=True)
            try:
                con.execute("BEGIN")  # mọi SELECT dưới đây nhìn thấy cùng một thời điểm
                if not con.execute("SELECT 1 FROM sqlite_master WHERE name='meta'").fetchone():
                    return False
                first = self._snap is None
                if first:
                    self._open_saved(con)
                old = self._snap
                new = self._delta(con, old) if old is not None else None
                if new is None:
                    new = self._full(con)
                    self._save(new)
                if new is self._snap:
                    return first
                self._snap = new
                if self._unsaved > SAVE_EVERY and len(new.files.ids) >= SNAP_MIN and time.monotonic() - self._saved_at >= SAVE_GAP:
                    # Dồn và chép ra đĩa mất vài giây với kho lớn, nên làm ở đây (luồng nền) thay vì lúc thoát app.
                    self._snap = replace(new, **dict(zip(("dirs", "files"), self._compact(new.dirs, new.files))),
                                         cache=OrderedDict())
                    self._save(self._snap)
                return True
            finally:
                con.close()

    def _open_saved(self, con) -> None:
        """Dùng ngay dữ liệu của lần chạy trước nếu còn; ``refresh`` nạp phần đổi sau."""
        saved = self._load_saved()
        if saved is not None and saved.uid == self._uid(con):
            self._snap = saved

    @staticmethod
    def _marks(con) -> Tuple[int, int, int]:
        """(seq, id tệp lớn nhất từng cấp, id thư mục lớn nhất từng cấp)"""
        d = dict(con.execute("SELECT name,seq FROM sqlite_sequence"))
        return int(d.get("log", 0)), int(d.get("files", 0)), int(d.get("dirs", 0))

    @staticmethod
    def _uid(con) -> str:
        r = con.execute("SELECT value FROM meta WHERE key='uid'").fetchone()
        return str(r[0]) if r else ""

    @staticmethod
    def _load_roots(con) -> Dict[int, str]:
        return {int(i): str(p) for i, p in con.execute("SELECT id,path FROM roots")}

    @staticmethod
    def _read_files(con, exts: Dict[str, int], where: str = "", par: Sequence = ()) -> dict:
        c = _table(con, f"SELECT {_FCOLS} FROM files {where}", par, (
            np.int64, np.int64, "text", (np.int32, lambda e: exts.setdefault(e, len(exts))),
            (np.uint8, lambda g: _GRP.get(g, _GRP[OTHER])), np.int64, np.int64))
        return dict(zip(("ids", "dir_id", "names", "ext", "grp", "size", "mtime"), c))

    @staticmethod
    def _read_dirs(con, where: str = "", par: Sequence = ()) -> dict:
        c = _table(con, f"SELECT {_DCOLS} FROM dirs {where}", par,
                   (np.int64, (np.int64, lambda p: p or 0), np.int64, np.int64, "text", "text"))
        return dict(zip(("ids", "parent", "root", "mtime", "pfold", "nfold"), c))

    def _full(self, con) -> Snapshot:
        seq, mf, md = self._marks(con)
        exts: Dict[str, int] = {}
        d = self._read_dirs(con)
        dirs = Dirs(parent_ix=np.zeros(0), alive=np.ones(len(d["ids"]), dtype=bool), rank=Rank(d["pfold"]), **d)
        c = self._read_files(con, exts)
        self.full_loads += 1
        files = Files(dir_ix=dirs.index_of(c.pop("dir_id")), alive=np.ones(len(c["ids"]), dtype=bool),
                      rank=Rank(c["names"]), **c)
        return Snapshot(dirs, files, exts, self._load_roots(con), self._uid(con), seq, mf, md)

    def _delta(self, con, old: Snapshot) -> Optional[Snapshot]:
        """None: phải nạp lại từ đầu."""
        seq, mf, md = self._marks(con)
        roots = self._load_roots(con)
        if self._uid(con) != old.uid:
            return None  # kho đã được tạo lại
        if (seq, mf, md) == (old.seq, old.max_file, old.max_dir) and roots == old.roots:
            return old
        if seq < old.seq or mf < old.max_file or md < old.max_dir:
            return None
        if seq > old.seq:
            first = con.execute("SELECT min(seq) FROM log").fetchone()[0]
            if first is None or first > old.seq + 1:
                return None  # nhật ký đã bị cắt bớt
        f, d = old.files, old.dirs

        def touched(kind: int, top: int) -> np.ndarray:
            return np.fromiter((r[0] for r in con.execute(
                "SELECT DISTINCT ref FROM log WHERE seq>? AND kind=? AND ref<=?", (old.seq, kind, top))), dtype=np.int64)

        tf, td, tt = touched(LOG_FILE, old.max_file), touched(LOG_DIR, old.max_dir), touched(LOG_DIR_TIME, old.max_dir)
        added = con.execute("SELECT count(*) FROM files WHERE id>?", (old.max_file,)).fetchone()[0]
        if added + len(tf) > max(20_000, len(f.ids) // 3):
            return None
        self._unsaved += added + seq - old.seq  # tính cả dòng log: log bị cắt trước khi chép thì lần sau phải đọc lại hết

        if len(td) or md != old.max_dir:
            new = self._read_dirs(con, f"WHERE id>? OR id IN {_IN}", (old.max_dir, _ids(td)))
            alive = d.alive.copy()
            moved = d.index_of(td)
            moved = moved[moved >= 0]
            alive[moved] = False
            pfold = d.pfold.extended(new["pfold"])
            dirs = Dirs(ids=_grown(d.ids, new["ids"]), parent=_grown(d.parent, new["parent"]), parent_ix=np.zeros(0),
                        root=_grown(d.root, new["root"]), mtime=_grown(d.mtime, new["mtime"]),
                        alive=_grown(alive, np.ones(len(new["ids"]), dtype=bool)), pfold=pfold,
                        nfold=d.nfold.extended(new["nfold"]),
                        rank=d.rank.extended(pfold) if self._few(d.rank, pfold) else None)
            dir_ix = f.dir_ix
            if len(moved):  # thư mục đổi tên sang dòng mới: tệp bên trong trỏ theo
                to = np.arange(len(d.ids) + 1, dtype=np.int32)
                to[-1] = -1  # tệp chưa có thư mục
                to[moved] = dirs.index_of(d.ids[moved])
                dir_ix = to[dir_ix]
        else:
            dirs, dir_ix = d, f.dir_ix
        if len(tt):
            did, when = _table(con, f"SELECT id,mtime FROM dirs WHERE id IN {_IN}", (_ids(tt),), (np.int64, np.int64))
            at = dirs.index_of(did)
            dirs = copy.copy(dirs)
            dirs.mtime = np.array(dirs.mtime)
            dirs.mtime[at[at >= 0]] = when[at >= 0]

        exts = dict(old.exts)
        c = self._read_files(con, exts, f"WHERE id>? OR id IN {_IN}", (old.max_file, _ids(tf)))
        files = replace(f, dir_ix=dir_ix)
        if len(tf):
            files.alive = f.alive.copy()
            files.alive[np.isin(f.ids, tf)] = False
        n = len(c["ids"])
        if n:
            files = Files(
                ids=_grown(files.ids, c["ids"]), names=files.names.extended(c["names"]),
                dir_ix=_grown(files.dir_ix, dirs.index_of(c["dir_id"])), size=_grown(files.size, c["size"]),
                mtime=_grown(files.mtime, c["mtime"]), grp=_grown(files.grp, c["grp"]), ext=_grown(files.ext, c["ext"]),
                alive=_grown(files.alive, np.ones(n, dtype=bool)), rank=files.rank)
            files.rank = f.rank.extended(files.names) if self._few(f.rank, files.names) else None
        if files.rank is None or dirs.rank is None or np.count_nonzero(~files.alive) > max(20_000, len(files.ids) // 10) \
                or np.count_nonzero(~dirs.alive) > max(20_000, len(dirs.ids) // 10):
            dirs, files = self._compact(dirs, files)
        return Snapshot(dirs, files, exts, roots, old.uid, seq, mf, md)

    @staticmethod
    def _few(r: Rank, blob: Blob) -> bool:
        """Chèn từng mục là vòng lặp Python (khoảng 25 µs mỗi mục, giữ GIL): nhiều quá thì xếp lại cả khối."""
        return len(blob) - len(r.values) <= 10_000 and len(blob) - r.base <= 60_000

    @staticmethod
    def _compact(d: Dirs, f: Files) -> Tuple[Dirs, Files]:
        """Bỏ các dòng chết và xếp lại hạng, không cần đọc SQL."""
        k = d.alive
        to = np.full(len(k) + 1, -1, dtype=np.int32)
        to[:-1][k] = np.arange(int(np.count_nonzero(k)), dtype=np.int32)
        pfold = d.pfold.kept(k)
        dirs = Dirs(ids=d.ids[k], parent=d.parent[k], parent_ix=np.zeros(0), root=d.root[k], mtime=d.mtime[k],
                    alive=np.ones(int(np.count_nonzero(k)), dtype=bool), pfold=pfold, nfold=d.nfold.kept(k), rank=Rank(pfold))
        a = f.alive
        names = f.names.kept(a)
        names._freq = f.names._freq
        return dirs, Files(ids=f.ids[a], names=names, dir_ix=to[f.dir_ix[a]], size=f.size[a], mtime=f.mtime[a], grp=f.grp[a],
                           ext=f.ext[a], alive=np.ones(len(names), dtype=bool), rank=Rank(names))

    # ------------------------------------------------------------ bản chụp trên đĩa
    @property
    def _snap_file(self) -> Path:
        return self.db.with_suffix(".snap")

    def _save(self, s: Snapshot) -> None:
        """Chỉ để mở nhanh hơn; ghi lỗi thì lần sau đọc lại từ kho."""
        if len(s.files.ids) < SNAP_MIN:
            return
        now = time.monotonic()
        if self._saved_at and now - self._saved_at < SAVE_GAP:
            self._unsaved = SAVE_EVERY + 1  # đang quét lần đầu, số tệp tăng liên tục: để lần sau
            return
        self._saved_at = now
        self._unsaved = 0  # kể cả khi ghi lỗi (đầy đĩa): lần sau mới thử lại
        for f in self.db.parent.glob(self._snap_file.name + ".*"):  # sót lại từ lần bị tắt ngang
            try:
                if time.time() - f.stat().st_mtime > 3600:
                    f.unlink()
            except OSError:
                pass
        try:
            if s.files.rank.tail or s.dirs.rank.tail or not s.files.alive.all() or not s.dirs.alive.all():
                s = replace(s, **dict(zip(("dirs", "files"), self._compact(s.dirs, s.files))))
            d, f = s.dirs, s.files
            cols = {"d.ids": d.ids, "d.parent": d.parent, "d.root": d.root, "d.mtime": d.mtime, "d.pd": d.pfold.data,
                    "d.po": d.pfold.off, "d.nd": d.nfold.data, "d.no": d.nfold.off, "d.order": d.rank.order,
                    "f.ids": f.ids, "f.nd": f.names.data, "f.no": f.names.off, "f.dir": f.dir_ix, "f.size": f.size,
                    "f.mtime": f.mtime, "f.grp": f.grp, "f.ext": f.ext, "f.order": f.rank.order}
            head = json.dumps({"v": SNAP_FORMAT, "groups": list(_GRP), "uid": s.uid, "seq": s.seq, "mf": s.max_file,
                               "md": s.max_dir, "roots": s.roots, "exts": s.exts,
                               "cols": [(k, a.dtype.str, len(a)) for k, a in cols.items()]}).encode()
            tmp = self._snap_file.with_suffix(f".snap.{os.getpid()}")
            try:
                with open(tmp, "wb") as fh:
                    fh.write(len(head).to_bytes(8, "little") + head)
                    for a in cols.values():
                        fh.write(memoryview(np.ascontiguousarray(a)).cast("B"))
                os.replace(tmp, self._snap_file)
            finally:
                if tmp.exists():
                    tmp.unlink()
        except (OSError, ValueError, MemoryError):
            pass

    def _load_saved(self) -> Optional[Snapshot]:
        try:
            with open(self._snap_file, "rb") as fh:
                h = json.loads(fh.read(int.from_bytes(fh.read(8), "little")))
                if h["v"] != SNAP_FORMAT or h["groups"] != list(_GRP):
                    return None
                if fh.tell() + sum(np.dtype(t).itemsize * n for _k, t, n in h["cols"]) != os.fstat(fh.fileno()).st_size:
                    return None
                c = {k: np.fromfile(fh, dtype=t, count=n) for k, t, n in h["cols"]}
            pf = Blob(c["d.pd"], c["d.po"])
            nd, nf = len(c["d.ids"]), len(c["f.ids"])
            dirs = Dirs(ids=c["d.ids"], parent=c["d.parent"], parent_ix=np.zeros(0), root=c["d.root"], mtime=c["d.mtime"],
                        alive=np.ones(nd, dtype=bool), pfold=pf, nfold=Blob(c["d.nd"], c["d.no"]), rank=Rank(pf, c["d.order"]))
            names = Blob(c["f.nd"], c["f.no"])
            files = Files(ids=c["f.ids"], names=names, dir_ix=c["f.dir"], size=c["f.size"], mtime=c["f.mtime"], grp=c["f.grp"],
                          ext=c["f.ext"], alive=np.ones(nf, dtype=bool), rank=Rank(names, c["f.order"]))
            return Snapshot(dirs, files, h["exts"], {int(k): v for k, v in h["roots"].items()}, h["uid"], h["seq"], h["mf"], h["md"])
        except Exception:  # tệp hỏng kiểu gì cũng chỉ có nghĩa là phải đọc lại từ kho
            return None

    # ------------------------------------------------------------ mặt nạ
    def _cached(self, s: Snapshot, kind: str, text: str, make) -> np.ndarray:
        """Đang gõ dở thì các từ trước lặp lại y nguyên ở mỗi phím bấm."""
        k = (kind, text)
        with self._cache_lock:
            m = s.cache.get(k)
            if m is not None:
                s.cache.move_to_end(k)
                return m
        m = make()
        with self._cache_lock:
            s.cache[k] = m
            while len(s.cache) > 64:
                s.cache.popitem(last=False)
        return m

    @staticmethod
    def _dirs_with(s: Snapshot, w: str) -> np.ndarray:
        """Thư mục có đường dẫn đầy đủ (kể cả gốc nguồn, và dấu \\ ở cuối) chứa ``w``."""
        d = s.dirs
        m = d.pfold.find(w)
        if w.endswith("\\"):
            m |= d.pfold.ends(w[:-1]) & (d.pfold.off[1:] - d.pfold.off[:-1] > 1)
        for r, p in s.roots.items():
            rf = fold(p).rstrip("\\") + "\\"
            if w in rf:
                m |= d.root == r
                continue
            # Phần khớp vắt qua ranh giới "<nguồn>\\<thư mục>".
            for cut in range(1, len(w)):
                if rf.endswith(w[:cut]):
                    head = w[cut:]
                    hit = d.pfold.starts(head)
                    if head.endswith("\\"):
                        hit |= d.pfold.equals(head[:-1])
                    m |= hit & (d.root == r)
        return m

    @staticmethod
    def _dirs_ending(s: Snapshot, w: str) -> np.ndarray:
        """Thư mục có đường dẫn đầy đủ kết thúc bằng ``w``."""
        d = s.dirs
        m = d.pfold.ends(w) if w else np.ones(len(d.pfold), dtype=bool)
        for r, p in s.roots.items():
            rf = fold(p).rstrip("\\")
            here = d.root == r
            if rf.endswith(w):
                m |= here & (d.pfold.off[1:] - d.pfold.off[:-1] == 1)
            for cut in range(1, len(w)):
                if (rf + "\\").endswith(w[:cut]):
                    m |= here & d.pfold.equals(w[cut:])
        return m

    def _dir_mask(self, s: Snapshot, t: Term) -> np.ndarray:
        d = s.dirs
        if t.kind == "path":
            return self._cached(s, "path", t.text, lambda: self._dirs_with(s, t.text))
        if t.kind == "glob":
            return self._cached(s, "dglob", t.text, lambda: d.nfold.glob(t.text))
        return self._cached(s, "dword", t.text, lambda: d.pfold.find(t.text))

    def _file_mask(self, s: Snapshot, t: Term, cur: Optional[np.ndarray], rows: Optional[np.ndarray] = None) -> np.ndarray:
        """Tệp nào khớp ``t``. Xét mọi tệp (``cur``: các tệp còn cần xét, ngoài ra trả gì cũng được),
        hoặc chỉ các vị trí ``rows``; mặt nạ trả về dài bằng phần được xét."""
        f = s.files

        def at(a: np.ndarray) -> np.ndarray:
            return a if rows is None else a[rows]

        n = len(f.ids) if rows is None else len(rows)
        if t.kind == "all":
            return np.ones(n, dtype=bool)
        if t.kind == "ext":
            lut = np.zeros(len(s.exts) + 1, dtype=bool)
            lut[[s.exts[e] for e in t.exts if e in s.exts]] = True
            return lut[at(f.ext)]
        if t.kind in ("size", "mtime"):
            v = at(getattr(f, t.kind))
            m = np.ones(n, dtype=bool)
            if t.lo is not None:
                m &= v >= t.lo
            if t.hi is not None:
                m &= v < t.hi
            return m

        def names(want: np.ndarray, whole, part) -> np.ndarray:
            """Dò tên cho các dòng ``want``: chép riêng ra nếu còn ít, không thì dò cả khối."""
            k = np.flatnonzero(want)
            if rows is None and len(k) > n // FEW:
                return whole()
            out = np.zeros(n, dtype=bool)
            if len(k):
                sub = f.names.taken(k if rows is None else rows[k])
                sub._freq = f.names._pairs()
                out[k] = part(sub)
            return out

        every = np.ones(n, dtype=bool) if cur is None else cur
        if t.kind == "glob":
            return names(every, lambda: f.names.glob(t.text, cur), lambda b: b.glob(t.text))
        dix = at(f.dir_ix)
        if t.kind == "full":
            ends = self._cached(s, "ends", t.text, lambda: self._dirs_ending(s, t.text))
            here = ends[dix] & every
            if t.exts:
                return names(here, lambda: f.names.glob(t.tail, here), lambda b: b.glob(t.tail))
            text = f"{t.text}\\{t.tail}"
            whole = self._cached(s, "path", text, lambda: self._dirs_with(s, text))
            return whole[dix] | names(here, lambda: f.names.starts(t.tail, here), lambda b: b.starts(t.tail))
        dm = self._dir_mask(s, t)
        in_dir = dm[dix] if len(dm) else np.zeros(n, dtype=bool)
        if t.kind == "path":
            return in_dir
        known = s.cache.get(("name", t.text))
        if known is not None:
            return in_dir | at(known)
        return in_dir | names(every & ~in_dir, lambda: self._cached(s, "name", t.text, lambda: f.names.find(t.text)),
                              lambda b: b.find(t.text))

    def _group_mask(self, s: Snapshot, groups: Sequence[str], custom: Sequence[str]) -> np.ndarray:
        """Các tệp còn sống thuộc nhóm đang bật. Bên gọi không được sửa mảng trả về."""
        f = s.files
        groups, custom = clean_groups(groups), clean_exts(custom)

        def make() -> np.ndarray:
            lut = np.zeros(256, dtype=bool)
            lut[[_GRP[g] for g in groups]] = True
            m = lut[f.grp]
            codes = [s.exts[e] for e in custom if e in s.exts]
            if codes:
                more = np.zeros(len(s.exts) + 1, dtype=bool)
                more[codes] = True
                m |= more[f.ext]
            return m & f.alive & (f.dir_ix >= 0)

        return self._cached(s, "group", "|".join(groups) + "#" + "|".join(custom), make)

    def _prefetch(self, s: Snapshot, p: Parsed) -> None:
        """Dò song song mọi từ của câu trên tên thư mục (NumPy nhả GIL khi so mảng). Tên tệp thì không: từ
        hiếm nhất được dò trước, các từ sau chỉ phải xem phần còn lại."""
        words = list(dict.fromkeys(t.text for alts in p.clauses for t in alts if t.kind == "word"))
        if len(words) < 2:
            return
        jobs = [self._pool.submit(self._cached, s, "dword", w, lambda w=w: s.dirs.pfold.find(w)) for w in words]
        for j in jobs:
            j.result()

    # ------------------------------------------------------------ tìm
    def _snapshot(self) -> Optional[Snapshot]:
        while self._snap is None:
            # Luồng nền có thể đang nạp phần đổi: bản cũ được đưa ra dùng trước đó, nên không chờ khoá tới cùng.
            if not self._load_lock.acquire(timeout=0.05):
                continue
            try:
                if self._snap is None and self.db.exists():
                    con = connect(self.db, readonly=True)
                    try:
                        self._open_saved(con)
                    except sqlite3.Error:
                        pass
                    finally:
                        con.close()
            finally:
                self._load_lock.release()
            if self._snap is None:
                self.refresh()
            break
        return self._snap

    def ready(self) -> bool:
        return self._snap is not None

    def locate_dir(self, path: str, s: Optional[Snapshot] = None) -> Optional[Tuple[int, int, str]]:
        """Đường dẫn thư mục -> (vị trí, id nguồn, đường dẫn tương đối), ưu tiên nguồn sâu nhất.
        Vị trí chỉ đúng trong ``s``: bên gọi phải dùng cùng một bản."""
        s = s or self._snapshot()
        if s is None or not str(path).strip():
            return None
        k = root_key(path)
        best: Optional[Tuple[int, str]] = None
        for rid, rp in s.roots.items():
            rk = root_key(rp)
            if (k == rk or k.startswith(rk + "\\")) and (best is None or len(rk) > len(best[1])):
                best = (rid, rk)
        if best is None:
            return None
        row = self._query("SELECT id,rel FROM dirs WHERE +root=? AND parent IS NULL", (best[0],))
        for part in [p for p in k[len(best[1]):].split("\\") if p]:
            if not row:
                return None
            row = [(i, r) for i, n, r in self._query("SELECT id,name,rel FROM dirs WHERE parent=? AND nfold=?", (row[0][0], fold(part)))
                   if os.path.normcase(n) == part][:1]
        if not row:
            return None
        ix = int(s.dirs.index_of(np.asarray([row[0][0]], dtype=np.int64))[0])
        return (ix, best[0], str(row[0][1])) if ix >= 0 else None

    def search(self, q: str, groups: Sequence[str], custom_exts: Sequence[str] = (), sort: str = "mtime",
               desc: bool = True, limit: int = 200, offset: int = 0, scope: str = "", mixed: bool = False) -> dict:
        """Ném ``QueryError`` nếu câu tìm sai. ``mixed``: thư mục khớp tên nằm chung kết quả với tệp."""
        p = parse(q)
        out = {"items": [], "total": 0, "folder_total": 0, "words": p.words, "folders": p.folders}
        s = self._snapshot()
        if s is None:
            return out
        limit, offset = max(1, min(1000, int(limit))), max(0, int(offset))
        span = None
        if scope:
            loc = self.locate_dir(scope, s)
            if loc is None:
                return out
            span = s.dirs.subtree(loc[0])
            span[loc[0]] = True
        di = fi = np.zeros(0, dtype=np.int64)
        # Câu trống là danh sách tệp mới nhất: thêm thư mục vào đó thì mỗi tệp vừa lưu hiện thành hai dòng.
        if p.folders or (mixed and p.names_something() and not p.files):
            di = self._folder_hits(s, p, span, loc[0] if scope else -1)
        if not p.folders:
            fi = self._file_hits(s, p, groups, custom_exts, span)
        out["folder_total"], out["total"] = int(len(di)), int(len(di) + len(fi))
        out["items"] = self._merge(s, di, fi, sort, desc, limit, offset)
        return out

    @staticmethod
    def _page(idx: np.ndarray, keys: Sequence[np.ndarray], desc: bool, limit: int, offset: int) -> np.ndarray:
        """Trang [offset, offset+limit) của ``idx`` xếp theo ``keys`` (khoá chính đứng đầu)."""
        need = offset + limit
        k0 = keys[0][idx]
        if need < len(idx) // 4:
            # Chỉ sắp phần có thể lọt vào trang, giữ cả các mục bằng nhau ở ranh giới.
            if desc:
                cut = np.partition(k0, len(k0) - need)[len(k0) - need]
                idx = idx[k0 >= cut]
            else:
                cut = np.partition(k0, need - 1)[need - 1]
                idx = idx[k0 <= cut]
        order = np.lexsort([k[idx] for k in reversed(keys)])
        if desc:
            order = order[::-1]
        return idx[order[offset:need]]

    def _file_hits(self, s: Snapshot, p: Parsed, groups, custom, span) -> np.ndarray:
        f = s.files
        m = self._group_mask(s, groups, custom)
        if span is not None:
            m = m & span[f.dir_ix]
        self._prefetch(s, p)
        # Điều kiện rẻ trước, từ hiếm trước, ký tự đại diện sau cùng.
        cost = {"ext": 0, "size": 0, "mtime": 0, "all": 0, "path": 1, "word": 1, "full": 2, "glob": 2}
        rows: Optional[np.ndarray] = None
        for alts in sorted(p.clauses, key=lambda a: (max(cost[t.kind] for t in a), max(t.neg for t in a), sum(
                f.names.rarity(t.text) if t.kind == "word" else 0 for t in a))):
            if rows is None:
                k = np.flatnonzero(m)
                rows = k if len(k) <= len(m) // FEW else None
            c = np.zeros(len(m) if rows is None else len(rows), dtype=bool)
            for t in alts:
                x = self._file_mask(s, t, m if rows is None else None, rows)
                c |= ~x if t.neg else x
            if rows is None:
                m = m & c
            else:
                rows = rows[c]
        return np.flatnonzero(m) if rows is None else rows

    def _folder_hits(self, s: Snapshot, p: Parsed, span, top: int) -> np.ndarray:
        d = s.dirs
        m = d.alive & (d.parent != 0) if span is None else d.alive & (d.parent != 0) & span
        if top >= 0:
            m[top] = False  # chính thư mục đang tìm bên trong
        named, need = np.zeros(len(m), dtype=bool), False
        for alts in p.clauses:
            c = np.zeros(len(m), dtype=bool)
            for t in alts:
                if t.kind == "all":
                    x = np.ones(len(m), dtype=bool)
                elif t.kind in ("ext", "size"):  # thư mục không có đuôi và kích thước
                    c |= t.neg
                    continue
                elif t.kind == "mtime":
                    x = np.ones(len(m), dtype=bool)
                    if t.lo is not None:
                        x &= d.mtime >= t.lo
                    if t.hi is not None:
                        x &= d.mtime < t.hi
                elif t.kind == "full":  # du an\\sofa: thư mục có tên bắt đầu như phần cuối
                    ends = self._cached(s, "ends", t.text, lambda t=t: self._dirs_ending(s, t.text))
                    nm = d.nfold.glob(t.tail) if t.exts else d.nfold.starts(t.tail)
                    x = nm & (d.parent_ix >= 0) & ends[d.parent_ix]
                else:
                    x = self._dir_mask(s, t)
                c |= ~x if t.neg else x
                if t.kind == "word" and not t.neg:
                    named |= d.nfold.find(t.text)
                    need = True
            m &= c
        if need:
            m &= named  # tên thư mục phải khớp ít nhất một từ, không kéo theo mọi thư mục con
        return np.flatnonzero(m)

    def _merge(self, s: Snapshot, di: np.ndarray, fi: np.ndarray, sort: str, desc: bool, limit: int, offset: int) -> List[dict]:
        """Một trang gồm cả thư mục lẫn tệp. Theo ngày thì trộn; theo tên thì thư mục đứng trước như Explorer;
        theo kích thước thì thư mục đứng cuối vì không có kích thước."""
        d, f = s.dirs, s.files
        if sort == "mtime" and len(di) and len(fi):
            need = offset + limit
            if need < len(fi) // 4:  # phần đầu của danh sách trộn chỉ lấy từ phần đầu của mỗi bên
                fi = self._page(fi, [f.mtime, f.name_rank, f.ids], desc, need, 0)
            if need < len(di) // 4:
                di = self._page(di, [d.mtime, d.rank.values, d.ids], desc, need, 0)
            n = len(di)
            both = np.arange(n + len(fi))
            t = np.concatenate([d.mtime[di], f.mtime[fi]])
            r = np.concatenate([d.rank.values[di] - len(d.ids) - 1, f.name_rank[fi]])
            pick = self._page(both, [t, r, both], desc, limit, offset)
            a = iter(self._folder_items(s, di[pick[pick < n]], True))
            b = iter(self._file_items(s, fi[pick[pick >= n] - n], True))
            return [x for x in (next(a) if k < n else next(b) for k in pick) if x is not None]
        dkeys = [d.mtime, d.rank.values] if sort == "mtime" else [d.rank.values]
        ddesc = desc and sort != "size"
        if sort in ("name", "path"):
            fkeys = [f.name_rank, f.ids]
            if sort == "path":
                fkeys.insert(0, d.rank.values[f.dir_ix])
        else:
            fkeys = [f.size if sort == "size" else f.mtime, f.name_rank, f.ids]
        first, second = ("f", "d") if sort == "size" else ("d", "f")
        out: List[dict] = []
        for kind in (first, second):
            ix, keys, ds = (di, dkeys, ddesc) if kind == "d" else (fi, fkeys, desc)
            if offset < len(ix) and limit > 0:
                pg = self._page(ix, keys, ds, limit, offset)
                out += self._folder_items(s, pg) if kind == "d" else self._file_items(s, pg)
                limit -= len(pg)
            offset = max(0, offset - len(ix))
        return out

    # ------------------------------------------------------------ dựng kết quả
    def _file_items(self, s: Snapshot, ix: np.ndarray, gaps: bool = False) -> List[dict]:
        """``gaps``: mục vừa bị xoá trả về None thay vì bỏ qua."""
        ids = [int(i) for i in s.files.ids[ix]]
        got = {}
        for k in range(0, len(ids), 500):
            part = ids[k:k + 500]
            for r in self._query("SELECT f.id,f.name,f.ext,f.grp,f.size,f.mtime,d.root,d.rel FROM files f JOIN dirs d "
                                 f"ON d.id=f.dir WHERE f.id IN ({','.join('?' * len(part))})", part):
                got[r[0]] = r
        out = []
        for i in ids:
            r = got.get(i)
            if r is None:  # vừa bị xoá sau lần nạp gần nhất
                if gaps:
                    out.append(None)
                continue
            root = s.roots.get(r[6], "")
            folder = join_path(root, r[7])
            out.append({"name": r[1], "ext": r[2], "group": r[3], "size": r[4], "mtime": r[5], "folder": folder,
                        "path": folder.rstrip("\\") + "\\" + r[1], "root": root, "rel": r[7]})
        return out

    def _folder_items(self, s: Snapshot, ix: np.ndarray, gaps: bool = False) -> List[dict]:
        out = []
        for i in ix:
            rows = self._query("SELECT name,root,rel,mtime FROM dirs WHERE id=?", (int(s.dirs.ids[i]),))
            if not rows and gaps:
                out.append(None)
            for name, root, rel, mtime in rows:
                full = join_path(s.roots.get(root, ""), rel)
                parent = rel.rpartition("\\")[0]
                out.append({"name": name, "ext": "", "group": "folder", "size": 0, "mtime": mtime,
                            "folder": join_path(s.roots.get(root, ""), parent), "path": full,
                            "root": s.roots.get(root, ""), "rel": parent})
        return out

    def siblings(self, folder: str, groups: Sequence[str], custom_exts: Sequence[str] = (), recursive: bool = False,
                 exclude: str = "", per_group: int = 50) -> Optional[dict]:
        """Tệp trong một thư mục (``recursive``: cả cây con), gom theo nhóm. None nếu chưa có trong danh mục."""
        s = self._snapshot()
        loc = self.locate_dir(folder, s) if s is not None else None
        if s is None or loc is None:
            return None
        f = s.files
        m = self._group_mask(s, groups, custom_exts) & (s.dirs.subtree(loc[0])[f.dir_ix] if recursive else f.dir_ix == loc[0])
        idx = np.flatnonzero(m)
        ex = os.path.normcase(exclude) if exclude else ""
        out = []
        for g in GROUPS:
            gi = idx[f.grp[idx] == _GRP[g.id]]
            if not len(gi):
                continue
            n = len(gi)
            if ex:
                w = fold(os.path.basename(exclude)).encode("utf-8", "surrogatepass")
                for i in gi[np.isin(gi, np.flatnonzero(f.names.find(fold(os.path.basename(exclude)), m)))]:
                    if f.names.get(i) == w and any(os.path.normcase(x["path"]) == ex
                                                   for x in self._file_items(s, np.asarray([i]))):
                        gi = gi[gi != i]
                        n -= 1
                        break
            if n:
                page = self._page(gi, [f.name_rank, f.ids], False, per_group, 0)
                out.append({"id": g.id, "name": g.name, "count": int(n), "items": self._file_items(s, page)})
        root = s.roots.get(loc[1], "")
        return {"folder": join_path(root, loc[2]), "crumbs": crumbs(root, loc[2]), "groups": out,
                "count": int(sum(g["count"] for g in out)), "source": "catalog"}

    def group_counts(self) -> Dict[str, int]:
        s = self._snap
        if s is None:
            return {}
        n = np.bincount(s.files.grp[s.files.alive], minlength=len(GROUPS))
        return {g.id: int(n[i]) for i, g in enumerate(GROUPS)}

    def marks(self) -> Optional[dict]:
        if not self.db.exists():
            return None
        try:
            d = dict(self._query("SELECT name,seq FROM sqlite_sequence"))
        except sqlite3.Error:
            return None
        return {"files": int(d.get("files", 0)), "log": int(d.get("log", 0))}

    def count_since(self, root: str, marks: dict, exts: Sequence[str]) -> int:
        """Số tệp có đuôi trong ``exts`` nằm trong thư mục ``root`` được thêm, sửa hoặc đổi chỗ sau mốc."""
        now = self.marks() or {"files": 0, "log": 0}
        fid, seq = int(marks.get("files", 0)), int(marks.get("log", 0))
        if now["files"] < fid or now["log"] < seq:
            fid = seq = 0  # kho đã được tạo lại, mốc cũ không còn nghĩa
        if now == {"files": fid, "log": seq}:
            return 0
        loc = self.locate_dir(root)
        if loc is None:
            return 0
        q = ",".join("?" * len(exts))
        return int(self._query(
            f"WITH n(id) AS (SELECT id FROM files WHERE id>? "
            f"UNION SELECT ref FROM log WHERE seq>? AND kind={LOG_FILE} "
            f"UNION SELECT f.id FROM log l JOIN files f ON f.dir=l.ref WHERE l.seq>? AND l.kind={LOG_DIR}) "
            f"SELECT count(*) FROM n JOIN files f ON f.id=n.id JOIN dirs d ON d.id=f.dir WHERE f.ext IN ({q}) "
            "AND d.root=? AND (?='' OR d.rel=? OR substr(d.rel,1,?)=?)",
            [fid, seq, seq, *exts, loc[1], loc[2], loc[2], len(loc[2]) + 1, loc[2] + "\\"])[0][0])

    def has_file(self, path: str) -> Optional[bool]:
        """Tệp có trong danh mục không; None nếu thư mục chứa nó chưa có trong danh mục."""
        folder, name = os.path.split(str(path))
        s = self._snap
        loc = self.locate_dir(folder, s) if s is not None else None
        if loc is None or s is None:
            return None
        low = name.lower()
        return any(n.lower() == low for (n,) in self._query("SELECT name FROM files WHERE dir=?",
                                                            (int(s.dirs.ids[loc[0]]),)))


__all__ = ["CUSTOM", "CatalogIndex", "crumbs", "join_path"]
