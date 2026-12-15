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
from contextlib import ExitStack, nullcontext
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


def backup(index_root: Path) -> Optional[Path]:
    from .shard_store import is_v3_index

    dst = index_root / "backups" / time.strftime("%Y%m%d_%H%M%S")
    copied = 0
    if is_v3_index(index_root):
        ver = index_root / "version.json"
        if ver.is_file():
            dst.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ver, dst / "version.json")
            copied += 1
        shards_dir = index_root / "shards"
        if shards_dir.is_dir():
            for p in shards_dir.rglob("*"):
                if p.is_file() and p.suffix in (".faiss", ".jsonl", ".json"):
                    rel = p.relative_to(index_root)
                    (dst / rel.parent).mkdir(parents=True, exist_ok=True)
                    shutil.copy2(p, dst / rel)
                    copied += 1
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


def _check_v3(index_root: Path) -> bool:
    from .root_identity import get_machine_id
    from .shard_store import load_shard_mode, resolve_shard_root, shard_dirs

    mid = get_machine_id()
    sds = shard_dirs(index_root)
    if not sds:
        _log(f"Không có shard nào trong {index_root}")
        return False
    ok = True
    total_g = 0
    total_o = 0
    for sd in sds:
        info = resolve_shard_root(sd, machine_id=mid)
        g = load_shard_mode(sd, "global", is_cloud_shard=(info["kind"] == "cloud"), shard_root=info["resolved_root"])
        o = load_shard_mode(sd, "objects", is_cloud_shard=(info["kind"] == "cloud"), shard_root=info["resolved_root"])
        total_g += len(g.records)
        total_o += len(o.records)
        bad = len(g.corrupt_segments) + len(o.corrupt_segments)
        if bad:
            ok = False
        tag = "của máy này" if info["active_binding"] else ("máy khác / offline" if info["foreign_offline"] else "khác")
        _log(
            f"[shard {sd.name}] ({tag}) {info['display_label']} | "
            f"global={len(g.records)}  objects={len(o.records)}  lỗi_seg={bad} -> {'OK' if not bad else 'LỖI'}"
        )
    _log(f"Tổng v3: {len(sds)} shard · global={total_g} · objects={total_o}")
    _log("KẾT QUẢ: " + ("Index nhất quán." if ok else "Cần chạy 'Sửa index'."))
    return ok


def check(index_root: Path) -> bool:
    from .shard_store import is_v3_index

    if is_v3_index(index_root):
        return _check_v3(index_root)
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


def _repair_v3(index_root: Path, prune_missing: bool = False) -> None:
    from .index_store import IndexLock
    from .root_identity import get_machine_id, join_root_rel, list_local_volumes, rel_path_key, rel_path_of, win_volume_info
    from .shard_store import (
        _read_single_segment,
        _unlink_seg_files,
        cleanup_tmp_files,
        compact_machine_segments,
        load_shard_mode,
        resolve_shard_root,
        shard_dirs,
        touch_version_file,
        update_tombstones,
    )

    with IndexLock(index_root):
        backup(index_root)
        mid = get_machine_id()
        vols = list_local_volumes()
        for sd in shard_dirs(index_root):
            info = resolve_shard_root(sd, machine_id=mid, local_volumes=vols)
            is_cl = info["kind"] == "cloud"
            rroot = info["resolved_root"]

            # Kiểm tra điều kiện được phép prune trên máy hiện tại (B4.1)
            can_prune = False
            if prune_missing and info["has_local_binding"] and info["active_binding"] and not is_cl and not info["foreign_offline"]:
                if rroot and os.path.isdir(long_path(rroot)):
                    can_prune = True
                    if info["kind"] == "local" and info["vol_serial"]:
                        mounted_serial, _lbl, _dt = win_volume_info(rroot)
                        if mounted_serial and mounted_serial.upper() != str(info["vol_serial"]).upper():
                            can_prune = False

            for mode in ("global", "objects"):
                md = sd / mode
                if not md.is_dir():
                    continue
                cleanup_tmp_files(md)
                # Dọn segment hỏng/chưa niêm phong
                for mp in list(md.glob("seg_*.meta.json")):
                    seg, bad = _read_single_segment(md, mp)
                    if seg is None and bad:
                        _unlink_seg_files(md, bad)
                        _log(f"[{sd.name}/{mode}] đã gỡ segment hỏng {bad}")

                loaded = load_shard_mode(sd, mode, cleanup_superseded=True, is_cloud_shard=is_cl, shard_root=rroot)
                if can_prune:
                    tomb: dict = {}
                    for rec in loaded.records:
                        rp = rec.get("rel_path") or (rel_path_of(rec["path"], rroot, False) if rroot else "")
                        if not rp:
                            continue
                        joined = join_root_rel(rroot, rp, False)
                        if not os.path.exists(long_path(joined)):
                            rk = rel_path_key(rp, False)
                            tomb[rk] = max(int(rec.get("mtime") or 0), 0)
                    if mode == "objects":
                        for pr in loaded.proc_records:
                            rp = pr.get("rel_path") or (rel_path_of(pr["path"], rroot, False) if rroot else "")
                            if not rp:
                                continue
                            joined = join_root_rel(rroot, rp, False)
                            if not os.path.exists(long_path(joined)):
                                rk = rel_path_key(rp, False)
                                tomb[rk] = max(tomb.get(rk, 0), int(pr.get("mtime") or 0))
                    if tomb:
                        update_tombstones(md, mid, tomb)
                        _log(f"[{sd.name}/{mode}] đã gỡ {len(tomb)} ảnh không còn trên đĩa")

                own_segs = [s for s in loaded.segments if s.machine_id == mid]
                if len(own_segs) > 1:
                    compact_machine_segments(sd, mode, mid, force=True, is_cloud_shard=is_cl, shard_root=rroot)
            _log(f"[{sd.name}] nhất quán.")
        touch_version_file(index_root)
    _log("@@DONE")


def repair(index_root: Path, prune_missing: bool = False) -> None:
    from .index_store import IndexLock, VectorStore, valid
    from .shard_store import is_v3_index

    if is_v3_index(index_root):
        _repair_v3(index_root, prune_missing=prune_missing)
        return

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


def _remap_v3(index_root: Path, old_prefix: str, new_prefix: str) -> int:
    from .index_store import IndexLock, read_jsonl
    from .root_identity import get_machine_id, inspect_path, rel_path_of
    from .shard_store import (
        read_shard_meta,
        resolve_shard_root,
        shard_dirs,
        touch_version_file,
        update_shard_meta,
        write_binding,
        write_jsonl_atomic,
    )

    old_k = _prefix_key(old_prefix)
    new_root = os.path.normpath(new_prefix).rstrip("\\/")
    if not old_k or not new_root:
        raise ValueError("Tiền tố rỗng")

    def mapped(p: str) -> Optional[str]:
        if is_cloud(p):
            return None
        k = path_key(p)
        if k == old_k or k.startswith(old_k + os.sep):
            rest = os.path.normpath(p)[len(old_k):].lstrip("\\/")
            return os.path.join(new_root, rest) if rest else new_root
        return None

    with IndexLock(index_root):
        backup(index_root)
        mid = get_machine_id()
        total = 0
        for sd in shard_dirs(index_root):
            info = resolve_shard_root(sd, machine_id=mid)
            if info["kind"] == "cloud":
                continue
            rroot = info["resolved_root"]
            new_shard_root = mapped(rroot) if rroot else None
            new_rid = inspect_path(new_shard_root) if new_shard_root else None
            shard_changed = 0
            if new_rid is not None:
                update_shard_meta(
                    sd,
                    kind=new_rid.kind,
                    canonical_uri=new_rid.canonical_uri,
                    unc_root=new_rid.unc_root,
                    vol_serial=new_rid.vol_serial,
                    vol_label=new_rid.vol_label,
                    rel_root=new_rid.rel_root,
                )
                write_binding(sd, mid, new_rid, active=info["active_binding"])

            for mode in ("global", "objects"):
                md = sd / mode
                if not md.is_dir():
                    continue
                for jp in sorted(md.glob("seg_*.jsonl")) + sorted(md.glob("proc_*.jsonl")):
                    recs = read_jsonl(jp, keep_invalid=False)
                    changed_here = False
                    for r in recs:
                        if not isinstance(r, dict) or not r.get("path"):
                            continue
                        np_ = mapped(r["path"])
                        if np_ is not None:
                            r["path"] = np_
                            if "drive" in r:
                                r["drive"] = canonical_drive(np_)
                            if new_rid is not None:
                                r["rel_path"] = rel_path_of(np_, new_rid.resolved_root, False)
                            elif rroot:
                                r["rel_path"] = rel_path_of(np_, rroot, False)
                            changed_here = True
                            shard_changed += 1
                    if changed_here:
                        write_jsonl_atomic(jp, recs)
            if shard_changed:
                total += shard_changed
                _log(f"[{sd.name}] đã đổi {shard_changed} đường dẫn {old_prefix} -> {new_root}")
        touch_version_file(index_root)
    _log("@@DONE")
    return total


def remap(index_root: Path, old_prefix: str, new_prefix: str) -> int:
    """Đổi tiền tố đường dẫn (không phân biệt hoa thường / kiểu dấu gạch)."""
    from .index_store import IndexLock, VectorStore, read_jsonl, valid
    from .shard_store import is_v3_index

    if is_v3_index(index_root):
        return _remap_v3(index_root, old_prefix, new_prefix)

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


def _verify_v3(index_root: Path, device: str = "cpu", samples: int = 24,
               fix: bool = False, threshold: float = 0.85) -> None:
    import numpy as np

    from .imaging import load_image
    from .index_store import IndexLock
    from .models import ClipEmbedder
    from .root_identity import get_machine_id, join_root_rel, rel_path_key, rel_path_of
    from .shard_store import (
        load_shard_mode,
        resolve_shard_root,
        shard_dirs,
        update_tombstones,
        v3_model_info,
    )

    embedder = None
    backed_up = False
    mid = get_machine_id()
    ctx = IndexLock(index_root) if fix else nullcontext()
    with ctx:
        for sd in shard_dirs(index_root):
            info = resolve_shard_root(sd, machine_id=mid)
            if info["foreign_offline"] or info["kind"] == "cloud":
                continue
            rroot = info["resolved_root"]
            for sub, _meta_name, mode in SUBDIRS:
                loaded = load_shard_mode(sd, mode, is_cloud_shard=False, shard_root=rroot)
                n = len(loaded.records)
                if not n or loaded.vectors is None:
                    continue
                if embedder is None:
                    m = info["meta"].get("model") or v3_model_info(index_root)[0]
                    p = info["meta"].get("pretrained") or v3_model_info(index_root)[1]
                    embedder = ClipEmbedder(m, p, device, _log)

                probes = sorted(set(int(x) for x in np.linspace(0, n - 1, min(samples, n))))
                bad_recs = []
                checked = 0
                for i in probes:
                    r = loaded.records[i]
                    rp = r.get("rel_path") or (rel_path_of(r["path"], rroot, False) if rroot else "")
                    fpath = join_root_rel(rroot, rp, False) if (rroot and rp) else str(r.get("path") or "")
                    if not fpath or not os.path.exists(long_path(fpath)):
                        continue
                    checked += 1
                    best_s = None
                    for use_exif in (True, False):
                        try:
                            img, (w, h) = load_image(fpath, 1024, exif=use_exif)
                            if r.get("box"):
                                sx, sy = img.size[0] / max(w, 1), img.size[1] / max(h, 1)
                                x1, y1, x2, y2 = r["box"]
                                img = img.crop((int(x1 * sx), int(y1 * sy), int(x2 * sx), int(y2 * sy)))
                            v = embedder.embed_images([img])[0]
                            val = float(np.dot(v, loaded.vectors[i]))
                            best_s = val if best_s is None else max(best_s, val)
                        except Exception:
                            pass
                        if best_s is not None and best_s >= threshold:
                            break
                    if best_s is not None and best_s < threshold:
                        bad_recs.append((rp, int(r.get("mtime") or 0)))

                if not bad_recs:
                    _log(f"[{sd.name}/{sub}] {checked} mẫu khớp — index đúng nội dung.")
                    continue
                _log(f"[{sd.name}/{sub}] PHÁT HIỆN {len(bad_recs)}/{checked} mẫu lệch nội dung.")
                if fix:
                    if not backed_up:
                        backup(index_root)
                        backed_up = True
                    tomb = {rel_path_key(rp, False): mt for rp, mt in bad_recs if rp}
                    update_tombstones(sd / mode, mid, tomb)
                    _log(f"[{sd.name}/{sub}] Đã đánh dấu làm mới {len(tomb)} ảnh lệch.")
                else:
                    _log("  -> Chạy lại với --fix (hoặc nút 'Kiểm tra sâu & sửa' trong app) để sửa.")
    _log("@@DONE")


def verify(index_root: Path, device: str = "cpu", samples: int = 24, fix: bool = False,
           threshold: float = 0.85) -> None:
    """Phát hiện index lệch nội dung bằng cách embed lại một số ảnh."""
    import numpy as np

    from .imaging import load_image
    from .index_store import IndexLock, VectorStore
    from .models import ClipEmbedder
    from .shard_store import is_v3_index

    if is_v3_index(index_root):
        _verify_v3(index_root, device=device, samples=samples, fix=fix, threshold=threshold)
        return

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


def migrate(index_root: Path, roots: Optional[List[str]] = None) -> bool:
    from .index_store import IndexLock
    from .shard_store import is_v3_index, migrate_v2_to_v3

    index_root = Path(index_root)
    if is_v3_index(index_root):
        _log("Index đã ở định dạng v3.")
        _log("@@DONE")
        return False
    with IndexLock(index_root):
        changed = migrate_v2_to_v3(index_root, roots or (), _log)
    _log("@@DONE")
    return changed


def _shard_match_key(smeta: dict, fallback_name: str) -> tuple:
    kind = str(smeta.get("kind") or "local")
    canon = str(smeta.get("canonical_uri") or "")
    if kind in ("smb", "cloud") and canon:
        return ("uri", kind, canon)
    serial = str(smeta.get("vol_serial") or "").upper()
    rel = str(smeta.get("rel_root") or "").replace("/", "\\").strip("\\").casefold()
    if kind == "local" and serial:
        return ("vol", serial, rel)
    return ("id", str(smeta.get("shard_id") or fallback_name))


def _index_model_signature(idx_dir: Path) -> Tuple[Optional[str], Optional[str], int]:
    from .shard_store import has_v2_index, is_v3_index, load_shard_mode, read_json_safe, read_shard_meta, shard_dirs

    if is_v3_index(idx_dir):
        for sd in shard_dirs(idx_dir):
            smeta = read_shard_meta(sd)
            m = smeta.get("model")
            p = smeta.get("pretrained")
            dim = int(smeta.get("dim") or 0)
            has_data = False
            for mode in ("global", "objects"):
                ld = load_shard_mode(sd, mode)
                if ld.records:
                    has_data = True
                    if not dim and ld.dim:
                        dim = ld.dim
                    break
            if has_data and m:
                return str(m), str(p or ""), dim
        for sd in shard_dirs(idx_dir):
            smeta = read_shard_meta(sd)
            if smeta.get("model"):
                return str(smeta["model"]), str(smeta.get("pretrained") or ""), int(smeta.get("dim") or 0)
        return None, None, 0

    if has_v2_index(idx_dir):
        from .index_store import index_model
        for sub in ("global", "objects"):
            meta = read_json_safe(idx_dir / sub / "meta.json")
            if meta or (idx_dir / sub / "index.faiss").is_file():
                m, p = index_model(meta)
                return str(m), str(p or ""), int(meta.get("dim") or 0)
    return None, None, 0


def _models_compatible(sig_a: Tuple[Optional[str], Optional[str], int],
                       sig_b: Tuple[Optional[str], Optional[str], int]) -> Tuple[bool, str]:
    ma, pa, da = sig_a
    mb, pb, db = sig_b
    if not ma or not mb:
        return True, ""
    if (ma, pa) != (mb, pb):
        return False, f"Model không khớp: {ma}/{pa} ≠ {mb}/{pb}."
    if da and db and da != db:
        return False, f"Số chiều vector không khớp: {da}d ≠ {db}d."
    return True, ""


def _inspect_dir_for_merge(idx_dir: Path) -> dict:
    from .shard_store import (
        collect_superseded_ids,
        has_v2_index,
        is_v3_index,
        read_all_bindings,
        read_json_safe,
        read_shard_meta,
        shard_dirs,
    )

    idx_dir = Path(idx_dir)
    if is_v3_index(idx_dir):
        shards: dict = {}
        for sd in shard_dirs(idx_dir):
            smeta = read_shard_meta(sd)
            mk = _shard_match_key(smeta, sd.name)
            segs_by_mode: dict = {}
            sup_by_mode: dict = {}
            for mode in ("global", "objects"):
                md = sd / mode
                sup = collect_superseded_ids(md)
                sup_by_mode[mode] = sup
                segs = {}
                if md.is_dir():
                    for mp in sorted(md.glob("seg_*.meta.json")):
                        mm = read_json_safe(mp)
                        sid = str(mm.get("seg_id") or "")
                        if sid and sid not in sup:
                            segs[sid] = int(mm.get("count") or 0)
                segs_by_mode[mode] = segs
            shards[mk] = {
                "dir": sd,
                "shard_id": smeta.get("shard_id") or sd.name,
                "meta": smeta,
                "bindings": read_all_bindings(sd),
                "segs": segs_by_mode,
                "sup": sup_by_mode,
            }
        return {"version": 3, "shards": shards}
    if has_v2_index(idx_dir):
        from .index_store import read_jsonl
        g_cnt = len(read_jsonl(idx_dir / "global" / "paths.jsonl", keep_invalid=False)) if (idx_dir / "global" / "paths.jsonl").is_file() else 0
        o_cnt = len(read_jsonl(idx_dir / "objects" / "objects.jsonl", keep_invalid=False)) if (idx_dir / "objects" / "objects.jsonl").is_file() else 0
        return {"version": 2, "shards": {}, "v2_global": g_cnt, "v2_objects": o_cnt}
    return {"version": 0, "shards": {}}


def preview_merge(index_root: Path, other_dir: Path) -> dict:
    index_root = Path(index_root)
    other_dir = Path(other_dir)
    if not other_dir.is_dir():
        raise ValueError(f"Không tồn tại thư mục nguồn: {other_dir}")
    if index_root.exists() and index_root.resolve() == other_dir.resolve():
        raise ValueError("Thư mục index nguồn và đích trùng nhau.")

    sig_a = _index_model_signature(index_root)
    sig_b = _index_model_signature(other_dir)
    ok, err = _models_compatible(sig_a, sig_b)

    info_a = _inspect_dir_for_merge(index_root)
    info_b = _inspect_dir_for_merge(other_dir)
    if info_b["version"] == 0:
        raise ValueError(f"Không tìm thấy dữ liệu index trong {other_dir}")

    shards_a = info_a["shards"]
    shards_b = info_b["shards"]

    if info_b["version"] == 2:
        return {
            "compatible": ok,
            "error": err,
            "local_model": f"{sig_a[0]}/{sig_a[1]}" if sig_a[0] else "Chưa có",
            "other_model": f"{sig_b[0]}/{sig_b[1]}" if sig_b[0] else "Chưa có",
            "other_version": 2,
            "common_shards": 0,
            "only_local_shards": len(shards_a),
            "only_other_shards": 0,
            "new_segments_in": 1,
            "new_segments_out": 0,
            "new_vectors_in": int(info_b.get("v2_global", 0)) + int(info_b.get("v2_objects", 0)),
            "new_vectors_out": 0,
        }

    common = set(shards_a) & set(shards_b)
    only_a = set(shards_a) - set(shards_b)
    only_b = set(shards_b) - set(shards_a)

    seg_in = vec_in = seg_out = vec_out = 0
    for mk in common:
        sa, sb = shards_a[mk], shards_b[mk]
        for mode in ("global", "objects"):
            sup_all = sa["sup"][mode] | sb["sup"][mode]
            for sid, cnt in sb["segs"][mode].items():
                if sid not in sup_all and sid not in sa["segs"][mode]:
                    seg_in += 1
                    vec_in += cnt
            for sid, cnt in sa["segs"][mode].items():
                if sid not in sup_all and sid not in sb["segs"][mode]:
                    seg_out += 1
                    vec_out += cnt
    for mk in only_b:
        sb = shards_b[mk]
        for mode in ("global", "objects"):
            seg_in += len(sb["segs"][mode])
            vec_in += sum(sb["segs"][mode].values())
    for mk in only_a:
        sa = shards_a[mk]
        for mode in ("global", "objects"):
            seg_out += len(sa["segs"][mode])
            vec_out += sum(sa["segs"][mode].values())

    return {
        "compatible": ok,
        "error": err,
        "local_model": f"{sig_a[0]}/{sig_a[1]}" if sig_a[0] else "Chưa có",
        "other_model": f"{sig_b[0]}/{sig_b[1]}" if sig_b[0] else "Chưa có",
        "other_version": info_b["version"],
        "common_shards": len(common),
        "only_local_shards": len(only_a),
        "only_other_shards": len(only_b),
        "new_segments_in": seg_in,
        "new_segments_out": seg_out,
        "new_vectors_in": vec_in,
        "new_vectors_out": vec_out,
    }


def _copy_segment_files(src_md: Path, dst_md: Path, sid: str) -> bool:
    dst_meta = dst_md / f"{sid}.meta.json"
    if dst_meta.is_file():
        return False
    dst_md.mkdir(parents=True, exist_ok=True)
    suffix = sid[4:] if sid.startswith("seg_") else sid
    for fname in (f"{sid}.jsonl", f"{sid}.faiss", f"proc_{suffix}.jsonl"):
        sp = src_md / fname
        if sp.is_file():
            dp = dst_md / fname
            tmp = dp.with_name(dp.name + ".tmp")
            shutil.copy2(sp, tmp)
            os.replace(tmp, dp)
    # Niêm phong .meta.json ở bước cuối cùng
    sp_m = src_md / f"{sid}.meta.json"
    if sp_m.is_file():
        tmp_m = dst_meta.with_name(dst_meta.name + ".tmp")
        shutil.copy2(sp_m, tmp_m)
        os.replace(tmp_m, dst_meta)
    return True


def _sync_v3_one_way(dst_root: Path, src_root: Path) -> Tuple[int, int, int]:
    """Gộp các shard & segment hợp lệ từ ``src_root`` sang ``dst_root``. Trả về ``(merged_shards, new_shards, segs_copied)``."""
    from .shard_store import (
        _read_single_segment,
        _unlink_seg_files,
        append_shard_samples,
        collect_superseded_ids,
        merge_tombstone_files,
        read_all_bindings,
        read_json_safe,
        read_shard_meta,
        shard_dirs,
        touch_version_file,
        update_shard_meta,
        write_json_atomic,
    )

    dst_shards_root = dst_root / "shards"
    dst_shards_root.mkdir(parents=True, exist_ok=True)
    dst_by_key: dict = {}
    for dsd in shard_dirs(dst_root):
        dmeta = read_shard_meta(dsd)
        dst_by_key[_shard_match_key(dmeta, dsd.name)] = dsd

    merged_shards = 0
    new_shards = 0
    segs_copied = 0

    for ssd in shard_dirs(src_root):
        smeta = read_shard_meta(ssd)
        mk = _shard_match_key(smeta, ssd.name)
        dsd = dst_by_key.get(mk)
        if dsd is None:
            cand = ssd.name
            n = 1
            while (dst_shards_root / cand).exists():
                n += 1
                cand = f"{ssd.name}_{n}"
            dsd = dst_shards_root / cand
            dsd.mkdir(parents=True, exist_ok=True)
            new_meta = dict(smeta)
            new_meta["shard_id"] = cand
            write_json_atomic(dsd / "shard.json", new_meta)
            dst_by_key[mk] = dsd
            new_shards += 1
        else:
            merged_shards += 1
            dmeta = read_shard_meta(dsd)
            updates: dict = {}
            for k in ("dim", "yolo_model", "unc_root", "canonical_uri"):
                if not dmeta.get(k) and smeta.get(k):
                    updates[k] = smeta[k]
            if updates:
                update_shard_meta(dsd, **updates)
            append_shard_samples(dsd, smeta.get("sample_rel_paths") or ())

        # Gộp bindings/*.json
        sb_all = read_all_bindings(ssd)
        db_all = read_all_bindings(dsd)
        for mid_b, sb in sb_all.items():
            db = db_all.get(mid_b)
            if db is None or int(sb.get("updated_at") or 0) > int(db.get("updated_at") or 0):
                write_json_atomic(dsd / "bindings" / f"{mid_b}.json", sb)

        for mode in ("global", "objects"):
            smd = ssd / mode
            dmd = dsd / mode
            all_sup = collect_superseded_ids(dmd) | collect_superseded_ids(smd)
            if dmd.is_dir() and all_sup:
                for old_sid in all_sup:
                    _unlink_seg_files(dmd, old_sid)
            if smd.is_dir():
                for mp in sorted(smd.glob("seg_*.meta.json")):
                    mm = read_json_safe(mp)
                    sid = str(mm.get("seg_id") or "")
                    if not sid or sid in all_sup:
                        continue
                    seg, _bad = _read_single_segment(smd, mp)
                    if seg is None:
                        continue
                    if _copy_segment_files(smd, dmd, sid):
                        segs_copied += 1
                merge_tombstone_files(dmd, smd)

    touch_version_file(dst_root)
    return merged_shards, new_shards, segs_copied


def _import_v2_readonly_into_v3(dst_root: Path, v2_src: Path, log: Log) -> int:
    """Nhập dữ liệu từ nguồn v2 chỉ đọc sang dst_root (v3) không làm thay đổi v2_src."""
    from .index_store import VectorStore, read_jsonl, valid
    from .root_identity import get_machine_id, inspect_path, rel_path_of
    from .shard_store import (
        MAX_SAMPLE_REL_PATHS,
        append_shard_samples,
        commit_segment,
        match_or_create_shard,
        touch_version_file,
    )

    mid = get_machine_id()
    g_store = VectorStore(v2_src / "global", "paths.jsonl", "global", log)
    o_store = VectorStore(v2_src / "objects", "objects.jsonl", "objects", log)
    has_g = g_store.exists()
    has_o = o_store.exists()
    if has_g:
        g_store.open(writable=False)
    if has_o:
        o_store.open(writable=False)

    meta_src = g_store.meta if (has_g and g_store.meta.get("model")) else (o_store.meta if has_o else {})
    model = str(meta_src.get("model") or "ViT-B-32")
    pretrained = str(meta_src.get("pretrained") or "laion2b_s34b_b79k")

    def _drv_root(p: str) -> str:
        d = canonical_drive(p)
        if is_cloud(p):
            from .cloud import CloudURI
            try:
                u = CloudURI.parse(p)
                return f"{u.scheme}://{u.account}/{u.root_ref}" if u.root_ref else u.drive
            except ValueError:
                return p
        return (d + "\\") if (len(d) == 2 and d[1] == ":") else d

    shard_cache: dict = {}
    segs = 0

    def _sd_for(p: str):
        rt = _drv_root(p)
        if rt not in shard_cache:
            rid = inspect_path(rt)
            sd = match_or_create_shard(dst_root, rid, model=model, pretrained=pretrained, machine_id=mid, active=False)
            shard_cache[rt] = (sd, rid)
        return shard_cache[rt]

    if has_g and g_store.index is not None and g_store.count:
        vecs = g_store.index.reconstruct_n(0, g_store.index.ntotal)
        groups: dict = {}
        for i, rec in enumerate(g_store.records):
            if not valid(rec):
                continue
            sd, rid = _sd_for(rec["path"])
            nr = dict(rec)
            nr["rel_path"] = rel_path_of(rec["path"], rid.resolved_root, rid.kind == "cloud")
            grp = groups.setdefault(sd, ([], []))
            grp[0].append(i)
            grp[1].append(nr)
        for sd, (idxs, recs) in groups.items():
            import numpy as np
            commit_segment(sd / "global", "global", mid, vecs[np.asarray(idxs, dtype="int64")], recs)
            append_shard_samples(sd, [r["rel_path"] for r in recs[:MAX_SAMPLE_REL_PATHS]])
            segs += 1

    if has_o:
        proc_path = v2_src / "objects" / "processed.jsonl"
        proc_groups: dict = {}
        if proc_path.is_file():
            for pr in read_jsonl(proc_path, keep_invalid=False):
                if not pr or not pr.get("path"):
                    continue
                sd, rid = _sd_for(pr["path"])
                npr = dict(pr)
                npr["rel_path"] = rel_path_of(pr["path"], rid.resolved_root, rid.kind == "cloud")
                proc_groups.setdefault(sd, []).append(npr)
        o_groups: dict = {}
        vecs = None
        if o_store.index is not None and o_store.count:
            vecs = o_store.index.reconstruct_n(0, o_store.index.ntotal)
            for i, rec in enumerate(o_store.records):
                if not valid(rec) or not isinstance(rec.get("box"), list) or len(rec["box"]) != 4:
                    continue
                sd, rid = _sd_for(rec["path"])
                nr = dict(rec)
                nr["rel_path"] = rel_path_of(rec["path"], rid.resolved_root, rid.kind == "cloud")
                grp = o_groups.setdefault(sd, ([], []))
                grp[0].append(i)
                grp[1].append(nr)
        for sd in set(o_groups) | set(proc_groups):
            import numpy as np
            idxs, recs = o_groups.get(sd, ([], []))
            sub_v = vecs[np.asarray(idxs, dtype="int64")] if (idxs and vecs is not None) else None
            commit_segment(sd / "objects", "objects", mid, sub_v, recs, proc_recs=proc_groups.get(sd, []))
            segs += 1

    touch_version_file(dst_root)
    return segs


def merge(index_root: Path, other_dir: Path, two_way: bool = False) -> dict:
    """Đồng bộ / Gộp hai thư mục index (1 chiều từ ``other_dir`` vào ``index_root`` hoặc 2 chiều)."""
    from .index_store import IndexLock
    from .shard_store import has_v2_index, is_v3_index, migrate_v2_to_v3

    index_root = Path(index_root)
    other_dir = Path(other_dir)
    if not other_dir.is_dir():
        raise ValueError(f"Không tồn tại thư mục nguồn: {other_dir}")
    if index_root.exists() and index_root.resolve() == other_dir.resolve():
        raise ValueError("Thư mục index nguồn và đích trùng nhau.")

    sig_a = _index_model_signature(index_root)
    sig_b = _index_model_signature(other_dir)
    ok, err = _models_compatible(sig_a, sig_b)
    if not ok:
        raise ValueError(err)

    # Khoá theo thứ tự đường dẫn cố định để tránh deadlock khi 2 chiều
    lock_paths = sorted({index_root.resolve(), other_dir.resolve()}, key=lambda p: str(p).lower()) if two_way else [index_root.resolve()]
    with ExitStack() as stack:
        for lp in lock_paths:
            stack.enter_context(IndexLock(lp))

        if has_v2_index(index_root) and not is_v3_index(index_root):
            migrate_v2_to_v3(index_root, log=_log)
        elif not is_v3_index(index_root):
            (index_root / "shards").mkdir(parents=True, exist_ok=True)

        if has_v2_index(other_dir) and not is_v3_index(other_dir):
            if two_way:
                migrate_v2_to_v3(other_dir, log=_log)
            else:
                segs_in = _import_v2_readonly_into_v3(index_root, other_dir, _log)
                _log(f"✔ Đã nhập index v2 từ {other_dir} ({segs_in} segment)")
                _log("@@DONE")
                return {
                    "merged_shards": 0,
                    "new_shards_in": 0,
                    "new_shards_out": 0,
                    "segments_copied_in": segs_in,
                    "segments_copied_out": 0,
                    "model": f"{sig_b[0]}/{sig_b[1]}" if sig_b[0] else "",
                }

        if not is_v3_index(other_dir):
            raise ValueError(f"Không tìm thấy index hợp lệ trong {other_dir}")

        m_in, new_in, seg_in = _sync_v3_one_way(index_root, other_dir)
        m_out = new_out = seg_out = 0
        if two_way:
            m_out, new_out, seg_out = _sync_v3_one_way(other_dir, index_root)

        final_sig = _index_model_signature(index_root)
        _log(
            f"✔ Gộp index xong: +{seg_in} segment mới (+{new_in} shard mới, gộp {m_in} shard chung)"
            + (f" · Chiều ngược: +{seg_out} segment (+{new_out} shard mới)" if two_way else "")
        )
        _log("@@DONE")
        return {
            "merged_shards": m_in,
            "new_shards_in": new_in,
            "new_shards_out": new_out,
            "segments_copied_in": seg_in,
            "segments_copied_out": seg_out,
            "model": f"{final_sig[0]}/{final_sig[1]}" if final_sig[0] else "",
        }


def main(argv: Optional[List[str]] = None) -> int:
    paths.fix_console_encoding()
    paths.setup_runtime_env()
    ap = argparse.ArgumentParser(prog="imagefinder doctor", description="Kiểm tra / sửa index")
    ap.add_argument("action", choices=["check", "repair", "verify", "import", "remap", "migrate", "merge"])
    ap.add_argument("--index", help="Thư mục index (với import: đích khi --copy)")
    ap.add_argument("--prune-missing", action="store_true")
    ap.add_argument("--fix", action="store_true")
    ap.add_argument("--device", default="cpu")
    ap.add_argument("--samples", type=int, default=24)
    ap.add_argument("--from", dest="src", help="import: thư mục bản cũ; remap: tiền tố cũ; merge: thư mục index nguồn")
    ap.add_argument("--to", help="remap: tiền tố mới")
    ap.add_argument("--copy", action="store_true", help="import: sao chép index sang thư mục của user")
    ap.add_argument("--two-way", action="store_true", help="merge: đồng bộ 2 chiều")
    a = ap.parse_args(argv)
    if a.action == "import":
        if not a.src:
            ap.error("import cần --from <thư mục bản cũ>")
        return import_cmd(Path(a.src).expanduser(), a.copy, Path(a.index).expanduser() if a.index else None)
    if not a.index:
        ap.error("cần --index")
    if a.action == "remap" and not (a.src and a.to):
        ap.error("remap cần --from và --to")
    if a.action == "merge" and not a.src:
        ap.error("merge cần --from <thư mục index nguồn>")
    root = Path(a.index).expanduser()
    if not root.exists() and a.action != "merge":
        _log(f"Không tồn tại: {root}")
        return 2
    try:
        if a.action == "check":
            return 0 if check(root) else 1
        if a.action == "repair":
            repair(root, a.prune_missing)
        elif a.action == "remap":
            remap(root, a.src, a.to)
        elif a.action == "migrate":
            migrate(root)
        elif a.action == "merge":
            merge(root, Path(a.src).expanduser(), two_way=a.two_way)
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
