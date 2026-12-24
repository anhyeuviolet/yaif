"""Kho danh mục tệp: SQLite WAL trên đĩa máy (WAL không chạy trên ổ mạng).

Chỉ tiến trình ``catalog`` ghi. Kho là bản lưu bền; việc tìm chạy trên mảng trong RAM
(``engine.py``), nạp từ đây một lần rồi chỉ nạp phần đổi:
  * mục mới: ``id`` lớn hơn id đã nạp (AUTOINCREMENT nên id không bao giờ dùng lại);
  * mục sửa / xoá: ghi vào bảng ``log``.
``dirs.rel`` là đường dẫn tương đối so với gốc nguồn, ``dirs.pfold`` là bản bỏ dấu
của nó để tìm theo tên thư mục, ``dirs.nfold`` là riêng tên của chính thư mục đó.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple, Union

from .filetypes import fold

SCHEMA_VERSION = 3
LOG_FILE, LOG_DIR, LOG_DIR_TIME = 0, 1, 2  # LOG_DIR_TIME: thư mục chỉ đổi ngày sửa
LOG_KEEP = 300_000  # người đọc tụt lại xa hơn mức này thì nạp lại từ đầu

_SCHEMA = """
CREATE TABLE roots(
  id INTEGER PRIMARY KEY, path TEXT NOT NULL, key TEXT NOT NULL UNIQUE,
  last_full REAL NOT NULL DEFAULT 0, signature TEXT NOT NULL DEFAULT '', skipped TEXT NOT NULL DEFAULT '{}',
  journal TEXT NOT NULL DEFAULT '', usn INTEGER NOT NULL DEFAULT 0,
  retry TEXT NOT NULL DEFAULT '[]');
CREATE TABLE dirs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, root INTEGER NOT NULL, parent INTEGER, name TEXT NOT NULL,
  rel TEXT NOT NULL, pfold TEXT NOT NULL, nfold TEXT NOT NULL, mtime INTEGER NOT NULL DEFAULT 0);
CREATE INDEX dirs_parent ON dirs(parent, nfold);
CREATE INDEX dirs_root ON dirs(root);
CREATE TABLE files(
  id INTEGER PRIMARY KEY AUTOINCREMENT, dir INTEGER NOT NULL, name TEXT NOT NULL, fold TEXT NOT NULL,
  ext TEXT NOT NULL, grp TEXT NOT NULL, size INTEGER NOT NULL, mtime INTEGER NOT NULL);
CREATE INDEX files_dir ON files(dir);
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE log(seq INTEGER PRIMARY KEY AUTOINCREMENT, kind INTEGER NOT NULL, ref INTEGER NOT NULL);
"""

# Tệp trong một thư mục: tên -> (đuôi, nhóm, kích thước, ngày sửa)
FileMap = Dict[str, Tuple[str, str, int, int]]

_SUBTREE = ("WITH RECURSIVE s(id) AS (SELECT id FROM dirs WHERE id=? UNION ALL "
            "SELECT d.id FROM dirs d JOIN s ON d.parent=s.id) SELECT id FROM s")


def root_key(path: str) -> str:
    return os.path.normcase(os.path.normpath(str(path))).rstrip("\\/")


def connect(db: Path, readonly: bool = False) -> sqlite3.Connection:
    con = sqlite3.connect(str(db), timeout=15.0, check_same_thread=False, isolation_level=None)
    con.execute("PRAGMA busy_timeout=15000")
    if readonly:
        con.execute("PRAGMA query_only=1")
        con.execute("PRAGMA cache_size=-65536")
    else:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.execute("PRAGMA cache_size=-65536")
    return con


# "+root": dấu cộng bảo SQLite đừng dùng chỉ mục theo nguồn. Chỉ mục đó bắt đọc qua mọi thư mục của nguồn (hàng trăm
# nghìn) để tìm đúng một thư mục gốc, và việc này lặp lại ở mỗi lần tra đường dẫn.
class Store:
    """Phía ghi. Mọi hàm công khai tự khoá nên dùng được từ nhiều luồng."""

    def __init__(self, db: Path):
        self.db = Path(db)
        self.db.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.con = connect(self.db)
        self._tx = False
        self._last_commit = time.monotonic()
        self._trimmed = 0
        self._counts: Dict[int, List[int]] = {}  # nguồn -> [số tệp, số thư mục]; đếm bằng SQL mất nửa giây ở 3 triệu tệp
        ver = self.con.execute("PRAGMA user_version").fetchone()[0]
        if ver != SCHEMA_VERSION:
            self._reset()
        self.trim_log()

    def _reset(self) -> None:
        for t in ("log", "files", "dirs", "roots", "meta"):
            self.con.execute(f"DROP TABLE IF EXISTS {t}")
        self.con.executescript(_SCHEMA)
        self.con.execute("INSERT INTO meta VALUES('uid', ?)", (uuid.uuid4().hex,))
        self.con.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    # ------------------------------------------------------------ giao dịch
    def _begin(self) -> None:
        if not self._tx:
            self.con.execute("BEGIN IMMEDIATE")
            self._tx = True

    def commit(self) -> None:
        with self.lock:
            if self._tx:
                self.con.execute("COMMIT")
                self._tx = False
            self._last_commit = time.monotonic()

    def trim_log_if_due(self) -> None:
        """App chạy nhiều ngày thì bảng log không được phình mãi."""
        with self.lock:
            top = self.con.execute("SELECT seq FROM sqlite_sequence WHERE name='log'").fetchone()
            if top and top[0] - self._trimmed > LOG_KEEP // 3:
                self.commit()
                self.trim_log()

    def trim_log(self) -> None:
        with self.lock:
            top = self.con.execute("SELECT max(seq) FROM log").fetchone()[0]
            self._trimmed = int(top or 0)
            if top and top > LOG_KEEP:
                self._begin()
                self.con.execute("DELETE FROM log WHERE seq <= ?", (top - LOG_KEEP,))
                self.commit()

    def _log(self, kind: int, ref: int) -> None:
        self.con.execute("INSERT INTO log(kind,ref) VALUES(?,?)", (kind, ref))

    def commit_if_due(self, seconds: float = 0.7) -> bool:
        with self.lock:
            if self._tx and time.monotonic() - self._last_commit >= seconds:
                self.commit()
                return True
            return False

    def close(self) -> None:
        with self.lock:
            try:
                self.commit()
                self.con.execute("PRAGMA optimize")
            except sqlite3.Error:
                pass
            self.con.close()

    # ------------------------------------------------------------ nguồn
    def ensure_root(self, path: str) -> Tuple[int, int]:
        """Trả về (id nguồn, id thư mục gốc)."""
        with self.lock:
            k = root_key(path)
            r = self.con.execute("SELECT id FROM roots WHERE key=?", (k,)).fetchone()
            if r is None:
                self._begin()
                rid = self.con.execute("INSERT INTO roots(path,key) VALUES(?,?)", (path, k)).lastrowid
                did = self.con.execute(
                    "INSERT INTO dirs(root,parent,name,rel,pfold,nfold) VALUES(?,NULL,'','','','')", (rid,)).lastrowid
                self.commit()
                return int(rid), int(did)
            did = self.con.execute("SELECT id FROM dirs WHERE +root=? AND parent IS NULL", (r[0],)).fetchone()[0]
            return int(r[0]), int(did)

    def roots(self) -> List[Tuple[int, str]]:
        with self.lock:
            return [(int(a), str(b)) for a, b in self.con.execute("SELECT id,path FROM roots")]

    def remove_root(self, root_id: int) -> None:
        with self.lock:
            r = self.con.execute("SELECT id FROM dirs WHERE +root=? AND parent IS NULL", (root_id,)).fetchone()
            self._begin()
            if r:
                self._delete_subtree(int(r[0]))
            self.con.execute("DELETE FROM roots WHERE id=?", (root_id,))
            self._counts.pop(root_id, None)
            self.commit()

    def root_info(self, root_id: int) -> dict:
        with self.lock:
            r = self.con.execute("SELECT path,last_full,signature,skipped,journal,usn,retry FROM roots WHERE id=?",
                                 (root_id,)).fetchone()
            files, dirs = self._count(root_id)
        return {"path": r[0], "last_full": r[1], "signature": r[2], "skipped": json.loads(r[3] or "{}"),
                "mark": (r[4], int(r[5])) if r[4] else None, "retry": json.loads(r[6] or "[]"), "files": files, "dirs": dirs}

    def _count(self, root_id: int) -> List[int]:
        c = self._counts.get(root_id)
        if c is None:
            files = self.con.execute(
                "SELECT count(*) FROM files WHERE dir IN (SELECT id FROM dirs WHERE root=?)", (root_id,)).fetchone()[0]
            dirs = self.con.execute("SELECT count(*) FROM dirs WHERE root=?", (root_id,)).fetchone()[0]
            c = self._counts[root_id] = [int(files), int(dirs)]
        return c

    def set_mark(self, root_id: int, mark: Optional[Tuple[str, int]], retry: Sequence[str] = ()) -> None:
        """Mọi thay đổi trước mốc nhật ký này đã nằm trong kho, trừ các thư mục ``retry`` chưa đọc được."""
        with self.lock:
            self._begin()
            self.con.execute("UPDATE roots SET journal=?, usn=?, retry=? WHERE id=?",
                             (*(mark or ("", 0)), json.dumps(list(retry)), root_id))
            self.commit()

    def touch_dir(self, dir_id: int, mtime: int) -> None:
        with self.lock:
            r = self.con.execute("SELECT mtime FROM dirs WHERE id=?", (dir_id,)).fetchone()
            if r is not None and r[0] != mtime:
                self._begin()
                self.con.execute("UPDATE dirs SET mtime=? WHERE id=?", (mtime, dir_id))
                self._log(LOG_DIR_TIME, dir_id)

    def drop_excluded(self, ex) -> int:
        """Gỡ các thư mục vừa bị thêm vào danh sách bỏ qua, không cần đọc lại đĩa."""
        with self.lock:
            roots = dict(self.con.execute("SELECT id,path FROM roots"))
            hit = [i for i, root, rel, name in self.con.execute(
                       "SELECT id,root,rel,name FROM dirs WHERE parent IS NOT NULL")
                   if ex.hit(f"{roots[root].rstrip(chr(92))}\\{rel.rpartition(chr(92))[0]}", name)]
            n = 0
            for i in hit:
                self._begin()
                n += self._delete_subtree(i)
            self.commit()
            return n

    def finish_full(self, root_id: int, signature: str, skipped: Dict[str, int], at: Optional[float] = None) -> None:
        with self.lock:
            self._begin()
            self.con.execute("UPDATE roots SET last_full=?, signature=?, skipped=? WHERE id=?",
                             (at or time.time(), signature, json.dumps(skipped), root_id))
            self.commit()

    # ------------------------------------------------------------ thư mục
    def find_dir(self, root_id: int, rel: str, exact: bool = False) -> Optional[int]:
        """Tìm thư mục theo đường dẫn tương đối; ``exact=False``: không phân biệt hoa thường."""
        with self.lock:
            cur = self.con.execute("SELECT id FROM dirs WHERE +root=? AND parent IS NULL", (root_id,)).fetchone()
            for part in [p for p in rel.replace("/", "\\").split("\\") if p]:
                if cur is None:
                    return None
                parent = int(cur[0])
                # Tra bằng tên bỏ dấu (có chỉ mục): thư mục cha có thể có hàng chục nghìn mục con, và khi cả
                # nghìn thư mục vừa bị xoá thì mỗi lần tra trượt không được đọc hết các mục đó.
                try:
                    same = self.con.execute("SELECT id,name FROM dirs WHERE parent=? AND nfold=?", (parent, fold(part))).fetchall()
                except UnicodeEncodeError:  # tên không hợp lệ, không bao giờ có trong kho
                    return None
                cur = next(((i,) for i, n in same if n == part), None)
                if cur is None and not exact:
                    low = part.lower()
                    cur = next(((i,) for i, n in same if n.lower() == low), None)
            return int(cur[0]) if cur is not None else None

    def is_empty(self, dir_id: int) -> bool:
        with self.lock:
            return (self.con.execute("SELECT 1 FROM dirs WHERE parent=? LIMIT 1", (dir_id,)).fetchone() is None
                    and self.con.execute("SELECT 1 FROM files WHERE dir=? LIMIT 1", (dir_id,)).fetchone() is None)

    def apply_listing(self, dir_id: int, subdirs: Union[Dict[str, int], Sequence[str]], files: FileMap,
                      fresh: bool = False) -> Tuple[List[Tuple[int, str, bool]], int]:
        """Làm cho kho khớp với danh sách vừa đọc **thành công** của một thư mục.
        ``subdirs`` là tên -> ngày sửa, hoặc chỉ là danh sách tên khi không biết ngày.

        Trả về (thư mục con [(id, tên, mới?)], số thay đổi). ``fresh``: thư mục vừa
        được thêm, chắc chắn chưa có gì trong kho nên bỏ bước đọc để so sánh."""
        with self.lock:
            me = self.con.execute("SELECT root,rel,pfold FROM dirs WHERE id=?", (dir_id,)).fetchone()
            if me is None:  # vừa bị xoá bởi một thay đổi khác
                return [], 0
            root, rel, pfold = me
            count = self._count(root)
            times = subdirs if isinstance(subdirs, dict) else {}
            changed = 0
            have_d: Dict[str, int] = {}
            have_t: Dict[str, int] = {}
            have_f: Dict[str, Tuple[int, int, int, str]] = {}
            if not fresh:
                for i, n, t in self.con.execute("SELECT id,name,mtime FROM dirs WHERE parent=?", (dir_id,)):
                    have_d[n], have_t[n] = int(i), t
                have_f = {n: (i, s, m, g) for i, n, s, m, g in
                          self.con.execute("SELECT id,name,size,mtime,grp FROM files WHERE dir=?", (dir_id,))}

            children: List[Tuple[int, str, bool]] = []
            want = set(subdirs)
            for n in subdirs:
                i = have_d.get(n)
                if i is not None:
                    children.append((i, n, False))
                    if n in times and times[n] != have_t[n]:
                        self._begin()
                        self.con.execute("UPDATE dirs SET mtime=? WHERE id=?", (times[n], i))
                        self._log(LOG_DIR_TIME, i)
                        changed += 1
                    continue
                self._begin()
                crel = f"{rel}\\{n}" if rel else n
                nf = fold(n)
                cpf = f"{pfold}\\{nf}" if pfold else nf
                nid = self.con.execute("INSERT INTO dirs(root,parent,name,rel,pfold,nfold,mtime) VALUES(?,?,?,?,?,?,?)",
                                       (root, dir_id, n, crel, cpf, nf, times.get(n, 0))).lastrowid
                count[1] += 1
                children.append((int(nid), n, True))
                changed += 1
            for n, i in have_d.items():
                if n not in want:
                    self._begin()
                    changed += self._delete_subtree(i)

            gone = [i for n, (i, _s, _m, _g) in have_f.items() if n not in files]
            if gone:
                self._begin()
                self._delete_files(gone)
                count[0] -= len(gone)
                changed += len(gone)
            for n, (ext, grp, size, mtime) in files.items():
                old = have_f.get(n)
                if old is None:
                    self._begin()
                    self.con.execute("INSERT INTO files(dir,name,fold,ext,grp,size,mtime) VALUES(?,?,?,?,?,?,?)",
                                     (dir_id, n, fold(n), ext, grp, size, mtime))
                    count[0] += 1
                    changed += 1
                elif old[1] != size or old[2] != mtime or old[3] != grp:
                    self._begin()
                    self.con.execute("UPDATE files SET size=?, mtime=?, grp=? WHERE id=?", (size, mtime, grp, old[0]))
                    self._log(LOG_FILE, old[0])
                    changed += 1
            return children, changed

    def rename_dir(self, root_id: int, old_rel: str, new_rel: str) -> bool:
        """Dời cây con sang tên mới để việc tìm không bị hụt trong lúc chờ đọc lại. Chỉ là gợi ý:
        bên gọi phải luôn quét lại ``new_rel``, vì sự kiện có thể đến sau khi đĩa đã đổi tiếp."""
        with self.lock:
            did = self.find_dir(root_id, old_rel)
            parent_rel, _, name = new_rel.rpartition("\\")
            pid = self.find_dir(root_id, parent_rel)
            if did is None or pid is None or not name or old_rel == "":
                return False
            clash = self.find_dir(root_id, new_rel)
            if clash is not None and clash != did:
                return False
            tree = {int(r[0]) for r in self.con.execute(_SUBTREE, (did,))}
            if pid in tree:
                return False
            prel, ppf = self.con.execute("SELECT rel,pfold FROM dirs WHERE id=?", (pid,)).fetchone()
            base = f"{prel}\\{name}" if prel else name
            bpf = f"{ppf}\\{fold(name)}" if ppf else fold(name)
            old_base, old_bpf = self.con.execute("SELECT rel,pfold FROM dirs WHERE id=?", (did,)).fetchone()
            self._begin()
            for i in tree:
                r, p = self.con.execute("SELECT rel,pfold FROM dirs WHERE id=?", (i,)).fetchone()
                self.con.execute("UPDATE dirs SET rel=?, pfold=? WHERE id=?",
                                 (base + r[len(old_base):], bpf + p[len(old_bpf):], i))
                self._log(LOG_DIR, i)
            self.con.execute("UPDATE dirs SET parent=?, name=?, nfold=? WHERE id=?", (pid, name, fold(name), did))
            return True

    # ------------------------------------------------------------ xoá
    def _delete_files(self, ids: Iterable[int]) -> None:
        for i in ids:
            self.con.execute("DELETE FROM files WHERE id=?", (i,))
            self._log(LOG_FILE, i)

    def _delete_subtree(self, dir_id: int) -> int:
        root = self.con.execute("SELECT root FROM dirs WHERE id=?", (dir_id,)).fetchone()
        if root is None:
            return 0
        count = self._count(root[0])
        self.con.execute("CREATE TEMP TABLE IF NOT EXISTS gone(id INTEGER PRIMARY KEY)")
        self.con.execute("DELETE FROM gone")
        self.con.execute("INSERT INTO gone " + _SUBTREE, (dir_id,))
        self.con.execute(f"INSERT INTO log(kind,ref) SELECT {LOG_FILE},f.id FROM gone g JOIN files f ON f.dir=g.id")
        files = self.con.execute("DELETE FROM files WHERE dir IN (SELECT id FROM gone)").rowcount
        self.con.execute(f"INSERT INTO log(kind,ref) SELECT {LOG_DIR},id FROM gone")
        dirs = self.con.execute("DELETE FROM dirs WHERE id IN (SELECT id FROM gone)").rowcount
        count[0] -= files
        count[1] -= dirs
        return files + dirs
