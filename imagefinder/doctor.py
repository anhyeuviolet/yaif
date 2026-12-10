"""Kiểm tra / sửa index — thay cho validate_index, check_alignment,
repair_alignment, migrate_drive_info, fix_object_boundaries, fix_index.bat,
Fix-ImageFinder.bat.

    imagefinder doctor check   --index <dir>
    imagefinder doctor repair  --index <dir> [--prune-missing]
    imagefinder doctor verify  --index <dir> [--fix] [--device cpu]
    imagefinder doctor import  --from <thư mục bản portable cũ> [--copy] [--index <đích>]
    imagefinder doctor remap   --index <dir> --from Z:\\Anh --to \\\\nas\\photos\\Anh

* ``repair`` sao lưu vào ``<index>/backups/<thời-gian>/`` rồi: gộp chunk cũ, cắt
  phần lệch giữa vector và metadata, gỡ dòng hỏng / trùng, chuẩn hoá lại trường
  ``drive``, (tuỳ chọn) gỡ ảnh không còn tồn tại.
* ``import`` nhập cài đặt + index từ bản portable cũ (dùng tại chỗ hoặc ``--copy``
  sang thư mục index của user), rồi chạy ``check``.
* ``remap`` đổi tiền tố đường dẫn trong index (ví dụ ổ map ``Z:`` -> UNC gốc) để
  không phải index lại; bản ghi trùng sau khi đổi bị gỡ.
* ``verify`` tính lại embedding cho một số ảnh mẫu để phát hiện index bị lệch
  nội dung (lỗi của bản cũ: chunk bị ghi đè). ``--fix`` cắt index tại vị trí lệch
  đầu tiên; lần index sau các ảnh đó sẽ được index lại đúng.

Ảnh trên mây (``gdrive://`` / ``onedrive://``) không có trên đĩa: ``repair
--prune-missing``, ``verify`` và ``remap`` bỏ qua chúng (chỉ indexer gỡ ảnh trên mây,
khi đã liệt kê đầy đủ thư mục).
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from typing import List, Optional

from . import paths
from .cloud import drive_label, is_cloud
from .drives import canonical_drive
from .imaging import long_path, path_key

SUBDIRS = (("global", "paths.jsonl", "global"), ("objects", "objects.jsonl", "objects"))
DATA_FILES = ("index.faiss", "paths.jsonl", "hashes.jsonl", "objects.jsonl", "processed.jsonl", "meta.json")


def _log(msg: str) -> None:
    print(msg, flush=True)


def _raw_counts(folder: Path, meta_name: str) -> dict:
    import faiss

    from .index_store import read_jsonl

    info = {"index": None, "records": 0, "invalid": 0, "chunks": 0, "tmp": 0, "drives": {}}
    p = folder / "index.faiss"
    if p.exists():
        try:
            info["index"] = faiss.read_index(str(p)).ntotal
        except Exception as e:
            info["index"] = f"lỗi đọc: {e}"
    recs = read_jsonl(folder / meta_name)
    info["records"] = len(recs)
    info["invalid"] = sum(1 for r in recs if not r or not r.get("path"))
    drives: dict = {}
    for r in recs:
        if r and r.get("path"):
            d = canonical_drive(r.get("drive") or r["path"])
            drives[d] = drives.get(d, 0) + 1
    info["drives"] = drives
    info["chunks"] = len(list(folder.glob("index_chunk_*.faiss")))
    info["tmp"] = len(list(folder.glob("*.tmp"))) + len(list(folder.glob("*.new")))
    return info


def check(index_root: Path) -> bool:
    ok = True
    found = False
    for sub, meta_name, _ in SUBDIRS:
        folder = index_root / sub
        if not folder.exists():
            continue
        found = True
        c = _raw_counts(folder, meta_name)
        aligned = (c["index"] or 0) == c["records"]
        _log(f"[{sub}] vector={c['index']}  metadata={c['records']}  dòng hỏng={c['invalid']}  "
             f"chunk cũ={c['chunks']}  file tạm={c['tmp']}  -> {'OK' if aligned else 'LỆCH'}")
        if c["drives"]:
            _log("    " + ", ".join(f"{drive_label(d)}: {c['drives'][d]}"
                                    for d in sorted(c["drives"], key=lambda x: (is_cloud(x), x.startswith("\\"), x.lower()))))
        if not aligned or c["invalid"] or c["chunks"]:
            ok = False
    if not found:
        _log(f"Không có index trong {index_root}")
        return False
    _log("KẾT QUẢ: " + ("Index nhất quán." if ok else "Cần chạy 'Sửa index'."))
    return ok


def backup(index_root: Path) -> Optional[Path]:
    dst = index_root / "backups" / time.strftime("%Y%m%d_%H%M%S")
    copied = 0
    for sub, _, _ in SUBDIRS:
        folder = index_root / sub
        if not folder.exists():
            continue
        for name in DATA_FILES + tuple(p.name for p in folder.glob("index_chunk_*.faiss")):
            src = folder / name
            if src.is_file():
                (dst / sub).mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst / sub / name)
                copied += 1
    if copied:
        _log(f"Đã sao lưu {copied} file vào {dst}")
        return dst
    return None


def repair(index_root: Path, prune_missing: bool = False) -> None:
    from .index_store import IndexLock, VectorStore, valid

    with IndexLock(index_root):
        backup(index_root)
        for sub, meta_name, mode in SUBDIRS:
            folder = index_root / sub
            if not folder.exists():
                continue
            store = VectorStore(folder, meta_name, mode, _log).open(writable=True)
            seen = set()
            drop = []
            changed_drive = 0
            for i, r in enumerate(store.records):
                if not valid(r) or (mode == "objects" and (not isinstance(r.get("box"), list) or len(r["box"]) != 4)):
                    drop.append(i)
                    continue
                key = (path_key(r["path"]), tuple(r.get("box") or ()))
                if key in seen:
                    drop.append(i)
                    continue
                seen.add(key)
                if prune_missing and not is_cloud(r["path"]):
                    drv = canonical_drive(r["path"])
                    if not os.path.exists(long_path(r["path"])) and os.path.isdir(drv + os.sep):
                        drop.append(i)
                        continue
                d = canonical_drive(r["path"])
                if r.get("drive") != d:
                    r["drive"] = d
                    changed_drive += 1
            if drop:
                store.remove_ids(drop)
                _log(f"[{sub}] đã gỡ {len(drop)} bản ghi hỏng/trùng/không tồn tại")
            elif changed_drive or store.repaired:
                store._rewrite_all()
            else:
                store.ensure_rewritten()
            if changed_drive:
                _log(f"[{sub}] đã chuẩn hoá drive cho {changed_drive} bản ghi")
            _log(f"[{sub}] còn {store.count} bản ghi — nhất quán.")
    _log("@@DONE")


def _prefix_key(p: str) -> str:
    return path_key(p).rstrip("\\/")


def remap(index_root: Path, old_prefix: str, new_prefix: str) -> int:
    """Đổi tiền tố đường dẫn (không phân biệt hoa thường / kiểu dấu gạch)."""
    from .index_store import IndexLock, VectorStore, read_jsonl, valid

    old_k = _prefix_key(old_prefix)
    new_root = os.path.normpath(new_prefix).rstrip("\\/")
    if not old_k or not new_root:
        raise ValueError("Tiền tố rỗng")

    def mapped(p: str) -> Optional[str]:
        if is_cloud(p):
            return None  # URI đám mây không đổi tiền tố
        k = path_key(p)
        if k == old_k or k.startswith(old_k + os.sep):
            rest = os.path.normpath(p)[len(old_k):].lstrip("\\/")
            return os.path.join(new_root, rest) if rest else new_root
        return None

    with IndexLock(index_root):
        backup(index_root)  # trước khi mở ghi (mở ghi có thể gộp chunk cũ...)
        total = 0
        for sub, meta_name, mode in SUBDIRS:
            folder = index_root / sub
            if not folder.exists():
                continue
            store = VectorStore(folder, meta_name, mode, _log).open(writable=True)
            changed = 0
            for r in store.records:
                if valid(r):
                    np_ = mapped(r["path"])
                    if np_ is not None:
                        r["path"], r["drive"] = np_, canonical_drive(np_)
                        changed += 1
            extra = None
            proc_path = folder / "processed.jsonl"
            if mode == "objects" and proc_path.exists():
                processed = [r for r in read_jsonl(proc_path, keep_invalid=False) if r and r.get("path")]
                for r in processed:
                    np_ = mapped(r["path"])
                    if np_ is not None:
                        r["path"] = np_
                        changed += 1
                extra = {"processed.jsonl": list({path_key(r["path"]): r for r in processed}.values())}
            if not changed:
                _log(f"[{sub}] không có đường dẫn nào bắt đầu bằng {old_prefix}")
                continue
            # Cả đường dẫn cũ và mới cùng có trong index -> giữ bản ghi đầu tiên.
            seen, drop = set(), []
            for i, r in enumerate(store.records):
                if not valid(r):
                    continue
                key = (path_key(r["path"]), tuple(r.get("box") or ()))
                if key in seen:
                    drop.append(i)
                seen.add(key)
            if drop:
                store.remove_ids(drop, extra)
            else:
                store._rewrite_all(extra)
            total += changed
            _log(f"[{sub}] đã đổi {changed} đường dẫn {old_prefix} -> {new_root}"
                 + (f", gỡ {len(drop)} bản ghi trùng" if drop else ""))
    _log("@@DONE")
    return total


def import_cmd(src: Path, copy: bool, dest: Optional[Path]) -> int:
    from .config import Config
    from .legacy import LegacyError, fmt_size, import_legacy

    cfg = Config()
    last = [-1]

    def progress(done: int, total: int) -> None:
        pct = int(done * 100 / max(total, 1))
        if pct != last[0]:
            last[0] = pct
            print(f"@@PROGRESS {done} {total}", flush=True)

    try:
        info, target = import_legacy(src, cfg, copy, dest, progress=progress, log=_log)
    except LegacyError as e:
        _log(f"LỖI: {e}")
        return 2
    _log(info.summary())
    _log(f"Cấu hình đã lưu: {cfg.path}")
    if not info.has_index:
        _log("Không có index cũ — chỉ nhập cài đặt.")
        return 0
    _log(f"Index dùng từ giờ: {target} ({fmt_size(info.size_bytes)})")
    if check(target):
        return 0
    _log("Gợi ý: chạy 'doctor repair' rồi 'doctor verify --fix' (index cũ từng bị lỗi chunk ghi đè).")
    return 1


def verify(index_root: Path, device: str = "cpu", samples: int = 24, fix: bool = False,
           threshold: float = 0.85) -> None:
    """Phát hiện index lệch nội dung bằng cách embed lại một số ảnh."""
    import numpy as np

    from .imaging import load_image
    from .index_store import IndexLock, VectorStore
    from .models import ClipEmbedder

    embedder = None
    backed_up = False
    ctx = IndexLock(index_root) if fix else nullcontext()
    with ctx:
        for sub, meta_name, mode in SUBDIRS:
            folder = index_root / sub
            if not (folder / "index.faiss").exists():
                continue
            store = VectorStore(folder, meta_name, mode, _log).open(writable=fix)
            n = store.count
            if not n:
                continue
            if embedder is None:
                m = store.meta.get("model", "ViT-B-32")
                p = store.meta.get("pretrained", "laion2b_s34b_b79k")
                embedder = ClipEmbedder(m, p, device, _log)

            cache = {}

            def sim(i: int) -> Optional[float]:
                if i in cache:
                    return cache[i]
                r = store.records[i]
                s = None
                if r and r.get("path") and not is_cloud(r["path"]) and os.path.exists(long_path(r["path"])):
                    # Index cũ không xoay theo EXIF -> thử cả 2 cách, lấy giá trị tốt nhất.
                    for use_exif in (True, False):
                        try:
                            img, (w, h) = load_image(r["path"], 1024, exif=use_exif)
                            if r.get("box"):
                                sx, sy = img.size[0] / max(w, 1), img.size[1] / max(h, 1)
                                x1, y1, x2, y2 = r["box"]
                                img = img.crop((int(x1 * sx), int(y1 * sy), int(x2 * sx), int(y2 * sy)))
                            v = embedder.embed_images([img])[0]
                            val = float(np.dot(v, store.index.reconstruct(i)))
                            s = val if s is None else max(s, val)
                        except Exception:
                            pass
                        if s is not None and s >= threshold:
                            break
                cache[i] = s
                return s

            def good(i: int) -> Optional[bool]:
                # Xét vài vị trí lân cận để tránh kết luận sai vì 1 ảnh bị sửa.
                vals = [sim(j) for j in range(i, min(n, i + 3))]
                vals = [v for v in vals if v is not None]
                if not vals:
                    return None
                return max(vals) >= threshold

            probes = sorted(set(int(x) for x in np.linspace(0, n - 1, min(samples, n))))
            results = [(i, good(i)) for i in probes]
            bad = [i for i, g in results if g is False]
            checked = sum(1 for _, g in results if g is not None)
            if not bad:
                _log(f"[{sub}] {checked} mẫu khớp — index đúng nội dung.")
                continue
            # Tìm chính xác vị trí lệch đầu tiên (nhị phân giữa mẫu tốt cuối và mẫu xấu đầu).
            first_bad = bad[0]
            prev_good = max([i for i, g in results if g and i < first_bad], default=-1)
            lo, hi = prev_good, first_bad
            while hi - lo > 1:
                mid = (lo + hi) // 2
                g = good(mid)
                if g is None:
                    hi = mid
                elif g:
                    lo = mid
                else:
                    hi = mid
            _log(f"[{sub}] PHÁT HIỆN LỆCH NỘI DUNG từ vị trí {hi}/{n} "
                 f"({len(bad)}/{checked} mẫu sai).")
            if fix:
                if not backed_up:
                    backup(index_root)
                    backed_up = True
                store.remove_ids(list(range(hi, n)))
                _log(f"[{sub}] Đã cắt index còn {store.count}. Chạy index để bổ sung {n - hi} mục.")
            else:
                _log("  -> Chạy lại với --fix (hoặc nút 'Kiểm tra sâu & sửa' trong app) để sửa.")
    _log("@@DONE")


def main(argv: Optional[List[str]] = None) -> int:
    paths.fix_console_encoding()
    paths.setup_runtime_env()
    ap = argparse.ArgumentParser(prog="imagefinder doctor", description="Kiểm tra / sửa index")
    ap.add_argument("action", choices=["check", "repair", "verify", "import", "remap"])
    ap.add_argument("--index", help="Thư mục index (với import: đích khi --copy)")
    ap.add_argument("--prune-missing", action="store_true")
    ap.add_argument("--fix", action="store_true")
    ap.add_argument("--device", default="cpu")
    ap.add_argument("--samples", type=int, default=24)
    ap.add_argument("--from", dest="src", help="import: thư mục bản cũ; remap: tiền tố cũ")
    ap.add_argument("--to", help="remap: tiền tố mới")
    ap.add_argument("--copy", action="store_true", help="import: sao chép index sang thư mục của user")
    a = ap.parse_args(argv)
    if a.action == "import":
        if not a.src:
            ap.error("import cần --from <thư mục bản cũ>")
        return import_cmd(Path(a.src).expanduser(), a.copy, Path(a.index).expanduser() if a.index else None)
    if not a.index:
        ap.error("cần --index")
    if a.action == "remap" and not (a.src and a.to):
        ap.error("remap cần --from và --to")
    root = Path(a.index).expanduser()
    if not root.exists():
        _log(f"Không tồn tại: {root}")
        return 2
    try:
        if a.action == "check":
            return 0 if check(root) else 1
        if a.action == "repair":
            repair(root, a.prune_missing)
        elif a.action == "remap":
            remap(root, a.src, a.to)
        else:
            verify(root, a.device, a.samples, a.fix)
    except Exception as e:
        import traceback
        traceback.print_exc()
        _log(f"LỖI: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
