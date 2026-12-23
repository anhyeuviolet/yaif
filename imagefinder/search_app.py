"""Lõi tìm kiếm ảnh (CLIP / SigLIP 2 + FAISS + YOLO) — không còn phụ thuộc Gradio.

Cải tiến v3:
  * Hỗ trợ model đa ngôn ngữ (SigLIP 2 / XLM-R) tìm tiếng Việt + prompt ensembling
    cho CLIP tiếng Anh.
  * Kết hợp ảnh + chữ có trọng số, trừ negative prompt, chọn/khoanh vùng vật thể
    trực tiếp trên ảnh mẫu.
  * Hỗ trợ cả Local, NAS SMB và Google Drive / OneDrive (``gdrive://``, ``onedrive://``).
  * Lọc theo thư mục con, nhãn YOLO, ngưỡng độ giống, nguồn.
  * Kiểm tra ổ mạng offline có timeout (1.5s) để không treo request.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

from . import paths
from .cloud import CloudAuthError, CloudURI, drive_label, is_cloud
from .drives import canonical_drive, condense_drives, drive_matches
from .imaging import long_path, short_path

GLOBAL_MODE = "Toàn ảnh"
OBJECT_MODE = "Theo vật thể (YOLO)"


def hamming(a: str, b: str) -> int:
    if not a or not b:
        return 999
    try:
        return bin(int(a, 16) ^ int(b, 16)).count("1")
    except ValueError:
        return 999


@dataclass
class Hit:
    idx: int
    score: float
    path: str
    drive: str
    box: Optional[list] = None
    label: str = ""
    phash: str = ""
    mtime: Optional[int] = None
    url: str = ""          # ảnh trên mây: trang xem ảnh
    purl: str = ""         # ảnh trên mây: trang thư mục chứa
    ref: Optional[list] = None  # kích thước ảnh mà toạ độ box tham chiếu
    name: str = ""
    folder: str = ""
    conf: float = 0.0
    size: int = 0
    wh: Optional[list] = None

    @property
    def cloud(self) -> bool:
        return is_cloud(self.path)

    @property
    def provider(self) -> str:
        if not self.cloud:
            return ""
        try:
            return CloudURI.parse(self.path).scheme
        except ValueError:
            return ""


@dataclass
class LoadedIndex:
    store: object
    drives: List[str] = field(default_factory=list)
    drive_ids: Dict[str, np.ndarray] = field(default_factory=dict)
    labels: List[Tuple[str, int]] = field(default_factory=list)

    @classmethod
    def build(cls, store) -> "LoadedIndex":
        from .index_store import valid

        drives = []
        groups: Dict[str, List[int]] = {}
        label_counts: Counter = Counter()
        for i, r in enumerate(store.records):
            d = canonical_drive((r or {}).get("drive") or (r or {}).get("path")) if valid(r) else ""
            drives.append(d)
            if d:
                groups.setdefault(d, []).append(i)
            if valid(r) and r.get("label"):
                label_counts[str(r["label"])] += 1
        return cls(
            store,
            drives,
            {d: np.asarray(v, dtype="int64") for d, v in groups.items()},
            label_counts.most_common(120),
        )

    @property
    def ntotal(self) -> int:
        return self.store.index.ntotal if self.store.index is not None else 0

    def allowed_ids(self, selected: set) -> Optional[np.ndarray]:
        """None = không lọc (đã chọn tất cả)."""
        chosen = [d for d in self.drive_ids if drive_matches(d, selected)]
        if len(chosen) == len(self.drive_ids):
            return None
        if not chosen:
            return np.zeros(0, dtype="int64")
        return np.sort(np.concatenate([self.drive_ids[d] for d in chosen]))

    def search(self, q: np.ndarray, k: int, allowed: Optional[np.ndarray]):
        import faiss

        k = min(k, self.ntotal if allowed is None else len(allowed))
        if k <= 0:
            return np.zeros(0, dtype="float32"), np.zeros(0, dtype="int64")
        q_arr = np.ascontiguousarray(q, dtype="float32")
        if q_arr.ndim == 1:
            q_arr = q_arr[None, :]
        if q_arr.shape[0] <= 1:
            if allowed is None:
                D, I = self.store.index.search(q_arr, k)
            else:
                try:
                    params = faiss.SearchParameters(sel=faiss.IDSelectorBatch(allowed))
                    D, I = self.store.index.search(q_arr, k, params=params)
                except Exception:
                    vecs = self.store.index.reconstruct_batch(allowed)
                    scores = vecs @ q_arr[0]
                    order = np.argsort(-scores)[:k]
                    return scores[order], allowed[order]
            mask = I[0] >= 0
            return D[0][mask], I[0][mask]

        # Multi-window Max-Sim: gộp điểm tối đa theo từng vector đích
        best: Dict[int, float] = {}
        if allowed is None:
            D, I = self.store.index.search(q_arr, k)
            for row_d, row_i in zip(D, I):
                for sc, doc_id in zip(row_d, row_i):
                    if doc_id < 0:
                        continue
                    did = int(doc_id)
                    fsc = float(sc)
                    if did not in best or fsc > best[did]:
                        best[did] = fsc
        else:
            try:
                params = faiss.SearchParameters(sel=faiss.IDSelectorBatch(allowed))
                D, I = self.store.index.search(q_arr, k, params=params)
                for row_d, row_i in zip(D, I):
                    for sc, doc_id in zip(row_d, row_i):
                        if doc_id < 0:
                            continue
                        did = int(doc_id)
                        fsc = float(sc)
                        if did not in best or fsc > best[did]:
                            best[did] = fsc
            except Exception:
                vecs = self.store.index.reconstruct_batch(allowed)
                scores = (vecs @ q_arr.T).max(axis=1)
                order = np.argsort(-scores)[:k]
                return scores[order].astype("float32"), allowed[order]

        if not best:
            return np.zeros(0, dtype="float32"), np.zeros(0, dtype="int64")
        ranked = sorted(best.items(), key=lambda x: -x[1])[:k]
        return (
            np.asarray([sc for _id, sc in ranked], dtype="float32"),
            np.asarray([did for did, _sc in ranked], dtype="int64"),
        )


def _check_dir_timeout(root: str, timeout: float = 1.5) -> bool:
    """Kiểm tra thư mục mạng có timeout để không treo khi NAS rớt mạng."""
    if not root.startswith("\\\\"):
        return os.path.isdir(root)
    res = [False]
    done = threading.Event()

    def probe() -> None:
        try:
            res[0] = os.path.isdir(root)
        except OSError:
            res[0] = False
        finally:
            done.set()

    threading.Thread(target=probe, daemon=True).start()
    return res[0] if done.wait(timeout) else False


def build_query_views(
    full_img,
    crop_px: Optional[Tuple[int, int, int, int]] = None,
) -> list:
    """Sinh các cửa sổ truy vấn (W_0 nguyên bản + cửa sổ trượt + ngữ cảnh vuông) để chống mất rìa CenterCrop."""
    from PIL import Image, ImageOps

    target = full_img.crop(crop_px) if crop_px is not None else full_img
    views = [target]
    tw, th = target.size
    short_s = min(tw, th)
    long_s = max(tw, th)
    aspect = long_s / max(short_s, 1)
    if aspect < 1.25 or short_s < 16:
        return views

    if aspect <= 2.2:
        offsets = [0, long_s - short_s]
    elif crop_px is not None:
        offsets = [0, (long_s - short_s) // 2, long_s - short_s]
    else:
        offsets = [
            0,
            (long_s - short_s) // 3,
            (2 * (long_s - short_s)) // 3,
            long_s - short_s,
        ]
    seen_off = set()
    for off in offsets:
        off = max(0, min(long_s - short_s, int(off)))
        if off in seen_off:
            continue
        seen_off.add(off)
        if tw >= th:
            views.append(target.crop((off, 0, off + short_s, short_s)))
        else:
            views.append(target.crop((0, off, short_s, off + short_s)))

    if crop_px is not None:
        fw, fh = full_img.size
        cx1, cy1, cx2, cy2 = crop_px
        side = max(cx2 - cx1, cy2 - cy1)
        mx, my = (cx1 + cx2) / 2.0, (cy1 + cy2) / 2.0
        if side <= fw and side <= fh:
            sx1 = max(0, min(fw - side, int(round(mx - side / 2.0))))
            sy1 = max(0, min(fh - side, int(round(my - side / 2.0))))
            views.append(full_img.crop((sx1, sy1, sx1 + side, sy1 + side)))
        else:
            arr = np.asarray(target)
            if arr.ndim == 3 and arr.shape[2] >= 3:
                edges = np.concatenate([arr[0, :, :3], arr[-1, :, :3], arr[:, 0, :3], arr[:, -1, :3]], axis=0)
                fill = tuple(int(v) for v in np.mean(edges, axis=0))
            else:
                fill = (128, 128, 128)
            views.append(ImageOps.pad(target, (side, side), color=fill))

    return views[:5]


class _MemStore:
    def __init__(self, index, records: list, meta: dict):
        self.index = index
        self.records = records
        self.meta = meta


class SearchEngine:
    def __init__(self, index_root: Path, device: str = "auto", log=print):
        self.root = Path(index_root)
        self.device = device
        self.log = log
        self.lock = threading.RLock()
        self.g: Optional[LoadedIndex] = None
        self.o: Optional[LoadedIndex] = None
        self.shards_info: List[dict] = []
        self._stamp = None
        self._checked = 0.0
        self.embedder = None
        self.detector = None
        self._drive_state: Dict[str, Tuple[bool, float]] = {}
        self.cloud_links: Dict[str, Tuple[str, str]] = {}
        # Hàm (path) -> True nếu chắc chắn tệp còn tồn tại (danh mục tệp đang theo dõi thư mục đó).
        self.file_exists_hint: Optional[Callable[[str], bool]] = None
        self.load_indexes()

    def set_index_root(self, new_root: Path, device: Optional[str] = None) -> None:
        new_root = Path(new_root)
        with self.lock:
            changed = os.path.normcase(str(new_root)) != os.path.normcase(str(self.root))
            if device and device != self.device:
                self.device = device
                self.embedder = None
                self.detector = None
            if changed:
                self.root = new_root
                self._drive_state.clear()
                self.cloud_links.clear()
                self.embedder = None
                self.detector = None
                self.load_indexes()

    def file_exists(self, path: str) -> bool:
        """Hỏi danh mục tệp trước (không tốn lượt đi về NAS); không chắc thì hỏi đĩa."""
        hint = self.file_exists_hint
        return bool(hint and hint(path)) or os.path.exists(long_path(path))

    def drive_online(self, drive: str) -> bool:
        """Ổ mạng mất kết nối làm os.path.exists treo vài giây/lần -> kiểm 1 lần / 30s.
        Tài khoản đám mây: online nếu tạo được Provider (đã đăng nhập)."""
        if not drive:
            return True
        now = time.time()
        st = self._drive_state.get(drive)
        if st and now - st[1] < 30:
            return st[0]
        if is_cloud(drive):
            ok = True
            try:
                from .cloud import registry
                u = CloudURI.parse(drive)
                registry.get_provider(u.scheme, u.account)
            except CloudAuthError:
                ok = False
            except Exception:
                ok = True
        else:
            root = drive if drive.endswith(("\\", "/")) else drive + os.sep
            ok = _check_dir_timeout(root, 1.5)
        self._drive_state[drive] = (ok, now)
        return ok

    def mark_auth_error(self, drive: str) -> None:
        """Tải ảnh trên mây báo cần đăng nhập lại -> coi tài khoản không truy cập được."""
        self._drive_state[drive] = (False, time.time())

    def load_previews(self, hits: Sequence["Hit"], mode: str) -> Tuple[list, str]:
        """Ảnh xem trước của các kết quả (song song) + cảnh báo cần đăng nhập lại (nếu có)."""
        from .imaging import load_preview

        auth: set = set()

        def preview(h: Hit):
            try:
                return load_preview(h.path, h.box if mode == OBJECT_MODE else None,
                                    ref=h.ref or h.wh, mtime=h.mtime)
            except Exception as e:
                if h.cloud:
                    if isinstance(e, CloudAuthError):
                        auth.add(h.drive)
                        self.mark_auth_error(h.drive)
                    from PIL import Image
                    return Image.new("RGB", (256, 256), (200, 200, 200))
                return None

        with ThreadPoolExecutor(max_workers=8) as pool:
            previews = list(pool.map(preview, hits))
        note = "".join(f"\n\n⚠️ Cần đăng nhập lại {drive_label(d)} trong launcher (tab Thư viện ảnh)"
                       for d in sorted(auth))
        return previews, note

    # ---------------- index loading ----------------
    def _files_stamp(self):
        from .shard_store import is_v3_index, shard_dirs

        if is_v3_index(self.root):
            st = []
            vf = self.root / "version.json"
            try:
                vs = vf.stat()
                st.append(("version.json", vs.st_mtime_ns, vs.st_size))
            except OSError:
                st.append(("version.json", None, None))
            for sd in shard_dirs(self.root):
                for p in sorted(sd.glob("*.json")) + sorted((sd / "bindings").glob("*.json")):
                    try:
                        s = p.stat()
                        st.append((str(p.relative_to(self.root)), s.st_mtime_ns, s.st_size))
                    except OSError:
                        pass
                for sub in ("global", "objects"):
                    md = sd / sub
                    if not md.is_dir():
                        continue
                    for p in sorted(md.glob("*.meta.json")) + sorted(md.glob("tomb_*.json")):
                        try:
                            s = p.stat()
                            st.append((str(p.relative_to(self.root)), s.st_mtime_ns, s.st_size))
                        except OSError:
                            pass
            return tuple(st)

        st = []
        for sub in ("global", "objects"):
            p = self.root / sub / "index.faiss"
            try:
                s = p.stat()
                st.append((sub, s.st_mtime_ns, s.st_size))
            except OSError:
                st.append((sub, None, None))
        return tuple(st)

    def load_indexes(self) -> None:
        from .index_store import VectorStore
        from .root_identity import get_machine_id
        from .shard_store import is_v3_index, load_merged_v3_mode, load_shard_mode, resolve_shard_root, shard_dirs

        with self.lock:
            stamp = self._files_stamp()
            if is_v3_index(self.root):
                mid = get_machine_id()
                shards_meta: List[dict] = []
                for sd in shard_dirs(self.root):
                    info = resolve_shard_root(sd, machine_id=mid)
                    g_cnt = len(load_shard_mode(sd, "global", is_cloud_shard=(info["kind"] == "cloud"), shard_root=info["resolved_root"]).records)
                    o_cnt = len(load_shard_mode(sd, "objects", is_cloud_shard=(info["kind"] == "cloud"), shard_root=info["resolved_root"]).records)
                    shards_meta.append({
                        "shard_id": info["shard_id"],
                        "kind": info["kind"],
                        "configured_root": info["configured_root"],
                        "resolved_root": info["resolved_root"],
                        "unc_root": info["unc_root"],
                        "drive_letter": info["drive_letter"],
                        "vol_serial": info["vol_serial"],
                        "display_label": info["display_label"],
                        "has_local_binding": info["has_local_binding"],
                        "active_binding": info["active_binding"],
                        "foreign_offline": info["foreign_offline"],
                        "machines": sorted(info["bindings"].keys()),
                        "global_count": g_cnt,
                        "objects_count": o_cnt,
                        "model": info["meta"].get("model", ""),
                        "pretrained": info["meta"].get("pretrained", ""),
                    })
                self.shards_info = shards_meta
                g_idx, g_recs, g_meta, _ = load_merged_v3_mode(self.root, "global", only_online=True, machine_id=mid)
                o_idx, o_recs, o_meta, _ = load_merged_v3_mode(self.root, "objects", only_online=True, machine_id=mid)
                self.g = LoadedIndex.build(_MemStore(g_idx, g_recs, g_meta)) if (g_idx is not None and g_recs) else None
                self.o = LoadedIndex.build(_MemStore(o_idx, o_recs, o_meta)) if (o_idx is not None and o_recs) else None
            else:
                self.shards_info = []
                g = VectorStore(self.root / "global", "paths.jsonl", "global", self.log)
                o = VectorStore(self.root / "objects", "objects.jsonl", "objects", self.log)
                self.g = LoadedIndex.build(g.open(writable=False)) if g.exists() else None
                self.o = LoadedIndex.build(o.open(writable=False)) if o.exists() else None
            self._stamp = stamp
            self.log(f"Đã nạp index: global={self.g.ntotal if self.g else 0}, "
                     f"objects={self.o.ntotal if self.o else 0}")

    def maybe_reload(self) -> bool:
        now = time.time()
        if now - self._checked < 2:
            return False
        self._checked = now
        if self._files_stamp() != self._stamp:
            try:
                self.load_indexes()
                return True
            except Exception as e:
                self.log(f"Chưa nạp lại được index: {e}")
        return False

    def model_info(self) -> Tuple[str, str]:
        for li in (self.g, self.o):
            if li and li.store.meta.get("model"):
                return li.store.meta["model"], li.store.meta.get("pretrained", "")
        from .config import DEFAULT_CLIP_MODEL, DEFAULT_CLIP_PRETRAINED
        return DEFAULT_CLIP_MODEL, DEFAULT_CLIP_PRETRAINED

    def ensure_models(self, need_detector: Optional[bool] = None) -> None:
        from .config import sanitize_yolo_weights
        from .models import ClipEmbedder, Detector, _find_file

        with self.lock:
            m, p = self.model_info()
            if self.embedder is not None:
                em = getattr(self.embedder, "model_name", None)
                ep = getattr(self.embedder, "pretrained", None)
                if em and (em, ep) != (m, p):
                    self.embedder = None
            if self.embedder is None:
                self.embedder = ClipEmbedder(m, p, self.device, self.log)
            want_det = (self.o is not None) if need_detector is None else bool(need_detector)
            meta = self.o.store.meta if self.o else {}
            want_w = meta.get("yolo_model") or None
            if want_w is None and self.o is not None and _find_file("yolov8s.pt") is not None:
                # Index v2 cũ không lưu yolo_model được tạo với yolov8s.pt
                want_w = "yolov8s.pt"
            if self.detector not in (None, False) and want_w is not None:
                cur_w = getattr(self.detector, "weights", None)
                if cur_w and cur_w != sanitize_yolo_weights(want_w):
                    self.detector = None
            if self.detector is None and want_det:
                try:
                    self.detector = Detector(self.device, float(meta.get("det_conf", 0.25)),
                                             float(meta.get("det_iou", 0.45)),
                                             int(meta.get("det_imgsz", 640)), self.log,
                                             weights=want_w)
                except Exception as e:
                    self.log(f"Không nạp được YOLO: {e}")
                    self.detector = False

    @property
    def drives(self) -> List[str]:
        ds = set()
        for li in (self.g, self.o):
            if li:
                ds.update(li.drive_ids)
        return condense_drives(ds)

    def modes(self) -> List[str]:
        m = []
        if self.g and self.g.ntotal:
            m.append(GLOBAL_MODE)
        if self.o and self.o.ntotal:
            m.append(OBJECT_MODE)
        return m

    def status(self) -> dict:
        from . import netdrive
        from .root_identity import path_display_for_drive
        from .shard_store import is_v3_index

        self.maybe_reload()
        model, pretrained = self.model_info()
        labels = [lbl for lbl, _ in (self.o.labels if self.o else [])]
        drives = self.drives
        mapped = netdrive.mapped_drives()
        return {
            "index_dir": str(self.root),
            "format_version": 3 if is_v3_index(self.root) else 2,
            "modes": self.modes(),
            "drives": drives,
            "drive_items": [
                {
                    "value": d,
                    "label": path_display_for_drive(d, mapped),
                    "cloud": is_cloud(d),
                }
                for d in drives
            ],
            "shards": list(self.shards_info),
            "labels": labels,
            "global_count": self.g.ntotal if self.g else 0,
            "objects_count": self.o.ntotal if self.o else 0,
            "model": model,
            "pretrained": pretrained,
        }

    # ---------------- query ----------------
    def detect_query(self, image) -> dict:
        from .imaging import prepare_query

        self.ensure_models(need_detector=True)
        img = prepare_query(image)
        w, h = img.size
        boxes_out = []
        if self.detector:
            boxes = self.detector.detect([img])[0]
            boxes = sorted(boxes, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]) * b[5], reverse=True)
            for idx, (x1, y1, x2, y2, label, conf) in enumerate(boxes):
                if x2 - x1 < 8 or y2 - y1 < 8:
                    continue
                boxes_out.append({
                    "index": idx,
                    "box": [int(x1), int(y1), int(x2), int(y2)],
                    "norm": [round(x1 / max(w, 1), 4), round(y1 / max(h, 1), 4),
                             round(x2 / max(w, 1), 4), round(y2 / max(h, 1), 4)],
                    "label": label,
                    "conf": round(float(conf), 3),
                })
        return {"width": w, "height": h, "boxes": boxes_out}

    def _embed_prompts(self, text: str) -> Optional[np.ndarray]:
        from .models import format_text_prompts

        model_name = getattr(self.embedder, "model_name", None) or self.model_info()[0]
        prompts = format_text_prompts(text, model_name)
        if not prompts:
            return None
        vecs = self.embedder.embed_text(prompts)
        v = np.mean(vecs, axis=0)
        n = float(np.linalg.norm(v))
        return (v / max(n, 1e-6)).astype("float32")

    def query_vector(self, image, text: str, mode: str,
                     negative_text: str = "", text_weight: float = 0.5,
                     crop_box: Optional[Sequence[float]] = None,
                     box_index: Optional[int] = None,
                     auto_detect: bool = False) -> Tuple[Optional[np.ndarray], str]:
        from .imaging import prepare_query

        img_vecs = None
        txt_vec = None
        note = ""
        if image is not None:
            img = prepare_query(image)
            w, h = img.size
            crop_px: Optional[Tuple[int, int, int, int]] = None
            if crop_box and len(crop_box) == 4:
                x1, y1, x2, y2 = [float(v) for v in crop_box]
                if max(abs(x1), abs(y1), abs(x2), abs(y2)) <= 1.05:
                    x1, y1, x2, y2 = x1 * w, y1 * h, x2 * w, y2 * h
                cx1, cy1 = max(0, min(w - 1, int(round(min(x1, x2))))), max(0, min(h - 1, int(round(min(y1, y2)))))
                cx2, cy2 = max(0, min(w, int(round(max(x1, x2))))), max(0, min(h, int(round(max(y1, y2)))))
                if cx2 - cx1 >= 8 and cy2 - cy1 >= 8:
                    crop_px = (cx1, cy1, cx2, cy2)
                    note = f"Tìm theo vùng đã khoanh ({cx2 - cx1}×{cy2 - cy1}px)"
            elif (
                mode == OBJECT_MODE
                and self.detector
                and ((box_index is not None and box_index >= 0) or (box_index is None and auto_detect))
            ):
                boxes = self.detector.detect([img])[0]
                if boxes:
                    boxes = sorted(boxes, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]) * b[5], reverse=True)
                    chosen = boxes[box_index] if (box_index is not None and 0 <= box_index < len(boxes)) else boxes[0]
                    x1, y1, x2, y2, label, conf = chosen
                    if x2 - x1 >= 8 and y2 - y1 >= 8:
                        crop_px = (int(x1), int(y1), int(x2), int(y2))
                        note = f"Vật thể trong ảnh mẫu: **{label}** ({conf:.0%})"
                if crop_px is None:
                    note = "Không phát hiện vật thể trong ảnh mẫu → dùng toàn ảnh"
            views = build_query_views(img, crop_px)
            img_vecs = np.ascontiguousarray(self.embedder.embed_images(views), dtype="float32")
            if img_vecs.ndim == 1:
                img_vecs = img_vecs[None, :]

        text = (text or "").strip()
        if text:
            txt_vec = self._embed_prompts(text)

        if img_vecs is None and txt_vec is None:
            return None, ""
        if img_vecs is not None and txt_vec is not None:
            wt = max(0.05, min(0.95, float(text_weight)))
            q = (1.0 - wt) * img_vecs + wt * txt_vec[None, :]
        elif img_vecs is not None:
            q = img_vecs
        else:
            q = txt_vec[None, :]

        neg = (negative_text or "").strip()
        if neg:
            neg_vec = self._embed_prompts(neg)
            if neg_vec is not None:
                q = q - 0.35 * neg_vec[None, :]

        norms = np.linalg.norm(q, axis=1, keepdims=True)
        norms = np.maximum(norms, 1e-6)
        q = q / norms
        return q.astype("float32"), note

    def _collect_hits(
        self,
        li: LoadedIndex,
        q: np.ndarray,
        k: int,
        allowed: Optional[np.ndarray],
        *,
        apply_dedupe: bool,
        thr: int,
        folder_variants: Sequence[str],
        label_q: str,
        min_sc: float,
        search_mode: str,
        offline: set,
    ) -> List[Hit]:
        limit = li.ntotal if allowed is None else len(allowed)
        hits: List[Hit] = []
        seen_paths = set()
        fetch = max(k * (8 if (search_mode == OBJECT_MODE or folder_variants or label_q) else 3), 64)
        examined = 0
        while True:
            D, I = li.search(q, min(fetch, limit), allowed)
            stop_score = False
            for sc, idx in zip(D[examined:], I[examined:]):
                score = float(sc)
                if min_sc > 0 and score < min_sc:
                    stop_score = True
                    break
                rec = li.store.records[int(idx)]
                if not rec or not rec.get("path"):
                    continue
                path = rec["path"]
                cloud = is_cloud(path)
                if label_q and str(rec.get("label", "")).lower() != label_q:
                    continue
                if folder_variants:
                    hay = (str(rec.get("folder") or "") + " " + path).lower().replace("/", "\\")
                    if not any(v in hay for v in folder_variants):
                        continue
                key = path if cloud else os.path.normcase(path)
                if key in seen_paths:
                    continue  # object mode: giữ box điểm cao nhất của mỗi ảnh
                drive = li.drives[int(idx)]
                if not self.drive_online(drive):
                    offline.add(drive)
                    continue
                if not cloud and not self.file_exists(path):
                    continue
                name = rec.get("name") or (CloudURI.parse(path).name if cloud else Path(path).name)
                folder = rec.get("folder") or (drive_label(drive) if cloud else str(Path(path).parent))
                h = Hit(
                    idx=int(idx),
                    score=score,
                    path=path,
                    drive=drive,
                    box=rec.get("box"),
                    label=rec.get("label", ""),
                    phash=rec.get("phash", ""),
                    mtime=rec.get("mtime"),
                    url=rec.get("url") or "",
                    purl=rec.get("purl") or "",
                    ref=rec.get("ref") or rec.get("wh"),
                    name=name,
                    folder=folder,
                    conf=float(rec.get("conf") or 0.0),
                    size=int(rec.get("size") or 0),
                    wh=rec.get("wh") or rec.get("ref"),
                )
                if apply_dedupe and h.phash and any(hamming(h.phash, o.phash) <= thr for o in hits):
                    continue
                seen_paths.add(key)
                hits.append(h)
                if cloud:
                    self.cloud_links[path] = (h.url, h.purl)
                if len(hits) >= k:
                    break
            examined = len(I)
            if stop_score or len(hits) >= k or fetch >= limit or examined < min(fetch, limit):
                break
            fetch = min(fetch * 4, limit)
        return hits

    def search(self, image, text: str, mode: str, selected_drives: Optional[Sequence[str]], k: int,
               dedupe: bool, thr: int, *,
               negative_text: str = "", text_weight: float = 0.5,
               folder_prefix: str = "", label_filter: str = "",
               min_score: float = 0.0,
               crop_box: Optional[Sequence[float]] = None,
               box_index: Optional[int] = None) -> Tuple[List[Hit], str]:
        from . import netdrive
        from .root_identity import expand_folder_query_variants

        self.maybe_reload()
        self.ensure_models()
        li = self.g if mode == GLOBAL_MODE else self.o
        if li is None or not li.ntotal:
            return [], "⚠️ Chưa có index cho chế độ này. Hãy chạy index trước."
        q, note = self.query_vector(
            image, text, mode,
            negative_text=negative_text,
            text_weight=text_weight,
            crop_box=crop_box,
            box_index=box_index,
        )
        if q is None:
            return [], "⚠️ Hãy tải ảnh mẫu hoặc nhập mô tả."
        drives_input = self.drives if selected_drives is None else selected_drives
        selected = set(condense_drives(drives_input or []))
        if not selected:
            return [], "⚠️ Chưa chọn nguồn / phân vùng nào."
        allowed = li.allowed_ids(selected)

        folder_variants = expand_folder_query_variants(folder_prefix, netdrive.mapped_drives())
        label_q = (label_filter or "").strip().lower()
        min_sc = float(min_score or 0.0)
        offline: set = set()

        has_crop = bool(crop_box and len(crop_box) == 4 and note.startswith("Tìm theo vùng"))
        use_hybrid = (mode == GLOBAL_MODE and has_crop and self.o is not None and self.o.ntotal > 0)

        if use_hybrid and self.o is not None:
            fetch_k = max(k * 2, 24)
            g_hits = self._collect_hits(
                li, q, fetch_k, allowed,
                apply_dedupe=False, thr=thr,
                folder_variants=folder_variants, label_q=label_q,
                min_sc=min_sc, search_mode=GLOBAL_MODE, offline=offline,
            )
            o_allowed = self.o.allowed_ids(selected)
            o_hits = self._collect_hits(
                self.o, q, fetch_k, o_allowed,
                apply_dedupe=False, thr=thr,
                folder_variants=folder_variants, label_q=label_q,
                min_sc=min_sc, search_mode=OBJECT_MODE, offline=offline,
            )
            merged: Dict[str, Hit] = {}
            for h in g_hits:
                key = h.path if h.cloud else os.path.normcase(h.path)
                merged[key] = h
            for h in o_hits:
                key = h.path if h.cloud else os.path.normcase(h.path)
                prev = merged.get(key)
                if prev is None or h.score >= prev.score:
                    merged[key] = h
            ordered = sorted(merged.values(), key=lambda x: -x.score)
            if dedupe:
                hits = []
                for h in ordered:
                    if h.phash and any(hamming(h.phash, o.phash) <= thr for o in hits):
                        continue
                    hits.append(h)
                    if len(hits) >= k:
                        break
            else:
                hits = ordered[:k]
        else:
            hits = self._collect_hits(
                li, q, k, allowed,
                apply_dedupe=(dedupe and mode == GLOBAL_MODE), thr=thr,
                folder_variants=folder_variants, label_q=label_q,
                min_sc=min_sc, search_mode=mode, offline=offline,
            )

        scope = "tất cả nguồn" if allowed is None else f"{len(selected)} nguồn"
        msg = f"✅ {len(hits)} kết quả ({scope})"
        if offline:
            msg += "\n\n⚠️ Không truy cập được: " + ", ".join(
                drive_label(d) + (" (cần đăng nhập lại trong tab Thư viện ảnh)" if is_cloud(d) else "")
                for d in sorted(offline))
        return hits, (note + "\n\n" if note else "") + msg


# ---------------------------------------------------------------------------
# UI / OS actions
# ---------------------------------------------------------------------------
def drive_choices(drives: Sequence[str]) -> list:
    """Lựa chọn cho bộ lọc nguồn: ổ thường giữ nguyên, tài khoản mây -> (nhãn, giá trị)."""
    return [(drive_label(d), d) if is_cloud(d) else d for d in drives]


def _cloud_web_url(path: str, folder: bool, links: Optional[Dict[str, Tuple[str, str]]] = None) -> str:
    url, purl = (links or {}).get(path, ("", ""))
    if folder and purl:
        return purl
    if url:
        return url
    try:
        from .cloud import registry
        u = CloudURI.parse(path)
        return registry.provider_for(path).web_url(u.item_ref) or ""
    except Exception:
        return ""


def open_cloud(path: str, folder: bool = False,
               links: Optional[Dict[str, Tuple[str, str]]] = None) -> str:
    import webbrowser

    url = _cloud_web_url(path, folder, links)
    name = Path(path).name
    if not url:
        return f"⚠️ Không lấy được liên kết của `{name}` (kiểm tra đăng nhập trong tab Thư viện & Nguồn)."
    try:
        webbrowser.open(url)
    except Exception as e:
        return f"❌ Không mở được trình duyệt: {e}"
    if folder:
        return f"🌐 Đã mở thư mục chứa `{name}` trên trình duyệt"
    return f"🌐 Đã mở `{name}` trên trình duyệt"


def _shell_open_and_select_win(win_path: str) -> bool:
    """Mở Windows Explorer và chọn đúng file bằng Win32 SHOpenFolderAndSelectItems.

    Hoạt động tin cậy với đường dẫn mạng UNC/SMB (``\\\\server\\share\\...``),
    tên thư mục/file chứa dấu cách, dấu phẩy hoặc ký tự Unicode — tránh lỗi
    ``explorer /select,...`` bị mở nhầm sang thư mục Documents.
    """
    import ctypes
    from ctypes import wintypes

    ok = False

    def _worker() -> None:
        nonlocal ok
        ole32 = ctypes.WinDLL("ole32")
        shell32 = ctypes.WinDLL("shell32")

        ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        ole32.CoInitializeEx.restype = ctypes.c_long
        ole32.CoUninitialize.argtypes = []
        ole32.CoUninitialize.restype = None

        shell32.ILCreateFromPathW.argtypes = [wintypes.LPCWSTR]
        shell32.ILCreateFromPathW.restype = ctypes.c_void_p
        shell32.ILFree.argtypes = [ctypes.c_void_p]
        shell32.ILFree.restype = None
        shell32.SHOpenFolderAndSelectItems.argtypes = [
            ctypes.c_void_p, wintypes.UINT, ctypes.c_void_p, wintypes.DWORD,
        ]
        shell32.SHOpenFolderAndSelectItems.restype = ctypes.c_long

        hr_co = ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
        co_inited = hr_co in (0, 1)  # S_OK or S_FALSE
        try:
            pidl = shell32.ILCreateFromPathW(win_path)
            if not pidl:
                return
            try:
                hr = shell32.SHOpenFolderAndSelectItems(pidl, 0, None, 0)
                ok = (hr == 0)
            finally:
                shell32.ILFree(pidl)
        except Exception:
            ok = False
        finally:
            if co_inited:
                ole32.CoUninitialize()

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    t.join(timeout=8.0)
    return ok


def _open_in_explorer_win(path: str) -> None:
    """Mở thư mục chứa file trên Windows (hỗ trợ cả Local và UNC/SMB)."""
    win_path = os.path.normpath(short_path(path))
    if _shell_open_and_select_win(win_path):
        return
    # Dự phòng 1: truyền chuỗi lệnh thô cho explorer.exe để KHÔNG bọc dấu ngoặc kép
    # quanh "/select," (tránh explorer mở nhầm sang Documents với đường dẫn UNC/có dấu cách).
    if "," not in win_path and '"' not in win_path:
        subprocess.Popen(f'explorer.exe /select,"{win_path}"')
        return
    # Dự phòng 2: mở thẳng thư mục cha nếu đường dẫn có dấu phẩy / ký tự đặc biệt.
    parent = os.path.dirname(win_path) or win_path
    os.startfile(parent)  # type: ignore[attr-defined]


def open_in_explorer(path: str, links: Optional[Dict[str, Tuple[str, str]]] = None) -> str:
    if not path:
        return "⚠️ Chưa chọn ảnh."
    if is_cloud(path):
        return open_cloud(path, True, links)
    p = Path(path)
    if not os.path.exists(long_path(path)):
        return f"⚠️ File không còn tồn tại: `{p}`"
    try:
        if os.name == "nt":
            _open_in_explorer_win(path)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(p)])
        else:
            subprocess.Popen(["xdg-open", str(p.parent)])
        return f"📂 Đã mở thư mục chứa `{p.name}`"
    except OSError as e:
        return f"❌ Không mở được Explorer: {e}"


def open_file(path: str, links: Optional[Dict[str, Tuple[str, str]]] = None) -> str:
    if path and is_cloud(path):
        return open_cloud(path, False, links)
    if not path or not os.path.exists(long_path(path)):
        return "⚠️ Chưa chọn ảnh hoặc file không còn tồn tại."
    try:
        if os.name == "nt":
            os.startfile(os.path.normpath(short_path(path)))  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", path])
        return f"🖼️ Đã mở `{Path(path).name}`"
    except OSError as e:
        return f"❌ Không mở được file: {e}"


def main(argv: Optional[List[str]] = None) -> int:
    paths.fix_console_encoding()
    paths.setup_runtime_env()
    ap = argparse.ArgumentParser(prog="imagefinder search")
    ap.add_argument("--index", required=True)
    ap.add_argument("--device", default="auto")
    ap.add_argument("--topk", type=int, default=24)
    ap.add_argument("--port", "--server-port", dest="port", type=int, default=7860)
    ap.add_argument("--open-browser", action="store_true")
    a = ap.parse_args(argv)

    from .server import run_standalone

    return run_standalone(
        index_root=Path(a.index).expanduser(),
        device=a.device,
        topk=a.topk,
        port=a.port,
        open_browser=a.open_browser,
    )


if __name__ == "__main__":
    sys.exit(main())
