"""Backend FastAPI thống nhất cho Yet Another Image Finder Desktop App & Standalone Web UI."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.parse
import webbrowser
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Deque, Dict, List, Optional, Tuple

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image

from . import APP_DISPLAY_NAME, __version__, autostart, netdrive, paths
from .autoindex import AutoIndexer
from .catalog.manager import CatalogManager
from .catalog.query import QueryError
from .cloud import CloudError, CloudURI, is_cloud, registry, root_uri
from .config import DEFAULTS, Config
from .fileops import is_odd
from .imaging import long_path, short_path
from .launcher import nested_cloud_root, root_display, same_root
from .models import MODEL_PRESETS, YOLO_PRESETS
from .search_app import GLOBAL_MODE, Hit, SearchEngine, open_cloud, open_file, open_in_explorer
from .shellicons import icons as shell_icons
from .thumbs import ThumbCache
from .updater import UpdateError, UpdateManager
from .winutil import spawn, terminate_tree


def _fmt_eta(sec: int) -> str:
    if sec < 0:
        return "--"
    h, rem = divmod(int(sec), 3600)
    m, s = divmod(rem, 60)
    return f"{h}h{m:02d}m" if h else (f"{m}m{s:02d}s" if m else f"{s}s")


def _index_mentions_drive(index_root: Path, letter: str) -> bool:
    pat = re.compile(rb'"(?:drive|path|configured_root|resolved_root|drive_letter)":\s*"' + re.escape(letter.encode("ascii")), re.IGNORECASE)
    candidates: List[Path] = []
    for sub, name in (("global", "paths.jsonl"), ("objects", "objects.jsonl")):
        candidates.append(index_root / sub / name)
    shards_dir = index_root / "shards"
    if shards_dir.is_dir():
        for sd in shards_dir.iterdir():
            if not sd.is_dir():
                continue
            candidates.extend((sd / "bindings").glob("*.json"))
            for sub in ("global", "objects"):
                if (sd / sub).is_dir():
                    candidates.extend((sd / sub).glob("seg_*.jsonl"))
    for p in candidates:
        try:
            with open(p, "rb") as f:
                tail = b""
                while True:
                    chunk = f.read(1 << 20)
                    if not chunk:
                        break
                    if pat.search(tail + chunk):
                        return True
                    tail = chunk[-64:]
        except OSError:
            continue
    return False


def _norm_box_for_hit(h: Hit) -> Optional[List[float]]:
    if not h.box or len(h.box) != 4:
        return None
    dims = h.ref or h.wh
    w, h_px = (dims[0], dims[1]) if (dims and len(dims) == 2 and dims[0] > 0 and dims[1] > 0) else (0, 0)
    if not w or not h_px:
        if h.cloud:
            return None
        try:
            with Image.open(long_path(h.path)) as im:
                w, h_px = im.size
                try:
                    if im.getexif().get(0x0112, 1) in (5, 6, 7, 8):
                        w, h_px = h_px, w
                except Exception:
                    pass
        except Exception:
            return None
    if w <= 0 or h_px <= 0:
        return None
    x1, y1, x2, y2 = h.box
    return [
        round(max(0.0, min(1.0, x1 / w)), 4),
        round(max(0.0, min(1.0, y1 / h_px)), 4),
        round(max(0.0, min(1.0, x2 / w)), 4),
        round(max(0.0, min(1.0, y2 / h_px)), 4),
    ]


class EventBus:
    """Phát sự kiện real-time tới SSE clients + lưu nhật ký ring-buffer."""

    def __init__(self, max_logs: int = 1000):
        self.logs: Deque[str] = deque(maxlen=max_logs)
        self._lock = threading.Lock()
        self._subs: List[Tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = []

    def publish(self, event: str, data: dict) -> None:
        if event == "log" and "text" in data:
            line = f"{time.strftime('%H:%M:%S')} {data['text']}"
            data = {**data, "line": line}
            with self._lock:
                self.logs.append(line)
        payload = {"event": event, "data": data}
        with self._lock:
            subs = list(self._subs)
        for loop, q in subs:
            try:
                loop.call_soon_threadsafe(q.put_nowait, payload)
            except Exception:
                pass

    def log(self, msg: str) -> None:
        self.publish("log", {"text": msg})

    def subscribe(self, loop: asyncio.AbstractEventLoop) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=256)
        with self._lock:
            self._subs.append((loop, q))
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        with self._lock:
            self._subs = [(lp, qq) for lp, qq in self._subs if qq is not q]

    def recent_logs(self) -> List[str]:
        with self._lock:
            return list(self.logs)

    def clear_logs(self) -> None:
        with self._lock:
            self.logs.clear()


class JobState:
    def __init__(self, bus: EventBus, on_index_updated: Callable[[], None],
                 on_notify: Optional[Callable[[str], None]] = None):
        self.bus = bus
        self.on_index_updated = on_index_updated
        self.on_notify = on_notify
        self.on_started: Callable[[List[str]], None] = lambda roots: None
        # (thành công, bị dừng, các nguồn đã làm trọn vẹn)
        self.on_finished: Callable[[bool, bool, List[str]], None] = lambda ok, stopped, roots: None
        self._closing = False
        self._background = False
        self._lock = threading.Lock()
        self.index_proc: Optional[subprocess.Popen] = None
        self.doctor_proc: Optional[subprocess.Popen] = None
        self.progress: dict = {
            "running": False,
            "phase": "idle",
            "done": 0,
            "total": 0,
            "rate": "0",
            "eta": "--",
            "message": "Sẵn sàng",
        }
        self.doctor_status: dict = {"running": False, "action": ""}

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "index": dict(self.progress),
                "doctor": dict(self.doctor_status),
            }

    def start_index(self, cfg: Config, prune: bool = True, roots: Optional[List[str]] = None,
                    background: bool = False) -> None:
        """``roots``: chỉ cập nhật các nguồn này. ``background``: chạy ưu tiên thấp, không hiện thông báo khi xong."""
        with self._lock:
            if self._closing:
                raise HTTPException(409, "App đang thoát.")
            if self.index_proc and self.index_proc.poll() is None:
                raise HTTPException(409, "Tiến trình cập nhật index đang chạy.")
            if not cfg.image_roots:
                raise HTTPException(400, "Chưa có thư mục ảnh nào. Hãy thêm thư mục trước.")
            out = Path(cfg.index_directory)
            args: List[str] = []
            use = [r for r in cfg.image_roots if roots is None or r in roots]
            if not use:
                raise HTTPException(400, "Nguồn cần cập nhật không còn trong danh sách.")
            for r in use:
                args += ["--root", r]
            args += [
                "--out", str(out),
                "--mode", cfg.scan_mode,
                "--batch-size", str(cfg.batch_size),
                "--device", cfg.device,
                "--workers", str(cfg.workers),
                "--det-conf", str(cfg.det_conf),
                "--det-iou", str(cfg.det_iou),
                "--det-imgsz", str(cfg.det_imgsz),
                "--min-box-ratio", str(cfg.min_box_ratio),
                "--clip-model", cfg.clip_model,
                "--clip-pretrained", cfg.clip_pretrained,
                "--yolo-model", cfg.yolo_model,
                "--net-workers", str(cfg.network_workers),
                "--cloud-size", str(cfg.cloud_index_size),
            ]
            if not prune:
                args.append("--no-prune")
            if cfg.download_cloud_files:
                args.append("--download-cloud")
            if background:
                args.append("--background")
            self._background = background
            self.on_started(use)
            proc = spawn("index", args, stdin=True)
            self.index_proc = proc
            self.progress = {
                "running": True,
                "phase": "scan",
                "done": 0,
                "total": 0,
                "rate": "0",
                "eta": "--",
                "message": "Đang quét thư mục…",
            }
        self.bus.log(f"▶ Bắt đầu cập nhật index ({cfg.scan_mode}) → {out}")
        self.bus.publish("index_progress", dict(self.progress))
        threading.Thread(target=self._pump_index, args=(proc,), daemon=True).start()

    def _pass_label(self) -> str:
        return {"index_global": "Lượt 1/2 (tìm bằng hình, mô tả): ",
                "index_objects": "Lượt 2/2 (vật thể): "}.get(self.progress["phase"], "")

    def _pump_index(self, proc: subprocess.Popen) -> None:
        stopped, roots_ok = False, []
        try:
            for raw in iter(proc.stdout.readline, b""):
                line = raw.decode("utf-8", errors="replace").rstrip()
                if not line:
                    continue
                if not line.startswith("@@"):
                    self.bus.log(line)
                    continue
                if line.startswith("@@ROOTS_OK "):
                    try:
                        roots_ok = [str(r) for r in json.loads(line[len("@@ROOTS_OK "):])]
                    except (ValueError, TypeError):
                        pass
                    continue
                parts = line[2:].split()
                ev, args = parts[0], parts[1:]
                with self._lock:
                    if ev == "PHASE":
                        ph = args[0] if args else "scan"
                        self.progress["phase"] = ph
                        self.progress["message"] = {
                            "scan": "Đang quét thư mục…",
                            "load_model": "Đang nạp model AI…",
                            "index": "Đang xử lý ảnh…",
                            "index_global": "Lượt 1/2: đang phân tích ảnh…",
                            "index_objects": "Lượt 2/2: đang nhận diện vật thể…",
                        }.get(ph, ph)
                    elif ev == "TOTAL":
                        tot = int(args[0])
                        self.progress["total"] = tot
                        self.progress["done"] = 0
                        self.progress["message"] = f"{self._pass_label()}0 / {tot}"
                    elif ev == "PROGRESS" and len(args) >= 2:
                        done, tot = int(args[0]), int(args[1])
                        rate = args[2] if len(args) > 2 else "0"
                        eta = int(args[3]) if len(args) > 3 else -1
                        self.progress.update({
                            "done": done,
                            "total": tot,
                            "rate": rate,
                            "eta": _fmt_eta(eta),
                            "message": f"{self._pass_label()}{done} / {tot} · {rate} ảnh/s · còn {_fmt_eta(eta)}",
                        })
                    elif ev == "COMMIT":
                        self.on_index_updated()
                    elif ev == "DONE":
                        self.progress["message"] = "✔ Hoàn tất"
                    elif ev == "STOPPED":
                        stopped = True
                        self.progress["message"] = "Đã dừng — phần đã xử lý được lưu"
                    elif ev == "FAILED":
                        self.progress["message"] = "✖ Lỗi — xem nhật ký"
                    snap = dict(self.progress)
                self.bus.publish("index_progress", snap)
        except Exception:
            pass
        rc = proc.wait()
        with self._lock:
            self.index_proc = None
            self.progress["running"] = False
            self.progress["phase"] = "idle"
            if rc == 0 and self.progress["message"].startswith("Đang"):
                self.progress["message"] = "✔ Index đã cập nhật"
            elif rc != 0:
                self.progress["message"] = f"✖ Indexer lỗi (mã {rc})"
            snap = dict(self.progress)
        self.on_finished(rc == 0, stopped, roots_ok if rc == 0 and not stopped else [])
        self.on_index_updated()
        self.bus.log("✔ Indexer kết thúc." if rc == 0 else f"✖ Indexer kết thúc với mã {rc}.")
        self.bus.publish("index_progress", snap)
        self.bus.publish("state_changed", {})
        if self.on_notify and rc == 0 and not self._background:
            self.on_notify("Đã cập nhật index xong.")

    def stop_index(self, wait: bool = False) -> None:
        with self._lock:
            proc = self.index_proc
        if not proc or proc.poll() is not None:
            return
        self.bus.log("■ Đang dừng — lưu phần đã xử lý…")
        try:
            if proc.stdin:
                proc.stdin.write(b"STOP\n")
                proc.stdin.flush()
        except OSError:
            pass

        def killer():
            deadline = time.time() + 60
            while proc.poll() is None and time.time() < deadline:
                time.sleep(0.2)
            if proc.poll() is None:
                terminate_tree(proc)

        t = threading.Thread(target=killer, daemon=True)
        t.start()
        if wait:
            t.join(65)

    def start_doctor(self, action: str, idx: Path, extra: Optional[List[str]] = None) -> None:
        with self._lock:
            if self.doctor_proc and self.doctor_proc.poll() is None:
                raise HTTPException(409, "Đang có tác vụ bảo trì chạy.")
            if action != "check" and self.index_proc and self.index_proc.poll() is None:
                raise HTTPException(409, "Hãy dừng cập nhật index trước khi bảo trì.")
            args = [action, "--index", str(idx)] + list(extra or [])
            proc = spawn("doctor", args)
            self.doctor_proc = proc
            self.doctor_status = {"running": True, "action": action}
        self.bus.log(f"▶ Bảo trì: {action}")
        self.bus.publish("doctor_status", dict(self.doctor_status))
        threading.Thread(target=self._pump_doctor, args=(proc, action), daemon=True).start()

    def _pump_doctor(self, proc: subprocess.Popen, action: str) -> None:
        try:
            for raw in iter(proc.stdout.readline, b""):
                line = raw.decode("utf-8", errors="replace").rstrip()
                if line and not line.startswith("@@"):
                    self.bus.log(line)
        except Exception:
            pass
        rc = proc.wait()
        with self._lock:
            self.doctor_proc = None
            self.doctor_status = {"running": False, "action": "", "last_action": action, "last_rc": rc}
            snap = dict(self.doctor_status)
        if action == "check":
            self.bus.log("✔ Index nhất quán." if rc == 0 else "⚠ Index có vấn đề — hãy chạy Sửa index.")
        else:
            self.bus.log("✔ Bảo trì xong." if rc == 0 else f"✖ Bảo trì lỗi (mã {rc}).")
        if action in ("repair", "remap", "verify", "migrate"):
            self.on_index_updated()
        self.bus.publish("doctor_status", snap)
        self.bus.publish("state_changed", {})

    def shutdown(self) -> None:
        with self._lock:
            self._closing = True
        self.stop_index(wait=True)
        with self._lock:
            dp = self.doctor_proc
        if dp and dp.poll() is None:
            terminate_tree(dp, timeout=3)


def _cloud_status_payload(cfg: Config) -> dict:
    from .cloud import clients
    from .cloud.gdrive import GoogleDriveProvider
    from .cloud.onedrive import OneDriveProvider

    return {
        "gdrive": {
            "configured": bool(clients.google_client(cfg)),
            "client_id": cfg.get_cloud("google_client_id"),
            "accounts": GoogleDriveProvider.accounts(),
        },
        "onedrive": {
            "configured": bool(clients.microsoft_client(cfg)),
            "client_id": cfg.get_cloud("microsoft_client_id"),
            "tenant": cfg.get_cloud("microsoft_tenant") or "common",
            "accounts": OneDriveProvider.accounts(),
        },
    }


class AppState:
    def __init__(self, cfg: Optional[Config] = None, index_dir: Optional[Path] = None,
                 engine: Optional[SearchEngine] = None, window_controller=None,
                 standalone: bool = False, on_notify: Optional[Callable[[str], None]] = None):
        self.cfg = cfg or Config()
        self.standalone = standalone
        self.window_controller = window_controller
        self.bus = EventBus()
        idx = Path(index_dir) if index_dir else Path(self.cfg.index_directory)
        self.engine = engine or SearchEngine(idx, self.cfg.device, log=self.bus.log)
        self.thumbs = ThumbCache(max_bytes=self.cfg.thumb_cache_mb * 1024 * 1024)
        self.jobs = JobState(self.bus, self.reload_engine, on_notify=on_notify)
        self.catalog = CatalogManager(self.cfg, self.bus)
        self.engine.file_exists_hint = self.catalog.known_file
        self.auto_index = AutoIndexer(self)
        self.jobs.on_started = self.auto_index.index_started
        self.jobs.on_finished = self.auto_index.index_finished
        quit_cb = getattr(window_controller, "quit_app", None)
        self.updater = UpdateManager(bus=self.bus, on_quit=quit_cb)

    def roots_changed(self) -> None:
        self.catalog.sync()
        self.bus.publish("state_changed", {})

    def start_background(self) -> None:
        """Danh mục tệp và tự phân tích ảnh mới (chỉ app chính gọi)."""
        self.catalog.start()
        self.auto_index.start()

    def shutdown(self) -> None:
        self.auto_index.stop()
        self.catalog.stop()
        self.jobs.shutdown()

    def reload_engine(self) -> None:
        try:
            self.engine.load_indexes()
        except Exception as e:
            self.bus.log(f"Chưa nạp được index: {e}")

    def build_state_payload(self) -> dict:
        c = self.cfg
        eng = self.engine.status()
        auto = autostart.status()
        root_items = []
        for r in c.all_roots:
            kind = "local"
            if is_cloud(r):
                try:
                    kind = CloudURI.parse(r).scheme
                except ValueError:
                    kind = "cloud"
            elif r.startswith("\\\\"):
                kind = "smb"
            root_items.append({
                "raw": r, "display": root_display(r), "kind": kind,
                "images": r in c.image_roots, "files": r in c.catalog_roots,
                "files_supported": not is_cloud(r),
            })

        return {
            "version": __version__,
            "app_name": APP_DISPLAY_NAME,
            "standalone": self.standalone,
            "portable": paths.is_portable(),
            "data_dir": str(paths.data_dir()),
            "engine": eng,
            "model_presets": MODEL_PRESETS,
            "yolo_presets": YOLO_PRESETS,
            "jobs": self.jobs.snapshot(),
            "update": self.updater.snapshot(),
            "cache": self.thumbs.stats(),
            "cloud": _cloud_status_payload(c),
            "catalog": self.catalog.payload(),
            "logs": self.bus.recent_logs()[-200:],
            "config": {
                "image_roots": c.image_roots,
                "root_items": root_items,
                "recent_scan_paths": c.recent_scan_paths,
                "index_directory": c.index_directory,
                "scan_mode": c.scan_mode,
                "batch_size": c.batch_size,
                "device": c.device,
                "workers": c.workers,
                "clip_model": c.clip_model,
                "clip_pretrained": c.clip_pretrained,
                "yolo_model": c.yolo_model,
                "download_cloud_files": c.download_cloud_files,
                "network_workers": c.network_workers,
                "cloud_index_size": c.cloud_index_size,
                "thumb_cache_mb": c.thumb_cache_mb,
                "det_conf": c.det_conf,
                "det_iou": c.det_iou,
                "det_imgsz": c.det_imgsz,
                "min_box_ratio": c.min_box_ratio,
                "topk": c.topk,
                "port": c.port,
                "open_browser_on_start": c.open_browser_on_start,
                "theme": c.theme,
                "network_shares": c.network_shares,
                "reconnect_on_start": c.reconnect_on_start,
                "startup": {
                    "start_minimized": c.get_startup("start_minimized"),
                    "start_search_server": c.get_startup("start_search_server"),
                    "auto_index_on_start": c.get_startup("auto_index_on_start"),
                    "auto_index_new": c.get_startup("auto_index_new"),
                    "minimize_to_tray": c.get_startup("minimize_to_tray"),
                    "auto_check_updates": c.get_startup("auto_check_updates"),
                },
            },
            "autostart": {
                "supported": os.name == "nt",
                "enabled": auto.enabled,
                "effective": auto.effective,
                "method": auto.method,
                "disabled_by_user": auto.disabled_by_user,
                "points_here": auto.points_here,
            },
        }


def _pick_folder_tk(title: str = "Chọn thư mục", initialdir: str = "") -> str:
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        kw = {"title": title, "mustexist": True}
        if initialdir and os.path.isdir(initialdir):
            kw["initialdir"] = initialdir
        return filedialog.askdirectory(**kw) or ""
    finally:
        root.destroy()


def _pick_file_tk(title: str = "Chọn file", filetypes=(("JSON", "*.json"), ("All", "*.*"))) -> str:
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        return filedialog.askopenfilename(title=title, filetypes=list(filetypes)) or ""
    finally:
        root.destroy()


class _LocalOnly:
    """API chỉ dành cho giao diện của chính app: chặn trang web lạ đang mở trong trình duyệt gọi sang."""

    HOSTS = {"127.0.0.1", "localhost", "[::1]", "testserver"}

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].startswith("/api/"):
            h = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
            host = h.get("host", "")
            name = host[:host.index("]") + 1] if host.startswith("[") and "]" in host else host.split(":")[0]
            origin = h.get("origin", "")
            foreign = origin and origin.split("://", 1)[-1].lower() != host.lower()
            # Cả GET cũng chặn: <img src="…/api/thumb?path=\\\\máy-lạ\\…"> đủ để app tự kết nối tới máy đó.
            if name.lower() not in self.HOSTS or foreign or h.get("sec-fetch-site", "none") not in ("same-origin", "none"):
                await JSONResponse({"detail": "Yêu cầu không đến từ app."}, status_code=403)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def create_app(cfg: Optional[Config] = None, index_dir: Optional[Path] = None,
               engine: Optional[SearchEngine] = None, window_controller=None,
               standalone: bool = False, on_notify: Optional[Callable[[str], None]] = None) -> FastAPI:
    state = AppState(cfg=cfg, index_dir=index_dir, engine=engine,
                     window_controller=window_controller, standalone=standalone,
                     on_notify=on_notify)
    app = FastAPI(title=APP_DISPLAY_NAME, version=__version__)
    app.state.app_state = state

    app.add_middleware(_LocalOnly)

    class _NoCacheStaticFiles(StaticFiles):
        async def get_response(self, path: str, scope):
            resp = await super().get_response(path, scope)
            resp.headers["Cache-Control"] = "no-cache"
            return resp

    web_root = paths.web_dir()
    if web_root.is_dir():
        app.mount("/static", _NoCacheStaticFiles(directory=str(web_root)), name="static")
    assets_root = paths.bundle_dir() / "assets"
    if assets_root.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_root)), name="assets")

    @app.get("/", response_class=HTMLResponse)
    def index_page():
        idx_file = web_root / "index.html"
        if not idx_file.exists():
            return HTMLResponse(f"<h1>{APP_DISPLAY_NAME}</h1><p>Thiếu file giao diện web/index.html.</p>",
                                status_code=500)
        return FileResponse(idx_file, headers={"Cache-Control": "no-store"})

    @app.get("/api/state")
    def get_state():
        return state.build_state_payload()

    @app.get("/api/events")
    async def sse_events():
        loop = asyncio.get_running_loop()
        q = state.bus.subscribe(loop)

        async def gen():
            try:
                yield f"event: hello\ndata: {json.dumps(state.jobs.snapshot())}\n\n"
                while True:
                    try:
                        msg = await asyncio.wait_for(q.get(), timeout=20.0)
                        yield f"event: {msg['event']}\ndata: {json.dumps(msg['data'], ensure_ascii=False)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                state.bus.unsubscribe(q)

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # ------------------------------------------------------------------ Search
    def _open_query_image(raw_bytes: Optional[bytes], image_path: str) -> Optional[Image.Image]:
        if raw_bytes:
            return Image.open(io.BytesIO(raw_bytes))
        if image_path:
            if is_cloud(image_path):
                u = CloudURI.parse(image_path)
                data = registry.provider_for(image_path).fetch_image(u.item_ref, 1024)
                return Image.open(io.BytesIO(data))
            if os.path.exists(long_path(image_path)):
                return Image.open(long_path(image_path))
        return None

    @app.post("/api/detect_query")
    async def detect_query(
        image: Optional[UploadFile] = File(default=None),
        image_path: str = Form(default=""),
    ):
        raw = await image.read() if image is not None else None
        im = _open_query_image(raw, image_path)
        if im is None:
            raise HTTPException(400, "Thiếu ảnh mẫu.")

        def work():
            with im:
                return state.engine.detect_query(im)

        return await asyncio.get_running_loop().run_in_executor(None, work)

    @app.post("/api/search")
    async def api_search(
        image: Optional[UploadFile] = File(default=None),
        image_path: str = Form(default=""),
        text: str = Form(default=""),
        negative_text: str = Form(default=""),
        mode: str = Form(default=GLOBAL_MODE),
        drives: str = Form(default=""),
        topk: int = Form(default=24),
        dedupe: bool = Form(default=True),
        thr: int = Form(default=4),
        text_weight: float = Form(default=0.5),
        folder_prefix: str = Form(default=""),
        label_filter: str = Form(default=""),
        min_score: float = Form(default=0.0),
        crop_box: str = Form(default=""),
        box_index: str = Form(default=""),
    ):
        raw = await image.read() if image is not None else None
        im = _open_query_image(raw, image_path)
        sel_drives = None
        if drives.strip():
            try:
                parsed = json.loads(drives)
                if isinstance(parsed, list):
                    sel_drives = [str(x) for x in parsed]
            except ValueError:
                sel_drives = [x.strip() for x in drives.split("|") if x.strip()]
        crop = None
        if crop_box.strip():
            try:
                c = json.loads(crop_box)
                if isinstance(c, list) and len(c) == 4:
                    crop = [float(v) for v in c]
            except ValueError:
                pass
        bidx = int(box_index) if box_index.strip().lstrip("-").isdigit() else None

        def work():
            try:
                t0 = time.time()
                hits, msg = state.engine.search(
                    im, text, mode, sel_drives, int(topk), bool(dedupe), int(thr),
                    negative_text=negative_text, text_weight=float(text_weight),
                    folder_prefix=folder_prefix, label_filter=label_filter,
                    min_score=float(min_score), crop_box=crop, box_index=bidx,
                )
            finally:
                if im is not None:
                    try:
                        im.close()
                    except Exception:
                        pass
            with ThreadPoolExecutor(max_workers=8) as pool:
                norm_boxes = list(pool.map(_norm_box_for_hit, hits))
            items = []
            for h, nb in zip(hits, norm_boxes):
                items.append({
                    "idx": h.idx,
                    "score": round(float(h.score), 4),
                    "path": h.path,
                    "drive": h.drive,
                    "name": h.name,
                    "folder": h.folder,
                    "box": h.box,
                    "box_norm": nb,
                    "label": h.label,
                    "conf": h.conf,
                    "mtime": h.mtime or 0,
                    "size": h.size,
                    "web_url": h.url,
                    "parent_url": h.purl,
                    "is_cloud": h.cloud,
                    "provider": h.provider,
                })
            return {
                "hits": items,
                "message": msg,
                "elapsed_ms": int((time.time() - t0) * 1000),
                "engine": state.engine.status(),
            }

        return await asyncio.get_running_loop().run_in_executor(None, work)

    @app.get("/api/thumb")
    async def get_thumb(path: str = Query(...), mtime: int = Query(0), size: int = Query(0),
                        max_side: int = Query(480)):
        loop = asyncio.get_running_loop()

        def work() -> bytes:
            if is_cloud(path):
                return state.thumbs.get_or_create_cloud(path, mtime, max_side=max_side)
            if not os.path.exists(long_path(path)):
                raise FileNotFoundError(path)
            return state.thumbs.get_or_create_local(path, mtime, size, max_side=max_side)

        try:
            data = await loop.run_in_executor(None, work)
        except FileNotFoundError:
            raise HTTPException(404, "Không tìm thấy ảnh")
        except Exception as e:
            raise HTTPException(502, f"Không đọc được ảnh: {e}")
        return Response(content=data, media_type="image/webp",
                        headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/api/image")
    async def get_full_image(path: str = Query(...)):
        if is_cloud(path):
            loop = asyncio.get_running_loop()

            def work():
                u = CloudURI.parse(path)
                return registry.provider_for(path).fetch_image(u.item_ref, 2048)

            try:
                data = await loop.run_in_executor(None, work)
            except Exception as e:
                raise HTTPException(502, f"Không tải được ảnh đám mây: {e}")
            return Response(content=data, media_type="image/jpeg")
        lp = long_path(path)
        if not os.path.exists(lp):
            raise HTTPException(404, "File không tồn tại")
        return FileResponse(lp)

    # ------------------------------------------------------------------ Actions & Dialogs
    @app.post("/api/action/open-file")
    def act_open_file(body: dict):
        path = str(body.get("path") or "")
        refuse = state.catalog.open_refusal(path)
        if refuse:
            raise HTTPException(403, refuse)
        return {"message": open_file(path, state.engine.cloud_links)}

    @app.post("/api/action/open-folder")
    def act_open_folder(body: dict):
        path = str(body.get("path") or "")
        if not is_cloud(path) and is_odd(os.path.normpath(path)):
            raise HTTPException(400, "Tên kết thúc bằng dấu chấm hoặc khoảng trắng nên Windows dễ mở nhầm thư mục khác. Hãy đổi tên trước.")
        if body.get("enter") and os.name == "nt" and not is_cloud(path) and os.path.isdir(long_path(path)):
            os.startfile(short_path(os.path.normpath(path)).rstrip("\\") + "\\")  # type: ignore[attr-defined]
            return {"message": f"Đã mở thư mục {os.path.basename(os.path.normpath(path)) or path}."}
        return {"message": open_in_explorer(body.get("path", ""), state.engine.cloud_links)}

    @app.post("/api/action/open-cloud")
    def act_open_cloud(body: dict):
        p = (body.get("path") or "").strip()
        folder = bool(body.get("folder", False))
        if p and is_cloud(p):
            return {"message": open_cloud(p, folder, state.engine.cloud_links)}
        url = (body.get("url") or "").strip()
        if url.startswith(("https://", "http://")):
            webbrowser.open(url)
            return {"message": "🌐 Đã mở trên trình duyệt"}
        raise HTTPException(400, "Thiếu đường dẫn hoặc URL đám mây.")

    @app.post("/api/action/open-url")
    def act_open_url(body: dict):
        url = (body.get("url") or "").strip()
        if not url.startswith(("https://", "http://")):
            raise HTTPException(400, "URL không hợp lệ.")
        webbrowser.open(url)
        return {"ok": True}

    @app.post("/api/action/open-data-dir")
    def act_open_data_dir(body: Optional[dict] = None):
        target = Path((body or {}).get("path") or paths.data_dir())
        target.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            os.startfile(str(target))  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", str(target)])
        return {"ok": True}

    @app.post("/api/action/open-startup-apps")
    def act_open_startup():
        if os.name == "nt":
            os.startfile("ms-settings:startupapps")  # type: ignore[attr-defined]
        return {"ok": True}

    @app.post("/api/dialog/folder")
    async def dialog_folder(body: Optional[dict] = None):
        title = (body or {}).get("title") or "Chọn thư mục"
        initialdir = (body or {}).get("initialdir") or ""
        if state.window_controller and hasattr(state.window_controller, "pick_folder"):
            picked = await asyncio.get_running_loop().run_in_executor(
                None, lambda: state.window_controller.pick_folder(title, initialdir)
            )
            return {"path": picked or ""}
        picked = await asyncio.get_running_loop().run_in_executor(
            None, lambda: _pick_folder_tk(title, initialdir)
        )
        return {"path": picked or ""}

    @app.post("/api/dialog/file")
    async def dialog_file(body: Optional[dict] = None):
        title = (body or {}).get("title") or "Chọn file"
        if state.window_controller and hasattr(state.window_controller, "pick_file"):
            picked = await asyncio.get_running_loop().run_in_executor(
                None, lambda: state.window_controller.pick_file(title)
            )
            return {"path": picked or ""}
        picked = await asyncio.get_running_loop().run_in_executor(
            None, lambda: _pick_file_tk(title)
        )
        return {"path": picked or ""}

    # ------------------------------------------------------------------ Roots, SMB, Local Cloud
    @app.post("/api/roots/add")
    def add_root(body: dict):
        raw = (body.get("path") or "").strip()
        if not raw:
            raise HTTPException(400, "Đường dẫn rỗng.")
        label = (body.get("label") or "").strip()
        remap_suggested = None
        nested_warning = None

        if is_cloud(raw):
            u = CloudURI.parse(raw)
            d = root_uri(u.scheme, u.account, u.root_ref, label) if label else raw
            roots = state.cfg.image_roots
            if any(same_root(r, d) for r in roots):
                state.cfg.image_roots = [d if same_root(r, d) else r for r in roots]
            else:
                nest = nested_cloud_root(d, roots)
                if nest:
                    other, inside = nest
                    nested_warning = (
                        f"Thư mục này nằm trong {root_display(other)}" if inside
                        else f"Thư mục này chứa {root_display(other)} đã có sẵn"
                    )
                state.cfg.image_roots = roots + [d]
        else:
            d = os.path.normpath(raw)
            unc = netdrive.to_unc(d)
            if unc:
                state.bus.log(f"{d} là ổ mạng đã map → dùng UNC {unc}")
                letter = d[:2].upper()
                new_prefix = (netdrive.to_unc(letter + "\\") or "").rstrip("\\")
                if new_prefix and _index_mentions_drive(Path(state.cfg.index_directory), letter):
                    remap_suggested = {"from": letter + "\\", "to": new_prefix}
                d = unc
            # Cả một ổ đĩa có hàng trăm nghìn ảnh rác: mặc định chỉ tìm tệp, muốn phân tích ảnh thì tự bật.
            whole = bool(re.fullmatch(r"[A-Za-z]:\\?", d))
            state.cfg.add_root(d, bool(body.get("images", not whole)), bool(body.get("files", True)))
        state.cfg.add_recent_scan_path(d)
        state.cfg.save()
        state.roots_changed()
        return {
            "path": d,
            "image_roots": state.cfg.image_roots,
            "remap_suggested": remap_suggested,
            "nested_warning": nested_warning,
        }

    @app.post("/api/roots/remove")
    def remove_root(body: dict):
        target = body.get("path") or ""
        for r in state.cfg.all_roots:
            if same_root(r, target):
                state.cfg.set_root_use(r, False, False)
        state.cfg.save()
        state.roots_changed()
        return {"image_roots": state.cfg.image_roots}

    @app.post("/api/roots/use")
    def set_root_use(body: dict):
        """Nguồn dùng để tìm ảnh, tìm tệp, hoặc cả hai."""
        target = body.get("path") or ""
        images, files = bool(body.get("images")), bool(body.get("files"))
        root = next((r for r in state.cfg.all_roots if same_root(r, target)), None)
        if root is None:
            raise HTTPException(404, "Không có nguồn này trong danh sách.")
        if files and is_cloud(root):
            raise HTTPException(400, "Tìm tệp chưa hỗ trợ nguồn đám mây qua API.")
        if not images and not files:
            raise HTTPException(400, "Nguồn phải dùng cho ít nhất một việc. Không cần nữa thì bấm Gỡ.")
        state.cfg.set_root_use(root, images, files)
        state.cfg.save()
        state.roots_changed()
        return {"ok": True}

    # ------------------------------------------------------------------ Danh mục tệp (tìm theo tên)
    async def _in_thread(fn):
        return await asyncio.get_running_loop().run_in_executor(None, fn)

    @app.get("/api/files/search")
    async def files_search(q: str = Query("", max_length=500), sort: str = Query("mtime"), desc: bool = Query(True),
                           limit: int = Query(200, ge=1, le=1000), offset: int = Query(0, ge=0),
                           scope: str = Query(""), mixed: bool = Query(False)):
        try:
            return await _in_thread(lambda: state.catalog.search(q, sort, desc, limit, offset, scope, mixed))
        except QueryError as e:
            raise HTTPException(400, str(e))

    @app.get("/api/files/siblings")
    async def files_siblings(path: str = Query(""), folder: str = Query(""), recursive: bool = Query(False)):
        if is_cloud(path) or is_cloud(folder):
            raise HTTPException(400, "Chưa hỗ trợ nguồn đám mây.")
        res = await _in_thread(lambda: state.catalog.siblings(path, folder, recursive))
        if res is None:
            raise HTTPException(404, "Thư mục nằm ngoài các nguồn đã thêm hoặc không đọc được.")
        return res

    @app.post("/api/files/icons")
    async def files_icons(body: dict):
        """Icon Windows theo đuôi tệp (data URI); null nếu Windows không có icon riêng."""
        keys = body.get("keys")
        if not isinstance(keys, list):
            raise HTTPException(400, "Thiếu danh sách đuôi tệp.")
        got = await _in_thread(lambda: shell_icons([str(k) for k in keys]))
        return {"icons": {k: v and "data:image/png;base64," + base64.b64encode(v).decode("ascii") for k, v in got.items()}}

    @app.post("/api/files/groups")
    def files_groups(body: dict):
        c = state.cfg
        if isinstance(body.get("groups"), list):
            c.catalog_groups = [str(g) for g in body["groups"]]
        if isinstance(body.get("custom_exts"), list):
            c.catalog_custom_exts = [str(e) for e in body["custom_exts"]]
        c.save()
        state.roots_changed()
        return state.catalog.payload()

    @app.post("/api/files/excludes")
    def files_excludes(body: dict):
        """Danh sách thư mục bỏ qua. ``rules`` là None thì về mặc định; ``add`` để thêm vào danh sách đang có."""
        from .catalog.exclude import DEFAULT_EXCLUDES

        c = state.cfg
        if isinstance(body.get("add"), list):
            c.catalog_excludes = [*c.catalog_excludes, *(str(r) for r in body["add"])]
        elif isinstance(body.get("rules"), list):
            c.catalog_excludes = [str(r) for r in body["rules"]]
        elif "rules" in body:
            c.catalog_excludes = list(DEFAULT_EXCLUDES)
        c.save()
        state.roots_changed()
        return state.catalog.payload()

    @app.post("/api/action/files")
    async def act_files(body: dict):
        """Kéo thả, chép, cắt, đổi tên, xoá, thuộc tính, mở bằng: chỉ khi người dùng tự làm."""
        from . import fileops as ops

        def run() -> dict:
            op, ps = body.get("op"), ops.clean_paths(body.get("paths"))
            sure = body.get("permanent")
            sure = [os.path.normpath(str(p)) for p in sure] if isinstance(sure, list) else []
            refuse = state.catalog.op_refusal(ps)
            if refuse:
                raise HTTPException(403, refuse)
            if op in ("copy", "cut"):
                return {"message": ops.copy_files(ps, op == "cut")}
            if op == "drag":
                ops.refuse_odd(ps)
                drag = getattr(state.window_controller, "drag_files", None)
                if drag is None or not drag(ps):
                    raise ops.OpError("Chỉ kéo thả được trong cửa sổ của app. Hãy dùng Chép (Ctrl+C) rồi dán.")
                return {"message": ""}
            if op == "delete_check":
                return {"permanent": ops.without_bin(ps)}
            if op == "delete":
                try:
                    return {"message": ops.delete(ps, sure)}
                finally:
                    state.catalog.touched(ps)
            if len(ps) != 1:
                raise ops.OpError("Việc này chỉ làm được với một mục.")
            if op == "rename":
                new = ops.rename(ps[0], str(body.get("name") or ""))
                state.catalog.touched([ps[0], new])
                return {"message": "Đã đổi tên.", "path": new}
            if op == "properties":
                return {"message": ops.properties(ps[0])}
            if op == "open_with":
                refuse = state.catalog.open_refusal(ps[0])
                if refuse:
                    raise HTTPException(403, refuse)
                return {"message": ops.open_with(ps[0])}
            raise HTTPException(400, "Không có việc này.")

        try:
            return await _in_thread(run)
        except ops.OpError as e:
            raise HTTPException(400, str(e))

    @app.post("/api/files/enable")
    def files_enable(body: dict):
        state.cfg.catalog_enabled = bool(body.get("enabled"))
        state.cfg.save()
        state.roots_changed()
        return state.catalog.payload()

    @app.post("/api/files/rescan")
    def files_rescan(body: Optional[dict] = None):
        state.catalog.rescan((body or {}).get("path") or "")
        return {"ok": True}

    @app.get("/api/cloud/local")
    async def list_local_clouds():
        from .clouddrives import detect_cloud_folders

        found = await asyncio.get_running_loop().run_in_executor(None, detect_cloud_folders)
        return {"folders": [{"label": lbl, "path": p} for lbl, p in found]}

    @app.get("/api/sources/quick")
    async def list_quick_sources():
        from .clouddrives import detect_cloud_folders

        def norm_key(p: str) -> str:
            return os.path.normcase(os.path.normpath(p))

        def detect() -> List[dict]:
            candidates: List[dict] = []
            seen = set()

            def add_cand(label: str, p: str, kind: str) -> None:
                if not p:
                    return
                np = os.path.normpath(p)
                k = os.path.normcase(np)
                if k in seen:
                    return
                seen.add(k)
                candidates.append({"label": label, "path": np, "kind": kind})

            pic = Path.home() / "Pictures"
            if pic.is_dir():
                add_cand("Pictures", str(pic), "local")
            if os.name == "nt":
                import ctypes

                bits = ctypes.windll.kernel32.GetLogicalDrives()
                for i in range(26):
                    d = f"{chr(65 + i)}:\\"
                    if bits >> i & 1 and ctypes.windll.kernel32.GetDriveTypeW(d) == 3:
                        add_cand(f"Cả ổ {d[:2]} (tìm tệp)", d, "drive")
            for lbl, p in detect_cloud_folders():
                add_cand(lbl, p, "cloud_local")
            for letter, remote in netdrive.mapped_drives():
                add_cand(f"{letter} → {remote}", remote, "smb")
            return candidates

        candidates = await asyncio.get_running_loop().run_in_executor(None, detect)
        existing = {norm_key(r) for r in state.cfg.all_roots if not is_cloud(r)}
        items = []
        for c in candidates:
            added = norm_key(c["path"]) in existing or any(
                same_root(r, c["path"]) for r in state.cfg.all_roots
            )
            items.append({**c, "already_added": added})
        return {"items": items}

    @app.get("/api/network/mapped")
    async def list_mapped_network():
        mapped = await asyncio.get_running_loop().run_in_executor(None, netdrive.mapped_drives)
        shares = []
        for s in state.cfg.network_shares:
            srv = netdrive.server_of(s)
            shares.append({"share": s, "server": srv, "user": netdrive.credential_user(srv) or ""})
        return {
            "supported": netdrive.IS_WINDOWS,
            "mapped": [{"letter": l, "remote": r} for l, r in mapped],
            "saved_shares": shares,
        }

    @app.post("/api/network/connect")
    async def connect_network_share(body: dict):
        if not netdrive.IS_WINDOWS:
            raise HTTPException(400, "Kết nối ổ mạng SMB chỉ hỗ trợ trên Windows.")
        raw = body.get("share") or ""
        folder = netdrive.normalize_share(raw)
        if not netdrive.valid_share(folder):
            raise HTTPException(400, "Nhập đường dẫn dạng \\\\server\\share.")
        share = netdrive.share_root(folder) or folder
        user = (body.get("user") or "").strip()
        pwd = body.get("password") or ""
        save_cred = bool(body.get("save_credential", True))
        add_to_roots = bool(body.get("add_to_roots", True))

        def work():
            netdrive.connect(share, user or None, pwd or None)
            if save_cred and user:
                netdrive.save_credential(netdrive.server_of(share), user, pwd)
            if not os.path.isdir(folder + "\\"):
                raise OSError(f"Đã kết nối nhưng không mở được thư mục {folder}")

        try:
            await asyncio.get_running_loop().run_in_executor(None, work)
        except OSError as e:
            raise HTTPException(400, str(e))
        state.cfg.add_network_share(share)
        if add_to_roots:
            state.cfg.add_root(folder)
            state.cfg.add_recent_scan_path(folder)
        state.cfg.save()
        state.bus.log(f"✔ Đã kết nối ổ mạng {folder}")
        state.roots_changed()
        return {"share": share, "folder": folder}

    @app.delete("/api/network/share")
    async def remove_network_share(share: str = Query(...)):
        norm = netdrive.normalize_share(share)
        srv = netdrive.server_of(norm)

        def work():
            netdrive.disconnect(norm)
            if srv:
                netdrive.delete_credential(srv)

        await asyncio.get_running_loop().run_in_executor(None, work)
        state.cfg.remove_network_share(norm)
        state.cfg.save()
        state.bus.log(f"Đã ngắt & xoá thông tin đăng nhập ổ mạng {norm}")
        state.bus.publish("state_changed", {})
        return {"ok": True}

    # ------------------------------------------------------------------ Cloud API (Google Drive + OneDrive)
    @app.get("/api/cloud/status")
    def cloud_status():
        return _cloud_status_payload(state.cfg)

    @app.post("/api/cloud/google/client")
    async def cloud_save_google_client(
        client_id: str = Form(default=""),
        client_secret: str = Form(default=""),
        client_json: Optional[UploadFile] = File(default=None),
        raw_json: str = Form(default=""),
    ):
        from .cloud import clients

        if client_json is not None or raw_json.strip():
            raw = await client_json.read() if client_json is not None else raw_json.encode("utf-8")
            with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
                tf.write(raw)
                tmp_path = Path(tf.name)
            try:
                cid, csec = clients.parse_google_client_json(tmp_path)
            except ValueError as e:
                raise HTTPException(400, str(e))
            finally:
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
        else:
            cid, csec = client_id.strip(), client_secret.strip()
        if not cid:
            raise HTTPException(400, "Thiếu Google OAuth Client ID.")
        clients.save_google_client(cid, csec, state.cfg)
        state.bus.publish("state_changed", {})
        return _cloud_status_payload(state.cfg)["gdrive"]

    @app.post("/api/cloud/microsoft/client")
    def cloud_save_ms_client(body: dict):
        from .cloud import clients

        cid = (body.get("client_id") or "").strip()
        tenant = (body.get("tenant") or "").strip() or "common"
        if not cid:
            raise HTTPException(400, "Thiếu Application (client) ID của Microsoft Entra.")
        clients.save_microsoft_client(cid, tenant, state.cfg)
        state.bus.publish("state_changed", {})
        return _cloud_status_payload(state.cfg)["onedrive"]

    @app.post("/api/cloud/{scheme}/login")
    async def cloud_login(scheme: str):
        if scheme not in ("gdrive", "onedrive"):
            raise HTTPException(400, f"Dịch vụ không hỗ trợ: {scheme}")

        def work():
            if scheme == "gdrive":
                from .cloud.gdrive import GoogleDriveProvider
                return GoogleDriveProvider.login()
            from .cloud.onedrive import OneDriveProvider
            return OneDriveProvider.login()

        try:
            acct = await asyncio.get_running_loop().run_in_executor(None, work)
        except CloudError as e:
            raise HTTPException(400, str(e))
        except Exception as e:
            raise HTTPException(400, f"Đăng nhập thất bại: {e}")
        registry.clear()
        state.bus.log(f"✔ Đã kết nối {scheme}://{acct}")
        state.bus.publish("state_changed", {})
        return {"scheme": scheme, "account": acct}

    @app.delete("/api/cloud/{scheme}/accounts/{account:path}")
    def cloud_logout(scheme: str, account: str):
        if scheme not in ("gdrive", "onedrive"):
            raise HTTPException(400, f"Dịch vụ không hỗ trợ: {scheme}")
        acct = urllib.parse.unquote(account).strip().lower()
        if scheme == "gdrive":
            from .cloud.gdrive import GoogleDriveProvider
            GoogleDriveProvider.logout(acct)
        else:
            from .cloud.onedrive import OneDriveProvider
            OneDriveProvider.logout(acct)
        registry.clear()
        state.bus.log(f"Đã đăng xuất {scheme}://{acct}")
        state.bus.publish("state_changed", {})
        return {"ok": True}

    @app.get("/api/cloud/{scheme}/folders")
    async def cloud_folders(scheme: str, account: str = Query(...), parent_ref: str = Query("")):
        if scheme not in ("gdrive", "onedrive"):
            raise HTTPException(400, f"Dịch vụ không hỗ trợ: {scheme}")

        def work():
            prov = registry.get_provider(scheme, account)
            items = prov.list_subfolders(parent_ref) if parent_ref else prov.root_folders()
            return [{"ref": f.ref, "name": f.name, "path": f.path} for f in items]

        try:
            items = await asyncio.get_running_loop().run_in_executor(None, work)
            return {"folders": items}
        except CloudError as e:
            raise HTTPException(400, str(e))

    # ------------------------------------------------------------------ Indexer / Doctor / Legacy
    @app.post("/api/gpu/retry")
    def retry_gpu():
        from .gpu import accel

        accel.forget()
        state.bus.log("Sẽ kiểm tra lại card đồ hoạ ở lần index tới.")
        return {"ok": True}

    @app.post("/api/index/start")
    def start_index(body: Optional[dict] = None):
        prune = bool((body or {}).get("prune", True))
        state.jobs.start_index(state.cfg, prune=prune)
        return {"ok": True}

    @app.post("/api/index/stop")
    def stop_index():
        state.jobs.stop_index(wait=False)
        return {"ok": True}

    @app.post("/api/doctor/{action}")
    def run_doctor(action: str, body: Optional[dict] = None):
        if action not in ("check", "repair", "verify", "remap", "migrate"):
            raise HTTPException(400, f"Hành động không hợp lệ: {action}")
        idx = Path(state.cfg.index_directory)
        if not idx.exists():
            raise HTTPException(400, "Thư mục index chưa tồn tại.")
        b = body or {}
        extra: List[str] = []
        if action == "repair" and b.get("prune_missing"):
            extra.append("--prune-missing")
        elif action == "verify":
            extra += ["--fix", "--device", state.cfg.device]
        elif action == "remap":
            old_p = (b.get("from") or "").strip()
            new_p = (b.get("to") or "").strip()
            if not old_p or not new_p:
                raise HTTPException(400, "remap cần 'from' và 'to'.")
            extra += ["--from", old_p, "--to", new_p]
        state.jobs.start_doctor(action, idx, extra)
        return {"ok": True}

    @app.post("/api/shards/bind")
    def bind_shard(body: dict):
        from .index_store import IndexLock
        from .root_identity import get_machine_id, inspect_path
        from .shard_store import write_binding

        shard_id = (body.get("shard_id") or "").strip()
        local_root = (body.get("local_root") or "").strip()
        add_to_roots = bool(body.get("add_to_roots", True))
        if not shard_id or "/" in shard_id or "\\" in shard_id or ".." in shard_id:
            raise HTTPException(400, "shard_id không hợp lệ.")
        if not local_root:
            raise HTTPException(400, "Thiếu đường dẫn thư mục trên máy này.")

        idx_dir = Path(state.cfg.index_directory)
        sd = idx_dir / "shards" / shard_id
        if not (sd / "shard.json").is_file():
            raise HTTPException(404, f"Không tìm thấy shard {shard_id}.")

        rid = inspect_path(local_root)
        if rid.kind != "cloud" and not os.path.isdir(rid.resolved_root):
            raise HTTPException(400, f"Không truy cập được thư mục: {rid.resolved_root}")

        mid = get_machine_id()
        with IndexLock(idx_dir):
            write_binding(sd, mid, rid, active=True)

        if add_to_roots:
            cand = rid.configured_root
            if not any(same_root(r, cand) for r in state.cfg.image_roots):
                known = cand in state.cfg.file_only_roots
                state.cfg.set_root_use(cand, True, known or not is_cloud(cand))
                state.cfg.add_recent_scan_path(cand)
                state.cfg.save()

        state.reload_engine()
        state.bus.log(f"🔗 Đã gắn shard {shard_id} → {rid.resolved_root}")
        state.roots_changed()
        return {"ok": True, "shard_id": shard_id, "resolved_root": rid.resolved_root}

    @app.delete("/api/shards/{shard_id}")
    def delete_shard(shard_id: str):
        import shutil
        from .index_store import IndexLock

        if not shard_id or "/" in shard_id or "\\" in shard_id or ".." in shard_id:
            raise HTTPException(400, "shard_id không hợp lệ.")
        idx_dir = Path(state.cfg.index_directory)
        sd = idx_dir / "shards" / shard_id
        if not sd.is_dir():
            raise HTTPException(404, f"Không tìm thấy shard {shard_id}.")
        with IndexLock(idx_dir):
            shutil.rmtree(sd)
        state.auto_index.forget()
        state.reload_engine()
        state.bus.log(f"🗑 Đã xoá shard {shard_id}")
        state.bus.publish("state_changed", {})
        return {"ok": True, "shard_id": shard_id}

    @app.post("/api/index/merge/preview")
    async def merge_preview(body: dict):
        from . import doctor

        other_dir = (body.get("other_dir") or "").strip()
        if not other_dir:
            raise HTTPException(400, "Thiếu đường dẫn thư mục index cần gộp.")
        idx_dir = Path(state.cfg.index_directory)
        try:
            return await asyncio.get_running_loop().run_in_executor(
                None, lambda: doctor.preview_merge(idx_dir, Path(other_dir))
            )
        except (ValueError, OSError) as e:
            raise HTTPException(400, str(e))

    @app.post("/api/index/merge/run")
    async def merge_run(body: dict):
        from . import doctor

        other_dir = (body.get("other_dir") or "").strip()
        two_way = bool(body.get("two_way", False))
        if not other_dir:
            raise HTTPException(400, "Thiếu đường dẫn thư mục index cần gộp.")
        idx_dir = Path(state.cfg.index_directory)
        try:
            res = await asyncio.get_running_loop().run_in_executor(
                None, lambda: doctor.merge(idx_dir, Path(other_dir), two_way=two_way)
            )
        except (ValueError, OSError) as e:
            raise HTTPException(400, str(e))
        state.reload_engine()
        state.bus.log(
            f"⇄ Đã gộp index từ {other_dir}: +{res['segments_copied_in']} segment"
            + (f", chiều ngược +{res['segments_copied_out']} segment" if two_way else "")
        )
        state.bus.publish("state_changed", {})
        return {"ok": True, **res}

    @app.post("/api/legacy/detect")
    def legacy_detect(body: dict):
        from .legacy import LegacyError, detect, model_warnings

        folder = (body.get("folder") or "").strip()
        try:
            info = detect(folder)
        except (LegacyError, OSError) as e:
            raise HTTPException(400, str(e))
        return {
            "folder": str(info.folder),
            "index_dir": str(info.index_dir),
            "has_index": info.has_index,
            "size_bytes": info.size_bytes,
            "image_roots": info.image_roots,
            "drives": info.drives,
            "summary": info.summary(),
            "warnings": model_warnings(info, state.cfg.clip_model, state.cfg.clip_pretrained),
        }

    @app.post("/api/legacy/import")
    async def legacy_import(body: dict):
        from .legacy import LegacyError, import_legacy

        folder = (body.get("folder") or "").strip()
        copy = bool(body.get("copy", False))
        settings = bool(body.get("settings", True))

        def work():
            return import_legacy(folder, state.cfg, copy=copy, settings=settings, log=state.bus.log)

        try:
            info, target = await asyncio.get_running_loop().run_in_executor(None, work)
        except (LegacyError, OSError) as e:
            raise HTTPException(400, str(e))
        state.engine.set_index_root(Path(state.cfg.index_directory), state.cfg.device)
        state.roots_changed()
        return {"ok": True, "index_dir": str(target), "has_index": info.has_index}

    # ------------------------------------------------------------------ Settings / Cache / Autostart / Logs
    @app.post("/api/settings")
    def update_settings(body: dict):
        from .cloud import cache as cloud_cache

        c = state.cfg
        old_idx = c.index_directory
        old_dev = c.device
        old_yolo = c.yolo_model
        mapping = {
            "index_directory": ("index_directory", str),
            "scan_mode": ("scan_mode", str),
            "device": ("device", str),
            "batch_size": ("batch_size", int),
            "workers": ("workers", int),
            "clip_model": ("clip_model", str),
            "clip_pretrained": ("clip_pretrained", str),
            "yolo_model": ("yolo_model", str),
            "download_cloud_files": ("download_cloud_files", bool),
            "network_workers": ("network_workers", int),
            "cloud_index_size": ("cloud_index_size", int),
            "thumb_cache_mb": ("thumb_cache_mb", int),
            "det_conf": ("det_conf", float),
            "det_iou": ("det_iou", float),
            "det_imgsz": ("det_imgsz", int),
            "min_box_ratio": ("min_box_ratio", float),
            "topk": ("topk", int),
            "port": ("port", int),
            "open_browser_on_start": ("open_browser_on_start", bool),
            "theme": ("theme", str),
            "reconnect_on_start": ("reconnect_on_start", bool),
        }
        for key, (prop, cast) in mapping.items():
            if key in body and body[key] is not None:
                try:
                    setattr(c, prop, cast(body[key]))
                except (ValueError, TypeError):
                    pass
        startup = body.get("startup")
        if isinstance(startup, dict):
            for sk in ("start_minimized", "start_search_server", "auto_index_on_start", "auto_index_new",
                       "minimize_to_tray", "auto_check_updates"):
                if sk in startup:
                    c.set_startup(sk, bool(startup[sk]))
        if not c.save():
            raise HTTPException(500, f"Không ghi được cấu hình vào {c.path}")
        state.thumbs.max_bytes = c.thumb_cache_mb * 1024 * 1024
        cloud_cache.set_limit_mb(c.thumb_cache_mb)
        if c.index_directory != old_idx or c.device != old_dev:
            state.engine.set_index_root(Path(c.index_directory), c.device)
        elif c.yolo_model != old_yolo:
            with state.engine.lock:
                state.engine.detector = None
        state.bus.publish("state_changed", {})
        return {"ok": True}

    @app.post("/api/settings/reset")
    def reset_settings():
        c = state.cfg
        keep = (
            c.image_roots,
            c.index_directory,
            c.network_shares,
            {k: c.get_cloud(k) for k in (
                "google_client_id", "google_client_secret", "microsoft_client_id",
                "microsoft_tenant", "microsoft_scopes",
            )},
        )
        catalog = {k: c.get_catalog(k) for k in DEFAULTS["CATALOG"]}
        c.reset_to_defaults()
        c.image_roots, c.index_directory = keep[0], keep[1]
        for k, v in catalog.items():
            c.set_catalog(k, v)
        for s in keep[2]:
            c.add_network_share(s)
        for k, v in keep[3].items():
            c.set_cloud(k, v)
        c.save()
        state.engine.set_index_root(Path(c.index_directory), c.device)
        state.bus.publish("state_changed", {})
        return {"ok": True}

    @app.post("/api/cache/clear")
    def clear_cache():
        n = state.thumbs.clear()
        state.bus.log(f"Đã xoá {n} thumbnail trong cache.")
        state.bus.publish("state_changed", {})
        return {"removed": n, "cache": state.thumbs.stats()}

    @app.post("/api/logs/clear")
    def clear_logs():
        state.bus.clear_logs()
        return {"ok": True}

    @app.post("/api/autostart/toggle")
    def toggle_autostart(body: dict):
        want = bool(body.get("enabled", False))
        try:
            if want:
                autostart.enable()
                state.bus.log("✔ Đã bật khởi động cùng Windows.")
            else:
                autostart.disable()
                state.bus.log("Đã tắt khởi động cùng Windows.")
        except OSError as e:
            raise HTTPException(400, str(e))
        state.bus.publish("state_changed", {})
        return state.build_state_payload()["autostart"]

    # ------------------------------------------------------------------ Auto Update
    @app.get("/api/update/status")
    def update_status():
        return state.updater.snapshot()

    @app.post("/api/update/check")
    async def update_check():
        return await asyncio.get_running_loop().run_in_executor(None, state.updater.check_now)

    @app.post("/api/update/download")
    def update_download():
        try:
            return state.updater.start_download()
        except UpdateError as e:
            raise HTTPException(400, str(e))

    @app.post("/api/update/cancel")
    def update_cancel():
        return state.updater.cancel_download()

    @app.post("/api/update/install")
    def update_install():
        jobs = state.jobs.snapshot()
        if jobs["index"]["running"] or jobs["doctor"]["running"]:
            raise HTTPException(409, "Đang có tác vụ quét hoặc bảo trì index — hãy đợi xong hoặc dừng trước khi cập nhật.")
        try:
            return state.updater.install_and_quit()
        except UpdateError as e:
            raise HTTPException(400, str(e))

    return app


def start_uvicorn_background(app: FastAPI, port: int) -> Tuple[object, threading.Thread]:
    """Khởi chạy uvicorn trên luồng nền, trả về (server, thread)."""
    import uvicorn

    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        access_log=False,
        log_config=None,
        ws="none",
        http="h11",
        loop="asyncio",
    )
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    deadline = time.time() + 15.0
    while not server.started and t.is_alive() and time.time() < deadline:
        time.sleep(0.05)
    if not server.started:
        raise RuntimeError(f"Không khởi động được server nội bộ trên cổng {port}.")
    return server, t


def run_standalone(index_root: Path, device: str = "auto", topk: int = 24,
                   port: int = 7860, open_browser: bool = False) -> int:
    """Chạy chế độ dòng lệnh `imagefinder search` (tương thích CI smoke test)."""
    cfg = Config()
    cfg.index_directory = str(index_root)
    cfg.device = device
    cfg.topk = topk
    engine = SearchEngine(index_root, device, lambda m: print(m, flush=True))
    if not engine.modes():
        print("@@FAILED no_index", flush=True)
        print(f"Không tìm thấy index trong {index_root}. Hãy chạy index trước.", flush=True)
        return 2
    try:
        engine.ensure_models()
    except Exception as e:
        print(f"LỖI: {e}", flush=True)
        print("@@FAILED model", flush=True)
        return 4

    app = create_app(cfg=cfg, index_dir=index_root, engine=engine, standalone=True)
    import uvicorn

    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        access_log=False,
        log_config=None,
        ws="none",
        http="h11",
        loop="asyncio",
    )
    server = uvicorn.Server(config)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    deadline = time.time() + 15.0
    while not server.started and t.is_alive() and time.time() < deadline:
        time.sleep(0.05)
    if not server.started:
        print(f"Không mở được cổng {port}", flush=True)
        print("@@FAILED port_busy", flush=True)
        return 3
    url = f"http://127.0.0.1:{port}"
    print(f"@@READY {url}", flush=True)
    app.state.app_state.catalog.start()
    if open_browser:
        webbrowser.open(url)
    try:
        while t.is_alive():
            t.join(timeout=0.5)
    except KeyboardInterrupt:
        server.should_exit = True
        t.join(timeout=3)
    return 0
