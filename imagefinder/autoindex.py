"""Tự phân tích ảnh mới: danh mục tệp thấy ảnh mới hoặc ảnh vừa sửa thì chạy cập nhật index.

Chỉ áp dụng cho nguồn đã được index trọn vẹn ít nhất một lần, với đúng thư mục index và model đang
dùng. Lần đầu có thể mất nhiều giờ nên luôn do người dùng bấm.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from typing import Dict, List, Optional

from .imaging import path_key

POLL_SECONDS = 15.0
QUIET_SECONDS = 40.0  # chờ yên: đang chép dở cả loạt ảnh thì đợi chép xong
MAX_WAIT_SECONDS = 900.0  # nhưng ảnh mới đến liên tục thì cũng không chờ quá lâu
MIN_GAP_SECONDS = 300.0  # hai lượt tự chạy cách nhau ít nhất chừng này
FAILED_GAP_SECONDS = 1800.0
STOPPED_GAP_SECONDS = 3600.0  # người dùng vừa bấm Dừng thì không chạy lại ngay


class AutoIndexer:
    """``state``: AppState (cfg, bus, jobs, catalog)."""

    def __init__(self, state):
        self.state = state
        self._halt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.RLock()
        self._done: Optional[Dict[str, dict]] = None  # nguồn -> {"marks", "ctx"}; bản trong RAM là chính
        self._started_marks: Optional[dict] = None
        self._not_before = 0.0
        self._marks: Optional[dict] = None
        self._todo: Dict[str, int] = {}
        self._changed_at = self._first_at = 0.0

    # ------------------------------------------------------------ mốc đã index
    @property
    def _file(self):
        from .catalog import catalog_db_path

        return catalog_db_path().parent / "indexed.json"

    def _context(self) -> str:
        """Đổi một trong các thứ này thì lượt kế tiếp là index lại từ đầu, phải để người dùng bấm."""
        c = self.state.cfg
        parts = [os.path.normcase(os.path.normpath(c.index_directory)), c.clip_model, c.clip_pretrained, c.scan_mode,
                 c.yolo_model if c.scan_mode != "global" else ""]
        return hashlib.sha1(json.dumps(parts).encode()).hexdigest()[:16]

    def _known(self) -> Dict[str, dict]:
        with self._lock:
            if self._done is None:
                try:
                    d = json.loads(self._file.read_text(encoding="utf-8")).get("roots")
                    self._done = {k: v for k, v in d.items() if isinstance(v, dict) and isinstance(v.get("marks"), dict)}
                except (OSError, ValueError, AttributeError):
                    self._done = {}
            return self._done

    def _save(self) -> None:
        try:
            tmp = self._file.with_suffix(".tmp")
            tmp.write_text(json.dumps({"roots": self._known()}, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self._file)
        except OSError as e:
            self.state.bus.log(f"Không ghi được mốc index: {e}")

    def forget(self) -> None:
        """Index vừa bị xoá bớt: chờ người dùng bấm index lại rồi mới tự chạy tiếp."""
        with self._lock:
            self._done = {}
            self._marks = None
            self._save()

    def index_started(self, roots) -> None:
        """Ghi lại danh mục đang tới đâu, trước khi indexer liệt kê thư mục."""
        m = self.state.catalog.marks()
        self._started_marks = {"marks": m, "ctx": self._context()} if m else None

    def index_finished(self, ok: bool, stopped: bool, done_roots: Optional[List[str]] = None) -> None:
        """``done_roots``: các nguồn indexer báo đã làm trọn vẹn (đọc được hết, không ảnh nào còn nợ)."""
        s, self._started_marks = self._started_marks, None
        done = list(done_roots or [])
        gap = STOPPED_GAP_SECONDS if stopped else (MIN_GAP_SECONDS if ok and done else FAILED_GAP_SECONDS)
        self._not_before = time.monotonic() + gap
        self._marks, self._todo = None, {}  # tính lại số ảnh còn nợ ở nhịp sau
        if not s or not done:
            return
        with self._lock:
            d = self._known()
            for r in done:
                d[path_key(r)] = s
            keep = {path_key(r) for r in self.state.cfg.image_roots}
            self._done = {k: v for k, v in d.items() if k in keep}
            self._save()

    # ------------------------------------------------------------ vòng theo dõi
    def start(self) -> None:
        if self._thread is None and not self._halt.is_set():
            self._thread = threading.Thread(target=self._loop, daemon=True, name="auto-index")
            self._thread.start()

    def stop(self) -> None:
        self._halt.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(5)

    def _loop(self) -> None:
        while not self._halt.wait(POLL_SECONDS):
            try:
                self.check()
            except Exception as e:  # không để một lỗi lạ làm chết vòng theo dõi
                self.state.bus.log(f"Tự cập nhật ảnh mới gặp lỗi: {type(e).__name__}: {e}")
                self._not_before = time.monotonic() + FAILED_GAP_SECONDS

    def pending(self) -> Dict[str, int]:
        """{nguồn: số ảnh mới hoặc vừa sửa}, chỉ tính nguồn đã từng được index trọn vẹn."""
        done, ctx = self._known(), self._context()
        out = {}
        for r in self.state.cfg.image_roots:
            m = done.get(path_key(r))
            if m and m.get("ctx") == ctx and r in self.state.cfg.catalog_roots:
                n = self.state.catalog.images_since(r, m["marks"])
                if n:
                    out[r] = n
        return out

    def check(self) -> bool:
        """Một nhịp kiểm tra; True nếu vừa cho chạy index."""
        st = self.state
        if self._halt.is_set() or not st.cfg.get_startup("auto_index_new") or not st.cfg.catalog_enabled:
            return False
        now = time.monotonic()
        jobs = st.jobs.snapshot()
        if now < self._not_before or jobs["index"]["running"] or jobs["doctor"]["running"] or st.catalog.busy():
            return False
        marks = st.catalog.marks()
        if marks is None:
            return False
        key = {**marks, "ctx": self._context()}
        if key != self._marks:  # chỉ tính lại khi danh mục có đổi
            self._marks, todo = key, self.pending()
            if todo != self._todo:  # chỉ ảnh mới tính; người khác lưu Excel liên tục thì không sao
                if not self._todo:
                    self._first_at = now
                self._todo, self._changed_at = todo, now
        if not self._todo:
            return False
        if now - self._changed_at < QUIET_SECONDS and now - self._first_at < MAX_WAIT_SECONDS:
            return False
        roots = list(self._todo)
        # Nguồn con nằm trong nguồn cần chạy phải đi cùng, nếu không ảnh của nó bị chép sang nguồn cha.
        for r in st.cfg.image_roots:
            if r not in roots and any(path_key(r).startswith(path_key(p).rstrip("\\/") + os.sep) for p in self._todo):
                roots.append(r)
        n = sum(self._todo.values())
        if self._halt.is_set():
            return False
        try:
            st.jobs.start_index(st.cfg, prune=True, roots=roots, background=True)
        except Exception as e:
            if getattr(e, "status_code", None) == 409:  # người dùng vừa bấm index đúng lúc này
                return False
            raise
        st.bus.log(f"Có {n} ảnh mới hoặc vừa sửa, tự cập nhật index.")
        self._todo = {}
        return True
