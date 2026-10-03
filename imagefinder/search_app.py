"""Web UI tìm ảnh (Gradio) — chỉ lắng nghe 127.0.0.1.

Cải tiến chất lượng / độ chính xác so với bản cũ:
  * Lọc ổ đĩa được áp dụng NGAY TRONG FAISS (IDSelector) thay vì lọc sau top-50
    -> không còn trường hợp chọn 1 ổ mà ra rất ít / không ra kết quả.
  * Tự nới rộng số ứng viên cho tới khi đủ Top-K sau khi lọc trùng / file mất.
  * "Lọc near-duplicate" thực sự loại ảnh gần trùng nhau trong kết quả (bản cũ
    chỉ gắn nhãn [DUP]).
  * Chế độ vật thể: mỗi ảnh chỉ xuất hiện 1 lần (box khớp nhất).
  * Ảnh query được xoay theo EXIF giống lúc index.
  * Tìm bằng mô tả chữ (CLIP text) và kết hợp ảnh + chữ.
  * Tự nạp lại index khi indexer cập nhật, không cần khởi động lại.
  * Ảnh trên Google Drive / OneDrive (URI gdrive:// onedrive://): xem trước qua bộ
    đệm thumbnail, "Mở ảnh" / "Mở thư mục" mở trang web của dịch vụ.
"""


import argparse
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

from . import APP_DISPLAY_NAME, paths
from .cloud import CloudAuthError, CloudURI, drive_label, is_cloud
from .drives import canonical_drive, condense_drives, drive_matches
from .imaging import long_path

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
    ref: Optional[list] = None  # kích thước ảnh mà toạ độ box tham chiếu (ảnh trên mây)

    @property
    def cloud(self) -> bool:
        return is_cloud(self.path)


@dataclass
class LoadedIndex:
    store: object
    drives: List[str] = field(default_factory=list)       # drive theo từng id
    drive_ids: Dict[str, np.ndarray] = field(default_factory=dict)

    @classmethod
    def build(cls, store) -> "LoadedIndex":
        from .index_store import valid

        drives = []
        groups: Dict[str, List[int]] = {}
        for i, r in enumerate(store.records):
            d = canonical_drive((r or {}).get("drive") or (r or {}).get("path")) if valid(r) else ""
            drives.append(d)
            if d:
                groups.setdefault(d, []).append(i)
        return cls(store, drives, {d: np.asarray(v, dtype="int64") for d, v in groups.items()})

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
        if allowed is None:
            D, I = self.store.index.search(q, k)
        else:
            try:
                params = faiss.SearchParameters(sel=faiss.IDSelectorBatch(allowed))
                D, I = self.store.index.search(q, k, params=params)
            except Exception:
                # FAISS cũ không hỗ trợ selector -> tính trực tiếp trên tập con.
                vecs = self.store.index.reconstruct_batch(allowed)
                scores = vecs @ q[0]
                order = np.argsort(-scores)[:k]
                return scores[order], allowed[order]
        mask = I[0] >= 0
        return D[0][mask], I[0][mask]


class SearchEngine:
    def __init__(self, index_root: Path, device: str = "auto", log=print):
        self.root = Path(index_root)
        self.device = device
        self.log = log
        self.lock = threading.RLock()
        self.g: Optional[LoadedIndex] = None
        self.o: Optional[LoadedIndex] = None
        self._stamp = None
        self._checked = 0.0
        self.embedder = None
        self.detector = None
        self._drive_state: Dict[str, Tuple[bool, float]] = {}
        # path -> (url, purl) của các ảnh trên mây đã hiện trong kết quả (cho nút "Mở ...").
        self.cloud_links: Dict[str, Tuple[str, str]] = {}
        self.load_indexes()

    def drive_online(self, drive: str) -> bool:
        """Ổ mạng mất kết nối làm os.path.exists treo vài giây/lần -> kiểm 1 lần / 30s.
        Tài khoản đám mây: online nếu tạo được Provider (đã đăng nhập)."""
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
                ok = True  # lỗi khác (mạng...) -> vẫn hiện, xem trước sẽ báo lỗi riêng
        else:
            root = drive if drive.endswith(("\\", "/")) else drive + os.sep
            ok = os.path.isdir(root) if drive else True
        self._drive_state[drive] = (ok, now)
        return ok

    def mark_auth_error(self, drive: str) -> None:
        """Tải ảnh trên mây báo cần đăng nhập lại -> coi tài khoản là không truy cập được
        (lần tìm sau báo cần đăng nhập thay vì hiện ô xám)."""
        self._drive_state[drive] = (False, time.time())

    def load_previews(self, hits: Sequence["Hit"], mode: str) -> Tuple[list, str]:
        """Ảnh xem trước của các kết quả (song song) + cảnh báo cần đăng nhập lại (nếu có)."""
        from .imaging import load_preview

        auth: set = set()

        def preview(h):
            try:
                return load_preview(h.path, h.box if mode == OBJECT_MODE else None,
                                    ref=h.ref, mtime=h.mtime)
            except Exception as e:
                if h.cloud:  # mất mạng / hết đăng nhập: vẫn hiện kết quả (ô xám) để mở trên web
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

        with self.lock:
            stamp = self._files_stamp()
            g = VectorStore(self.root / "global", "paths.jsonl", "global", self.log)
            o = VectorStore(self.root / "objects", "objects.jsonl", "objects", self.log)
            self.g = LoadedIndex.build(g.open(writable=False)) if g.exists() else None
            self.o = LoadedIndex.build(o.open(writable=False)) if o.exists() else None
            self._stamp = stamp
            self.log(f"Đã nạp index: global={self.g.ntotal if self.g else 0}, "
                     f"objects={self.o.ntotal if self.o else 0}")

    def maybe_reload(self) -> bool:
        now = time.time()
        if now - self._checked < 3:
            return False
        self._checked = now
        if self._files_stamp() != self._stamp:
            try:
                self.load_indexes()
                return True
            except Exception as e:  # đang ghi dở -> lần sau thử lại
                self.log(f"Chưa nạp lại được index: {e}")
        return False

    def model_info(self) -> Tuple[str, str]:
        for li in (self.g, self.o):
            if li and li.store.meta.get("model"):
                return li.store.meta["model"], li.store.meta.get("pretrained", "")
        from .config import DEFAULT_CLIP_MODEL, DEFAULT_CLIP_PRETRAINED
        return DEFAULT_CLIP_MODEL, DEFAULT_CLIP_PRETRAINED

    def ensure_models(self) -> None:
        from .models import ClipEmbedder, Detector

        with self.lock:
            if self.embedder is None:
                m, p = self.model_info()
                self.embedder = ClipEmbedder(m, p, self.device, self.log)
            if self.detector is None and self.o is not None:
                meta = self.o.store.meta
                try:
                    self.detector = Detector(self.device, float(meta.get("det_conf", 0.25)),
                                             float(meta.get("det_iou", 0.45)),
                                             int(meta.get("det_imgsz", 640)), self.log)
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

    # ---------------- query ----------------
    def query_vector(self, image, text: str, mode: str) -> Tuple[Optional[np.ndarray], str]:
        from .imaging import prepare_query

        vecs = []
        note = ""
        if image is not None:
            img = prepare_query(image)
            target = img
            if mode == OBJECT_MODE and self.detector:
                boxes = self.detector.detect([img])[0]
                if boxes:
                    # Vật thể nổi bật nhất: diện tích x độ tin cậy.
                    x1, y1, x2, y2, label, conf = max(
                        boxes, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]) * b[5])
                    if x2 - x1 >= 8 and y2 - y1 >= 8:
                        target = img.crop((int(x1), int(y1), int(x2), int(y2)))
                        note = f"Vật thể trong ảnh mẫu: **{label}** ({conf:.0%})"
                if target is img:
                    note = "Không phát hiện vật thể trong ảnh mẫu → dùng toàn ảnh"
            vecs.append(self.embedder.embed_images([target])[0])
        text = (text or "").strip()
        if text:
            t = self.embedder.embed_text([f"a photo of {text}"])[0]
            vecs.append(t)
        if not vecs:
            return None, ""
        q = np.sum(vecs, axis=0)
        q = q / max(np.linalg.norm(q), 1e-6)
        return q.astype("float32")[None, :], note

    def search(self, image, text: str, mode: str, selected_drives: Sequence[str], k: int,
               dedupe: bool, thr: int) -> Tuple[List[Hit], str]:
        self.maybe_reload()
        self.ensure_models()
        li = self.g if mode == GLOBAL_MODE else self.o
        if li is None or not li.ntotal:
            return [], "⚠️ Chưa có index cho chế độ này. Hãy chạy index trước."
        q, note = self.query_vector(image, text, mode)
        if q is None:
            return [], "⚠️ Hãy tải ảnh mẫu hoặc nhập mô tả."
        selected = set(condense_drives(selected_drives or []))
        if not selected:
            return [], "⚠️ Chưa chọn phân vùng nào."
        allowed = li.allowed_ids(selected)
        limit = li.ntotal if allowed is None else len(allowed)

        hits: List[Hit] = []
        seen_paths = set()
        offline = set()
        fetch = max(k * (6 if mode == OBJECT_MODE else 3), 64)
        examined = 0
        while True:
            D, I = li.search(q, min(fetch, limit), allowed)
            for sc, idx in zip(D[examined:], I[examined:]):
                rec = li.store.records[int(idx)]
                if not rec or not rec.get("path"):
                    continue
                path = rec["path"]
                cloud = is_cloud(path)
                key = path if cloud else os.path.normcase(path)  # id trên mây phân biệt hoa thường
                if key in seen_paths:
                    continue  # object mode: giữ box điểm cao nhất của mỗi ảnh
                drive = li.drives[int(idx)]
                if not self.drive_online(drive):
                    offline.add(drive)
                    continue
                if not cloud and not os.path.exists(long_path(path)):
                    continue
                h = Hit(int(idx), float(sc), path, li.drives[int(idx)], rec.get("box"),
                        rec.get("label", ""), rec.get("phash", ""), rec.get("mtime"),
                        rec.get("url") or "", rec.get("purl") or "", rec.get("ref"))
                if dedupe and mode == GLOBAL_MODE and h.phash and any(
                        hamming(h.phash, o.phash) <= thr for o in hits):
                    continue
                seen_paths.add(key)
                hits.append(h)
                if cloud:
                    self.cloud_links[path] = (h.url, h.purl)
                if len(hits) >= k:
                    break
            examined = len(I)
            if len(hits) >= k or fetch >= limit or examined < min(fetch, limit):
                break
            fetch = min(fetch * 4, limit)
        scope = "tất cả phân vùng" if allowed is None else f"{len(selected)} phân vùng"
        msg = f"✅ {len(hits)} kết quả ({scope})"
        if offline:
            msg += "\n\n⚠️ Không truy cập được: " + ", ".join(
                drive_label(d) + (" (cần đăng nhập lại trong tab Thư viện ảnh)" if is_cloud(d) else "")
                for d in sorted(offline))
        return hits, (note + "\n\n" if note else "") + msg


# ---------------------------------------------------------------------------
# UI
# ---------------------------------------------------------------------------
def drive_choices(drives: Sequence[str]) -> list:
    """Lựa chọn cho CheckboxGroup: ổ thường giữ nguyên, tài khoản mây -> (nhãn, giá trị)."""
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
        return f"⚠️ Không lấy được liên kết của `{name}` (kiểm tra đăng nhập trong tab Thư viện ảnh)."
    try:
        webbrowser.open(url)
    except Exception as e:
        return f"❌ Không mở được trình duyệt: {e}"
    if folder:
        return f"🌐 Đã mở thư mục chứa `{name}` trên trình duyệt"
    return f"🌐 Đã mở `{name}` trên trình duyệt"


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
            subprocess.Popen(["explorer", f"/select,{p}"])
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
            os.startfile(path)  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", path])
        return f"🖼️ Đã mở `{Path(path).name}`"
    except OSError as e:
        return f"❌ Không mở được file: {e}"


CSS = """
#results .caption-label {white-space: normal !important; font-size: 12px}
footer {display: none !important}
"""


def build_ui(engine: SearchEngine, default_topk: int = 24):
    import gradio as gr

    from .imaging import MAX_SIDE_FOR_EMB, load_image

    modes = engine.modes() or [GLOBAL_MODE]
    drives = engine.drives

    with gr.Blocks(title=APP_DISPLAY_NAME, css=CSS, analytics_enabled=False) as demo:
        gr.Markdown(f"## 🔍 {APP_DISPLAY_NAME}")
        hits_state = gr.State([])
        with gr.Row():
            with gr.Column(scale=1, min_width=320):
                img_in = gr.Image(label="Ảnh mẫu (kéo thả / dán Ctrl+V)", type="pil",
                                  sources=["upload", "clipboard"], height=260)
                txt_in = gr.Textbox(label="Hoặc mô tả bằng chữ (tiếng Anh cho kết quả tốt nhất)",
                                    placeholder="vd: red car, cat on sofa, logo...", lines=1)
                mode = gr.Radio(choices=modes, value=modes[0], label="Chế độ tìm")
                with gr.Accordion("Phân vùng / ổ đĩa", open=len(drives) > 1):
                    drive_filter = gr.CheckboxGroup(choices=drive_choices(drives), value=drives, label=None,
                                                    show_label=False)
                topk = gr.Slider(1, 120, value=default_topk, step=1, label="Số kết quả")
                with gr.Row():
                    dup_chk = gr.Checkbox(value=True, label="Ẩn ảnh gần trùng nhau")
                    dup_thr = gr.Slider(0, 16, value=4, step=1, label="Độ giống (Hamming ≤)")
                btn = gr.Button("🔍 Tìm ảnh", variant="primary")
                status = gr.Markdown("")
            with gr.Column(scale=3):
                gallery = gr.Gallery(label="Kết quả", columns=6, height=620, preview=False,
                                     object_fit="contain", elem_id="results", allow_preview=True)
                with gr.Row():
                    sel = gr.Textbox(label="Ảnh đang chọn", interactive=False, scale=4)
                    btn_open_dir = gr.Button("📂 Mở thư mục", scale=1)
                    btn_open = gr.Button("🖼️ Mở ảnh", scale=1)
                    btn_more = gr.Button("🔁 Tìm ảnh giống ảnh này", scale=1)
                action_msg = gr.Markdown("")

        def do_search(image, text, m, ds, k, dd, thr):
            try:
                hits, msg = engine.search(image, text, m, ds, int(k), bool(dd), int(thr))
            except Exception as e:
                return [], [], "", f"❌ Lỗi: {e}"
            previews, note = engine.load_previews(hits, m)
            msg += note
            items, shown = [], []
            for h, im in zip(hits, previews):
                if im is None:
                    continue
                cap = f"{h.score:.3f} · {Path(h.path).name}"
                if h.label:
                    cap += f" · {h.label}"
                items.append((im, cap))
                shown.append(h.path)
            return items, shown, (shown[0] if shown else ""), msg

        inputs = [img_in, txt_in, mode, drive_filter, topk, dup_chk, dup_thr]
        outputs = [gallery, hits_state, sel, status]
        btn.click(do_search, inputs, outputs)
        txt_in.submit(do_search, inputs, outputs)
        img_in.upload(do_search, inputs, outputs)

        def on_select(evt: gr.SelectData, hp):
            if evt.index is not None and 0 <= evt.index < len(hp):
                return hp[evt.index]
            return gr.update()

        gallery.select(on_select, [hits_state], [sel])
        btn_open_dir.click(lambda p: open_in_explorer(p, engine.cloud_links), [sel], [action_msg])
        btn_open.click(lambda p: open_file(p, engine.cloud_links), [sel], [action_msg])

        def use_as_query(path):
            if path and is_cloud(path):
                from .cloud import cache
                try:
                    return cache.get_preview(path, MAX_SIDE_FOR_EMB), ""
                except CloudAuthError as e:
                    engine.mark_auth_error(canonical_drive(path))
                    return gr.update(), f"⚠️ Cần đăng nhập lại {drive_label(canonical_drive(path))} " \
                                        f"trong launcher (tab Thư viện ảnh): {e}"
                except Exception as e:
                    return gr.update(), f"❌ Không tải được ảnh từ đám mây: {e}"
            if not path or not os.path.exists(long_path(path)):
                return gr.update(), "⚠️ Chưa chọn ảnh."
            img, _ = load_image(path)
            return img, ""

        btn_more.click(use_as_query, [sel], [img_in, action_msg]).then(do_search, inputs, outputs)
    return demo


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

    root = Path(a.index).expanduser()
    engine = SearchEngine(root, a.device, lambda m: print(m, flush=True))
    if not engine.modes():
        print("@@FAILED no_index", flush=True)
        print(f"Không tìm thấy index trong {root}. Hãy chạy index trước.", flush=True)
        return 2
    try:
        engine.ensure_models()
    except Exception as e:
        print(f"LỖI: {e}", flush=True)
        print("@@FAILED model", flush=True)
        return 4
    demo = build_ui(engine, a.topk)
    icon = paths.bundle_dir() / "assets" / "icon.png"
    try:
        demo.queue(default_concurrency_limit=2).launch(
            server_name="127.0.0.1",  # chỉ máy này: không cần mở firewall (cần Admin)
            server_port=a.port,
            inbrowser=a.open_browser,
            share=False,
            show_api=False,
            quiet=True,
            favicon_path=str(icon) if icon.exists() else None,
            prevent_thread_lock=True,
        )
    except OSError as e:
        print(f"Không mở được cổng {a.port}: {e}", flush=True)
        print("@@FAILED port_busy", flush=True)
        return 3
    print(f"@@READY http://127.0.0.1:{a.port}", flush=True)
    demo.block_thread()
    return 0


if __name__ == "__main__":
    sys.exit(main())
