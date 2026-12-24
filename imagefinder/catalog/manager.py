"""Phía server của danh mục tệp: nuôi tiến trình con ``catalog`` và trả lời câu tìm.

Tiến trình con là bên duy nhất ghi kho. Ở đây chỉ đọc, và nạp lại phần đổi mỗi khi được báo.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from typing import Dict, List, Optional

from ..cloud import is_cloud
from ..fileops import is_odd
from ..imaging import ALLOWED_EXTS, long_path
from ..winutil import spawn, terminate_tree
from . import catalog_db_path
from .engine import CatalogIndex, crumbs
from .exclude import Excluder
from .filetypes import GROUPS, Classifier, fold, is_blocked_open
from .scan import list_dir
from .service import EXIT_BUSY, EXIT_CORRUPT
from .store import root_key

RESTART_SECONDS = (2, 10, 30, 60)


def top_roots(roots: List[str], ex: Optional[Excluder] = None) -> List[str]:
    """Bỏ nguồn nằm trong nguồn khác để một tệp không hiện hai lần. Nguồn con nằm ở chỗ mà nguồn cha bỏ qua
    thì giữ lại: người dùng đã thêm riêng nó."""
    keys = {root_key(r): r for r in roots}
    return [r for k, r in keys.items() if not any(
        k != o and k.startswith(o + "\\") and not (ex and ex.covers(p, k[len(o) + 1:])) for o, p in keys.items())]


def inside(path: str, roots: List[str]) -> bool:
    k = root_key(path)
    return any(k == rk or k.startswith(rk + "\\") for rk in map(root_key, roots))


class CatalogManager:
    def __init__(self, cfg, bus):
        self.cfg, self.bus = cfg, bus
        self._lock = threading.RLock()
        self._index: Optional[CatalogIndex] = None
        self._proc: Optional[subprocess.Popen] = None
        self._started = False  # chỉ app thật mới gọi start(); test / import thì không sinh tiến trình
        self._sent: Optional[dict] = None
        self._status: dict = {}
        self._fails = 0
        self._stop = threading.Event()
        self._dirty = threading.Event()
        self._refresher: Optional[threading.Thread] = None
        self.error = ""

    # ------------------------------------------------------------ vòng đời
    def settings(self) -> dict:
        c = self.cfg
        return {"roots": self._tops(), "groups": c.catalog_groups, "custom_exts": c.catalog_custom_exts,
                "excludes": c.catalog_excludes,
                "workers": c.catalog_workers, "reconcile_hours": c.catalog_reconcile_hours}

    def _tops(self) -> List[str]:
        return top_roots(self.cfg.catalog_roots, Excluder(self.cfg.catalog_excludes))

    def start(self) -> None:
        with self._lock:
            if self._started or self._stop.is_set():
                return
            self._started = True
            self._refresher = threading.Thread(target=self._refresh_loop, daemon=True, name="catalog-refresh")
            self._refresher.start()
        self._dirty.set()
        self.sync()

    def sync(self) -> None:
        """Đưa cấu hình hiện tại tới tiến trình con; chạy / dừng nó khi cần."""
        with self._lock:
            if not self._started or self._stop.is_set():
                return
            want = self.settings()
            alive = self._proc is not None and self._proc.poll() is None
            if not self.cfg.catalog_enabled:
                if alive:
                    self._halt()
                return
            if alive:
                if want != self._sent:
                    self._send({"cmd": "config", **want})
                    self._sent = want
                return
            if not want["roots"] and not catalog_db_path().exists():
                return
            self._spawn(want)

    def _spawn(self, want: dict) -> None:
        try:
            # Cấu hình đi qua stdin: danh sách bỏ qua có thể dài quá mức cho phép của dòng lệnh.
            proc = spawn("catalog", ["--stdin-config"], stdin=True)
        except OSError as e:
            self.error = f"Không chạy được tiến trình danh mục: {e}"
            self.bus.log(f"⚠ {self.error}")
            return
        self._proc, self._sent = proc, want
        self._send(want)
        threading.Thread(target=self._pump, args=(proc,), daemon=True, name="catalog-pump").start()

    def _send(self, cmd) -> None:
        p = self._proc
        if p is None or p.stdin is None:
            return
        line = cmd if isinstance(cmd, str) else json.dumps(cmd, ensure_ascii=False)
        try:
            p.stdin.write(line.encode("utf-8") + b"\n")
            p.stdin.flush()
        except (OSError, ValueError):
            pass

    def _halt(self, timeout: float = 10.0) -> None:
        with self._lock:
            p, self._proc, self._sent, self._status = self._proc, None, None, {}
        if p is None or p.poll() is not None:
            return
        try:
            p.stdin.write(b"STOP\n")
            p.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            p.wait(timeout)
        except subprocess.TimeoutExpired:
            terminate_tree(p, timeout=3)  # WAL chịu được việc bị tắt ngang

    def stop(self) -> None:
        self._stop.set()
        self._dirty.set()
        self._halt()
        with self._lock:
            ix, self._index = self._index, None
        if ix:
            ix.close()

    def rescan(self, root: str = "") -> None:
        self._send({"cmd": "rescan", **({"root": root} if root else {})})

    def touched(self, paths: List[str]) -> None:
        """App vừa tự đổi các đường dẫn này: đọc lại thư mục chứa chúng ngay, khỏi chờ hệ điều hành báo."""
        self._send({"cmd": "touch", "paths": paths})

    def _pump(self, proc: subprocess.Popen) -> None:
        t0 = time.monotonic()
        try:
            for raw in iter(proc.stdout.readline, b""):
                line = raw.decode("utf-8", errors="replace").rstrip()
                if line.startswith("@@"):
                    ev, _, data = line[2:].partition(" ")
                    try:
                        self._event(proc, ev, json.loads(data or "{}"))
                    except ValueError:
                        continue
                elif line:
                    self.bus.log(line)
        except (OSError, ValueError):
            pass
        rc = proc.wait()
        with self._lock:
            if self._proc is not proc:  # đã chủ động dừng hoặc thay bằng tiến trình mới
                return
            self._proc, self._sent, self._status = None, None, {}
            if self._stop.is_set():
                return
            self._fails = 1 if time.monotonic() - t0 > 300 else self._fails + 1
            wait, before = RESTART_SECONDS[min(self._fails, len(RESTART_SECONDS)) - 1], self.error
            if rc == EXIT_BUSY:
                self.error = "Một cửa sổ khác của app đang giữ danh mục tệp."
                wait = 30
            elif rc == EXIT_CORRUPT:
                self.error = "Danh mục tệp bị hỏng, đang tạo lại."
                self._drop_db()
            else:
                self.error = f"Tiến trình danh mục dừng bất thường (mã {rc})."
        if self.error != before:
            self.bus.log(f"⚠ {self.error} Thử lại sau {wait} giây.")
        self.bus.publish("catalog_status", self.payload())
        if not self._stop.wait(wait):
            self.sync()

    def _drop_db(self) -> None:
        """Kho chỉ là bản chép tên tệp, xoá đi thì lần quét sau dựng lại đủ."""
        ix, self._index = self._index, None
        if ix:
            ix.close()
        db = catalog_db_path()
        for f in (f"{db}", f"{db}-wal", f"{db}-shm", str(db.with_suffix(".snap"))):
            try:
                os.remove(f)
            except OSError:
                pass

    def _event(self, proc, ev: str, data: dict) -> None:
        with self._lock:
            if self._proc is not proc:
                return
            if ev == "CATALOG":
                self._status = data
                self.error = ""
        if ev == "CATALOG":
            self.bus.publish("catalog_status", self.payload())
        elif ev == "CATALOG_CHANGED":
            self._dirty.set()

    def _refresh_loop(self) -> None:
        while not self._stop.is_set():
            # Hết giờ mà không ai báo thì vẫn ngó một lần: có thể cửa sổ khác đang ghi kho.
            self._dirty.wait(30.0)
            self._dirty.clear()
            if self._stop.is_set():
                return
            ix = self.index()
            t0 = time.monotonic()
            try:
                changed = ix is not None and ix.refresh()
            except Exception as e:  # kho đang được tạo lại
                self.bus.log(f"Chưa nạp được danh mục tệp: {e}")
                changed = False
            if changed:
                self.bus.publish("catalog_changed", {})
            # Đang quét lượt đầu thì tin báo đến liên tục: nghỉ theo thời gian vừa nạp để dành CPU cho việc tìm.
            self._stop.wait(min(20.0, max(0.3, (time.monotonic() - t0) * 4)))

    # ------------------------------------------------------------ đọc
    def index(self) -> Optional[CatalogIndex]:
        with self._lock:
            if self._stop.is_set():
                return None
            if self._index is None:
                self._index = CatalogIndex(catalog_db_path())
            return self._index

    def payload(self) -> dict:
        c = self.cfg
        with self._lock:
            st, ix = self._status, self._index
        on = set(c.catalog_groups)
        counts = ix.group_counts() if ix else {}
        skipped: Dict[str, int] = {}
        for r in st.get("roots", []):
            for g, n in (r.get("skipped") or {}).items():
                skipped[g] = skipped.get(g, 0) + int(n)
        return {
            "enabled": c.catalog_enabled, "running": bool(st), "error": self.error,
            "groups": [{"id": g.id, "name": g.name, "on": g.id in on, "default": g.default, "exts": list(g.exts),
                        "count": counts.get(g.id, 0) if g.id in on else skipped.get(g.id) or counts.get(g.id, 0)} for g in GROUPS],
            "custom_exts": c.catalog_custom_exts, "roots": st.get("roots", []), "scan": st.get("scan"),
            "root_count": len(self._tops()), "excludes": c.catalog_excludes,
        }

    def search(self, q: str, sort: str, desc: bool, limit: int, offset: int, scope: str, mixed: bool = False) -> dict:
        ix = self.index()
        if ix is None or not self.cfg.catalog_enabled:
            return {"items": [], "total": 0, "folder_total": 0, "words": [], "folders": False}
        r = ix.search(q, self.cfg.catalog_groups, self.cfg.catalog_custom_exts, sort, desc, limit, offset, scope, mixed)
        for i in r["items"]:
            i["blocked"] = i["group"] != "folder" and is_blocked_open(i["name"])
        return r

    def siblings(self, path: str, folder: str, recursive: bool) -> Optional[dict]:
        folder = folder or os.path.dirname(path)
        if not folder:
            return None
        folder = os.path.normpath(folder)
        c = self.cfg
        ix = self.index() if c.catalog_enabled else None
        res = ix.siblings(folder, c.catalog_groups, c.catalog_custom_exts, recursive, path) if ix else None
        if res is None:
            res = self._live_siblings(path, folder) if inside(folder, c.all_roots) else None
        for g in (res or {}).get("groups", []):
            for i in g["items"]:
                i["blocked"] = is_blocked_open(i["name"])
        return res

    def _live_siblings(self, path: str, folder: str) -> Optional[dict]:
        """Thư mục chưa có trong danh mục (đang quét dở, nguồn chỉ dùng cho ảnh): đọc thẳng một thư mục."""
        cls = Classifier(self.cfg.catalog_groups, self.cfg.catalog_custom_exts)
        try:
            lst = list_dir(folder, cls)
        except OSError:
            return None
        root = max((r for r in self.cfg.all_roots if inside(folder, [r])), key=len)
        rel = os.path.normpath(folder)[len(os.path.normpath(root).rstrip("\\")):].strip("\\")
        me, by = os.path.normcase(os.path.basename(path)), {}
        for n, (ext, grp, size, mtime) in lst.files.items():
            if os.path.normcase(n) != me:
                by.setdefault(grp, []).append({"name": n, "ext": ext, "group": grp, "size": size, "mtime": mtime,
                                               "folder": folder, "path": os.path.join(folder, n), "root": root, "rel": rel})
        groups = [{"id": g.id, "name": g.name, "count": len(by[g.id]),
                   "items": sorted(by[g.id], key=lambda i: fold(i["name"]))[:50]} for g in GROUPS if g.id in by]
        return {"folder": folder, "crumbs": crumbs(root, rel), "groups": groups,
                "count": sum(g["count"] for g in groups), "source": "live"}

    def known_file(self, path: str) -> bool:
        """True chỉ khi chắc chắn tệp còn đó: nguồn đang được theo dõi và danh mục có tệp này."""
        with self._lock:
            ix = self._index
            roots = self._status.get("roots", [])
            # Đang quét thì thay đổi có thể đang xếp hàng chờ: khi đó hỏi thẳng đĩa cho chắc.
            busy = any(r.get("state") == "scanning" for r in roots)
            live = [r["path"] for r in roots if r.get("state") == "watching" and r.get("last_full") and not busy]
        try:
            return bool(ix and ix.ready() and inside(path, live) and ix.has_file(path))
        except Exception:
            return False

    def busy(self) -> bool:
        """Đang quét, hoặc chưa có tin gì từ tiến trình danh mục."""
        with self._lock:
            roots = self._status.get("roots")
        return not roots or any(r.get("state") in ("scanning", "starting") for r in roots)

    def marks(self) -> Optional[dict]:
        """Danh mục đang tới đâu; dùng với ``images_since``."""
        ix = self.index()
        return ix.marks() if ix and self.cfg.catalog_enabled else None

    def images_since(self, root: str, marks: dict) -> int:
        """Số ảnh được thêm hoặc sửa trong ``root`` kể từ mốc ``marks``."""
        ix = self.index()
        return ix.count_since(root, marks, [e[1:] for e in sorted(ALLOWED_EXTS)]) if ix else 0

    def op_refusal(self, paths: List[str]) -> str:
        """Lý do không được đổi tên / xoá / chép các mục này từ app; rỗng nếu được."""
        roots = {root_key(r) for r in self.cfg.all_roots}
        for p in paths:
            if is_cloud(p) or not os.path.isabs(p) or ":" in p[2:] or p.startswith(("\\\\?\\", "\\\\.\\")):
                return "Đường dẫn không hợp lệ."
            if root_key(p) in roots:
                return "Đây là thư mục gốc của một nguồn. Hãy làm việc này trong Explorer."
            if not inside(p, self.cfg.all_roots):
                return "Tệp nằm ngoài các nguồn đã thêm."
        return ""

    def open_refusal(self, path: str) -> str:
        """Lý do không được mở tệp này từ app; rỗng nếu được."""
        if not path or is_cloud(path):
            return ""
        p = os.path.normpath(path)
        name = re.split(r"[\\/]", p)[-1]
        if is_blocked_open(p) or ":" in name:
            return "Tệp chạy được hoặc lối tắt: chỉ mở thư mục, không mở thẳng từ app."
        if is_odd(p):
            return "Tên kết thúc bằng dấu chấm hoặc khoảng trắng nên Windows dễ mở nhầm tệp khác. Hãy đổi tên trước."
        if os.path.isdir(long_path(p)):
            return "Đây là thư mục. Hãy dùng “Mở thư mục”."
        # Ảnh có thể đến từ index cũ của nguồn đã gỡ, nên không đòi nằm trong nguồn.
        if os.path.splitext(name.rstrip(". "))[1].lower() in ALLOWED_EXTS or inside(p, self.cfg.all_roots):
            return ""
        return "Tệp nằm ngoài các nguồn đã thêm."
