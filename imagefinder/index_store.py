"""Lưu trữ index (FAISS + metadata JSONL) an toàn khi mất điện / bị kill.

Định dạng trên đĩa (tương thích index cũ)::

    <index>/global/index.faiss     IndexFlatIP, vector đã chuẩn hoá L2
    <index>/global/paths.jsonl     1 dòng / vector: {"path","drive","phash","mtime","size"}
    <index>/global/hashes.jsonl    (cũ) phash theo dòng — chỉ đọc, được gộp vào paths.jsonl
    <index>/objects/index.faiss
    <index>/objects/objects.jsonl  1 dòng / vector: {"path","box","label","conf","drive","mtime","size"}
    <index>/objects/processed.jsonl ảnh đã chạy YOLO (kể cả ảnh không có vật thể)
    <index>/*/meta.json            {"version","mode","count","model","pretrained","dim"}

Giao thức ghi (commit) — dòng thứ i của JSONL luôn ứng với vector id i:

1. Thêm vector vào index trong RAM, ghi ra ``index.faiss.tmp`` (fsync).
2. Append các dòng metadata mới vào JSONL (fsync).
3. ``os.replace(index.faiss.tmp, index.faiss)``.

Nếu tiến trình chết giữa chừng, lúc mở lại chỉ có thể xảy ra "JSONL dài hơn
index" → cắt đuôi JSONL (ảnh đó sẽ được index lại). Các thao tác ghi lại toàn
bộ (xoá ảnh đã xoá/đổi) dùng journal ``rewrite.pending`` để luôn roll-forward
được. Chunk ``index_chunk_*.faiss`` của bản cũ cũng được tự động gộp.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence

import numpy as np

try:
    import faiss
except ImportError as e:  # pragma: no cover
    raise SystemExit(f"Thiếu thư viện FAISS (pip install faiss-cpu): {e}") from e

from .config import DEFAULT_CLIP_MODEL, DEFAULT_CLIP_PRETRAINED
from .drives import canonical_drive
from .imaging import path_key

FORMAT_VERSION = 2
JOURNAL = "rewrite.pending"

Log = Callable[[str], None]


def _noop(_msg: str) -> None:
    pass


# ---------------------------------------------------------------------------
# File helpers
# ---------------------------------------------------------------------------
def _fsync_file(f) -> None:
    f.flush()
    try:
        os.fsync(f.fileno())
    except OSError:
        pass


def replace_retry(src: Path, dst: Path, attempts: int = 20, delay: float = 0.1) -> None:
    """os.replace có thử lại — trên Windows file đích có thể đang bị process
    khác (Web UI, antivirus) mở trong chốc lát."""
    for i in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(delay * (1 + i))


def write_index_file(index, dst: Path) -> None:
    tmp = dst.with_name(dst.name + ".tmp")
    faiss.write_index(index, str(tmp))
    with open(tmp, "rb+") as f:
        _fsync_file(f)
    replace_retry(tmp, dst)


def write_jsonl(dst: Path, records: Iterable[dict]) -> None:
    tmp = dst.with_name(dst.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
        _fsync_file(f)
    replace_retry(tmp, dst)


def read_jsonl(p: Path, keep_invalid: bool = True) -> List[Optional[dict]]:
    """Đọc JSONL. Dòng hỏng ở giữa -> None (giữ đúng vị trí). Dòng cuối bị
    ghi dở (không có '\\n') và hỏng -> bỏ."""
    out: List[Optional[dict]] = []
    if not p.exists():
        # Cầu tương thích v3: đọc gộp từ shards khi caller trỏ tới đường dẫn v2 cũ.
        if p.parent.name in ("global", "objects"):
            from .shard_store import is_v3_index, load_merged_v3_mode

            root = p.parent.parent
            if is_v3_index(root):
                if p.name == "processed.jsonl" and p.parent.name == "objects":
                    return list(load_merged_v3_mode(root, "objects", only_online=False)[3])
                if p.name in ("paths.jsonl", "objects.jsonl"):
                    return list(load_merged_v3_mode(root, p.parent.name, only_online=False)[1])
        return out
    with open(p, "r", encoding="utf-8", errors="replace", newline="") as f:
        lines = f.read().split("\n")
    last = len(lines) - 1
    for i, line in enumerate(lines):
        s = line.strip()
        if not s:
            continue
        try:
            rec = json.loads(s)
        except ValueError:
            if i == last:  # dòng cuối ghi dở
                continue
            if keep_invalid:
                out.append(None)
            continue
        if isinstance(rec, str):  # định dạng rất cũ: chỉ có path
            rec = {"path": rec}
        if not isinstance(rec, dict):
            rec = None
        out.append(rec)
    return out


def read_json(p: Path) -> dict:
    try:
        with open(p, "r", encoding="utf-8") as f:
            v = json.load(f)
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


class IndexLockedError(RuntimeError):
    pass


class IndexLock:
    """Khoá tiến trình ghi index trên <index_root>/.imagefinder.lock (non-blocking)."""

    def __init__(self, index_root: Path):
        self.root = Path(index_root)
        self.path = self.root / ".imagefinder.lock"
        self._fh = None

    def acquire(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+", encoding="utf-8")
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                if os.path.getsize(self.path) == 0:
                    fh.write("1")
                    fh.flush()
                fh.seek(0)
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError as e:
                    raise IndexLockedError(
                        f"Index tại {self.root} đang được tiến trình khác cập nhật/sửa."
                    ) from e
            else:
                import fcntl
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as e:
                    raise IndexLockedError(
                        f"Index tại {self.root} đang được tiến trình khác cập nhật/sửa."
                    ) from e
            self._fh = fh
        except BaseException:
            try:
                fh.close()
            except OSError:
                pass
            raise

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                self._fh.seek(0)
                try:
                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                import fcntl
                try:
                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None

    def __enter__(self) -> "IndexLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


def _truncate_index(index, n: int) -> None:
    if index.ntotal > n:
        index.remove_ids(faiss.IDSelectorRange(n, index.ntotal))


def _chunk_id(p: Path) -> int:
    try:
        return int(p.stem.split("_")[-1])
    except ValueError:
        return 1 << 30


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------
class VectorStore:
    """Một thư mục index (global hoặc objects)."""

    def __init__(self, folder: Path, meta_name: str, mode: str, log: Log = _noop):
        self.dir = Path(folder)
        self.meta_name = meta_name
        self.mode = mode
        self.log = log
        self.index = None
        self.records: List[Optional[dict]] = []
        self.meta: dict = {}
        self._pending_vecs: List[np.ndarray] = []
        self._pending_recs: List[dict] = []
        self.repaired = False

    # ---------------- paths ----------------
    @property
    def index_path(self) -> Path:
        return self.dir / "index.faiss"

    @property
    def records_path(self) -> Path:
        return self.dir / self.meta_name

    @property
    def meta_path(self) -> Path:
        return self.dir / "meta.json"

    @property
    def legacy_hashes_path(self) -> Path:
        return self.dir / "hashes.jsonl"

    def exists(self) -> bool:
        if self.index_path.exists():
            return True
        if self.dir.name in ("global", "objects"):
            from .shard_store import is_v3_index, shard_dirs

            root = self.dir.parent
            if is_v3_index(root):
                for sd in shard_dirs(root):
                    md = sd / self.dir.name
                    if md.is_dir() and any(md.glob("seg_*.meta.json")):
                        return True
        return False

    # ---------------- open ----------------
    def open(self, writable: bool) -> "VectorStore":
        """Nạp index. writable=True: sửa lỗi trên đĩa (chỉ tiến trình indexer)."""
        if not writable and not self.index_path.exists() and self.dir.name in ("global", "objects"):
            from .shard_store import is_v3_index, load_merged_v3_mode

            root = self.dir.parent
            if is_v3_index(root):
                idx, recs, meta, _ = load_merged_v3_mode(root, self.dir.name, only_online=False)
                self.index = idx
                self.records = recs
                self.meta = meta
                return self

        if writable:
            self.dir.mkdir(parents=True, exist_ok=True)
            self._finish_journal()
            self._cleanup_tmp()
            self._merge_legacy_chunks()

        self.meta = read_json(self.meta_path)
        # Đọc index TRƯỚC rồi mới đọc JSONL: index luôn được thay sau khi JSONL
        # đã append, nên JSONL đọc sau không bao giờ ngắn hơn index.
        self.index = faiss.read_index(str(self.index_path)) if self.index_path.exists() else None
        self.records = read_jsonl(self.records_path)
        self._attach_legacy_hashes()

        n_idx = self.index.ntotal if self.index is not None else 0
        n_rec = len(self.records)
        if n_idx != n_rec:
            n = min(n_idx, n_rec)
            self.log(f"Index {self.dir.name}: lệch {n_idx} vector / {n_rec} dòng -> cắt về {n}")
            if self.index is not None:
                _truncate_index(self.index, n)
            del self.records[n:]
            self.repaired = True
            if writable:
                self._rewrite_all()
        return self

    def _attach_legacy_hashes(self) -> None:
        p = self.legacy_hashes_path
        if not p.exists() or not self.records:
            return
        if all(r is None or "phash" in r for r in self.records):
            return
        hashes = read_jsonl(p)
        for i, r in enumerate(self.records):
            if r is not None and "phash" not in r:
                h = hashes[i] if i < len(hashes) else None
                r["phash"] = (h or {}).get("phash", "") if isinstance(h, dict) else ""

    def _cleanup_tmp(self) -> None:
        for p in self.dir.glob("*.tmp"):
            try:
                p.unlink()
            except OSError:
                pass

    def _merge_legacy_chunks(self) -> None:
        """Gộp index_chunk_*.faiss do bản cũ bỏ lại khi bị dừng/crash."""
        chunks = sorted(self.dir.glob("index_chunk_*.faiss"), key=_chunk_id)
        if not chunks:
            return
        base = faiss.read_index(str(self.index_path)) if self.index_path.exists() else None
        added = 0
        for c in chunks:
            try:
                ci = faiss.read_index(str(c))
            except Exception as e:
                self.log(f"Bỏ qua chunk hỏng {c.name}: {e}")
                continue
            if ci.ntotal == 0:
                continue
            vecs = ci.reconstruct_n(0, ci.ntotal)
            if base is None:
                base = faiss.IndexFlatIP(vecs.shape[1])
            base.add(vecs)
            added += ci.ntotal
        if base is not None and added:
            write_index_file(base, self.index_path)
            self.log(f"Đã gộp {added} vector từ {len(chunks)} chunk cũ vào {self.dir.name}")
        for c in chunks:
            try:
                c.unlink()
            except OSError:
                pass

    # ---------------- journal ----------------
    def _finish_journal(self) -> None:
        j = self.dir / JOURNAL
        if not j.exists():
            return
        for name in read_json(j).get("files", []):
            tmp = self.dir / (name + ".new")
            if tmp.exists():
                replace_retry(tmp, self.dir / name)
        j.unlink()
        self.log(f"Đã hoàn tất thao tác ghi dở trong {self.dir.name}")

    def _rewrite_all(self, extra_files: Optional[Dict[str, List[dict]]] = None) -> None:
        """Ghi lại toàn bộ index + JSONL một cách nguyên tử (journal)."""
        self.dir.mkdir(parents=True, exist_ok=True)
        staged = {}
        idx_new = self.dir / "index.faiss.new"
        index = self.index if self.index is not None else None
        if index is not None:
            faiss.write_index(index, str(idx_new))
            with open(idx_new, "rb+") as f:
                _fsync_file(f)
            staged["index.faiss"] = idx_new
        rec_new = self.dir / (self.meta_name + ".new")
        with open(rec_new, "w", encoding="utf-8", newline="\n") as f:
            for r in self.records:
                f.write(json.dumps(r if r is not None else {"path": None}, ensure_ascii=False) + "\n")
            _fsync_file(f)
        staged[self.meta_name] = rec_new
        for name, recs in (extra_files or {}).items():
            p = self.dir / (name + ".new")
            with open(p, "w", encoding="utf-8", newline="\n") as f:
                for r in recs:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
                _fsync_file(f)
            staged[name] = p
        j = self.dir / JOURNAL
        with open(j, "w", encoding="utf-8") as f:
            json.dump({"files": list(staged)}, f)
            _fsync_file(f)
        for name, p in staged.items():
            replace_retry(p, self.dir / name)
        j.unlink()
        # phash đã nằm trong JSONL; hashes.jsonl cũ không còn cần.
        if self.legacy_hashes_path.exists():
            try:
                self.legacy_hashes_path.unlink()
            except OSError:
                pass
        self._write_meta()

    # ---------------- info ----------------
    @property
    def count(self) -> int:
        return len(self.records)

    @property
    def dim(self) -> Optional[int]:
        return self.index.d if self.index is not None else None

    def check_model(self, model: str, pretrained: str) -> Optional[str]:
        """Trả về thông báo lỗi nếu index được tạo bằng model khác."""
        if not self.count:
            return None
        return model_mismatch(self.meta, self.dir, model, pretrained)

    def set_model(self, model: str, pretrained: str) -> None:
        self.meta["model"] = model
        self.meta["pretrained"] = pretrained

    def _write_meta(self) -> None:
        self.meta.update({
            "version": FORMAT_VERSION,
            "mode": self.mode,
            "count": self.count,
            "dim": self.dim,
            "updated": int(time.time()),
        })
        tmp = self.meta_path.with_name("meta.json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.meta, f, ensure_ascii=False, indent=2)
        replace_retry(tmp, self.meta_path)

    # ---------------- write ----------------
    def add(self, vecs: np.ndarray, recs: Sequence[dict]) -> None:
        vecs = np.ascontiguousarray(vecs, dtype="float32")
        if len(vecs) != len(recs):
            raise ValueError("Số vector và số metadata không khớp")
        if len(recs):
            self._pending_vecs.append(vecs)
            self._pending_recs.extend(recs)

    @property
    def pending(self) -> int:
        return len(self._pending_recs)

    def commit(self, extra_append: Optional[Dict[str, List[dict]]] = None) -> int:
        extra_append = extra_append or {}
        if not self._pending_recs and not any(extra_append.values()):
            return 0
        self.dir.mkdir(parents=True, exist_ok=True)
        n = len(self._pending_recs)
        if n:
            vecs = np.concatenate(self._pending_vecs, axis=0)
            if self.index is None:
                self.index = faiss.IndexFlatIP(vecs.shape[1])
            elif self.index.d != vecs.shape[1]:
                raise ValueError(f"Kích thước vector {vecs.shape[1]} khác index ({self.index.d})")
            self.index.add(vecs)
            tmp = self.index_path.with_name("index.faiss.tmp")
            faiss.write_index(self.index, str(tmp))
            with open(tmp, "rb+") as f:
                _fsync_file(f)
            with open(self.records_path, "a", encoding="utf-8", newline="\n") as f:
                for r in self._pending_recs:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
                _fsync_file(f)
        for name, recs in extra_append.items():
            if not recs:
                continue
            with open(self.dir / name, "a", encoding="utf-8", newline="\n") as f:
                for r in recs:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
                _fsync_file(f)
        if n:
            replace_retry(tmp, self.index_path)
            self.records.extend(self._pending_recs)
            self._pending_vecs.clear()
            self._pending_recs.clear()
            self._write_meta()
        return n

    def remove_where(self, pred: Callable[[Optional[dict]], bool],
                     extra_files: Optional[Dict[str, List[dict]]] = None) -> int:
        """Xoá các vector có metadata thoả pred (bao gồm dòng hỏng = None)."""
        return self.remove_ids([i for i, r in enumerate(self.records) if pred(r)], extra_files)

    def remove_ids(self, ids: Sequence[int],
                   extra_files: Optional[Dict[str, List[dict]]] = None) -> int:
        if self._pending_recs:
            raise RuntimeError("commit() trước khi xoá")
        ids = sorted(set(int(i) for i in ids))
        if not ids and not extra_files:
            return 0
        if ids:
            if self.index is not None:
                self.index.remove_ids(faiss.IDSelectorBatch(np.asarray(ids, dtype="int64")))
            drop = set(ids)
            self.records = [r for i, r in enumerate(self.records) if i not in drop]
        self._rewrite_all(extra_files)
        return len(ids)

    def ensure_rewritten(self) -> None:
        """Chuyển index cũ sang định dạng mới (phash nội tuyến, meta đầy đủ)."""
        if self.legacy_hashes_path.exists() or self.meta.get("version") != FORMAT_VERSION:
            if self.records or self.index is not None:
                self._rewrite_all()


def index_model(meta: dict) -> tuple:
    """(model, pretrained) ghi trong meta.json; index cũ không ghi -> ViT-B-32/laion2b."""
    m = meta.get("model")
    if m is None:
        return DEFAULT_CLIP_MODEL, DEFAULT_CLIP_PRETRAINED
    return m, meta.get("pretrained")


def model_mismatch(meta: dict, folder, model: str, pretrained: str) -> Optional[str]:
    """Thông báo lỗi nếu index (theo meta.json) được tạo bằng model khác."""
    m, p = index_model(meta)
    if (m, p) != (model, pretrained):
        return (f"Index {folder} được tạo bằng model {m}/{p}, khác model hiện tại "
                f"{model}/{pretrained}. Hãy chọn thư mục index khác hoặc tạo lại index.")
    return None


def valid(rec: Optional[dict]) -> bool:
    return bool(rec) and bool(rec.get("path"))


def record_drive(rec: dict) -> str:
    return canonical_drive(rec.get("drive") or rec.get("path"))


def record_key(rec: dict) -> str:
    return path_key(rec["path"])


def open_global(index_root: Path, writable: bool, log: Log = _noop) -> VectorStore:
    return VectorStore(Path(index_root) / "global", "paths.jsonl", "global", log).open(writable)


def open_objects(index_root: Path, writable: bool, log: Log = _noop) -> VectorStore:
    return VectorStore(Path(index_root) / "objects", "objects.jsonl", "objects", log).open(writable)
