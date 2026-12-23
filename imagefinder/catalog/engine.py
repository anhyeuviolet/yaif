"""Tìm trên mảng trong RAM.

Tên (đã bỏ dấu) của mọi tệp nằm liền nhau trong một khối byte; các thuộc tính nằm trong
mảng song song. Một từ được tìm bằng cách quét cả khối: vài mili-giây cho hàng trăm nghìn
tên và không cần chỉ mục riêng cho từng kiểu tìm. Tên thật và đường dẫn chỉ đọc từ kho cho
đúng trang kết quả đang hiện.

Khi kho đổi, ``refresh`` chỉ nạp phần mới: mục bị xoá / sửa được đánh dấu chết, mục mới nối
vào cuối. Phần nối thêm lớn dần tới một ngưỡng thì nạp lại toàn bộ cho gọn.
"""

from __future__ import annotations

import bisect
import os
import re
import sqlite3
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

from .filetypes import CUSTOM, GROUPS, OTHER, clean_exts, clean_groups, fold
from .query import Parsed, Term, parse
from .store import LOG_DIR, LOG_FILE, connect, root_key

_GRP = {g.id: i for i, g in enumerate(GROUPS)}
_SEP = "\x01"  # thay cho dấu \ khi sắp thư mục, để cả cây con nằm liền nhau
SORTS = ("name", "size", "mtime", "path")
# Dò song song từng đoạn của khối tên: NumPy nhả GIL khi so mảng.
_CHUNK = 3_000_000
_THREADS = min(8, max(1, (os.cpu_count() or 2) - 1))
_chunks = ThreadPoolExecutor(_THREADS, thread_name_prefix="catfind")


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
        b = Blob(np.concatenate([self.data, other.data]), np.concatenate([self.off, other.off[1:] + self.off[-1]]))
        b._freq = self._freq
        return b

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
            if len(rows) <= 4000:
                for i in rows:
                    out[i] = pat in self.get(i)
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

    def starts(self, text: str) -> np.ndarray:
        """Mặt nạ các chuỗi bắt đầu bằng ``text``."""
        return self._edge(text.encode("utf-8", "surrogatepass"), self.off[:-1])

    def ends(self, text: str) -> np.ndarray:
        pat = text.encode("utf-8", "surrogatepass")
        return self._edge(pat, self.off[1:] - 1 - len(pat))

    def _edge(self, pat: bytes, at: np.ndarray) -> np.ndarray:
        ok = (self.off[1:] - 1 - self.off[:-1]) >= len(pat)
        idx = np.flatnonzero(ok)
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
                out &= self.starts(segs[0])
            if segs[-1]:
                out &= self.ends(segs[-1])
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


@dataclass
class Dirs:
    """Thư mục xếp sao cho mỗi cây con là một đoạn liền nhau."""

    ids: np.ndarray  # id theo thứ tự này
    keys: List[str]  # "<nguồn>\x01rel" với \ thay bằng \x01
    pfold: Blob
    nfold: Blob
    root: np.ndarray
    rank: np.ndarray  # thứ hạng theo đường dẫn đã bỏ dấu
    by_id: np.ndarray  # vị trí khi xếp theo id
    sorted_ids: np.ndarray

    def index_of(self, dir_ids: np.ndarray) -> np.ndarray:
        """id -> vị trí; -1 nếu không có."""
        if not len(self.sorted_ids):
            return np.full(len(dir_ids), -1, dtype=np.int32)
        p = np.minimum(np.searchsorted(self.sorted_ids, dir_ids), len(self.sorted_ids) - 1)
        return np.where(self.sorted_ids[p] == dir_ids, self.by_id[p], -1).astype(np.int32)

    def subtree(self, i: int) -> Tuple[int, int]:
        k = self.keys[i]
        return i, bisect.bisect_left(self.keys, k + "\x02", i)


@dataclass
class Files:
    ids: np.ndarray
    names: Blob
    dir_id: np.ndarray
    dir_ix: np.ndarray
    size: np.ndarray
    mtime: np.ndarray
    grp: np.ndarray
    ext: np.ndarray
    alive: np.ndarray
    name_rank: np.ndarray
    base: int  # số mục của lần nạp đầy đủ gần nhất
    base_order: np.ndarray  # các mục đó xếp theo tên


@dataclass
class Snapshot:
    dirs: Dirs
    files: Files
    exts: Dict[str, int]
    roots: Dict[int, str]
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


class CatalogIndex:
    def __init__(self, db: Path):
        self.db = Path(db)
        self._snap: Optional[Snapshot] = None
        self._load_lock = threading.Lock()  # chỉ một lượt nạp tại một thời điểm
        self._con_lock = threading.Lock()
        self._con: Optional[sqlite3.Connection] = None
        self._cache_lock = threading.Lock()
        self.full_loads = 0
        self._pool = ThreadPoolExecutor(min(6, os.cpu_count() or 2), thread_name_prefix="catfind")

    # ------------------------------------------------------------ kết nối
    def close(self) -> None:
        self._pool.shutdown(wait=False)
        with self._load_lock, self._con_lock:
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
                if not con.execute("SELECT 1 FROM sqlite_master WHERE name='log'").fetchone():
                    return False
                old = self._snap
                new = self._delta(con, old) if old is not None else None
                if new is None:
                    new = self._full(con)
                if new is old:
                    return False
                self._snap = new
                return True
            finally:
                con.close()

    @staticmethod
    def _marks(con) -> Tuple[int, int, int]:
        """(seq, id tệp lớn nhất từng cấp, id thư mục lớn nhất từng cấp)"""
        d = dict(con.execute("SELECT name,seq FROM sqlite_sequence"))
        return int(d.get("log", 0)), int(d.get("files", 0)), int(d.get("dirs", 0))

    @staticmethod
    def _load_dirs(con) -> Dirs:
        rows = con.execute("SELECT id,root,rel,pfold,nfold FROM dirs").fetchall()
        rows = sorted(((f"{r[1]}{_SEP}{r[2]}".replace("\\", _SEP).rstrip(_SEP), r) for r in rows), key=lambda x: x[0])
        keys = [k for k, _ in rows]
        n = len(rows)
        ids = np.fromiter((r[0] for _, r in rows), dtype=np.int64, count=n)
        order = np.argsort(ids, kind="stable")
        rank = np.empty(n, dtype=np.int64)
        rank[sorted(range(n), key=lambda i: (rows[i][1][3], keys[i]))] = np.arange(n)
        return Dirs(ids, keys, Blob.build([r[3] for _, r in rows]), Blob.build([r[4] for _, r in rows]),
                    np.fromiter((r[1] for _, r in rows), dtype=np.int64, count=n), rank, order.astype(np.int64), ids[order])

    @staticmethod
    def _columns(rows: list, exts: Dict[str, int]) -> dict:
        n = len(rows)

        def col(i, t=np.int64):
            return np.fromiter((r[i] for r in rows), dtype=t, count=n)

        return {"ids": col(0), "dir_id": col(1), "names": Blob.build([r[2] for r in rows]),
                "ext": np.fromiter((exts.setdefault(r[3], len(exts)) for r in rows), dtype=np.int32, count=n),
                "grp": np.fromiter((_GRP.get(r[4], _GRP[OTHER]) for r in rows), dtype=np.uint8, count=n),
                "size": col(5), "mtime": col(6)}

    def _full(self, con) -> Snapshot:
        seq, mf, md = self._marks(con)
        exts: Dict[str, int] = {}
        dirs = self._load_dirs(con)
        rows = con.execute(f"SELECT {_FCOLS} FROM files").fetchall()
        c = self._columns(rows, exts)
        n = len(rows)
        order = np.fromiter(sorted(range(n), key=lambda i: (rows[i][2], rows[i][0])), dtype=np.int64, count=n)
        rank = np.empty(n, dtype=np.float64)
        rank[order] = np.arange(n)
        self.full_loads += 1
        files = Files(dir_ix=dirs.index_of(c["dir_id"]), alive=np.ones(n, dtype=bool), name_rank=rank, base=n,
                      base_order=order, **c)
        return Snapshot(dirs, files, exts, self._load_roots(con), seq, mf, md)

    @staticmethod
    def _load_roots(con) -> Dict[int, str]:
        return {int(i): str(p) for i, p in con.execute("SELECT id,path FROM roots")}

    def _delta(self, con, old: Snapshot) -> Optional[Snapshot]:
        """None: phải nạp lại từ đầu."""
        seq, mf, md = self._marks(con)
        roots = self._load_roots(con)
        if (seq, mf, md) == (old.seq, old.max_file, old.max_dir) and roots == old.roots:
            return old
        if seq < old.seq or mf < old.max_file or md < old.max_dir:
            return None  # kho đã được tạo lại
        if seq > old.seq:
            first = con.execute("SELECT min(seq) FROM log").fetchone()[0]
            if first is None or first > old.seq + 1:
                return None  # nhật ký đã bị cắt bớt
        f = old.files
        touched = [r[0] for r in con.execute("SELECT DISTINCT ref FROM log WHERE seq>? AND kind=?", (old.seq, LOG_FILE))]
        dirs_changed = md != old.max_dir or con.execute(
            "SELECT 1 FROM log WHERE seq>? AND kind=? LIMIT 1", (old.seq, LOG_DIR)).fetchone() is not None
        added = con.execute("SELECT count(*) FROM files WHERE id>?", (old.max_file,)).fetchone()[0]
        extra = len(f.ids) - f.base + added + len(touched)
        if extra > max(20_000, f.base // 5):
            return None

        dirs = self._load_dirs(con) if dirs_changed else old.dirs
        exts = dict(old.exts)
        rows = con.execute(f"SELECT {_FCOLS} FROM files WHERE id>?", (old.max_file,)).fetchall()
        for i in range(0, len(touched), 500):
            part = [x for x in touched[i:i + 500] if x <= old.max_file]
            rows += con.execute(f"SELECT {_FCOLS} FROM files WHERE id IN ({','.join('?' * len(part))})", part).fetchall()
        c = self._columns(rows, exts)
        alive = f.alive.copy()
        if touched:
            alive[np.isin(f.ids, np.asarray(touched, dtype=np.int64))] = False
        dir_id = np.concatenate([f.dir_id, c["dir_id"]])
        files = Files(
            ids=np.concatenate([f.ids, c["ids"]]), names=f.names.extended(c["names"]), dir_id=dir_id,
            dir_ix=dirs.index_of(dir_id) if dirs_changed else np.concatenate([f.dir_ix, dirs.index_of(c["dir_id"])]),
            size=np.concatenate([f.size, c["size"]]), mtime=np.concatenate([f.mtime, c["mtime"]]),
            grp=np.concatenate([f.grp, c["grp"]]), ext=np.concatenate([f.ext, c["ext"]]),
            alive=np.concatenate([alive, np.ones(len(rows), dtype=bool)]), name_rank=f.name_rank, base=f.base,
            base_order=f.base_order)
        files.name_rank = self._rank_tail(files)
        return Snapshot(dirs, files, exts, roots, seq, mf, md)

    @staticmethod
    def _rank_tail(f: Files) -> np.ndarray:
        """Chèn các mục nối thêm vào giữa thứ hạng tên của phần nền mà không phải sắp lại tất cả."""
        n = len(f.ids)
        rank = np.empty(n, dtype=np.float64)
        rank[:f.base] = f.name_rank[:f.base]
        tail = sorted((f.names.get(i), int(f.ids[i]), i) for i in range(f.base, n))
        lo = 0
        for j, (name, _id, i) in enumerate(tail):
            a, b = lo, f.base
            while a < b:
                mid = (a + b) // 2
                if f.names.get(f.base_order[mid]) <= name:
                    a = mid + 1
                else:
                    b = mid
            lo = a
            rank[i] = a - 1 + (j + 1) / (len(tail) + 1)
        return rank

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

    def _file_mask(self, s: Snapshot, t: Term, cur: np.ndarray) -> np.ndarray:
        f = s.files
        if t.kind == "all":
            return np.ones(len(f.ids), dtype=bool)
        if t.kind == "ext":
            codes = [s.exts[e] for e in t.exts if e in s.exts]
            return np.isin(f.ext, np.asarray(codes, dtype=np.int32))
        if t.kind in ("size", "mtime"):
            v = getattr(f, t.kind)
            m = np.ones(len(v), dtype=bool)
            if t.lo is not None:
                m &= v >= t.lo
            if t.hi is not None:
                m &= v < t.hi
            return m
        if t.kind == "glob":
            return f.names.glob(t.text, cur)
        if t.kind == "full":
            whole = self._cached(s, "path", f"{t.text}\\{t.tail}", lambda: self._dirs_with(s, f"{t.text}\\{t.tail}")) \
                if not t.exts else np.zeros(len(s.dirs.ids), dtype=bool)
            ends = self._cached(s, "ends", t.text, lambda: self._dirs_ending(s, t.text))
            here = ends[f.dir_ix]
            return whole[f.dir_ix] | (f.names.glob(t.tail, cur & here) if t.exts else here & f.names.starts(t.tail))
        dm = self._dir_mask(s, t)
        in_dir = dm[f.dir_ix] if len(dm) else np.zeros(len(f.ids), dtype=bool)
        if t.kind == "path":
            return in_dir
        # Đã lọc còn ít thì chỉ xem các mục còn lại; còn nhiều thì quét cả khối và nhớ lại.
        rest = cur & ~in_dir
        if ("name", t.text) not in s.cache and np.count_nonzero(rest) <= 4000:
            return in_dir | f.names.find(t.text, rest)
        return in_dir | self._cached(s, "name", t.text, lambda: f.names.find(t.text))

    def _group_mask(self, s: Snapshot, groups: Sequence[str], custom: Sequence[str]) -> np.ndarray:
        f = s.files
        lut = np.zeros(256, dtype=bool)
        lut[[_GRP[g] for g in clean_groups(groups)]] = True
        m = lut[f.grp]
        codes = [s.exts[e] for e in clean_exts(custom) if e in s.exts]
        if codes:
            m = m | np.isin(f.ext, np.asarray(codes, dtype=np.int32))
        return m & f.alive & (f.dir_ix >= 0)

    def _prefetch(self, s: Snapshot, p: Parsed) -> None:
        """Dò song song mọi từ của câu (NumPy nhả GIL khi so mảng); kết quả nằm trong bộ nhớ đệm."""
        words = list(dict.fromkeys(t.text for alts in p.clauses for t in alts if t.kind == "word"))
        if len(words) < 2:
            return
        jobs = [self._pool.submit(self._cached, s, "name", w, lambda w=w: s.files.names.find(w)) for w in words]
        jobs += [self._pool.submit(self._cached, s, "dword", w, lambda w=w: s.dirs.pfold.find(w)) for w in words]
        for j in jobs:
            j.result()

    # ------------------------------------------------------------ tìm
    def _snapshot(self) -> Optional[Snapshot]:
        if self._snap is None:
            self.refresh()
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
        row = self._query("SELECT id,rel FROM dirs WHERE root=? AND parent IS NULL", (best[0],))
        for part in [p for p in k[len(best[1]):].split("\\") if p]:
            if not row:
                return None
            row = [(i, r) for i, n, r in self._query("SELECT id,name,rel FROM dirs WHERE parent=?", (row[0][0],))
                   if os.path.normcase(n) == part][:1]
        if not row:
            return None
        ix = int(s.dirs.index_of(np.asarray([row[0][0]], dtype=np.int64))[0])
        return (ix, best[0], str(row[0][1])) if ix >= 0 else None

    def search(self, q: str, groups: Sequence[str], custom_exts: Sequence[str] = (), sort: str = "mtime",
               desc: bool = True, limit: int = 200, offset: int = 0, scope: str = "") -> dict:
        """Ném ``QueryError`` nếu câu tìm sai."""
        p = parse(q)
        out = {"items": [], "total": 0, "words": p.words, "folders": p.folders}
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
        ix, total = (self._folders if p.folders else self._files)(s, p, groups, custom_exts, sort, desc, limit, offset, span)
        out["total"] = total
        out["items"] = self._folder_items(s, ix) if p.folders else self._file_items(s, ix)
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

    def _files(self, s: Snapshot, p: Parsed, groups, custom, sort, desc, limit, offset, span):
        f = s.files
        m = self._group_mask(s, groups, custom)
        if span:
            m &= (f.dir_ix >= span[0]) & (f.dir_ix < span[1])
        self._prefetch(s, p)
        # Điều kiện rẻ trước, ký tự đại diện sau cùng.
        cost = {"ext": 0, "size": 0, "mtime": 0, "all": 0, "path": 1, "word": 1, "full": 2, "glob": 2}
        for alts in sorted(p.clauses, key=lambda a: max(cost[t.kind] for t in a)):
            c = np.zeros(len(m), dtype=bool)
            for t in alts:
                x = self._file_mask(s, t, m)
                c |= ~x if t.neg else x
            m &= c
        idx = np.flatnonzero(m)
        keys = {"size": [f.size, f.name_rank, f.ids], "mtime": [f.mtime, f.name_rank, f.ids],
                "name": [f.name_rank, f.ids]}.get(sort)
        if keys is None:
            # Gộp hai khoá thành một số: hạng thư mục rồi tới hạng tên.
            pr = np.full(len(f.ids), -1.0)
            pr[idx] = s.dirs.rank[f.dir_ix[idx]] * float(f.base + 2) + f.name_rank[idx] + 1
            keys = [pr, f.ids]
        return self._page(idx, keys, desc, limit, offset), int(len(idx))

    def _folders(self, s: Snapshot, p: Parsed, groups, custom, sort, desc, limit, offset, span):
        d = s.dirs
        m = np.asarray([_SEP in k for k in d.keys], dtype=bool) if d.keys else np.zeros(0, dtype=bool)
        if span:
            m[:span[0]] = False
            m[span[1]:] = False
        named = np.zeros(len(m), dtype=bool)
        for alts in p.clauses:
            c = np.zeros(len(m), dtype=bool)
            for t in alts:
                x = np.ones(len(m), dtype=bool) if t.kind == "all" else self._dir_mask(s, t)
                c |= ~x if t.neg else x
                if t.kind == "word" and not t.neg:
                    named |= d.nfold.find(t.text)
            m &= c
        if p.words:
            m &= named  # tên thư mục phải khớp ít nhất một từ, không kéo theo mọi thư mục con
        idx = np.flatnonzero(m)
        return self._page(idx, [d.rank], bool(desc and sort in ("name", "path")), limit, offset), int(len(idx))

    # ------------------------------------------------------------ dựng kết quả
    def _file_items(self, s: Snapshot, ix: np.ndarray) -> List[dict]:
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
                continue
            root = s.roots.get(r[6], "")
            folder = join_path(root, r[7])
            out.append({"name": r[1], "ext": r[2], "group": r[3], "size": r[4], "mtime": r[5], "folder": folder,
                        "path": folder.rstrip("\\") + "\\" + r[1], "root": root, "rel": r[7]})
        return out

    def _folder_items(self, s: Snapshot, ix: np.ndarray) -> List[dict]:
        out = []
        for i in ix:
            for name, root, rel in self._query("SELECT name,root,rel FROM dirs WHERE id=?", (int(s.dirs.ids[i]),)):
                full = join_path(s.roots.get(root, ""), rel)
                parent = rel.rpartition("\\")[0]
                out.append({"name": name, "ext": "", "group": "folder", "size": 0, "mtime": 0,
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
        a, b = s.dirs.subtree(loc[0]) if recursive else (loc[0], loc[0] + 1)
        f = s.files
        m = self._group_mask(s, groups, custom_exts) & (f.dir_ix >= a) & (f.dir_ix < b)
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
        top = self._query("SELECT id FROM dirs WHERE root=? AND rel=?", (loc[1], loc[2]))
        if not top:
            return 0
        q = ",".join("?" * len(exts))
        return int(self._query(
            "WITH RECURSIVE s(id) AS (SELECT ? UNION ALL SELECT d.id FROM dirs d JOIN s ON d.parent=s.id), "
            f"n(id) AS (SELECT id FROM files WHERE id>? "
            f"UNION SELECT ref FROM log WHERE seq>? AND kind={LOG_FILE} "
            f"UNION SELECT f.id FROM log l JOIN files f ON f.dir=l.ref WHERE l.seq>? AND l.kind={LOG_DIR}) "
            f"SELECT count(*) FROM n JOIN files f ON f.id=n.id WHERE f.ext IN ({q}) AND f.dir IN s",
            [top[0][0], fid, seq, seq, *exts])[0][0])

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
