"""Lưu trữ Sharded Index v3 (tách theo nguồn ảnh + segment bất biến theo từng máy).

Cấu trúc trên đĩa::

    <index_root>/
      .imagefinder.lock
      version.json                         # {"format_version": 3, "updated": ...}
      shards/
        <shard_id>/
          shard.json                       # Danh tính nguồn & thông số AI (model/yolo)
          bindings/<machine_id>.json       # Đường dẫn/chữ cái ổ của từng máy
          global/
            seg_<machine_id>_<gen>.faiss
            seg_<machine_id>_<gen>.jsonl
            seg_<machine_id>_<gen>.meta.json
            tomb_<machine_id>.json
          objects/
            seg_<machine_id>_<gen>.faiss
            seg_<machine_id>_<gen>.jsonl
            seg_<machine_id>_<gen>.meta.json
            proc_<machine_id>_<gen>.jsonl
            tomb_<machine_id>.json

Mọi thao tác ghi segment đều dùng dấu niêm phong ``.meta.json`` ghi sau cùng nên
ngay cả khi copy dở dang hoặc sập nguồn giữa chừng, vector và metadata không bao
giờ bị lệch dòng. Copy đè thư mục ``index/`` qua lại giữa các máy sẽ tự gộp các
nguồn chung và bảo toàn tuyệt đối các nguồn riêng của từng máy.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import numpy as np

try:
    import faiss
except ImportError as e:  # pragma: no cover
    raise SystemExit(f"Thiếu thư viện FAISS (pip install faiss-cpu): {e}") from e

from .cloud import is_cloud, strip_label
from .config import DEFAULT_CLIP_MODEL, DEFAULT_CLIP_PRETRAINED
from .drives import canonical_drive
from .imaging import path_key
from .root_identity import (
    RootIdentity,
    _reverse_mapped_letter,
    get_machine_id,
    inspect_path,
    join_root_rel,
    list_local_volumes,
    normalize_root_path,
    rel_path_key,
    rel_path_of,
)

FORMAT_VERSION_V3 = 3
MAX_MACHINE_SEGMENTS = 8
MAX_SAMPLE_REL_PATHS = 20

Log = Callable[[str], None]


def _noop(_msg: str) -> None:
    pass


# ---------------------------------------------------------------------------
# Atomic file helpers (tránh import vòng với index_store)
# ---------------------------------------------------------------------------
def _fsync_file(f) -> None:
    f.flush()
    try:
        os.fsync(f.fileno())
    except OSError:
        pass


def _replace_retry(src: Path, dst: Path, attempts: int = 20, delay: float = 0.05) -> None:
    for i in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(delay * (1 + i))


def write_json_atomic(dst: Path, data: dict) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        _fsync_file(f)
    _replace_retry(tmp, dst)


def write_jsonl_atomic(dst: Path, records: Iterable[dict]) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
        _fsync_file(f)
    _replace_retry(tmp, dst)


def write_faiss_atomic(index, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".tmp")
    faiss.write_index(index, str(tmp))
    with open(tmp, "rb+") as f:
        _fsync_file(f)
    _replace_retry(tmp, dst)


def read_json_safe(p: Path) -> dict:
    try:
        with open(p, "r", encoding="utf-8") as f:
            v = json.load(f)
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def read_jsonl_strict(p: Path) -> Optional[List[dict]]:
    """Đọc JSONL của segment đã niêm phong. Nếu có dòng hỏng -> None."""
    if not p.is_file():
        return None
    out: List[dict] = []
    try:
        with open(p, "r", encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if not s:
                    continue
                rec = json.loads(s)
                if not isinstance(rec, dict):
                    return None
                out.append(rec)
    except (OSError, ValueError):
        return None
    return out


# ---------------------------------------------------------------------------
# Version & Layout detection
# ---------------------------------------------------------------------------
def is_v3_index(index_root: Path) -> bool:
    root = Path(index_root)
    if (root / "shards").is_dir():
        return True
    ver = read_json_safe(root / "version.json")
    return int(ver.get("format_version") or 0) >= FORMAT_VERSION_V3


def has_v2_index(index_root: Path) -> bool:
    root = Path(index_root)
    for sub in ("global", "objects"):
        d = root / sub
        if not d.is_dir():
            continue
        if (d / "index.faiss").is_file() or list(d.glob("index_chunk_*.faiss")):
            return True
    return False


def touch_version_file(index_root: Path) -> None:
    write_json_atomic(
        Path(index_root) / "version.json",
        {"format_version": FORMAT_VERSION_V3, "updated": int(time.time())},
    )


def shard_dirs(index_root: Path) -> List[Path]:
    sdir = Path(index_root) / "shards"
    if not sdir.is_dir():
        return []
    return sorted(
        (p for p in sdir.iterdir() if p.is_dir() and (p / "shard.json").is_file()),
        key=lambda p: p.name.lower(),
    )


# ---------------------------------------------------------------------------
# Segment naming & commit
# ---------------------------------------------------------------------------
_SEG_META_RE = re.compile(r"^seg_([A-Za-z0-9_-]+)_(\d+)\.meta\.json$")


def seg_id_for(machine_id: str, gen: int) -> str:
    return f"seg_{machine_id}_{int(gen):06d}"


def _next_gen(mode_dir: Path, machine_id: str) -> int:
    mx = 0
    if mode_dir.is_dir():
        prefix = f"seg_{machine_id}_"
        for p in mode_dir.iterdir():
            name = p.name
            if not name.startswith(prefix):
                continue
            m = _SEG_META_RE.match(name)
            if m:
                mx = max(mx, int(m.group(2)))
                continue
            # Kể cả file không có .meta.json (crash/superseded) -> tăng gen vượt qua để không đụng
            stem = name.split(".", 1)[0]
            tail = stem[len(prefix):]
            if tail.isdigit():
                mx = max(mx, int(tail))
    return mx + 1


def _unlink_seg_files(mode_dir: Path, seg_id: str) -> None:
    suffix = seg_id[4:] if seg_id.startswith("seg_") else seg_id
    for p in (
        mode_dir / f"{seg_id}.faiss",
        mode_dir / f"{seg_id}.jsonl",
        mode_dir / f"{seg_id}.meta.json",
        mode_dir / f"proc_{suffix}.jsonl",
    ):
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass


def cleanup_tmp_files(folder: Path) -> None:
    if not folder.is_dir():
        return
    for p in folder.glob("*.tmp"):
        try:
            p.unlink()
        except OSError:
            pass


def commit_segment(
    mode_dir: Path,
    mode: str,
    machine_id: str,
    vecs: Optional[np.ndarray],
    recs: Sequence[dict],
    *,
    proc_recs: Optional[Sequence[dict]] = None,
    superseded: Optional[Sequence[str]] = None,
    gen: Optional[int] = None,
) -> Optional[str]:
    """Ghi nguyên tử 1 segment bất biến. Niêm phong bằng ``.meta.json`` ở bước cuối."""
    n = len(recs)
    proc_list = list(proc_recs or ())
    if n == 0 and not proc_list and not superseded:
        return None
    mode_dir.mkdir(parents=True, exist_ok=True)
    if gen is None:
        gen = _next_gen(mode_dir, machine_id)
    sid = seg_id_for(machine_id, gen)
    suffix = f"{machine_id}_{int(gen):06d}"

    dim = 0
    if n > 0:
        if vecs is None or len(vecs) != n:
            raise ValueError("Số vector và số metadata không khớp khi commit segment")
        arr = np.ascontiguousarray(vecs, dtype="float32")
        dim = int(arr.shape[1])
        idx = faiss.IndexFlatIP(dim)
        idx.add(arr)
        write_jsonl_atomic(mode_dir / f"{sid}.jsonl", recs)
        write_faiss_atomic(idx, mode_dir / f"{sid}.faiss")
    else:
        write_jsonl_atomic(mode_dir / f"{sid}.jsonl", ())

    if mode == "objects" and proc_list:
        write_jsonl_atomic(mode_dir / f"proc_{suffix}.jsonl", proc_list)

    meta = {
        "seg_id": sid,
        "machine_id": machine_id,
        "gen": int(gen),
        "mode": mode,
        "count": n,
        "dim": dim,
        "committed_at": int(time.time()),
        "committed_ms": int(time.time() * 1000),
        "superseded": sorted(set(str(x) for x in (superseded or ()) if x and x != sid)),
        "has_proc": bool(mode == "objects" and proc_list),
    }
    write_json_atomic(mode_dir / f"{sid}.meta.json", meta)
    return sid


# ---------------------------------------------------------------------------
# Tombstones (CRDT LWW-Element-Set)
# ---------------------------------------------------------------------------
def load_tombstones(mode_dir: Path) -> Dict[str, Tuple[int, int]]:
    """Hợp nhất toàn bộ ``tomb_<machine>.json`` -> ``{rel_path_key: (deleted_mtime, deleted_ts_ms)}``."""
    out: Dict[str, Tuple[int, int]] = {}
    if not mode_dir.is_dir():
        return out
    for p in sorted(mode_dir.glob("tomb_*.json")):
        data = read_json_safe(p)
        deleted = data.get("deleted")
        if not isinstance(deleted, dict):
            continue
        deleted_ts = data.get("deleted_ts") if isinstance(data.get("deleted_ts"), dict) else {}
        fallback_ts = int(data.get("updated_at") or 0) * 1000
        for k, mt in deleted.items():
            try:
                val = int(mt)
            except (TypeError, ValueError):
                continue
            try:
                ts_ms = int(deleted_ts.get(k, fallback_ts))
            except (TypeError, ValueError):
                ts_ms = fallback_ts
            ks = str(k)
            cand = (val, ts_ms)
            prev = out.get(ks)
            if prev is None or cand > prev:
                out[ks] = cand
    return out


def _is_tombstoned(rk: str, mt: int, committed_ms: int, tombstones: Dict[str, Tuple[int, int]]) -> bool:
    t = tombstones.get(rk)
    if t is None:
        return False
    t_mt, t_ts = t
    if mt < t_mt:
        return True
    if mt > t_mt:
        return False
    return committed_ms <= t_ts


def update_tombstones(
    mode_dir: Path,
    machine_id: str,
    entries: Dict[str, int],
    *,
    revived: Iterable[str] = (),
) -> None:
    revived_set = {str(k) for k in revived if k}
    if not entries and not revived_set:
        return
    p = mode_dir / f"tomb_{machine_id}.json"
    if not entries and not p.is_file():
        return
    mode_dir.mkdir(parents=True, exist_ok=True)
    cur = read_json_safe(p)
    deleted = dict(cur.get("deleted") or {}) if isinstance(cur.get("deleted"), dict) else {}
    deleted_ts = dict(cur.get("deleted_ts") or {}) if isinstance(cur.get("deleted_ts"), dict) else {}
    now_ms = int(time.time() * 1000)
    changed = False
    for rk in revived_set:
        if rk in deleted:
            del deleted[rk]
            deleted_ts.pop(rk, None)
            changed = True
    for k, mt in entries.items():
        ks = str(k)
        val = int(mt)
        prev = deleted.get(ks)
        prev_ts = int(deleted_ts.get(ks, 0)) if ks in deleted_ts else 0
        if prev is None or (val, now_ms) > (int(prev), prev_ts):
            deleted[ks] = val
            deleted_ts[ks] = now_ms
            changed = True
    if not changed and p.is_file():
        return
    write_json_atomic(
        p,
        {
            "machine_id": machine_id,
            "updated_at": int(time.time()),
            "deleted": deleted,
            "deleted_ts": deleted_ts,
        },
    )


def merge_tombstone_files(dst_mode_dir: Path, src_mode_dir: Path) -> int:
    """Chép/hợp nhất mọi ``tomb_*.json`` từ src sang dst (lấy max mtime)."""
    if not src_mode_dir.is_dir():
        return 0
    dst_mode_dir.mkdir(parents=True, exist_ok=True)
    updated = 0
    for sp in sorted(src_mode_dir.glob("tomb_*.json")):
        sdata = read_json_safe(sp)
        sdel = sdata.get("deleted")
        if not isinstance(sdel, dict):
            continue
        s_ts = sdata.get("deleted_ts") if isinstance(sdata.get("deleted_ts"), dict) else {}
        s_fb = int(sdata.get("updated_at") or 0) * 1000
        dp = dst_mode_dir / sp.name
        ddata = read_json_safe(dp) if dp.is_file() else {}
        ddel = dict(ddata.get("deleted") or {}) if isinstance(ddata.get("deleted"), dict) else {}
        d_ts = dict(ddata.get("deleted_ts") or {}) if isinstance(ddata.get("deleted_ts"), dict) else {}
        d_fb = int(ddata.get("updated_at") or 0) * 1000
        changed = not dp.is_file()
        for k, mt in sdel.items():
            try:
                val = int(mt)
            except (TypeError, ValueError):
                continue
            try:
                ts_val = int(s_ts.get(k, s_fb))
            except (TypeError, ValueError):
                ts_val = s_fb
            prev = ddel.get(k)
            prev_ts = int(d_ts.get(k, d_fb)) if prev is not None else -1
            if prev is None or (val, ts_val) > (int(prev), prev_ts):
                ddel[k] = val
                d_ts[k] = ts_val
                changed = True
        if changed:
            write_json_atomic(
                dp,
                {
                    "machine_id": str(sdata.get("machine_id") or ddata.get("machine_id") or ""),
                    "updated_at": max(int(sdata.get("updated_at") or 0), int(ddata.get("updated_at") or 0), int(time.time())),
                    "deleted": ddel,
                    "deleted_ts": d_ts,
                },
            )
            updated += 1
    return updated


# ---------------------------------------------------------------------------
# Reading & Validating Segments in a Shard
# ---------------------------------------------------------------------------
@dataclass
class SegmentData:
    seg_id: str
    machine_id: str
    gen: int
    committed_at: int
    committed_ms: int
    mode: str
    meta: dict
    index: object  # faiss Index or None when count == 0
    records: List[dict]
    proc_records: List[dict] = field(default_factory=list)
    superseded: List[str] = field(default_factory=list)


@dataclass
class LoadedShardMode:
    records: List[dict] = field(default_factory=list)
    vectors: Optional[np.ndarray] = None
    proc_records: List[dict] = field(default_factory=list)
    segments: List[SegmentData] = field(default_factory=list)
    all_superseded: Set[str] = field(default_factory=set)
    tombstones: Dict[str, int] = field(default_factory=dict)
    corrupt_segments: List[str] = field(default_factory=list)
    dim: Optional[int] = None


def collect_superseded_ids(mode_dir: Path) -> Set[str]:
    out: Set[str] = set()
    if not mode_dir.is_dir():
        return out
    for mp in mode_dir.glob("seg_*.meta.json"):
        meta = read_json_safe(mp)
        for sid in meta.get("superseded") or ():
            if sid:
                out.add(str(sid))
    return out


def _read_single_segment(mode_dir: Path, meta_path: Path) -> Tuple[Optional[SegmentData], Optional[str]]:
    meta = read_json_safe(meta_path)
    sid = str(meta.get("seg_id") or "")
    if not sid:
        return None, meta_path.name
    try:
        count = int(meta.get("count", -1))
        gen = int(meta.get("gen", 0))
        committed_at = int(meta.get("committed_at", 0))
        committed_ms = int(meta.get("committed_ms", committed_at * 1000))
    except (TypeError, ValueError):
        return None, sid
    if count < 0:
        return None, sid
    recs = read_jsonl_strict(mode_dir / f"{sid}.jsonl")
    if recs is None or len(recs) != count:
        return None, sid
    idx = None
    if count > 0:
        fpath = mode_dir / f"{sid}.faiss"
        if not fpath.is_file():
            return None, sid
        try:
            idx = faiss.read_index(str(fpath))
        except Exception:
            return None, sid
        if idx.ntotal != count:
            return None, sid

    proc_recs: List[dict] = []
    suffix = sid[4:] if sid.startswith("seg_") else sid
    ppath = mode_dir / f"proc_{suffix}.jsonl"
    if ppath.is_file():
        pr = read_jsonl_strict(ppath)
        if pr is None:
            return None, sid
        proc_recs = pr

    return (
        SegmentData(
            seg_id=sid,
            machine_id=str(meta.get("machine_id") or ""),
            gen=gen,
            committed_at=committed_at,
            committed_ms=committed_ms,
            mode=str(meta.get("mode") or mode_dir.name),
            meta=meta,
            index=idx,
            records=recs,
            proc_records=proc_recs,
            superseded=[str(x) for x in (meta.get("superseded") or ()) if x],
        ),
        None,
    )


def _rec_rel_key(rec: dict, is_cloud_shard: bool, shard_root: str) -> str:
    rp = rec.get("rel_path")
    if not rp and rec.get("path"):
        rp = rel_path_of(rec["path"], shard_root, is_cloud_shard) if shard_root else rec["path"]
    return rel_path_key(str(rp or ""), is_cloud_shard)


def _rec_mtime(rec: dict) -> int:
    if "mtime" not in rec or rec["mtime"] is None:
        return 0
    try:
        return int(rec["mtime"])
    except (TypeError, ValueError):
        return 0


def load_shard_mode(
    shard_dir: Path,
    mode: str,
    *,
    cleanup_superseded: bool = False,
    is_cloud_shard: bool = False,
    shard_root: str = "",
) -> LoadedShardMode:
    """Nạp toàn bộ segment hợp lệ (từ mọi máy) trong 1 mode của 1 shard."""
    mode_dir = Path(shard_dir) / mode
    res = LoadedShardMode()
    if not mode_dir.is_dir():
        return res

    if cleanup_superseded:
        cleanup_tmp_files(mode_dir)

    raw_metas = sorted(mode_dir.glob("seg_*.meta.json"))
    all_sup = collect_superseded_ids(mode_dir)
    res.all_superseded = set(all_sup)

    valid_segs: List[SegmentData] = []
    for mp in raw_metas:
        meta = read_json_safe(mp)
        sid = str(meta.get("seg_id") or "")
        if sid and sid in all_sup:
            if cleanup_superseded:
                _unlink_seg_files(mode_dir, sid)
            continue
        seg, bad = _read_single_segment(mode_dir, mp)
        if seg is None:
            if bad:
                res.corrupt_segments.append(bad)
            continue
        if seg.seg_id in all_sup:
            if cleanup_superseded:
                _unlink_seg_files(mode_dir, seg.seg_id)
            continue
        valid_segs.append(seg)

    # Dọn các file seg_* mồ côi nằm trong all_sup (khi .meta.json cũ đã bị xoá trước đó)
    if cleanup_superseded and all_sup:
        for sid in all_sup:
            _unlink_seg_files(mode_dir, sid)

    valid_segs.sort(key=lambda s: (s.committed_ms, s.gen, s.seg_id))
    res.segments = valid_segs
    tombstones = load_tombstones(mode_dir)
    res.tombstones = tombstones

    if mode == "global":
        # Với cùng 1 rel_path_key: giữ bản có (mtime, committed_ms, gen, seg_id) cao nhất
        best: Dict[str, Tuple[Tuple[int, int, int, str], int, int, dict]] = {}
        for s_ord, seg in enumerate(valid_segs):
            if seg.index is not None and res.dim is None:
                res.dim = int(seg.index.d)
            for row_i, rec in enumerate(seg.records):
                if not rec or not (rec.get("rel_path") or rec.get("path")):
                    continue
                rk = _rec_rel_key(rec, is_cloud_shard, shard_root)
                mt = _rec_mtime(rec)
                if _is_tombstoned(rk, mt, seg.committed_ms, tombstones):
                    continue
                prio = (mt, seg.committed_ms, seg.gen, seg.seg_id)
                cur = best.get(rk)
                if cur is None or prio > cur[0]:
                    best[rk] = (prio, s_ord, row_i, rec)

        winners = sorted(best.values(), key=lambda x: (x[1], x[2]))
        if winners:
            seg_vecs_cache: Dict[int, np.ndarray] = {}
            rows_vecs: List[np.ndarray] = []
            out_recs: List[dict] = []
            for _prio, s_ord, row_i, rec in winners:
                if s_ord not in seg_vecs_cache:
                    idx = valid_segs[s_ord].index
                    seg_vecs_cache[s_ord] = idx.reconstruct_n(0, idx.ntotal) if idx is not None and idx.ntotal else np.zeros((0, 0), dtype="float32")
                rows_vecs.append(seg_vecs_cache[s_ord][row_i])
                out_recs.append(rec)
            res.records = out_recs
            res.vectors = np.stack(rows_vecs, axis=0).astype("float32")
        return res

    # mode == "objects"
    # Tìm phiên bản (mtime, committed_at, gen, seg_id) mới nhất cho mỗi rel_path_key
    latest_ver: Dict[str, Tuple[int, int, int, str]] = {}
    latest_proc: Dict[str, Tuple[Tuple[int, int, int, str], dict]] = {}
    for seg in valid_segs:
        if seg.index is not None and res.dim is None:
            res.dim = int(seg.index.d)
        for pr in seg.proc_records:
            if not pr or not (pr.get("rel_path") or pr.get("path")):
                continue
            rk = _rec_rel_key(pr, is_cloud_shard, shard_root)
            mt = _rec_mtime(pr)
            if _is_tombstoned(rk, mt, seg.committed_ms, tombstones):
                continue
            ver = (mt, seg.committed_ms, seg.gen, seg.seg_id)
            if rk not in latest_ver or ver > latest_ver[rk]:
                latest_ver[rk] = ver
            if rk not in latest_proc or ver > latest_proc[rk][0]:
                latest_proc[rk] = (ver, pr)
        for rec in seg.records:
            if not rec or not (rec.get("rel_path") or rec.get("path")):
                continue
            rk = _rec_rel_key(rec, is_cloud_shard, shard_root)
            mt = _rec_mtime(rec)
            if _is_tombstoned(rk, mt, seg.committed_ms, tombstones):
                continue
            ver = (mt, seg.committed_ms, seg.gen, seg.seg_id)
            if rk not in latest_ver or ver > latest_ver[rk]:
                latest_ver[rk] = ver

    seen_boxes: Set[Tuple[str, tuple]] = set()
    kept: List[Tuple[int, int, dict]] = []
    for s_ord, seg in enumerate(valid_segs):
        for row_i, rec in enumerate(seg.records):
            if not rec or not (rec.get("rel_path") or rec.get("path")):
                continue
            box = rec.get("box")
            if not isinstance(box, list) or len(box) != 4:
                continue
            rk = _rec_rel_key(rec, is_cloud_shard, shard_root)
            mt = _rec_mtime(rec)
            if _is_tombstoned(rk, mt, seg.committed_ms, tombstones):
                continue
            win = latest_ver.get(rk)
            if win is None:
                continue
            # Chỉ giữ box thuộc lần chạy thắng cuộc (tránh trộn 2 lần quét / hoặc file đã đổi thành 0 vật thể)
            if (mt, seg.committed_ms, seg.gen, seg.seg_id) != win:
                continue
            try:
                bk = (rk, tuple(int(v) for v in box))
            except (TypeError, ValueError):
                continue
            if bk in seen_boxes:
                continue
            seen_boxes.add(bk)
            kept.append((s_ord, row_i, rec))

    if kept:
        seg_vecs_cache = {}
        rows_vecs = []
        out_recs = []
        for s_ord, row_i, rec in kept:
            if s_ord not in seg_vecs_cache:
                idx = valid_segs[s_ord].index
                seg_vecs_cache[s_ord] = idx.reconstruct_n(0, idx.ntotal) if idx is not None and idx.ntotal else np.zeros((0, 0), dtype="float32")
            rows_vecs.append(seg_vecs_cache[s_ord][row_i])
            out_recs.append(rec)
        res.records = out_recs
        res.vectors = np.stack(rows_vecs, axis=0).astype("float32")
    res.proc_records = [v[1] for v in latest_proc.values()]
    return res


def compact_machine_segments(
    shard_dir: Path,
    mode: str,
    machine_id: str,
    *,
    force: bool = False,
    max_segments: int = MAX_MACHINE_SEGMENTS,
    is_cloud_shard: bool = False,
    shard_root: str = "",
) -> Optional[str]:
    """Gộp các segment của riêng ``machine_id`` thành 1 segment mới kèm danh sách ``superseded``.

    Không bao giờ đụng tới segment của máy khác.
    """
    mode_dir = Path(shard_dir) / mode
    if not mode_dir.is_dir():
        return None
    loaded = load_shard_mode(
        shard_dir,
        mode,
        cleanup_superseded=True,
        is_cloud_shard=is_cloud_shard,
        shard_root=shard_root,
    )
    own_segs = [s for s in loaded.segments if s.machine_id == machine_id]
    if not own_segs:
        return None
    if not force and len(own_segs) <= max_segments:
        return None

    own_ids = {s.seg_id for s in own_segs}
    superseded: Set[str] = set(own_ids) | set(loaded.all_superseded)
    tombstones = loaded.tombstones

    recs_out: List[dict] = []
    vecs_out: List[np.ndarray] = []
    proc_out: List[dict] = []

    if mode == "global":
        best: Dict[str, Tuple[Tuple[int, int, int, str], int, int, dict]] = {}
        for s_ord, seg in enumerate(own_segs):
            for row_i, rec in enumerate(seg.records):
                if not rec or not (rec.get("rel_path") or rec.get("path")):
                    continue
                rk = _rec_rel_key(rec, is_cloud_shard, shard_root)
                mt = _rec_mtime(rec)
                if _is_tombstoned(rk, mt, seg.committed_ms, tombstones):
                    continue
                prio = (mt, seg.committed_ms, seg.gen, seg.seg_id)
                cur = best.get(rk)
                if cur is None or prio > cur[0]:
                    best[rk] = (prio, s_ord, row_i, rec)
        winners = sorted(best.values(), key=lambda x: (x[1], x[2]))
        cache_v: Dict[int, np.ndarray] = {}
        for _p, s_ord, row_i, rec in winners:
            if s_ord not in cache_v:
                idx = own_segs[s_ord].index
                cache_v[s_ord] = idx.reconstruct_n(0, idx.ntotal) if idx is not None and idx.ntotal else np.zeros((0, 0), dtype="float32")
            vecs_out.append(cache_v[s_ord][row_i])
            recs_out.append(rec)
    else:
        latest_ver: Dict[str, Tuple[int, int, int, str]] = {}
        latest_proc: Dict[str, Tuple[Tuple[int, int, int, str], dict]] = {}
        for seg in own_segs:
            for pr in seg.proc_records:
                if not pr or not (pr.get("rel_path") or pr.get("path")):
                    continue
                rk = _rec_rel_key(pr, is_cloud_shard, shard_root)
                mt = _rec_mtime(pr)
                if _is_tombstoned(rk, mt, seg.committed_ms, tombstones):
                    continue
                ver = (mt, seg.committed_ms, seg.gen, seg.seg_id)
                if rk not in latest_ver or ver > latest_ver[rk]:
                    latest_ver[rk] = ver
                if rk not in latest_proc or ver > latest_proc[rk][0]:
                    latest_proc[rk] = (ver, pr)
            for rec in seg.records:
                if not rec or not (rec.get("rel_path") or rec.get("path")):
                    continue
                rk = _rec_rel_key(rec, is_cloud_shard, shard_root)
                mt = _rec_mtime(rec)
                if _is_tombstoned(rk, mt, seg.committed_ms, tombstones):
                    continue
                ver = (mt, seg.committed_ms, seg.gen, seg.seg_id)
                if rk not in latest_ver or ver > latest_ver[rk]:
                    latest_ver[rk] = ver
        seen_boxes: Set[Tuple[str, tuple]] = set()
        cache_v = {}
        for s_ord, seg in enumerate(own_segs):
            for row_i, rec in enumerate(seg.records):
                box = rec.get("box")
                if not isinstance(box, list) or len(box) != 4:
                    continue
                rk = _rec_rel_key(rec, is_cloud_shard, shard_root)
                mt = _rec_mtime(rec)
                if _is_tombstoned(rk, mt, seg.committed_ms, tombstones):
                    continue
                if (mt, seg.committed_ms, seg.gen, seg.seg_id) != latest_ver.get(rk):
                    continue
                bk = (rk, tuple(int(v) for v in box))
                if bk in seen_boxes:
                    continue
                seen_boxes.add(bk)
                if s_ord not in cache_v:
                    idx = seg.index
                    cache_v[s_ord] = idx.reconstruct_n(0, idx.ntotal) if idx is not None and idx.ntotal else np.zeros((0, 0), dtype="float32")
                vecs_out.append(cache_v[s_ord][row_i])
                recs_out.append(rec)
        proc_out = [v[1] for v in latest_proc.values()]

    vec_arr = np.stack(vecs_out, axis=0).astype("float32") if vecs_out else None
    new_sid = commit_segment(
        mode_dir,
        mode,
        machine_id,
        vec_arr,
        recs_out,
        proc_recs=proc_out,
        superseded=sorted(superseded),
    )
    for old_sid in own_ids:
        if old_sid != new_sid:
            _unlink_seg_files(mode_dir, old_sid)
    return new_sid


# ---------------------------------------------------------------------------
# Shard Metadata, Bindings & 5-Tier Matching
# ---------------------------------------------------------------------------
def read_shard_meta(shard_dir: Path) -> dict:
    return read_json_safe(Path(shard_dir) / "shard.json")


def read_all_bindings(shard_dir: Path) -> Dict[str, dict]:
    bdir = Path(shard_dir) / "bindings"
    out: Dict[str, dict] = {}
    if not bdir.is_dir():
        return out
    for p in sorted(bdir.glob("*.json")):
        d = read_json_safe(p)
        if d:
            mid = str(d.get("machine_id") or p.stem)
            out[mid] = d
    return out


def write_binding(
    shard_dir: Path,
    machine_id: str,
    root_id: RootIdentity,
    *,
    active: bool = True,
) -> Path:
    import platform

    dst = Path(shard_dir) / "bindings" / f"{machine_id}.json"
    data = {
        "machine_id": machine_id,
        "hostname": platform.node() or "",
        "configured_root": root_id.configured_root,
        "resolved_root": root_id.resolved_root,
        "unc_root": root_id.unc_root,
        "drive_letter": root_id.drive_letter,
        "vol_serial": root_id.vol_serial,
        "vol_label": root_id.vol_label,
        "active": bool(active),
        "updated_at": int(time.time()),
    }
    write_json_atomic(dst, data)
    return dst


def _overlap_fingerprint_matches(shard_meta: dict, local_root: str) -> bool:
    """Mức 4: Kiểm tra 20 đường dẫn mẫu của shard xem có trùng ít nhất 1 file trên thư mục local không."""
    samples = [str(s) for s in (shard_meta.get("sample_rel_paths") or ()) if s][:MAX_SAMPLE_REL_PATHS]
    if not samples:
        return True  # shard chưa có dữ liệu mẫu
    if not local_root or not os.path.isdir(local_root):
        return False
    for rel in samples:
        cand = join_root_rel(local_root, rel, cloud_root=False)
        if os.path.exists(cand):
            return True
    # Thư mục local đang trống hoàn toàn thì vẫn cho gắn chung; nếu có file mà 0 trùng -> tách shard!
    try:
        with os.scandir(local_root) as it:
            for _ in it:
                return False
    except OSError:
        return False
    return True


def _unique_shard_dir(shards_root: Path, base_id: str) -> Tuple[str, Path]:
    cand = base_id
    n = 1
    while (shards_root / cand).exists():
        n += 1
        cand = f"{base_id}_{n}"
    return cand, shards_root / cand


def match_or_create_shard(
    index_root: Path,
    root_id: RootIdentity,
    *,
    model: str = DEFAULT_CLIP_MODEL,
    pretrained: str = DEFAULT_CLIP_PRETRAINED,
    dim: int = 0,
    yolo_model: str = "",
    det_conf: float = 0.25,
    det_iou: float = 0.45,
    det_imgsz: int = 640,
    min_box_ratio: float = 0.02,
    machine_id: Optional[str] = None,
    active: bool = True,
) -> Path:
    """Khớp hoặc tạo Shard theo đúng 5 mức ưu tiên trong PLAN_V3_1.md §B3.2."""
    mid = machine_id or get_machine_id()
    index_root = Path(index_root)
    shards_root = index_root / "shards"
    existing = shard_dirs(index_root)

    def _same_local_path(a: str, b: str) -> bool:
        if not a or not b:
            return False
        return os.path.normcase(normalize_root_path(a)) == os.path.normcase(normalize_root_path(b))

    # Mức 1: Đã có bindings/<machine_id>.json khớp đường dẫn/URI trên máy này
    for sd in existing:
        smeta = read_shard_meta(sd)
        bindings = read_all_bindings(sd)
        b = bindings.get(mid)
        if not b:
            continue
        if root_id.kind == "cloud":
            if smeta.get("canonical_uri") == root_id.canonical_uri or strip_label(b.get("configured_root", "")) == root_id.resolved_root:
                write_binding(sd, mid, root_id, active=active)
                return sd
        elif root_id.kind == "smb":
            if smeta.get("canonical_uri") == root_id.canonical_uri or _same_local_path(b.get("configured_root", ""), root_id.configured_root):
                write_binding(sd, mid, root_id, active=active)
                return sd
        else:
            if _same_local_path(b.get("resolved_root", ""), root_id.resolved_root) or _same_local_path(b.get("configured_root", ""), root_id.configured_root):
                b_serial = str(b.get("vol_serial") or "")
                if not b_serial or not root_id.vol_serial or b_serial.upper() == root_id.vol_serial.upper():
                    write_binding(sd, mid, root_id, active=active)
                    return sd

    # Mức 2: Khớp canonical_uri cho SMB hoặc Cloud (Z:\Design <-> \\192.168.1.50\Share\Design)
    if root_id.kind in ("smb", "cloud") and root_id.canonical_uri:
        for sd in existing:
            smeta = read_shard_meta(sd)
            if smeta.get("kind") == root_id.kind and smeta.get("canonical_uri") == root_id.canonical_uri:
                write_binding(sd, mid, root_id, active=active)
                return sd

    # Mức 3: Khớp vol_serial + rel_root.casefold() cho ổ Local / ổ cứng rời đổi chữ cái
    if root_id.kind == "local" and root_id.vol_serial:
        for sd in existing:
            smeta = read_shard_meta(sd)
            if smeta.get("kind") != "local":
                continue
            s_serial = str(smeta.get("vol_serial") or "").upper()
            s_rel = str(smeta.get("rel_root") or "").replace("/", "\\").strip("\\").casefold()
            r_rel = str(root_id.rel_root or "").replace("/", "\\").strip("\\").casefold()
            if s_serial and s_serial == root_id.vol_serial.upper() and s_rel == r_rel:
                write_binding(sd, mid, root_id, active=active)
                return sd

    # Mức 4: Hai ổ cứng Local khác vol_serial nhưng cùng thư mục đồng bộ (chỉ khi rel_root != "")
    if root_id.kind == "local" and root_id.rel_root:
        for sd in existing:
            smeta = read_shard_meta(sd)
            if smeta.get("kind") != "local":
                continue
            if not smeta.get("rel_root"):
                continue  # Tuyệt đối KHÔNG gộp 2 ổ đĩa trần D:\ khác vol_serial!
            bindings = read_all_bindings(sd)
            cand_paths = [b.get("configured_root", "") for b in bindings.values()] + [
                b.get("resolved_root", "") for b in bindings.values()
            ]
            if any(_same_local_path(cp, root_id.resolved_root) for cp in cand_paths):
                if _overlap_fingerprint_matches(smeta, root_id.resolved_root):
                    write_binding(sd, mid, root_id, active=active)
                    return sd

    # Mức 5 (Tạo mới): Tạo thư mục shard mới
    sid, sdir = _unique_shard_dir(shards_root, root_id.shard_id)
    sdir.mkdir(parents=True, exist_ok=True)
    meta = {
        "format_version": FORMAT_VERSION_V3,
        "shard_id": sid,
        "kind": root_id.kind,
        "canonical_uri": root_id.canonical_uri,
        "unc_root": root_id.unc_root,
        "vol_serial": root_id.vol_serial,
        "vol_label": root_id.vol_label,
        "rel_root": root_id.rel_root,
        "sample_rel_paths": [],
        "model": model,
        "pretrained": pretrained,
        "dim": dim,
        "yolo_model": yolo_model,
        "det_conf": det_conf,
        "det_iou": det_iou,
        "det_imgsz": det_imgsz,
        "min_box_ratio": min_box_ratio,
        "created_by": mid,
        "created_at": int(time.time()),
    }
    write_json_atomic(sdir / "shard.json", meta)
    write_binding(sdir, mid, root_id, active=active)
    touch_version_file(index_root)
    return sdir


def resolve_shard_root(
    shard_dir: Path,
    *,
    machine_id: Optional[str] = None,
    mapped: Optional[Sequence[Tuple[str, str]]] = None,
    local_volumes: Optional[Dict[str, Tuple[str, str, int]]] = None,
) -> dict:
    """Suy ra đường dẫn hiệu lực của Shard trên máy hiện tại (tự xử lý ổ map & đổi chữ cái ổ)."""
    from . import netdrive

    mid = machine_id or get_machine_id()
    sdir = Path(shard_dir)
    smeta = read_shard_meta(sdir)
    bindings = read_all_bindings(sdir)
    kind = str(smeta.get("kind") or "local")
    mapped_list = list(mapped) if mapped is not None else list(netdrive.mapped_drives())
    vols = local_volumes if local_volumes is not None else list_local_volumes()

    own = bindings.get(mid)
    has_binding = own is not None
    active_binding = bool(own.get("active")) if own else False

    resolved = ""
    configured = ""
    drive_letter = ""
    unc_root = str(smeta.get("unc_root") or "")
    vol_serial = str(smeta.get("vol_serial") or "")
    vol_label = str(smeta.get("vol_label") or "")
    rel_root = str(smeta.get("rel_root") or "")
    foreign_offline = False

    if kind == "cloud":
        if own:
            configured = str(own.get("configured_root") or "")
            resolved = str(own.get("resolved_root") or strip_label(configured))
        else:
            for b in bindings.values():
                configured = str(b.get("configured_root") or "")
                resolved = str(b.get("resolved_root") or strip_label(configured))
                if resolved:
                    break
            if not resolved:
                resolved = str(smeta.get("canonical_uri") or "")
        disp = root_id_display(configured or resolved, kind, "", "")
        return {
            "shard_id": smeta.get("shard_id") or sdir.name,
            "shard_dir": sdir,
            "kind": kind,
            "configured_root": configured or resolved,
            "resolved_root": resolved,
            "unc_root": "",
            "drive_letter": "",
            "vol_serial": "",
            "vol_label": "",
            "rel_root": "",
            "display_label": disp,
            "has_local_binding": has_binding,
            "active_binding": active_binding,
            "foreign_offline": False,
            "online": True,
            "meta": smeta,
            "bindings": bindings,
        }

    if kind == "smb":
        mapped_letters = {
            (str(ml).strip().rstrip("\\/")[:2].upper() + (":" if len(str(ml).strip().rstrip("\\/")) == 1 else ""))
            for ml, _rem in mapped_list
        }
        if own:
            configured = str(own.get("configured_root") or "")
            resolved = str(own.get("resolved_root") or configured)
            drive_letter = str(own.get("drive_letter") or "")
            unc_root = str(own.get("unc_root") or unc_root)
            # Nếu binding lưu Z:\... mà phiên hiện tại chưa map Z: -> dùng unc_root dự phòng (không chạm mạng)
            if drive_letter and resolved.upper().startswith(drive_letter.upper()):
                if unc_root and drive_letter.upper() not in mapped_letters and not os.path.isdir(drive_letter + "\\"):
                    resolved = unc_root
        else:
            if not unc_root:
                for b in bindings.values():
                    if b.get("unc_root"):
                        unc_root = str(b["unc_root"])
                        break
            if unc_root:
                ltr, lpath = _reverse_mapped_letter(unc_root, mapped_list)
                drive_letter = ltr
                resolved = unc_root
                configured = lpath or unc_root
            else:
                for b in bindings.values():
                    resolved = str(b.get("resolved_root") or b.get("configured_root") or "")
                    configured = str(b.get("configured_root") or resolved)
                    if resolved:
                        break
        if unc_root and not drive_letter:
            drive_letter, _ = _reverse_mapped_letter(unc_root, mapped_list)
        disp = root_id_display(resolved, kind, drive_letter, unc_root)
        return {
            "shard_id": smeta.get("shard_id") or sdir.name,
            "shard_dir": sdir,
            "kind": kind,
            "configured_root": configured or resolved,
            "resolved_root": resolved,
            "unc_root": unc_root,
            "drive_letter": drive_letter,
            "vol_serial": "",
            "vol_label": "",
            "rel_root": rel_root,
            "display_label": disp,
            "has_local_binding": has_binding,
            "active_binding": active_binding,
            "foreign_offline": False,
            "online": bool(resolved),
            "meta": smeta,
            "bindings": bindings,
        }

    # kind == "local"
    if own:
        configured = str(own.get("configured_root") or "")
        resolved = str(own.get("resolved_root") or configured)
        drive_letter = str(own.get("drive_letter") or "")
        vol_serial = str(own.get("vol_serial") or vol_serial)
        vol_label = str(own.get("vol_label") or vol_label)
        # Tự theo dõi ổ rời nếu đổi chữ cái trên cùng máy
        if vol_serial and vol_serial.upper() in {k.upper(): v for k, v in vols.items()}:
            vols_up = {k.upper(): v for k, v in vols.items()}
            new_ltr, new_lbl, _ = vols_up[vol_serial.upper()]
            if drive_letter and new_ltr.upper() != drive_letter.upper():
                drive_letter = new_ltr.upper()
                vol_label = new_lbl or vol_label
                resolved = join_root_rel(drive_letter + "\\", rel_root, cloud_root=False)
        elif vol_serial and vols and not os.path.isdir(resolved):
            foreign_offline = True
    else:
        vols_up = {k.upper(): v for k, v in vols.items()}
        if vol_serial and vol_serial.upper() in vols_up:
            new_ltr, new_lbl, _ = vols_up[vol_serial.upper()]
            drive_letter = new_ltr.upper()
            vol_label = new_lbl or vol_label
            resolved = join_root_rel(drive_letter + "\\", rel_root, cloud_root=False)
            configured = resolved
        else:
            for b in bindings.values():
                configured = str(b.get("configured_root") or "")
                resolved = str(b.get("resolved_root") or configured)
                drive_letter = str(b.get("drive_letter") or "")
                if resolved:
                    break
            # Nếu ổ có vol_serial mà máy này không gắn ổ đó (kể cả máy này cũng có ổ D:\ khác serial) -> foreign_offline!
            if vol_serial and vols and vol_serial.upper() not in vols_up:
                foreign_offline = True
            elif not rel_root:
                # Ổ đĩa trần (D:\) của máy khác chưa binding trên máy này -> cô lập!
                foreign_offline = True

    online = (not foreign_offline) and bool(resolved and os.path.isdir(resolved))
    disp = root_id_display(resolved, kind, drive_letter, "", vol_label, rel_root)
    return {
        "shard_id": smeta.get("shard_id") or sdir.name,
        "shard_dir": sdir,
        "kind": kind,
        "configured_root": configured or resolved,
        "resolved_root": resolved,
        "unc_root": "",
        "drive_letter": drive_letter,
        "vol_serial": vol_serial,
        "vol_label": vol_label,
        "rel_root": rel_root,
        "display_label": disp,
        "has_local_binding": has_binding,
        "active_binding": active_binding,
        "foreign_offline": foreign_offline,
        "online": online,
        "meta": smeta,
        "bindings": bindings,
    }


def root_id_display(
    resolved: str,
    kind: str,
    drive_letter: str = "",
    unc_root: str = "",
    vol_label: str = "",
    rel_root: str = "",
) -> str:
    if kind == "cloud":
        from .launcher import root_display
        return root_display(resolved)
    if kind == "smb":
        u = unc_root or resolved
        return f"🌐 {drive_letter} · {u}" if drive_letter else f"🌐 {u}"
    if not rel_root and drive_letter:
        return f"💾 {drive_letter}\\ ({vol_label})" if vol_label else f"💾 {drive_letter}\\"
    return f"📁 {resolved}"


def update_shard_meta(shard_dir: Path, **updates) -> dict:
    p = Path(shard_dir) / "shard.json"
    meta = read_shard_meta(shard_dir)
    meta.update(updates)
    write_json_atomic(p, meta)
    return meta


def append_shard_samples(shard_dir: Path, rel_paths: Iterable[str]) -> None:
    meta = read_shard_meta(shard_dir)
    cur = list(meta.get("sample_rel_paths") or [])
    seen = {str(x) for x in cur}
    added = False
    for rp in rel_paths:
        if len(cur) >= MAX_SAMPLE_REL_PATHS:
            break
        s = str(rp or "")
        if s and s not in seen:
            seen.add(s)
            cur.append(s)
            added = True
    if added:
        meta["sample_rel_paths"] = cur
        write_json_atomic(Path(shard_dir) / "shard.json", meta)


def check_v3_models(index_root: Path, model: str, pretrained: str) -> Optional[str]:
    for sd in shard_dirs(index_root):
        smeta = read_shard_meta(sd)
        sm = smeta.get("model")
        sp = smeta.get("pretrained")
        if sm and (sm, sp) != (model, pretrained):
            # Chỉ báo lỗi nếu shard thực sự có vector
            has_data = False
            for mode in ("global", "objects"):
                loaded = load_shard_mode(sd, mode)
                if loaded.records:
                    has_data = True
                    break
            if has_data:
                return (
                    f"Shard {sd.name} được tạo bằng model {sm}/{sp}, khác model hiện tại "
                    f"{model}/{pretrained}. Hãy chọn thư mục index khác hoặc tạo lại index."
                )
    return None


def v3_model_info(index_root: Path) -> Tuple[str, str]:
    for sd in shard_dirs(index_root):
        smeta = read_shard_meta(sd)
        if smeta.get("model"):
            return str(smeta["model"]), str(smeta.get("pretrained", ""))
    return DEFAULT_CLIP_MODEL, DEFAULT_CLIP_PRETRAINED


# ---------------------------------------------------------------------------
# Auto-migration v2 -> v3
# ---------------------------------------------------------------------------
def _longest_root_match(path_str: str, roots: Sequence[str]) -> Optional[str]:
    if is_cloud(path_str):
        best = None
        best_len = -1
        for r in roots:
            if not is_cloud(r):
                continue
            base = strip_label(r).rstrip("/")
            if path_str.startswith(base + "/") and len(base) > best_len:
                best = r
                best_len = len(base)
        return best
    pk = path_key(path_str)
    best = None
    best_len = -1
    for r in roots:
        if is_cloud(r):
            continue
        rn = normalize_root_path(r).rstrip("\\")
        rk = os.path.normcase(rn)
        if pk == rk or pk.startswith(rk + "\\") or (rn.endswith(":\\") and pk.startswith(os.path.normcase(rn))):
            if len(rk) > best_len:
                best = r
                best_len = len(rk)
    return best


def _fallback_root_for_path(path_str: str) -> str:
    if is_cloud(path_str):
        from .cloud import CloudURI
        try:
            u = CloudURI.parse(path_str)
            return f"{u.scheme}://{u.account}/{u.root_ref}" if u.root_ref else u.drive
        except ValueError:
            return path_str
    drv = canonical_drive(path_str)
    if drv.startswith("\\\\"):
        return drv
    if len(drv) == 2 and drv[1] == ":":
        return drv + "\\"
    return str(Path(path_str).parent)


def _backup_v2_dir(index_root: Path, log: Log) -> Optional[Path]:
    dst = Path(index_root) / "backups" / time.strftime("v2_%Y%m%d_%H%M%S")
    copied = 0
    for sub in ("global", "objects"):
        folder = Path(index_root) / sub
        if not folder.is_dir():
            continue
        for p in folder.iterdir():
            if p.is_file() and p.suffix in (".faiss", ".jsonl", ".json", ".pending", ".new"):
                (dst / sub).mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, dst / sub / p.name)
                copied += 1
    if copied:
        log(f"Đã sao lưu {copied} file index v2 vào {dst}")
        return dst
    return None


def migrate_v2_to_v3(
    index_root: Path,
    image_roots: Sequence[str] = (),
    log: Log = _noop,
) -> bool:
    """Chuyển đổi index v2 (``global/``, ``objects/``) sang v3 ``shards/`` không chạy lại AI."""
    from .index_store import VectorStore, read_jsonl, valid

    index_root = Path(index_root)
    if is_v3_index(index_root):
        return False
    if not has_v2_index(index_root):
        return False

    _backup_v2_dir(index_root, log)
    mid = get_machine_id()
    roots = list(image_roots or ())

    g_store = VectorStore(index_root / "global", "paths.jsonl", "global", log)
    o_store = VectorStore(index_root / "objects", "objects.jsonl", "objects", log)
    has_g = g_store.exists()
    has_o = o_store.exists()
    if has_g:
        g_store.open(writable=True)
    if has_o:
        o_store.open(writable=True)

    meta_src = g_store.meta if (has_g and g_store.meta.get("model")) else (o_store.meta if has_o else {})
    model = str(meta_src.get("model") or DEFAULT_CLIP_MODEL)
    pretrained = str(meta_src.get("pretrained") or DEFAULT_CLIP_PRETRAINED)
    yolo_model = str((o_store.meta if has_o else {}).get("yolo_model") or "")
    det_conf = float((o_store.meta if has_o else {}).get("det_conf") or 0.25)
    det_iou = float((o_store.meta if has_o else {}).get("det_iou") or 0.45)
    det_imgsz = int((o_store.meta if has_o else {}).get("det_imgsz") or 640)
    min_box_ratio = float((o_store.meta if has_o else {}).get("min_box_ratio") or 0.02)

    shard_cache: Dict[str, Tuple[Path, RootIdentity]] = {}

    def _get_shard(path_str: str) -> Tuple[Path, RootIdentity]:
        owner = _longest_root_match(path_str, roots) or _fallback_root_for_path(path_str)
        ok_key = strip_label(owner) if is_cloud(owner) else os.path.normcase(normalize_root_path(owner))
        if ok_key not in shard_cache:
            rid = inspect_path(owner)
            dim = (g_store.dim or 0) if has_g else (o_store.dim or 0)
            sd = match_or_create_shard(
                index_root,
                rid,
                model=model,
                pretrained=pretrained,
                dim=int(dim or 0),
                yolo_model=yolo_model,
                det_conf=det_conf,
                det_iou=det_iou,
                det_imgsz=det_imgsz,
                min_box_ratio=min_box_ratio,
                machine_id=mid,
                active=any(
                    (strip_label(owner) == strip_label(r) if is_cloud(owner) else os.path.normcase(normalize_root_path(owner)) == os.path.normcase(normalize_root_path(r)))
                    for r in roots
                ),
            )
            shard_cache[ok_key] = (sd, rid)
        return shard_cache[ok_key]

    # Nhóm bản ghi global
    expected_g = 0
    if has_g and g_store.index is not None and g_store.count:
        g_vecs = g_store.index.reconstruct_n(0, g_store.index.ntotal)
        g_groups: Dict[Path, Tuple[RootIdentity, List[int], List[dict]]] = {}
        seen_g: Set[str] = set()
        for i, rec in enumerate(g_store.records):
            if not valid(rec):
                continue
            pk = path_key(rec["path"])
            if pk in seen_g:
                continue
            seen_g.add(pk)
            sd, rid = _get_shard(rec["path"])
            rp = rel_path_of(rec["path"], rid.resolved_root, rid.kind == "cloud")
            new_rec = dict(rec)
            new_rec["rel_path"] = rp
            grp = g_groups.setdefault(sd, (rid, [], []))
            grp[1].append(i)
            grp[2].append(new_rec)
        for sd, (rid, idxs, recs) in g_groups.items():
            sub_vecs = g_vecs[np.asarray(idxs, dtype="int64")]
            commit_segment(sd / "global", "global", mid, sub_vecs, recs)
            append_shard_samples(sd, [r["rel_path"] for r in recs[:MAX_SAMPLE_REL_PATHS]])
            expected_g += len(recs)

    # Nhóm bản ghi objects + processed
    expected_o = 0
    o_groups: Dict[Path, Tuple[RootIdentity, List[int], List[dict]]] = {}
    proc_groups: Dict[Path, List[dict]] = {}
    if has_o:
        proc_path = index_root / "objects" / "processed.jsonl"
        if proc_path.is_file():
            for pr in read_jsonl(proc_path, keep_invalid=False):
                if not pr or not pr.get("path"):
                    continue
                sd, rid = _get_shard(pr["path"])
                rp = rel_path_of(pr["path"], rid.resolved_root, rid.kind == "cloud")
                npr = dict(pr)
                npr["rel_path"] = rp
                proc_groups.setdefault(sd, []).append(npr)

        if o_store.index is not None and o_store.count:
            o_vecs = o_store.index.reconstruct_n(0, o_store.index.ntotal)
            seen_o: Set[Tuple[str, tuple]] = set()
            for i, rec in enumerate(o_store.records):
                if not valid(rec) or not isinstance(rec.get("box"), list) or len(rec["box"]) != 4:
                    continue
                bk = (path_key(rec["path"]), tuple(int(v) for v in rec["box"]))
                if bk in seen_o:
                    continue
                seen_o.add(bk)
                sd, rid = _get_shard(rec["path"])
                rp = rel_path_of(rec["path"], rid.resolved_root, rid.kind == "cloud")
                new_rec = dict(rec)
                new_rec["rel_path"] = rp
                grp = o_groups.setdefault(sd, (rid, [], []))
                grp[1].append(i)
                grp[2].append(new_rec)

        all_o_sds = set(o_groups) | set(proc_groups)
        for sd in all_o_sds:
            rid_i = o_groups.get(sd)
            idxs = rid_i[1] if rid_i else []
            recs = rid_i[2] if rid_i else []
            sub_vecs = o_vecs[np.asarray(idxs, dtype="int64")] if idxs else None
            precs = proc_groups.get(sd, [])
            commit_segment(sd / "objects", "objects", mid, sub_vecs, recs, proc_recs=precs)
            if recs:
                append_shard_samples(sd, [r["rel_path"] for r in recs[:MAX_SAMPLE_REL_PATHS]])
            expected_o += len(recs)

    # Xác nhận tổng vector sau tách khớp đúng trước khi dọn thư mục v2 cũ
    actual_g = sum(len(load_shard_mode(sd, "global").records) for sd in shard_dirs(index_root))
    actual_o = sum(len(load_shard_mode(sd, "objects").records) for sd in shard_dirs(index_root))
    if actual_g != expected_g or actual_o != expected_o:
        raise RuntimeError(
            f"Kiểm tra sau chuyển đổi v2→v3 bị lệch (global {actual_g}!={expected_g}, objects {actual_o}!={expected_o})."
        )

    touch_version_file(index_root)
    for sub in ("global", "objects"):
        old_d = index_root / sub
        if old_d.is_dir():
            shutil.rmtree(old_d, ignore_errors=True)
    log(f"✔ Đã nâng cấp index v2 → v3 ({len(shard_dirs(index_root))} shard, global={actual_g}, objects={actual_o})")
    return True


# ---------------------------------------------------------------------------
# Merged view (cho VectorStore.open(False) bridge & SearchEngine)
# ---------------------------------------------------------------------------
def load_merged_v3_mode(
    index_root: Path,
    mode: str,
    *,
    only_online: bool = False,
    machine_id: Optional[str] = None,
) -> Tuple[Optional[object], List[dict], dict, List[dict]]:
    """Nạp và gộp nhiều shard thành 1 ``(faiss_index, records, meta, proc_records)`` trên RAM."""
    mid = machine_id or get_machine_id()
    sds = shard_dirs(index_root)
    all_recs: List[dict] = []
    all_vecs: List[np.ndarray] = []
    all_proc_map: Dict[str, Tuple[int, dict]] = {}
    seen_paths: Dict[str, Tuple[int, int]] = {}  # resolved_path_key -> (mtime, out_idx)
    latest_obj_mtime: Dict[str, int] = {}
    shard_entries = []
    dim: Optional[int] = None
    first_meta: dict = {}

    for sd in sds:
        info = resolve_shard_root(sd, machine_id=mid)
        smeta = info["meta"]
        if not first_meta and smeta.get("model"):
            first_meta = smeta
        if only_online and info["foreign_offline"]:
            continue
        is_cl = info["kind"] == "cloud"
        rroot = info["resolved_root"]
        loaded = load_shard_mode(sd, mode, is_cloud_shard=is_cl, shard_root=rroot)
        if loaded.dim and dim is None:
            dim = loaded.dim
        if mode == "objects":
            for pr in loaded.proc_records:
                npr = dict(pr)
                if rroot and npr.get("rel_path"):
                    npr["path"] = join_root_rel(rroot, npr["rel_path"], cloud_root=is_cl)
                p = str(npr.get("path") or "")
                if not p:
                    continue
                pk = path_key(p)
                mt = _rec_mtime(npr)
                if mt >= latest_obj_mtime.get(pk, -1):
                    latest_obj_mtime[pk] = mt
                prev_pr = all_proc_map.get(pk)
                if prev_pr is None or mt >= prev_pr[0]:
                    all_proc_map[pk] = (mt, npr)
            for rec in loaded.records:
                rp_p = join_root_rel(rroot, rec["rel_path"], cloud_root=is_cl) if (rroot and rec.get("rel_path")) else str(rec.get("path") or "")
                if rp_p:
                    pk = path_key(rp_p)
                    mt = _rec_mtime(rec)
                    if mt > latest_obj_mtime.get(pk, -1):
                        latest_obj_mtime[pk] = mt
        shard_entries.append((info, loaded))

    seen_obj_boxes: Set[Tuple[str, tuple]] = set()
    for info, loaded in shard_entries:
        if not loaded.records or loaded.vectors is None:
            continue
        is_cl = info["kind"] == "cloud"
        rroot = info["resolved_root"]

        for i, rec in enumerate(loaded.records):
            nrec = dict(rec)
            if rroot and nrec.get("rel_path"):
                nrec["path"] = join_root_rel(rroot, nrec["rel_path"], cloud_root=is_cl)
            p = str(nrec.get("path") or "")
            if not p:
                continue
            nrec["drive"] = canonical_drive(p)
            pk = path_key(p)
            mt = _rec_mtime(nrec)
            if mode == "global":
                prev = seen_paths.get(pk)
                if prev is not None:
                    if mt <= prev[0]:
                        continue
                    out_i = prev[1]
                    all_recs[out_i] = nrec
                    all_vecs[out_i] = loaded.vectors[i]
                    seen_paths[pk] = (mt, out_i)
                    continue
                seen_paths[pk] = (mt, len(all_recs))
                all_recs.append(nrec)
                all_vecs.append(loaded.vectors[i])
            else:
                if mt < latest_obj_mtime.get(pk, 0):
                    continue
                box = nrec.get("box")
                if not isinstance(box, list) or len(box) != 4:
                    continue
                bk = (pk, tuple(int(v) for v in box))
                if bk in seen_obj_boxes:
                    continue
                seen_obj_boxes.add(bk)
                all_recs.append(nrec)
                all_vecs.append(loaded.vectors[i])

    idx = None
    if all_vecs and dim:
        mat = np.stack(all_vecs, axis=0).astype("float32")
        idx = faiss.IndexFlatIP(int(mat.shape[1]))
        idx.add(mat)

    meta_out = dict(first_meta)
    meta_out.update({
        "version": FORMAT_VERSION_V3,
        "mode": mode,
        "count": len(all_recs),
        "dim": dim,
    })
    all_proc = [v[1] for v in all_proc_map.values()]
    return idx, all_recs, meta_out, all_proc


def canonical_file_id_from_shard(smeta: dict, rel_path: str, resolved_path: str = "") -> str:
    """Tạo khoá file chuẩn bất biến giữa shard cha và shard con."""
    kind = str(smeta.get("kind") or "local")
    if kind == "cloud":
        from .cloud import CloudURI
        if resolved_path:
            try:
                u = CloudURI.parse(resolved_path)
                if u.item_ref:
                    return f"{u.scheme}://{u.account.lower()}/{u.item_ref}"
            except ValueError:
                pass
        canon = str(smeta.get("canonical_uri") or "").rstrip("/")
        item = str(rel_path or "").split("/", 1)[0]
        return f"{canon.split('/', 3)[0]}//{canon.split('/', 3)[2]}/{item}" if item and canon.count("/") >= 2 else f"{canon}/{rel_path}"
    rel_fwd = str(rel_path or "").replace("\\", "/").lstrip("/").lower()
    if kind == "smb" and smeta.get("canonical_uri"):
        base = str(smeta["canonical_uri"]).rstrip("/")
        return f"{base}/{rel_fwd}" if rel_fwd else base
    serial = str(smeta.get("vol_serial") or "").lower()
    if kind == "local" and serial:
        s_rel = str(smeta.get("rel_root") or "").replace("\\", "/").strip("/").lower()
        full_rel = "/".join(p for p in (s_rel, rel_fwd) if p)
        return f"vol://{serial}/{full_rel}"
    if resolved_path:
        return f"path://{os.path.normcase(normalize_root_path(resolved_path))}"
    return f"rel://{smeta.get('shard_id', '')}/{rel_fwd}"

