"""Tạo / cập nhật index ảnh.

Cải tiến so với bản cũ:
  * Chỉ giải mã mỗi ảnh MỘT lần cho cả global + object + phash (trước: 3-4 lần).
  * Đọc/tiền xử lý ảnh song song bằng thread pool, chồng lấp với lúc model chạy.
  * JPEG được giải mã ở độ phân giải thấp (draft) — nhanh hơn nhiều với ảnh lớn.
  * YOLO chạy theo batch, box lấy trên đúng ảnh đã xoay EXIF (trước đây crop lệch
    với ảnh chụp điện thoại xoay dọc).
  * Commit an toàn (xem index_store) + IndexLock — dừng/kill bất kỳ lúc nào không làm lệch index.
  * Ảnh đã bị xoá / sửa được gỡ khỏi index; ảnh không có vật thể không bị chạy
    YOLO lại mỗi lần; đường dẫn trùng (khác kiểu '/' '\\') bị loại.
  * Không lỗi khi chọn thiết bị 'auto' (bản cũ truyền 'auto' vào torch).
  * Thư mục đồng bộ đám mây: file "chỉ có trên mây" được bỏ qua (không bị tải về,
    không bị coi là đã xoá) trừ khi bật ``--download-cloud``.
  * Ổ mạng: giới hạn số luồng đọc riêng, thử lại khi mạng chập chờn; share mất
    kết nối giữa chừng -> lưu phần đã làm, phần còn lại để lần sau.
  * Google Drive / OneDrive qua API (root ``gdrive://`` / ``onedrive://``): liệt kê
    metadata, tải thumbnail (``--cloud-size``) thay vì ảnh gốc; mất mạng / hết hạn
    đăng nhập -> giữ nguyên index, lần sau làm tiếp. Ảnh trên mây đã có bản đồng bộ
    trong thư mục máy được bỏ qua (không index 2 lần).

Giao tiếp với launcher qua stdout: các dòng bắt đầu bằng ``@@`` là sự kiện máy
đọc (``@@PROGRESS done total``...). Dừng êm bằng cách gửi dòng ``STOP`` vào stdin.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from . import paths
from .config import DEFAULT_YOLO_MODEL
from .cloud import (CloudAuthError, CloudFile, CloudOffline, CloudURI, cloud_drive, drive_label,
                    file_uri, is_cloud, root_label, strip_label)
from .clouddrives import is_placeholder
from .drives import canonical_drive
from .imaging import (ALLOWED_EXTS, MAX_SIDE_FOR_EMB, load_image, long_path, norm_path, path_key,
                      short_path)

Log = Callable[[str], None]
SMB_SCAN_WORKERS = 16  # số thư mục được liệt kê cùng lúc trên ổ mạng
TWO_PASS_MIN = 256  # từ chừng này ảnh thì làm hai lượt; ít hơn thì đọc mỗi ảnh một lần cho gọn
# Cỡ ảnh ở lượt đầu: đọc nhanh gấp 3 lần cỡ 1280, vector gần như trùng (cos trung vị 0,998; cỡ 448 là 0,994)
FIRST_PASS_SIDE = 640


def emit(event: str, *args) -> None:
    print("@@" + " ".join([event] + [str(a) for a in args]), flush=True)


def log(msg: str) -> None:
    print(msg, flush=True)


# ---------------------------------------------------------------------------
# Quét thư mục
# ---------------------------------------------------------------------------
@dataclass
class ScanResult:
    files: Dict[str, Tuple[str, int, int]] = field(default_factory=dict)  # key -> (path, mtime, size)
    ok_roots: List[str] = field(default_factory=list)
    failed_dirs: List[str] = field(default_factory=list)
    cloud_only: Set[str] = field(default_factory=set)  # key file "chỉ có trên mây" bị bỏ qua
    cloud: Dict[str, CloudFile] = field(default_factory=dict)  # key URI -> file trên mây (API)
    # (scheme, account, item_ref) -> URI đã nhận: các root lồng nhau (cha + con) cùng
    # thấy một file -> chỉ giữ URI của root xuất hiện trước (thứ tự trong cấu hình).
    cloud_items: Dict[Tuple[str, str, str], str] = field(default_factory=dict)

    def prunable(self, path: str) -> bool:
        """Có chắc chắn file này đã bị xoá không (nằm trong root quét được và
        không thuộc thư mục bị lỗi truy cập)?"""
        k = path_key(path)
        if k in self.cloud_only:
            return False
        if not any(_under(k, r) for r in self.ok_roots):
            return False
        return not any(_under(k, d) for d in self.failed_dirs)


def _under(key: str, root_key: str) -> bool:
    root_key = root_key.rstrip("\\/")
    sep = "/" if is_cloud(root_key) else os.sep
    return key == root_key or key.startswith(root_key + sep)


def _cloud_name(uri: str) -> str:
    """'Google Drive (a@b.com) · Ảnh' để hiển thị trong log."""
    lbl = root_label(uri)
    return drive_label(cloud_drive(uri)) + (f" · {lbl}" if lbl else "")


def scan_cloud_root(root: str, res: ScanResult, stop: threading.Event, log: Log = log) -> None:
    """Liệt kê ảnh dưới một thư mục trên mây. Chỉ đưa root vào ``ok_roots`` (cho
    phép prune) khi danh sách đầy đủ; mọi lỗi được ghi log, không ném ra ngoài."""
    from .cloud import registry

    base = strip_label(root)
    name = _cloud_name(root)
    try:
        u = CloudURI.parse(base)
    except ValueError as e:
        log(f"Bỏ qua thư mục trên mây không hợp lệ: {root} ({e})")
        return
    keep = " — giữ nguyên ảnh đã index, sẽ thử lại lần sau."
    try:
        prov = registry.provider_for(base)
        lr = prov.list_images(u.root_ref, stop)
    except CloudAuthError as e:
        log(f"⚠ {name}: cần đăng nhập lại trong tab Thư viện ảnh ({e}){keep}")
        return
    except CloudOffline as e:
        log(f"⚠ Không kết nối được {name}: {e}{keep}")
        return
    except Exception as e:  # CloudNotFound, lỗi API khác...
        log(f"⚠ Không liệt kê được {name}: {type(e).__name__}: {e}{keep}")
        return
    for f in lr.files:
        try:
            p = file_uri(u.scheme, u.account, u.root_ref, f.item_ref, f.name)
            ik = (u.scheme, u.account.lower(), f.item_ref)
            if res.cloud_items.setdefault(ik, p) != p:
                continue  # đã có qua root khác (root lồng nhau) -> không index lần hai
            if p not in res.files:
                res.files[p] = (p, int(f.mtime or 0), int(f.size or 0))
                res.cloud[p] = f
        except Exception:
            continue
    if lr.complete and not stop.is_set():
        res.ok_roots.append(path_key(base))
    else:
        for err in (lr.errors or [])[:10]:
            log(f"  {name}: {err}")
        log(f"⚠ Danh sách ảnh trên {name} chưa đầy đủ{keep}")


def _drop_synced_duplicates(res: ScanResult, log: Log) -> None:
    """Bỏ ảnh trên mây trùng với file đã quét trong thư mục đồng bộ trên máy
    (cùng tên không phân biệt hoa thường, cùng dung lượng, mtime lệch <= 2s)."""
    if not res.cloud:
        return
    local: Dict[Tuple[str, int], List[int]] = {}
    for k, (p, mt, sz) in res.files.items():
        if k not in res.cloud:
            local.setdefault((os.path.basename(p).casefold(), sz), []).append(mt)
    if not local:
        return
    dropped = 0
    for k, f in list(res.cloud.items()):
        _, mt, sz = res.files[k]
        mts = local.get(((f.name or "").casefold(), sz))
        if mts and any(abs(mt - m) <= 2 for m in mts):
            del res.files[k]
            del res.cloud[k]
            dropped += 1
    if dropped:
        log(f"Bỏ qua {dropped} ảnh trên mây đã có bản đồng bộ trên máy.")


def _list_image_dir(d: str, download_cloud: bool):
    """(thư mục con theo thứ tự duyệt, [(đường dẫn, stat, chỉ-trên-mây)]) hoặc ném OSError."""
    with os.scandir(long_path(d)) as it:
        entries = list(it)
    subdirs, files = [], []
    for e in entries:
        try:
            if e.is_dir(follow_symlinks=False):
                if not e.name.startswith(("$", ".")):
                    subdirs.append(e.path)
                continue
            if os.path.splitext(e.name)[1].lower() not in ALLOWED_EXTS:
                continue
            st = e.stat()  # Windows: lấy từ kết quả liệt kê, không tốn I/O
            p = norm_path(short_path(e.path))
            files.append((p, int(st.st_mtime), int(st.st_size), not download_cloud and is_placeholder(st)))
        except OSError:
            continue
    return sorted(subdirs), files


def _scan_workers(root: str) -> int:
    return SMB_SCAN_WORKERS if root.startswith("\\\\") else 1


def _scan_root(root: str, res: ScanResult, stop: threading.Event, log: Log, download_cloud: bool) -> None:
    """Duyệt một nguồn. Ổ mạng: đọc trước nhiều thư mục cùng lúc, vì mỗi thư mục tốn một lượt đi về.
    Kết quả vẫn được ghi nhận theo đúng thứ tự duyệt tuần tự."""
    workers = _scan_workers(root)
    stack: List[Tuple[str, Optional[Future]]] = [(root, None)]
    pool = ThreadPoolExecutor(workers, thread_name_prefix="scandir") if workers > 1 else None
    try:
        while stack and not stop.is_set():
            d, fut = stack.pop()
            try:
                subdirs, files = fut.result() if fut else _list_image_dir(d, download_cloud)
            except OSError as e:
                res.failed_dirs.append(path_key(short_path(d)))
                log(f"Không đọc được thư mục {short_path(d)}: {e}")
                continue
            for p, mtime, size, cloud_only in files:
                if cloud_only:
                    res.cloud_only.add(path_key(p))
                else:
                    res.files.setdefault(path_key(p), (p, mtime, size))
            subs = [(x, pool.submit(_list_image_dir, x, download_cloud) if pool else None) for x in subdirs]
            stack.extend(reversed(subs))
    finally:
        if pool:
            pool.shutdown(wait=True, cancel_futures=True)


def scan_images(roots: Iterable[str], stop: threading.Event, log: Log = log,
                download_cloud: bool = False) -> ScanResult:
    res = ScanResult()
    for root in roots:
        if stop.is_set():
            break
        if is_cloud(root):
            scan_cloud_root(str(root), res, stop, log)
            continue
        root = norm_path(root)
        if not os.path.isdir(root):
            log(f"Bỏ qua (không truy cập được): {root}")
            continue
        res.ok_roots.append(path_key(root))
        _scan_root(root, res, stop, log, download_cloud)
    if res.cloud_only:
        log(f"Bỏ qua {len(res.cloud_only)} file chỉ có trên mây (chưa tải về máy). "
            "Bật “Cho phép tải file chỉ-trên-mây” nếu muốn index cả các file này.")
    _drop_synced_duplicates(res, log)
    return res


# ---------------------------------------------------------------------------
# Kế hoạch index
# ---------------------------------------------------------------------------
def _stale(rec: dict, info: Tuple[str, int, int]) -> bool:
    if "mtime" not in rec:
        return False  # index cũ không có mtime -> coi như còn mới
    return int(rec.get("mtime", -1)) != info[1] or int(rec.get("size", -1)) != info[2]


def plan_global(store, scan: ScanResult, prune: bool, log: Log) -> Set[str]:
    """Gỡ bản ghi hỏng/trùng/đã đổi/đã xoá; trả về tập key cần index."""
    from .index_store import valid

    seen: Set[str] = set()
    removed = {"invalid": 0, "dup": 0, "stale": 0, "missing": 0}

    def drop(rec) -> bool:
        if not valid(rec):
            removed["invalid"] += 1
            return True
        k = path_key(rec["path"])
        if k in seen:
            removed["dup"] += 1
            return True
        info = scan.files.get(k)
        if info is not None and _stale(rec, info):
            removed["stale"] += 1
            return True
        if info is None and prune and scan.prunable(rec["path"]):
            removed["missing"] += 1
            return True
        seen.add(k)
        return False

    flags = [drop(r) for r in store.records]
    if any(flags):
        store.remove_ids([i for i, f in enumerate(flags) if f])
        log("Global: gỡ " + ", ".join(f"{v} {k}" for k, v in removed.items() if v))
    return {k for k in scan.files if k not in seen}


def plan_objects(store, scan: ScanResult, prune: bool, log: Log) -> Set[str]:
    from .index_store import read_jsonl, valid

    processed_path = store.dir / "processed.jsonl"
    processed: Dict[str, dict] = {}
    for r in read_jsonl(processed_path, keep_invalid=False):
        if r and r.get("path"):
            processed[path_key(r["path"])] = r

    bad_keys: Set[str] = set()
    for k, info in scan.files.items():
        pr = processed.get(k)
        if pr is not None and _stale(pr, info):
            bad_keys.add(k)
    box_keys: Dict[str, Set[tuple]] = {}
    removed = {"invalid": 0, "dup": 0, "stale": 0, "missing": 0}

    def drop(rec) -> bool:
        if not valid(rec) or not isinstance(rec.get("box"), list) or len(rec["box"]) != 4:
            removed["invalid"] += 1
            return True
        k = path_key(rec["path"])
        info = scan.files.get(k)
        if k in bad_keys or (info is not None and _stale(rec, info)):
            bad_keys.add(k)
            removed["stale"] += 1
            return True
        if info is None and prune and scan.prunable(rec["path"]):
            removed["missing"] += 1
            return True
        bk = tuple(int(v) for v in rec["box"])
        s = box_keys.setdefault(k, set())
        if bk in s:
            removed["dup"] += 1
            return True
        s.add(bk)
        return False

    flags = [drop(r) for r in store.records]
    # Ảnh stale phát hiện muộn (qua box) -> gỡ toàn bộ box của ảnh đó.
    if bad_keys:
        flags = [f or (valid(r) and path_key(r["path"]) in bad_keys) for f, r in zip(flags, store.records)]
        for k in bad_keys:
            box_keys.pop(k, None)
    keep_processed = [r for k, r in processed.items()
                      if k not in bad_keys
                      and not (k not in scan.files and prune and scan.prunable(r["path"]))]
    if any(flags) or len(keep_processed) != len(processed):
        store.remove_ids([i for i, f in enumerate(flags) if f],
                         extra_files={"processed.jsonl": keep_processed})
        if any(removed.values()):
            log("Object: gỡ " + ", ".join(f"{v} {k}" for k, v in removed.items() if v))
    done = set(box_keys) | {k for k in processed if k not in bad_keys}
    return {k for k in scan.files if k not in done}


# ---------------------------------------------------------------------------
# Chạy index
# ---------------------------------------------------------------------------
@dataclass
class Options:
    mode: str = "both"
    batch_size: int = 64
    workers: int = 0
    prune: bool = True
    det_conf: float = 0.25
    det_iou: float = 0.45
    det_imgsz: int = 640
    min_box_ratio: float = 0.02
    det_batch: int = 8
    commit_every: int = 2048
    commit_seconds: float = 180.0
    model: str = "ViT-B-32"
    pretrained: str = "laion2b_s34b_b79k"
    yolo_model: str = DEFAULT_YOLO_MODEL
    download_cloud: bool = False
    net_workers: int = 4       # số ảnh đọc đồng thời trên mỗi share mạng
    net_retries: int = 3
    net_retry_delay: float = 2.0
    cloud_size: int = 1024     # cạnh dài thumbnail tải từ Google Drive / OneDrive
    cloud_workers: int = 4     # số ảnh tải đồng thời trên mỗi tài khoản đám mây


@dataclass
class _Loaded:
    path: str
    mtime: int
    size: int
    img: object = None
    orig: Tuple[int, int] = (0, 0)
    tensor: object = None
    phash: str = ""
    error: str = ""
    offline: bool = False  # share mạng / đám mây mất kết nối -> index lần sau
    extra: dict = field(default_factory=dict)  # url/purl của ảnh trên mây
    cloud: bool = False


def run_indexing(roots: Sequence[str], out: Path, opts: Options, embedder,
                 detector_factory: Optional[Callable[[], object]] = None,
                 stop: Optional[threading.Event] = None, log: Log = log,
                 accelerate: Optional[Callable[[int, object, object], None]] = None) -> dict:
    """Chạy index (v3 Sharded + Machine-Segmented). embedder cần: preprocess(img)->tensor,
    embed_tensors(list)->ndarray. detector_factory() -> đối tượng có detect(list_img)->list[list[box]].
    accelerate(số ảnh, embedder, detector hoặc None): gọi trước mỗi lượt để gắn card đồ hoạ nếu có."""
    import imagehash
    import numpy as np

    from .index_store import IndexLock
    from .root_identity import (
        RootIdentity,
        canonical_file_id,
        get_machine_id,
        inspect_path,
        join_root_rel,
        rel_path_key,
        rel_path_of,
    )
    from .shard_store import (
        MAX_SAMPLE_REL_PATHS,
        append_shard_samples,
        canonical_file_id_from_shard,
        check_v3_models,
        commit_segment,
        compact_machine_segments,
        has_v2_index,
        is_v3_index,
        load_shard_mode,
        match_or_create_shard,
        migrate_v2_to_v3,
        read_shard_meta,
        resolve_shard_root,
        shard_dirs,
        touch_version_file,
        update_shard_meta,
        update_tombstones,
    )

    stop = stop or threading.Event()
    do_global = opts.mode in ("global", "both")
    do_obj = opts.mode in ("object", "both")
    out = Path(out)
    mid = get_machine_id()
    stats = {"scanned": 0, "global_added": 0, "objects_added": 0, "images_done": 0,
             "errors": 0, "offline": 0, "stopped": False,
             "roots_ok": []}  # nguồn đã làm trọn vẹn: đọc được, không ảnh nào còn nợ

    with IndexLock(out):
        emit("PHASE", "scan")
        if has_v2_index(out) and not is_v3_index(out):
            migrate_v2_to_v3(out, roots, log)

        err = check_v3_models(out, opts.model, opts.pretrained)
        if err:
            raise SystemExit(err)

        t0 = time.time()
        scan = scan_images(roots, stop, log, opts.download_cloud)
        stats["scanned"] = len(scan.files)
        log(f"Tìm thấy {len(scan.files)} ảnh trong {time.time() - t0:.1f}s")
        if stop.is_set():
            stats["stopped"] = True
            return stats

        ok_root_keys = set(scan.ok_roots)

        # Khớp hoặc tạo shard cho từng root hợp lệ (hoặc root đã có shard sẵn)
        root_entries: List[Tuple[str, RootIdentity, Path]] = []
        seen_root_keys: Set[str] = set()
        for r in roots:
            r_str = str(r)
            rk_norm = path_key(strip_label(r_str) if is_cloud(r_str) else norm_path(r_str))
            if rk_norm in seen_root_keys:
                continue
            seen_root_keys.add(rk_norm)
            rid = inspect_path(r_str)
            is_ok = rk_norm in ok_root_keys
            if not is_ok:
                # Kiểm tra xem có shard nào đã tồn tại sẵn khớp root này không; nếu không thì bỏ qua root lỗi
                existing_match = None
                for sd_ex in shard_dirs(out):
                    sm = read_shard_meta(sd_ex)
                    if sm.get("canonical_uri") and sm.get("canonical_uri") == rid.canonical_uri:
                        existing_match = sd_ex
                        break
                if existing_match is None and not scan.files:
                    continue
                if existing_match is None and not is_cloud(r_str) and not os.path.isdir(rid.resolved_root):
                    continue
            sd = match_or_create_shard(
                out,
                rid,
                model=opts.model,
                pretrained=opts.pretrained,
                yolo_model=opts.yolo_model,
                det_conf=opts.det_conf,
                det_iou=opts.det_iou,
                det_imgsz=opts.det_imgsz,
                min_box_ratio=opts.min_box_ratio,
                machine_id=mid,
                active=True,
            )
            if do_obj:
                smeta = read_shard_meta(sd)
                if (
                    smeta.get("yolo_model") != opts.yolo_model
                    or float(smeta.get("det_conf") or 0) != float(opts.det_conf)
                    or int(smeta.get("det_imgsz") or 0) != int(opts.det_imgsz)
                ):
                    update_shard_meta(
                        sd,
                        yolo_model=opts.yolo_model,
                        det_conf=opts.det_conf,
                        det_iou=opts.det_iou,
                        det_imgsz=opts.det_imgsz,
                        min_box_ratio=opts.min_box_ratio,
                    )
            root_entries.append((r_str, rid, sd))

        touch_version_file(out)

        # Gán mỗi file quét được cho root sở hữu (khớp tiền tố dài nhất)
        def _find_owner(file_key: str, file_path: str) -> Optional[Tuple[str, RootIdentity, Path]]:
            if file_key in scan.cloud:
                best = None
                best_len = -1
                for entry in root_entries:
                    r_str = entry[0]
                    if not is_cloud(r_str):
                        continue
                    base = strip_label(r_str).rstrip("/") + "/"
                    if file_path.startswith(base) and len(base) > best_len:
                        best = entry
                        best_len = len(base)
                return best
            best = None
            best_len = -1
            for entry in root_entries:
                r_str = entry[0]
                if is_cloud(r_str):
                    continue
                rk = path_key(norm_path(r_str))
                if _under(file_key, rk) and len(rk) > best_len:
                    best = entry
                    best_len = len(rk)
            return best

        # shard_dir -> (rid, {rel_key -> (file_key, rel_path, path, mtime, size)})
        shard_scans: Dict[Path, Tuple[RootIdentity, Dict[str, Tuple[str, str, str, int, int]]]] = {
            sd: (rid, {}) for _r, rid, sd in root_entries
        }
        file_meta_map: Dict[str, Tuple[Path, RootIdentity, str, str]] = {}
        for fk, (p, mt, sz) in scan.files.items():
            owner = _find_owner(fk, p)
            if owner is None:
                continue
            _r, rid, sd = owner
            is_cl = rid.kind == "cloud"
            rp = rel_path_of(p, rid.resolved_root, is_cl)
            rk = rel_path_key(rp, is_cl)
            shard_scans[sd][1][rk] = (fk, rp, p, mt, sz)
            file_meta_map[fk] = (sd, rid, rp, rk)

        # Dựng bể tái sử dụng vector từ các shard hiện có (phục vụ cha <-> con)
        reusable_global: Dict[Tuple[str, int, int], Tuple[np.ndarray, str]] = {}
        reusable_objects: Dict[Tuple[str, int, int], Tuple[int, List[Tuple[np.ndarray, dict]]]] = {}
        all_sds = shard_dirs(out)
        if len(all_sds) > 1 or any(sd not in shard_scans for sd in all_sds):
            for ex_sd in all_sds:
                ex_smeta = read_shard_meta(ex_sd)
                if (ex_smeta.get("model"), ex_smeta.get("pretrained")) != (opts.model, opts.pretrained):
                    continue
                ex_info = resolve_shard_root(ex_sd, machine_id=mid)
                ex_cl = ex_info["kind"] == "cloud"
                ex_root = ex_info["resolved_root"]
                if do_global:
                    ex_g = load_shard_mode(ex_sd, "global", is_cloud_shard=ex_cl, shard_root=ex_root)
                    if ex_g.records and ex_g.vectors is not None:
                        for idx_r, rec in enumerate(ex_g.records):
                            mt = int(rec.get("mtime") or 0)
                            sz = int(rec.get("size") or 0)
                            if mt <= 0 and sz <= 0:
                                continue
                            rp_ex = rec.get("rel_path") or (rel_path_of(rec["path"], ex_root, ex_cl) if ex_root else rec.get("path", ""))
                            cfid = canonical_file_id_from_shard(ex_smeta, rp_ex, rec.get("path", ""))
                            reusable_global.setdefault((cfid, mt, sz), (ex_g.vectors[idx_r], str(rec.get("phash") or "")))
                if do_obj:
                    same_yolo = (
                        (not ex_smeta.get("yolo_model") or ex_smeta.get("yolo_model") == opts.yolo_model)
                        and float(ex_smeta.get("det_conf") or opts.det_conf) == float(opts.det_conf)
                        and int(ex_smeta.get("det_imgsz") or opts.det_imgsz) == int(opts.det_imgsz)
                        and float(ex_smeta.get("min_box_ratio") or opts.min_box_ratio) == float(opts.min_box_ratio)
                    )
                    if same_yolo:
                        ex_o = load_shard_mode(ex_sd, "objects", is_cloud_shard=ex_cl, shard_root=ex_root)
                        grouped_boxes: Dict[str, List[Tuple[np.ndarray, dict]]] = {}
                        if ex_o.records and ex_o.vectors is not None:
                            for idx_r, rec in enumerate(ex_o.records):
                                rp_ex = rec.get("rel_path") or (rel_path_of(rec["path"], ex_root, ex_cl) if ex_root else rec.get("path", ""))
                                rpk = rel_path_key(rp_ex, ex_cl)
                                grouped_boxes.setdefault(rpk, []).append((ex_o.vectors[idx_r], rec))
                        for pr in ex_o.proc_records:
                            mt = int(pr.get("mtime") or 0)
                            sz = int(pr.get("size") or 0)
                            if mt <= 0 and sz <= 0:
                                continue
                            rp_ex = pr.get("rel_path") or (rel_path_of(pr["path"], ex_root, ex_cl) if ex_root else pr.get("path", ""))
                            rpk = rel_path_key(rp_ex, ex_cl)
                            cfid = canonical_file_id_from_shard(ex_smeta, rp_ex, pr.get("path", ""))
                            reusable_objects.setdefault((cfid, mt, sz), (int(pr.get("n") or 0), grouped_boxes.get(rpk, [])))

        # Lập kế hoạch cho từng shard đang sở hữu
        todo_g: Set[str] = set()
        todo_o: Set[str] = set()
        existing_g_total = 0
        existing_o_total = 0

        pending_g_vecs: Dict[Path, List[np.ndarray]] = {}
        pending_g_recs: Dict[Path, List[dict]] = {}
        pending_o_vecs: Dict[Path, List[np.ndarray]] = {}
        pending_o_recs: Dict[Path, List[dict]] = {}
        pending_proc: Dict[Path, List[dict]] = {}

        for sd, (rid, owned_files) in shard_scans.items():
            is_cl = rid.kind == "cloud"
            rroot = rid.resolved_root
            if do_global:
                g_loaded = load_shard_mode(sd, "global", cleanup_superseded=True, is_cloud_shard=is_cl, shard_root=rroot)
                existing_g_total += len(g_loaded.records)
                tomb_g: Dict[str, int] = {}
                done_g: Set[str] = set()
                revived_g: List[str] = []
                for rec in g_loaded.records:
                    rp_rec = rec.get("rel_path") or (rel_path_of(rec["path"], rroot, is_cl) if rroot else rec.get("path", ""))
                    rk = rel_path_key(rp_rec, is_cl)
                    info_tuple = owned_files.get(rk)
                    if info_tuple is not None:
                        fk, _rp, p, mt, sz = info_tuple
                        if _stale(rec, (p, mt, sz)):
                            todo_g.add(fk)
                        else:
                            done_g.add(rk)
                            if rk in g_loaded.tombstones:
                                revived_g.append(rk)
                    else:
                        joined = join_root_rel(rroot, rp_rec, is_cl) if (rroot and rec.get("rel_path")) else str(rec.get("path") or "")
                        if opts.prune and joined and scan.prunable(joined):
                            tomb_g[rk] = max(int(rec.get("mtime") or 0), 0)
                for rk, (fk, rp, p, mt, sz) in owned_files.items():
                    if rk not in done_g:
                        if rk in g_loaded.tombstones:
                            revived_g.append(rk)
                        cfid = canonical_file_id(p, rid, rp)
                        reused = reusable_global.get((cfid, mt, sz))
                        if reused is not None:
                            vec, ph = reused
                            extra_d: dict = {}
                            cf_obj = scan.cloud.get(fk)
                            if cf_obj is not None:
                                if cf_obj.web_url:
                                    extra_d["url"] = cf_obj.web_url
                                if cf_obj.parent_url:
                                    extra_d["purl"] = cf_obj.parent_url
                            pending_g_vecs.setdefault(sd, []).append(vec[None, :])
                            pending_g_recs.setdefault(sd, []).append({
                                "rel_path": rp,
                                "path": p,
                                "drive": canonical_drive(p),
                                "phash": ph,
                                "mtime": mt,
                                "size": sz,
                                **extra_d,
                            })
                        else:
                            todo_g.add(fk)
                if tomb_g or revived_g:
                    update_tombstones(sd / "global", mid, tomb_g, revived=revived_g)
                if tomb_g:
                    log(f"Global ({sd.name}): gỡ {len(tomb_g)} ảnh đã xoá")

            if do_obj:
                o_loaded = load_shard_mode(sd, "objects", cleanup_superseded=True, is_cloud_shard=is_cl, shard_root=rroot)
                existing_o_total += len(o_loaded.records)
                tomb_o: Dict[str, int] = {}
                done_o: Set[str] = set()
                revived_o: List[str] = []
                latest_o_rec: Dict[str, dict] = {}
                for pr in o_loaded.proc_records:
                    rp_rec = pr.get("rel_path") or (rel_path_of(pr["path"], rroot, is_cl) if rroot else pr.get("path", ""))
                    latest_o_rec[rel_path_key(rp_rec, is_cl)] = pr
                for rec in o_loaded.records:
                    rp_rec = rec.get("rel_path") or (rel_path_of(rec["path"], rroot, is_cl) if rroot else rec.get("path", ""))
                    latest_o_rec.setdefault(rel_path_key(rp_rec, is_cl), rec)
                for rk, rec in latest_o_rec.items():
                    rp_rec = rec.get("rel_path") or (rel_path_of(rec["path"], rroot, is_cl) if rroot else rec.get("path", ""))
                    info_tuple = owned_files.get(rk)
                    if info_tuple is not None:
                        fk, _rp, p, mt, sz = info_tuple
                        if _stale(rec, (p, mt, sz)):
                            todo_o.add(fk)
                        else:
                            done_o.add(rk)
                            if rk in o_loaded.tombstones:
                                revived_o.append(rk)
                    else:
                        joined = join_root_rel(rroot, rp_rec, is_cl) if (rroot and rec.get("rel_path")) else str(rec.get("path") or "")
                        if opts.prune and joined and scan.prunable(joined):
                            tomb_o[rk] = max(int(rec.get("mtime") or 0), 0)
                for rk, (fk, rp, p, mt, sz) in owned_files.items():
                    if rk not in done_o:
                        if rk in o_loaded.tombstones:
                            revived_o.append(rk)
                        cfid = canonical_file_id(p, rid, rp)
                        reused_o = reusable_objects.get((cfid, mt, sz))
                        if reused_o is not None:
                            proc_n, box_pairs = reused_o
                            cf_obj = scan.cloud.get(fk)
                            extra_d = {}
                            if cf_obj is not None:
                                if cf_obj.web_url:
                                    extra_d["url"] = cf_obj.web_url
                                if cf_obj.parent_url:
                                    extra_d["purl"] = cf_obj.parent_url
                            for b_vec, b_rec in box_pairs:
                                new_b = dict(b_rec)
                                new_b["rel_path"] = rp
                                new_b["path"] = p
                                new_b["drive"] = canonical_drive(p)
                                if not is_cl:
                                    new_b.pop("ref", None)
                                    new_b.pop("url", None)
                                    new_b.pop("purl", None)
                                else:
                                    new_b.update(extra_d)
                                pending_o_vecs.setdefault(sd, []).append(b_vec[None, :])
                                pending_o_recs.setdefault(sd, []).append(new_b)
                            pending_proc.setdefault(sd, []).append({
                                "rel_path": rp,
                                "path": p,
                                "mtime": mt,
                                "size": sz,
                                "n": len(box_pairs) if box_pairs else proc_n,
                            })
                        else:
                            todo_o.add(fk)
                if tomb_o or revived_o:
                    update_tombstones(sd / "objects", mid, tomb_o, revived=revived_o)
                if tomb_o:
                    log(f"Object ({sd.name}): gỡ {len(tomb_o)} ảnh đã xoá")

        if do_global:
            log(f"Global: đã có {existing_g_total}, cần index {len(todo_g)}")
        if do_obj:
            log(f"Object: đã có {existing_o_total} vật thể, cần quét {len(todo_o)} ảnh")

        def _commit_shards() -> None:
            nonlocal last_commit
            touched = False
            for sd_c in set(pending_g_recs) | set(pending_o_recs) | set(pending_proc):
                g_recs = pending_g_recs.pop(sd_c, [])
                g_vecs = pending_g_vecs.pop(sd_c, [])
                if g_recs:
                    g_arr = np.concatenate(g_vecs, axis=0)
                    commit_segment(sd_c / "global", "global", mid, g_arr, g_recs)
                    stats["global_added"] += len(g_recs)
                    append_shard_samples(sd_c, [r.get("rel_path", "") for r in g_recs[:MAX_SAMPLE_REL_PATHS]])
                    smeta_c = read_shard_meta(sd_c)
                    if not smeta_c.get("dim"):
                        update_shard_meta(sd_c, dim=int(g_arr.shape[1]))
                    touched = True

                o_recs = pending_o_recs.pop(sd_c, [])
                o_vecs = pending_o_vecs.pop(sd_c, [])
                p_recs = pending_proc.pop(sd_c, [])
                if o_recs or p_recs:
                    o_arr = np.concatenate(o_vecs, axis=0) if o_vecs else None
                    commit_segment(sd_c / "objects", "objects", mid, o_arr, o_recs, proc_recs=p_recs)
                    stats["objects_added"] += len(o_recs)
                    if o_recs:
                        append_shard_samples(sd_c, [r.get("rel_path", "") for r in o_recs[:MAX_SAMPLE_REL_PATHS]])
                    smeta_c = read_shard_meta(sd_c)
                    if o_arr is not None and not smeta_c.get("dim"):
                        update_shard_meta(sd_c, dim=int(o_arr.shape[1]))
                    touched = True
            last_commit = time.time()
            if touched:
                touch_version_file(out)
                emit("COMMIT", stats["global_added"], stats["objects_added"])

        last_commit = time.time()
        if pending_g_recs or pending_o_recs or pending_proc:
            _commit_shards()

        todo = [k for k in scan.files if k in todo_g or k in todo_o]
        if not todo:
            emit("TOTAL", 0)
            emit("PROGRESS", 0, 0)
            log("Index đã cập nhật, không có ảnh mới.")
            stats["roots_ok"] = _finished_roots(root_entries, ok_root_keys, set())
            return stats

        # Nhận diện vật thể chiếm khoảng 2/3 thời gian. Nhiều ảnh thì làm vector toàn ảnh cho mọi ảnh
        # trước, để tìm bằng hình và mô tả dùng được sớm, rồi mới tới vật thể. Ảnh trên mây luôn làm
        # một lần ở lượt sau để khỏi tải hai lần.
        first = [k for k in todo if k in todo_g and k not in scan.cloud]
        if sum(1 for k in first if k in todo_o) >= TWO_PASS_MIN:
            in_first = set(first)
            passes = [(first, False), ([k for k in todo if k in todo_o or k not in in_first], True)]
        else:
            passes = [(todo, True)]

        detector = None
        cur_objects = False  # lượt đang chạy có làm vật thể không
        done_global: Set[str] = set()  # đã có vector toàn ảnh từ lượt trước
        failed: Set[str] = set()
        no_yolo = False

        def wants_global(key: str) -> bool:
            return key in todo_g and key not in done_global

        prep = embedder.preprocess
        net = _NetGuard(opts, log)
        cg = _CloudGuard(opts, log)
        cloud_side = max(64, int(opts.cloud_size or MAX_SIDE_FOR_EMB))

        def load_cloud(key: str, cf: CloudFile, item: _Loaded) -> _Loaded:
            item.cloud = True
            if cf.web_url:
                item.extra["url"] = cf.web_url
            if cf.parent_url:
                item.extra["purl"] = cf.parent_url
            acct = cloud_drive(item.path)
            if cg.is_offline(acct):
                item.offline = True
                return item
            try:
                data = cg.fetch(item.path, cf.item_ref, cloud_side)
                img, _ = load_image(io.BytesIO(data), cloud_side)
                item.img, item.orig = img, img.size
                if wants_global(key):
                    item.tensor = prep(img)
                    item.phash = str(imagehash.phash(img))
            except _ShareOffline:
                item.offline = True
            except Exception as e:
                item.error = f"{type(e).__name__}: {e}"
            return item

        def load(key: str) -> _Loaded:
            p, mt, sz = scan.files[key]
            item = _Loaded(p, mt, sz)
            cf = scan.cloud.get(key)
            if cf is not None:
                return load_cloud(key, cf, item)
            share = net.share_of(p)
            if share and net.is_offline(share):
                item.offline = True
                return item
            try:
                side = MAX_SIDE_FOR_EMB if cur_objects and key in todo_o else (FIRST_PASS_SIDE if len(passes) > 1 else 448)
                img, orig = net.read(p, share, lambda: load_image(p, side))
                item.img, item.orig = img, orig
                if wants_global(key):
                    item.tensor = prep(img)
                    item.phash = str(imagehash.phash(img))
            except _ShareOffline:
                item.offline = True
            except Exception as e:  # ảnh hỏng, không có quyền đọc...
                item.error = f"{type(e).__name__}: {e}"
            return item

        n_workers = opts.workers if opts.workers > 0 else max(2, min(8, (os.cpu_count() or 4) - 1))
        bs = max(1, opts.batch_size)
        t_start = time.time()
        last_commit = time.time()
        crop_tensors: List = []
        crop_recs: List[dict] = []
        crop_shards: List[Path] = []
        offline_paths: Set[str] = set()
        seen_paths: Set[str] = set()

        def flush_crops(force: bool = False) -> None:
            nonlocal crop_tensors, crop_recs, crop_shards
            while crop_tensors and (force or len(crop_tensors) >= bs):
                t, r, s = crop_tensors[:bs], crop_recs[:bs], crop_shards[:bs]
                crop_tensors, crop_recs, crop_shards = crop_tensors[bs:], crop_recs[bs:], crop_shards[bs:]
                vecs = embedder.embed_tensors(t)
                for idx_c, sd_c in enumerate(s):
                    pending_o_vecs.setdefault(sd_c, []).append(vecs[idx_c:idx_c + 1])
                    pending_o_recs.setdefault(sd_c, []).append(r[idx_c])

        def commit(final: bool = False) -> None:
            if do_obj:
                flush_crops(force=True)
            _commit_shards()

        for n_pass, (keys, cur_objects) in enumerate(passes):
            keys = [k for k in keys if k not in failed]
            if stop.is_set() or not keys:
                continue
            if cur_objects and todo_o and detector is None:
                detector = detector_factory() if detector_factory else None
                if detector is None:
                    log("Không nạp được YOLO -> bỏ qua object index.")
                    no_yolo = True
                    todo_o = set()
                    keys = [k for k in keys if wants_global(k)]
                    if not keys:
                        continue
            if len(passes) > 1:
                log(f"Lượt {n_pass + 1}/2: " + (f"nhận diện vật thể trong {len(keys)} ảnh" if cur_objects
                    else f"{len(keys)} ảnh. Xong lượt này là tìm được bằng hình và mô tả"))
            if accelerate is not None:
                accelerate(len(keys), embedder, detector if cur_objects else None)
            total, done = len(keys), 0
            emit("PHASE", "index" if len(passes) == 1 else ("index_objects" if cur_objects else "index_global"))
            emit("TOTAL", total)
            t_pass = time.time()
            batches = [keys[i:i + bs] for i in range(0, total, bs)]
            with ThreadPoolExecutor(max_workers=n_workers, thread_name_prefix="imgload") as pool:
                nxt = [pool.submit(load, k) for k in batches[0]] if batches else []
                for bi in range(len(batches)):
                    if stop.is_set():
                        break
                    items = [f.result() for f in nxt]
                    nxt = [pool.submit(load, k) for k in batches[bi + 1]] if bi + 1 < len(batches) else []

                    ok = [it for it in items if not it.error and not it.offline]
                    for it in items:
                        if it.error:
                            stats["errors"] += 1
                            failed.add(path_key(it.path))
                            log(f"Bỏ qua {it.path}: {it.error}")
                    n_offline = sum(1 for it in items if it.offline)
                    offline_paths.update(it.path for it in items if it.offline)
                    stats["offline"] = len(offline_paths)

                    # ---- global ----
                    g_items = [it for it in ok if it.tensor is not None]
                    if g_items and do_global:
                        vecs = embedder.embed_tensors([it.tensor for it in g_items])
                        for idx_g, it in enumerate(g_items):
                            fk = path_key(it.path)
                            finfo = file_meta_map.get(fk)
                            if finfo is None:
                                continue
                            sd_g, _rid_g, rp_g, _rk_g = finfo
                            pending_g_vecs.setdefault(sd_g, []).append(vecs[idx_g:idx_g + 1])
                            pending_g_recs.setdefault(sd_g, []).append({
                                "rel_path": rp_g,
                                "path": it.path,
                                "drive": canonical_drive(it.path),
                                "phash": it.phash,
                                "mtime": it.mtime,
                                "size": it.size,
                                **it.extra,
                            })

                    # ---- objects ----
                    o_items = [it for it in ok if cur_objects and path_key(it.path) in todo_o]
                    for j in range(0, len(o_items), max(1, opts.det_batch)):
                        if stop.is_set():
                            break
                        sub = o_items[j:j + opts.det_batch]
                        try:
                            dets = detector.detect([it.img for it in sub])
                        except Exception as e:
                            log(f"Lỗi YOLO: {e}")
                            dets = [None] * len(sub)
                        for it, boxes in zip(sub, dets):
                            if boxes is None:
                                continue
                            fk = path_key(it.path)
                            finfo = file_meta_map.get(fk)
                            if finfo is None:
                                continue
                            sd_o, _rid_o, rp_o, _rk_o = finfo
                            n = _add_crops(
                                it, boxes, opts.min_box_ratio, prep,
                                crop_tensors, crop_recs, crop_shards, sd_o, rp_o,
                            )
                            pending_proc.setdefault(sd_o, []).append({
                                "rel_path": rp_o,
                                "path": it.path,
                                "mtime": it.mtime,
                                "size": it.size,
                                "n": n,
                            })
                        flush_crops()

                    for it in items:
                        it.img = it.tensor = None
                    done += len(items)
                    seen_paths.update(it.path for it in items)
                    stats["images_done"] = len(seen_paths)
                    elapsed = time.time() - t_pass
                    rate = done / elapsed if elapsed > 0 else 0
                    eta = int((total - done) / rate) if rate > 0 else -1
                    emit("PROGRESS", done, total, f"{rate:.1f}", eta)

                    pend = (
                        sum(len(v) for v in pending_g_recs.values())
                        + sum(len(v) for v in pending_o_recs.values())
                        + sum(len(v) for v in pending_proc.values())
                        + len(crop_recs)
                    )
                    if (pend >= opts.commit_every
                            or (time.time() - last_commit >= opts.commit_seconds and pend >= 64)
                            or (n_offline and pend)):
                        commit()  # share / cloud vừa mất kết nối -> lưu ngay phần đã làm
                    embedder_cache = getattr(embedder, "empty_cache", None)
                    if embedder_cache and bi % 20 == 19:
                        embedder_cache()
                for f in nxt:
                    f.cancel()

            if not cur_objects:
                commit()
                done_global = set(keys)

        commit(final=True)
        for sd_c, (rid_c, _) in shard_scans.items():
            is_cl_c = rid_c.kind == "cloud"
            if do_global:
                compact_machine_segments(sd_c, "global", mid, is_cloud_shard=is_cl_c, shard_root=rid_c.resolved_root)
            if do_obj:
                compact_machine_segments(sd_c, "objects", mid, is_cloud_shard=is_cl_c, shard_root=rid_c.resolved_root)

        stats["stopped"] = stop.is_set()
        if not stats["stopped"] and not no_yolo:
            owing = {file_meta_map[k][0] for k in map(path_key, offline_paths) if k in file_meta_map}
            stats["roots_ok"] = _finished_roots(root_entries, ok_root_keys, owing)
        log(f"Xong: +{stats['global_added']} ảnh (global), +{stats['objects_added']} vật thể, "
            f"{stats['errors']} lỗi, {time.time() - t_start:.0f}s")
        if stats["offline"]:
            where = sorted(net.offline) + [drive_label(d) for d in sorted(cg.offline)]
            log(f"{stats['offline']} ảnh trên ổ mạng / đám mây mất kết nối ({', '.join(where)}) "
                "chưa được index — sẽ được xử lý ở lần cập nhật sau.")
        return stats


def _finished_roots(entries, ok_keys: Set[str], owing: Set[Path]) -> List[str]:
    out = []
    for r, _rid, sd in entries:
        k = path_key(strip_label(r) if is_cloud(r) else norm_path(r))
        if k in ok_keys and sd not in owing:
            out.append(r)
    return out


class _ShareOffline(Exception):
    pass


class _NetGuard:
    """Đọc ảnh trên share mạng: giới hạn số luồng / share, thử lại khi mạng chập
    chờn, đánh dấu share mất kết nối để bỏ qua nhanh phần còn lại."""

    def __init__(self, opts: Options, log: Log):
        self.opts = opts
        self.log = log
        self.offline: Set[str] = set()
        self._sems: Dict[str, threading.Semaphore] = {}
        self._lock = threading.Lock()
        self._remote_letters: Dict[str, bool] = {}

    def share_of(self, path: str) -> Optional[str]:
        d = canonical_drive(path)
        if d.startswith("\\"):
            return d
        if len(d) == 2 and d[1] == ":":
            with self._lock:
                if d not in self._remote_letters:
                    from .netdrive import is_remote_letter
                    self._remote_letters[d] = is_remote_letter(d)
            return d if self._remote_letters[d] else None
        return None

    def is_offline(self, share: str) -> bool:
        return share in self.offline

    def _sem(self, share: str) -> threading.Semaphore:
        with self._lock:
            s = self._sems.get(share)
            if s is None:
                s = self._sems[share] = threading.Semaphore(max(1, self.opts.net_workers))
            return s

    @staticmethod
    def reachable(share: str) -> bool:
        return os.path.isdir(share + os.sep)

    def read(self, path: str, share: Optional[str], fn):
        if not share:
            return fn()
        from .netdrive import is_network_error

        attempts = max(1, self.opts.net_retries)
        for i in range(attempts):
            if share in self.offline:
                raise _ShareOffline(share)
            try:
                with self._sem(share):
                    return fn()
            except OSError as e:
                # File hỏng / không đọc được trên share vẫn online -> lỗi thường, không thử lại.
                if not is_network_error(e) and self.reachable(share):
                    raise
                if i + 1 < attempts:
                    time.sleep(self.opts.net_retry_delay * (i + 1))
                    continue
                if self.reachable(share):
                    raise
                with self._lock:
                    if share not in self.offline:
                        self.offline.add(share)
                        self.log(f"⚠ Mất kết nối tới {share} — lưu phần đã làm, bỏ qua ảnh còn lại "
                                 "trên ổ này (sẽ index ở lần sau).")
                raise _ShareOffline(share) from e
        raise AssertionError("unreachable")


class _CloudGuard:
    """Tải ảnh từ Google Drive / OneDrive: giới hạn số luồng / tài khoản; mất mạng
    hoặc hết hạn đăng nhập -> đánh dấu tài khoản offline, bỏ qua nhanh phần còn lại."""

    def __init__(self, opts: Options, log: Log):
        self.opts = opts
        self.log = log
        self.offline: Set[str] = set()   # 'gdrive://acct' | 'onedrive://acct'
        self._sems: Dict[str, threading.Semaphore] = {}
        self._lock = threading.Lock()

    def is_offline(self, acct: str) -> bool:
        return acct in self.offline

    def _sem(self, acct: str) -> threading.Semaphore:
        with self._lock:
            s = self._sems.get(acct)
            if s is None:
                s = self._sems[acct] = threading.Semaphore(max(1, int(self.opts.cloud_workers or 1)))
            return s

    def _mark_offline(self, acct: str, e: Exception) -> None:
        with self._lock:
            if acct in self.offline:
                return
            self.offline.add(acct)
        name = drive_label(acct)
        if isinstance(e, CloudAuthError):
            self.log(f"⚠ {name}: cần đăng nhập lại trong tab Thư viện ảnh — lưu phần đã làm, "
                     "bỏ qua ảnh còn lại trên tài khoản này (sẽ index ở lần sau).")
        else:
            self.log(f"⚠ Mất kết nối tới {name} ({e}) — lưu phần đã làm, bỏ qua ảnh còn lại "
                     "trên tài khoản này (sẽ index ở lần sau).")

    def fetch(self, uri: str, item_ref: str, max_side: int) -> bytes:
        from .cloud import registry

        acct = cloud_drive(uri)
        if acct in self.offline:
            raise _ShareOffline(acct)
        try:
            with self._sem(acct):
                if acct in self.offline:
                    raise _ShareOffline(acct)
                return registry.provider_for(uri).fetch_image(item_ref, max_side)
        except (CloudOffline, CloudAuthError) as e:
            self._mark_offline(acct, e)
            raise _ShareOffline(acct) from e


def _add_crops(it: _Loaded, boxes, min_ratio: float, prep, out_t: list, out_r: list,
               out_s: Optional[list] = None, shard_dir: Optional[Path] = None,
               rel_path: str = "") -> int:
    img = it.img
    n = 0
    w, h = img.size
    ow, oh = it.orig if it.orig[0] else (w, h)
    sx, sy = ow / w, oh / h
    area = float(w * h)
    for (x1, y1, x2, y2, label, conf) in boxes:
        x1, y1 = max(0, int(x1)), max(0, int(y1))
        x2, y2 = min(w, int(round(x2))), min(h, int(round(y2)))
        if x2 - x1 < 8 or y2 - y1 < 8:
            continue
        if (x2 - x1) * (y2 - y1) / area < min_ratio:
            continue
        crop = img.crop((x1, y1, x2, y2))
        out_t.append(prep(crop))
        rec = {
            "path": it.path,
            # Box lưu theo toạ độ ảnh gốc (đã xoay EXIF) để hiển thị đúng.
            "box": [int(x1 * sx), int(y1 * sy), int(x2 * sx), int(y2 * sy)],
            "wh": [int(ow), int(oh)],
            "label": label, "conf": round(conf, 3),
            "drive": canonical_drive(it.path), "mtime": it.mtime, "size": it.size,
        }
        if rel_path:
            rec["rel_path"] = rel_path
        if it.cloud:
            # Ảnh trên mây: box theo toạ độ thumbnail kích thước "ref".
            rec["ref"] = [int(ow), int(oh)]
        rec.update(it.extra)
        out_r.append(rec)
        if out_s is not None:
            out_s.append(shard_dir)
        n += 1
    return n


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _watch_stdin(stop: threading.Event) -> None:
    """Theo dõi lệnh STOP trên stdin mà không giữ ReadFile chặn khi nạp DLL trên Windows."""
    if sys.stdin is None:
        return
    try:
        if sys.stdin.isatty():
            return
        fd = sys.stdin.fileno()
    except Exception:
        return

    def _handle_line(line: str) -> bool:
        if line.strip().upper() == "STOP":
            log("Nhận lệnh dừng — đang lưu phần đã xử lý...")
            stop.set()
            return True
        return False

    def _drain_lines(buf: bytearray) -> bool:
        while True:
            nl = buf.find(b"\n")
            if nl < 0:
                break
            raw = bytes(buf[:nl])
            del buf[:nl + 1]
            if _handle_line(raw.decode("utf-8", errors="replace")):
                return True
        if buf.strip().upper() == b"STOP":
            return _handle_line(buf.decode("utf-8", errors="replace"))
        return False

    def worker() -> None:
        try:
            if os.name == "nt":
                import ctypes
                import msvcrt
                from ctypes import wintypes

                k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                k32.GetFileType.argtypes = [wintypes.HANDLE]
                k32.GetFileType.restype = wintypes.DWORD
                k32.PeekNamedPipe.argtypes = [
                    wintypes.HANDLE,
                    wintypes.LPVOID,
                    wintypes.DWORD,
                    ctypes.POINTER(wintypes.DWORD),
                    ctypes.POINTER(wintypes.DWORD),
                    ctypes.POINTER(wintypes.DWORD),
                ]
                k32.PeekNamedPipe.restype = wintypes.BOOL

                handle = msvcrt.get_osfhandle(fd)
                ftype = k32.GetFileType(handle)
                if ftype == 3:  # FILE_TYPE_PIPE
                    avail = wintypes.DWORD(0)
                    buf = bytearray()
                    while not stop.is_set():
                        if not k32.PeekNamedPipe(handle, None, 0, None, ctypes.byref(avail), None):
                            return
                        if avail.value == 0:
                            time.sleep(0.15)
                            continue
                        chunk = os.read(fd, min(4096, int(avail.value)))
                        if not chunk:
                            return
                        buf.extend(chunk)
                        if _drain_lines(buf):
                            return
                    return
                if ftype == 1:  # FILE_TYPE_DISK
                    buf = bytearray()
                    while not stop.is_set():
                        chunk = os.read(fd, 4096)
                        if not chunk:
                            if buf:
                                _handle_line(buf.decode("utf-8", errors="replace"))
                            return
                        buf.extend(chunk)
                        if _drain_lines(buf):
                            return
                    return
                return

            import select

            buf = bytearray()
            while not stop.is_set():
                ready, _, _ = select.select([fd], [], [], 0.2)
                if not ready:
                    continue
                chunk = os.read(fd, 4096)
                if not chunk:
                    if buf:
                        _handle_line(buf.decode("utf-8", errors="replace"))
                    return
                buf.extend(chunk)
                if _drain_lines(buf):
                    return
        except Exception:
            pass

    threading.Thread(target=worker, daemon=True, name="stdin-watch").start()


class _Lazy:
    def __init__(self, factory):
        self._factory = factory
        self._obj = None

    def load(self):
        if self._obj is None:
            self._obj = self._factory()
        return self._obj

    def __getattr__(self, name):
        return getattr(self.load(), name)


class _GpuSwitch:
    """Gắn card đồ hoạ (DirectML) vào model cho từng lượt; không được thì để nguyên CPU."""

    def __init__(self, background: bool, log: Log):
        self.background, self.log = background, log
        self.accel = None
        self.gave_up = False

    def __call__(self, n: int, embedder, detector) -> None:
        from .gpu import accel

        if self.gave_up or n < accel.MIN_IMAGES or embedder.device != "cpu":
            return
        self.close()
        models = [embedder] + ([detector] if detector is not None and detector.accel_supported else [])
        if isinstance(embedder, _Lazy):
            models[0] = embedder.load()
        self.accel = accel.setup(models, self.log, self.background)
        self.gave_up = self.accel is None
        for m in models:
            m.accel = self.accel

    def close(self) -> None:
        if self.accel is not None:
            self.accel.close()
            self.accel = None


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="imagefinder index", description="Tạo/cập nhật index ảnh")
    ap.add_argument("--root", action="append", required=True, help="Thư mục ảnh (lặp lại được)")
    ap.add_argument("--out", required=True, help="Thư mục index")
    ap.add_argument("--mode", choices=["global", "object", "both"], default="both")
    ap.add_argument("--batch-size", type=int, default=64)
    ap.add_argument("--device", default="auto")
    ap.add_argument("--workers", type=int, default=0)
    ap.add_argument("--det-conf", type=float, default=0.25)
    ap.add_argument("--det-iou", type=float, default=0.45)
    ap.add_argument("--det-imgsz", type=int, default=640)
    ap.add_argument("--min-box-ratio", type=float, default=0.02)
    ap.add_argument("--no-prune", action="store_true", help="Không gỡ ảnh đã bị xoá khỏi index")
    ap.add_argument("--download-cloud", action="store_true",
                    help="Index cả file chỉ có trên mây (OneDrive...) — client sẽ tải chúng về máy")
    ap.add_argument("--background", action="store_true", help="Chạy ưu tiên thấp để không làm chậm việc đang dùng")
    ap.add_argument("--net-workers", type=int, default=4, help="Số ảnh đọc đồng thời trên mỗi ổ mạng")
    ap.add_argument("--cloud-size", type=int, default=1024,
                    help="Cạnh dài (px) ảnh thu nhỏ tải từ Google Drive / OneDrive để index")
    ap.add_argument("--cloud-workers", type=int, default=4,
                    help="Số ảnh tải đồng thời trên mỗi tài khoản đám mây")
    ap.add_argument("--clip-model", default="ViT-B-32")
    ap.add_argument("--clip-pretrained", default="laion2b_s34b_b79k")
    ap.add_argument("--yolo-model", default=DEFAULT_YOLO_MODEL)
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    paths.fix_console_encoding()
    paths.setup_runtime_env()
    a = build_parser().parse_args(argv)
    stop = threading.Event()
    if a.background and os.name == "nt":
        from .catalog._win32 import lower_priority

        lower_priority()

    from .models import ClipEmbedder, Detector, configure_threads

    configure_threads(a.workers)
    _watch_stdin(stop)
    opts = Options(mode=a.mode, batch_size=a.batch_size, workers=a.workers, prune=not a.no_prune,
                   det_conf=a.det_conf, det_iou=a.det_iou, det_imgsz=a.det_imgsz,
                   min_box_ratio=a.min_box_ratio, model=a.clip_model, pretrained=a.clip_pretrained,
                   yolo_model=a.yolo_model,
                   download_cloud=a.download_cloud, net_workers=max(1, a.net_workers),
                   cloud_size=max(64, a.cloud_size), cloud_workers=max(1, a.cloud_workers))
    try:
        def make_embedder():
            emit("PHASE", "load_model")
            return ClipEmbedder(a.clip_model, a.clip_pretrained, a.device, log)

        embedder = _Lazy(make_embedder)  # chỉ nạp model khi thực sự có ảnh cần index

        def make_detector():
            try:
                return Detector(a.device, a.det_conf, a.det_iou, a.det_imgsz, log, weights=a.yolo_model)
            except Exception as e:
                log(f"Lỗi nạp YOLO: {e}")
                return None

        gpu = _GpuSwitch(a.background, log) if a.device == "auto" else None
        try:
            stats = run_indexing(a.root, Path(a.out).expanduser(), opts, embedder, make_detector, stop, log,
                                 accelerate=gpu)
        finally:
            if gpu:
                gpu.close()
    except KeyboardInterrupt:
        emit("STOPPED")
        return 0
    except SystemExit as e:
        if e.code not in (0, None):
            log(str(e.code))
            emit("FAILED")
            return 2
        raise
    except Exception as e:
        from .models import ModelLoadError
        if not isinstance(e, ModelLoadError):
            import traceback
            traceback.print_exc()
        log(f"LỖI: {e}")
        emit("FAILED")
        return 1
    print("@@ROOTS_OK " + json.dumps(stats.get("roots_ok") or []), flush=True)
    emit("STOPPED" if stats.get("stopped") else "DONE", stats["global_added"], stats["objects_added"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
