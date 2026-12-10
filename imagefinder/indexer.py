"""Tạo / cập nhật index ảnh.

Cải tiến so với bản cũ:
  * Chỉ giải mã mỗi ảnh MỘT lần cho cả global + object + phash (trước: 3-4 lần).
  * Đọc/tiền xử lý ảnh song song bằng thread pool, chồng lấp với lúc model chạy.
  * JPEG được giải mã ở độ phân giải thấp (draft) — nhanh hơn nhiều với ảnh lớn.
  * YOLO chạy theo batch, box lấy trên đúng ảnh đã xoay EXIF (trước đây crop lệch
    với ảnh chụp điện thoại xoay dọc).
  * Commit an toàn (xem index_store) — dừng/kill bất kỳ lúc nào không làm lệch index.
  * Ảnh đã bị xoá / sửa được gỡ khỏi index; ảnh không có vật thể không bị chạy
    YOLO lại mỗi lần; đường dẫn trùng (khác kiểu '/' '\\') bị loại.
  * Không lỗi khi chọn thiết bị 'auto' (bản cũ truyền 'auto' vào torch).
  * Thư mục đồng bộ đám mây: file "chỉ có trên mây" được bỏ qua (không bị tải về,
    không bị coi là đã xoá) trừ khi bật ``--download-cloud``.
  * Ổ mạng: giới hạn số luồng đọc riêng, thử lại khi mạng chập chờn; share mất
    kết nối giữa chừng -> lưu phần đã làm, phần còn lại để lần sau.

Giao tiếp với launcher qua stdout: các dòng bắt đầu bằng ``@@`` là sự kiện máy
đọc (``@@PROGRESS done total``...). Dừng êm bằng cách gửi dòng ``STOP`` vào stdin.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from . import paths
from .clouddrives import is_placeholder
from .drives import canonical_drive, is_gdrive_path
from .imaging import (ALLOWED_EXTS, MAX_SIDE_FOR_EMB, load_image, long_path, norm_path, path_key,
                      prepare_query, short_path)

Log = Callable[[str], None]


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
    gdrive_meta: Dict[str, dict] = field(default_factory=dict)  # key -> metadata Drive
    ok_gdrive_accounts: Set[str] = field(default_factory=set)

    def prunable(self, path: str) -> bool:
        """Có chắc chắn file này đã bị xoá không (nằm trong root quét được và
        không thuộc thư mục bị lỗi truy cập)?"""
        if is_gdrive_path(path):
            return canonical_drive(path).lower() in self.ok_gdrive_accounts
        k = path_key(path)
        if k in self.cloud_only:
            return False
        if not any(_under(k, r) for r in self.ok_roots):
            return False
        return not any(_under(k, d) for d in self.failed_dirs)


def _under(key: str, root_key: str) -> bool:
    root_key = root_key.rstrip("\\/")
    return key == root_key or key.startswith(root_key + os.sep)


def scan_images(roots: Iterable[str], stop: threading.Event, log: Log = log,
                download_cloud: bool = False,
                gdrive_state: Optional[dict] = None,
                gdrive_client_factory: Optional[Callable[[str], object]] = None) -> ScanResult:
    res = ScanResult()
    gd_roots: List[str] = []
    for root in roots:
        if is_gdrive_path(root):
            gd_roots.append(str(root).strip())
            continue
        root = norm_path(root)
        if not os.path.isdir(root):
            log(f"Bỏ qua (không truy cập được): {root}")
            continue
        res.ok_roots.append(path_key(root))
        stack = [root]
        while stack and not stop.is_set():
            d = stack.pop()
            try:
                with os.scandir(long_path(d)) as it:
                    entries = list(it)
            except OSError as e:
                res.failed_dirs.append(path_key(short_path(d)))
                log(f"Không đọc được thư mục {short_path(d)}: {e}")
                continue
            subdirs = []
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
                    if not download_cloud and is_placeholder(st):
                        res.cloud_only.add(path_key(p))
                        continue
                    res.files.setdefault(path_key(p), (p, int(st.st_mtime), int(st.st_size)))
                except OSError:
                    continue
            stack.extend(sorted(subdirs, reverse=True))
    if res.cloud_only:
        log(f"Bỏ qua {len(res.cloud_only)} file chỉ có trên mây (chưa tải về máy). "
            "Bật “Cho phép tải file chỉ-trên-mây” nếu muốn index cả các file này.")

    if gd_roots and not stop.is_set():
        _scan_gdrive_roots(gd_roots, res, stop, log, gdrive_state, gdrive_client_factory)
    return res


def _scan_gdrive_roots(gd_roots: List[str], res: ScanResult, stop: threading.Event,
                       log: Log, gdrive_state: Optional[dict],
                       gdrive_client_factory: Optional[Callable[[str], object]]) -> None:
    from .gdrive import GDriveClient, GDriveError, make_uri, parse_uri

    factory = gdrive_client_factory or (lambda acct: GDriveClient(acct))
    state = gdrive_state if isinstance(gdrive_state, dict) else {}
    by_acct: Dict[str, List[Tuple[str, str]]] = {}
    for root in gd_roots:
        try:
            acct, fid = parse_uri(root)
        except ValueError:
            continue
        by_acct.setdefault(acct, []).append((root, fid))

    for acct, items in by_acct.items():
        if stop.is_set():
            break
        all_ok = True
        try:
            with factory(acct) as cli:
                for root_uri, fid in items:
                    if stop.is_set():
                        all_ok = False
                        break
                    prev = state.get(root_uri)
                    try:
                        files, new_st = cli.scan_folder(fid, stop, state=prev, log=log)
                    except GDriveError as e:
                        all_ok = False
                        log(f"⚠ Google Drive ({acct}): không quét được {root_uri} ({e}) — giữ nguyên index cũ.")
                        continue
                    state[root_uri] = new_st
                    for file_id, meta in files.items():
                        uri = make_uri(acct, file_id)
                        k = path_key(uri)
                        res.files[k] = (uri, int(meta.get("mtime") or 0), int(meta.get("size") or 0))
                        res.gdrive_meta[k] = {**meta, "account": acct}
        except Exception as e:
            all_ok = False
            log(f"⚠ Google Drive ({acct}): {e} — giữ nguyên ảnh đã index.")
        if all_ok and not stop.is_set():
            res.ok_gdrive_accounts.add(f"gdrive://{acct}")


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
    download_cloud: bool = False
    net_workers: int = 4       # số ảnh đọc đồng thời trên mỗi share mạng
    net_retries: int = 3
    net_retry_delay: float = 2.0
    gdrive_thumb_size: int = 1024
    gdrive_workers: int = 4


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
    offline: bool = False  # share mạng mất kết nối -> không tính là lỗi, index lần sau


def run_indexing(roots: Sequence[str], out: Path, opts: Options, embedder,
                 detector_factory: Optional[Callable[[], object]] = None,
                 stop: Optional[threading.Event] = None, log: Log = log,
                 gdrive_client_factory: Optional[Callable[[str], object]] = None) -> dict:
    """Chạy index. embedder cần: preprocess(img)->tensor, embed_tensors(list)->ndarray.
    detector_factory() -> đối tượng có detect(list_img)->list[list[box]]."""
    import io

    import imagehash
    from PIL import Image

    from .gdrive import GDriveClient, GDriveError, load_gdrive_state, save_gdrive_state
    from .index_store import IndexLock, VectorStore

    stop = stop or threading.Event()
    do_global = opts.mode in ("global", "both")
    do_obj = opts.mode in ("object", "both")
    out = Path(out)
    stats = {"scanned": 0, "global_added": 0, "objects_added": 0, "images_done": 0,
             "errors": 0, "offline": 0, "stopped": False}

    with IndexLock(out):
        gd_state = load_gdrive_state(out)
        emit("PHASE", "scan")
        t0 = time.time()
        scan = scan_images(roots, stop, log, opts.download_cloud, gd_state, gdrive_client_factory)
        if scan.ok_gdrive_accounts:
            save_gdrive_state(out, gd_state)
        stats["scanned"] = len(scan.files)
        log(f"Tìm thấy {len(scan.files)} ảnh trong {time.time() - t0:.1f}s")
        if stop.is_set():
            stats["stopped"] = True
            return stats

        gstore = ostore = None
        todo_g: Set[str] = set()
        todo_o: Set[str] = set()
        if do_global:
            gstore = VectorStore(out / "global", "paths.jsonl", "global", log).open(writable=True)
            err = gstore.check_model(opts.model, opts.pretrained)
            if err:
                raise SystemExit(err)
            gstore.set_model(opts.model, opts.pretrained)
            gstore.ensure_rewritten()
            todo_g = plan_global(gstore, scan, opts.prune, log)
            log(f"Global: đã có {gstore.count}, cần index {len(todo_g)}")
        if do_obj:
            ostore = VectorStore(out / "objects", "objects.jsonl", "objects", log).open(writable=True)
            err = ostore.check_model(opts.model, opts.pretrained)
            if err:
                raise SystemExit(err)
            ostore.set_model(opts.model, opts.pretrained)
            ostore.meta.update({"det_conf": opts.det_conf, "det_iou": opts.det_iou,
                                "det_imgsz": opts.det_imgsz, "min_box_ratio": opts.min_box_ratio})
            ostore.ensure_rewritten()
            todo_o = plan_objects(ostore, scan, opts.prune, log)
            log(f"Object: đã có {ostore.count} vật thể, cần quét {len(todo_o)} ảnh")

        todo = [k for k in scan.files if k in todo_g or k in todo_o]
        total = len(todo)
        emit("TOTAL", total)
        if not total:
            emit("PROGRESS", 0, 0)
            log("Index đã cập nhật, không có ảnh mới.")
            return stats

        detector = None
        if do_obj and todo_o:
            detector = detector_factory() if detector_factory else None
            if detector is None:
                log("Không nạp được YOLO -> bỏ qua object index.")
                todo_o = set()

        max_side = MAX_SIDE_FOR_EMB if todo_o else 448
        prep = embedder.preprocess
        net = _NetGuard(opts, log)

        gd_clients: Dict[str, object] = {}
        gd_lock = threading.Lock()
        gd_sem = threading.Semaphore(max(1, opts.gdrive_workers))

        def get_gd_client(acct: str):
            with gd_lock:
                cli = gd_clients.get(acct)
                if cli is None:
                    cli = (gdrive_client_factory or (lambda a: GDriveClient(a)))(acct)
                    gd_clients[acct] = cli
                return cli

        def load(key: str) -> _Loaded:
            p, mt, sz = scan.files[key]
            item = _Loaded(p, mt, sz)
            gmeta = scan.gdrive_meta.get(key)
            if gmeta is not None:
                try:
                    cli = get_gd_client(gmeta["account"])
                    with gd_sem:
                        raw = cli.download_image_bytes(
                            gmeta["id"], gmeta.get("thumbnail_link", ""), opts.gdrive_thumb_size
                        )
                    with Image.open(io.BytesIO(raw)) as im:
                        orig = im.size
                        img = prepare_query(im, max_side=max_side)
                    item.img, item.orig = img, orig
                    if key in todo_g:
                        item.tensor = prep(img)
                        item.phash = str(imagehash.phash(img))
                except GDriveError as e:
                    item.offline = True
                    item.error = str(e)
                except Exception as e:
                    item.error = f"{type(e).__name__}: {e}"
                return item

            share = net.share_of(p)
            if share and net.is_offline(share):
                item.offline = True
                return item
            try:
                img, orig = net.read(p, share, lambda: load_image(p, max_side))
                item.img, item.orig = img, orig
                if key in todo_g:
                    item.tensor = prep(img)
                    item.phash = str(imagehash.phash(img))
            except _ShareOffline:
                item.offline = True
            except Exception as e:  # ảnh hỏng, không có quyền đọc...
                item.error = f"{type(e).__name__}: {e}"
            return item

        n_workers = opts.workers if opts.workers > 0 else max(2, min(8, (os.cpu_count() or 4) - 1))
        bs = max(1, opts.batch_size)
        emit("PHASE", "index")
        t_start = time.time()
        last_commit = time.time()
        processed_buf: List[dict] = []
        crop_tensors: List = []
        crop_recs: List[dict] = []
        done = 0

        def flush_crops(force: bool = False) -> None:
            nonlocal crop_tensors, crop_recs
            while crop_tensors and (force or len(crop_tensors) >= bs):
                t, r = crop_tensors[:bs], crop_recs[:bs]
                crop_tensors, crop_recs = crop_tensors[bs:], crop_recs[bs:]
                ostore.add(embedder.embed_tensors(t), r)

        def commit(final: bool = False) -> None:
            nonlocal last_commit, processed_buf
            if gstore is not None and gstore.pending:
                stats["global_added"] += gstore.commit()
            if ostore is not None:
                flush_crops(force=True)
                extra = {"processed.jsonl": processed_buf} if processed_buf else None
                stats["objects_added"] += ostore.commit(extra_append=extra)
                processed_buf = []
            last_commit = time.time()
            emit("COMMIT", stats["global_added"], stats["objects_added"])

        try:
            batches = [todo[i:i + bs] for i in range(0, total, bs)]
            with ThreadPoolExecutor(max_workers=n_workers, thread_name_prefix="imgload") as pool:
                nxt = [pool.submit(load, k) for k in batches[0]] if batches else []
                for bi in range(len(batches)):
                    if stop.is_set():
                        break
                    items = [f.result() for f in nxt]
                    nxt = [pool.submit(load, k) for k in batches[bi + 1]] if bi + 1 < len(batches) else []

                    ok = [it for it in items if not it.error and not it.offline]
                    for it in items:
                        if it.error and not it.offline:
                            stats["errors"] += 1
                            log(f"Bỏ qua {it.path}: {it.error}")
                    n_offline = sum(1 for it in items if it.offline)
                    stats["offline"] += n_offline

                    # ---- global ----
                    g_items = [it for it in ok if it.tensor is not None]
                    if g_items and gstore is not None:
                        vecs = embedder.embed_tensors([it.tensor for it in g_items])
                        recs = []
                        for it in g_items:
                            rec = {"path": it.path, "drive": canonical_drive(it.path),
                                   "phash": it.phash, "mtime": it.mtime, "size": it.size}
                            gm = scan.gdrive_meta.get(path_key(it.path))
                            if gm:
                                rec["name"] = gm.get("name", "")
                                rec["folder"] = gm.get("folder_path", "")
                                rec["web_url"] = gm.get("web_url", "")
                            recs.append(rec)
                        gstore.add(vecs, recs)

                    # ---- objects ----
                    o_items = [it for it in ok if path_key(it.path) in todo_o]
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
                            n = _add_crops(it, boxes, opts.min_box_ratio, prep, crop_tensors, crop_recs,
                                             scan.gdrive_meta.get(path_key(it.path)))
                            processed_buf.append({"path": it.path, "mtime": it.mtime, "size": it.size, "n": n})
                        flush_crops()

                    for it in items:
                        it.img = it.tensor = None
                    done += len(items)
                    stats["images_done"] = done
                    elapsed = time.time() - t_start
                    rate = done / elapsed if elapsed > 0 else 0
                    eta = int((total - done) / rate) if rate > 0 else -1
                    emit("PROGRESS", done, total, f"{rate:.1f}", eta)

                    pend = ((gstore.pending if gstore else 0) + (ostore.pending if ostore else 0)
                            + len(processed_buf))
                    if (pend >= opts.commit_every
                            or (time.time() - last_commit >= opts.commit_seconds and pend >= 64)
                            or (n_offline and pend)):
                        commit()  # share vừa mất kết nối -> lưu ngay phần đã làm
                    embedder_cache = getattr(embedder, "empty_cache", None)
                    if embedder_cache and bi % 20 == 19:
                        embedder_cache()
                for f in nxt:
                    f.cancel()

            commit(final=True)
        finally:
            for cli in gd_clients.values():
                try:
                    cli.close()
                except Exception:
                    pass

        stats["stopped"] = stop.is_set()
        log(f"Xong: +{stats['global_added']} ảnh (global), +{stats['objects_added']} vật thể, "
            f"{stats['errors']} lỗi, {time.time() - t_start:.0f}s")
        if stats["offline"]:
            log(f"{stats['offline']} ảnh trên ổ mạng/đám mây mất kết nối ({', '.join(sorted(net.offline))}) "
                "chưa được index — sẽ được xử lý ở lần cập nhật sau.")
        return stats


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


def _add_crops(it: _Loaded, boxes, min_ratio: float, prep, out_t: list, out_r: list,
               gmeta: Optional[dict] = None) -> int:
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
        if gmeta:
            rec["name"] = gmeta.get("name", "")
            rec["folder"] = gmeta.get("folder_path", "")
            rec["web_url"] = gmeta.get("web_url", "")
        out_r.append(rec)
        n += 1
    return n


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _watch_stdin(stop: threading.Event) -> None:
    def worker():
        try:
            for line in sys.stdin:
                if line.strip().upper() == "STOP":
                    log("Nhận lệnh dừng — đang lưu phần đã xử lý...")
                    stop.set()
                    return
        except Exception:
            pass
    if sys.stdin is not None and not sys.stdin.isatty():
        threading.Thread(target=worker, daemon=True).start()


class _Lazy:
    def __init__(self, factory):
        self._factory = factory
        self._obj = None

    def __getattr__(self, name):
        if self._obj is None:
            self._obj = self._factory()
        return getattr(self._obj, name)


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
    ap.add_argument("--net-workers", type=int, default=4, help="Số ảnh đọc đồng thời trên mỗi ổ mạng")
    ap.add_argument("--gdrive-thumb-size", type=int, default=1024, help="Cỡ thumbnail tải từ Google Drive")
    ap.add_argument("--gdrive-workers", type=int, default=4, help="Số luồng tải ảnh Google Drive")
    ap.add_argument("--clip-model", default="ViT-B-32")
    ap.add_argument("--clip-pretrained", default="laion2b_s34b_b79k")
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    paths.fix_console_encoding()
    paths.setup_runtime_env()
    a = build_parser().parse_args(argv)
    stop = threading.Event()
    _watch_stdin(stop)

    from .models import ClipEmbedder, Detector, configure_threads

    configure_threads(a.workers)
    opts = Options(mode=a.mode, batch_size=a.batch_size, workers=a.workers, prune=not a.no_prune,
                   det_conf=a.det_conf, det_iou=a.det_iou, det_imgsz=a.det_imgsz,
                   min_box_ratio=a.min_box_ratio, model=a.clip_model, pretrained=a.clip_pretrained,
                   download_cloud=a.download_cloud, net_workers=max(1, a.net_workers),
                   gdrive_thumb_size=max(256, a.gdrive_thumb_size),
                   gdrive_workers=max(1, a.gdrive_workers))
    try:
        def make_embedder():
            emit("PHASE", "load_model")
            return ClipEmbedder(a.clip_model, a.clip_pretrained, a.device, log)

        embedder = _Lazy(make_embedder)  # chỉ nạp model khi thực sự có ảnh cần index

        def make_detector():
            try:
                return Detector(a.device, a.det_conf, a.det_iou, a.det_imgsz, log)
            except Exception as e:
                log(f"Lỗi nạp YOLO: {e}")
                return None

        stats = run_indexing(a.root, Path(a.out).expanduser(), opts, embedder, make_detector, stop, log)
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
    emit("STOPPED" if stats.get("stopped") else "DONE", stats["global_added"], stats["objects_added"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
