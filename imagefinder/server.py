"""Backend FastAPI thống nhất cho Image Finder Desktop App & Standalone Web UI."""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image

from . import APP_DISPLAY_NAME, __version__, autostart, netdrive, paths
from .config import Config
from .drives import canonical_drive, is_gdrive_path
from .imaging import long_path
from .models import MODEL_PRESETS
from .search_app import GLOBAL_MODE, OBJECT_MODE, Hit, SearchEngine, open_file, open_in_explorer
from .thumbs import ThumbCache
from .winutil import spawn, terminate_tree


def _fmt_eta(sec: int) -> str:
    if sec < 0:
        return "--"
    h, rem = divmod(int(sec), 3600)
    m, s = divmod(rem, 60)
    return f"{h}h{m:02d}m" if h else (f"{m}m{s:02d}s" if m else f"{s}s")


def _index_mentions_drive(index_root: Path, letter: str) -> bool:
    pat = re.compile(rb'"(?:drive|path)":\s*"' + re.escape(letter.encode("ascii")), re.IGNORECASE)
    for sub, name in (("global", "paths.jsonl"), ("objects", "objects.jsonl")):
        p = index_root / sub / name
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
    w, h_px = (h.wh[0], h.wh[1]) if (h.wh and len(h.wh) == 2 and h.wh[0] > 0 and h.wh[1] > 0) else (0, 0)
    if not w or not h_px:
        if h.is_gdrive:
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

    def start_index(self, cfg: Config, prune: bool = True) -> None:
        with self._lock:
            if self.index_proc and self.index_proc.poll() is None:
                raise HTTPException(409, "Tiến trình cập nhật index đang chạy.")
            if not cfg.image_roots:
                raise HTTPException(400, "Chưa có thư mục ảnh nào. Hãy thêm thư mục trước.")
            out = Path(cfg.index_directory)
            args: List[str] = []
            for r in cfg.image_roots:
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
                "--net-workers", str(cfg.network_workers),
                "--gdrive-thumb-size", str(cfg.gdrive_thumb_size),
                "--gdrive-workers", str(cfg.gdrive_workers),
            ]
            if not prune:
                args.append("--no-prune")
            if cfg.download_cloud_files:
                args.append("--download-cloud")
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

    def _pump_index(self, proc: subprocess.Popen) -> None:
        try:
            for raw in iter(proc.stdout.readline, b""):
                line = raw.decode("utf-8", errors="replace").rstrip()
                if not line:
                    continue
                if not line.startswith("@@"):
                    self.bus.log(line)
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
                        }.get(ph, ph)
                    elif ev == "TOTAL":
                        tot = int(args[0])
                        self.progress["total"] = tot
                        self.progress["done"] = 0
                        self.progress["message"] = f"0 / {tot}"
                    elif ev == "PROGRESS" and len(args) >= 2:
                        done, tot = int(args[0]), int(args[1])
                        rate = args[2] if len(args) > 2 else "0"
                        eta = int(args[3]) if len(args) > 3 else -1
                        self.progress.update({
                            "done": done,
                            "total": tot,
                            "rate": rate,
                            "eta": _fmt_eta(eta),
                            "message": f"{done} / {tot} · {rate} ảnh/s · còn {_fmt_eta(eta)}",
                        })
                    elif ev == "COMMIT":
                        self.on_index_updated()
                    elif ev == "DONE":
                        self.progress["message"] = "✔ Hoàn tất"
                    elif ev == "STOPPED":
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
        self.on_index_updated()
        self.bus.log("✔ Indexer kết thúc." if rc == 0 else f"✖ Indexer kết thúc với mã {rc}.")
        self.bus.publish("index_progress", snap)
        self.bus.publish("state_changed", {})
        if self.on_notify and rc == 0:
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
        if action in ("repair", "remap", "verify"):
            self.on_index_updated()
        self.bus.publish("doctor_status", snap)
        self.bus.publish("state_changed", {})

    def shutdown(self) -> None:
        self.stop_index(wait=True)
        with self._lock:
            dp = self.doctor_proc
        if dp and dp.poll() is None:
            terminate_tree(dp, timeout=3)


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
        self.thumbs = ThumbCache()
        self.jobs = JobState(self.bus, self.reload_engine, on_notify=on_notify)
        self._gd_clients: Dict[str, object] = {}
        self._gd_lock = threading.Lock()

    def reload_engine(self) -> None:
        try:
            self.engine.load_indexes()
        except Exception as e:
            self.bus.log(f"Chưa nạp được index: {e}")

    def get_gdrive_client(self, account: str):
        from .gdrive import GDriveClient

        key = account.strip().lower()
        with self._gd_lock:
            cli = self._gd_clients.get(key)
            if cli is None:
                cli = GDriveClient(key, self.cfg.gdrive_client_id, self.cfg.gdrive_client_secret)
                self._gd_clients[key] = cli
            return cli

    def drop_gdrive_client(self, account: str) -> None:
        key = account.strip().lower()
        with self._gd_lock:
            cli = self._gd_clients.pop(key, None)
        if cli is not None:
            try:
                cli.close()
            except Exception:
                pass

    def build_state_payload(self) -> dict:
        from .gdrive import list_saved_accounts

        c = self.cfg
        eng = self.engine.status()
        auto = autostart.status()
        saved_gd = {a["email"].lower(): a for a in list_saved_accounts()}
        for email in c.gdrive_accounts:
            saved_gd.setdefault(email.lower(), {"email": email, "name": email, "has_refresh": False})
        return {
            "version": __version__,
            "app_name": APP_DISPLAY_NAME,
            "standalone": self.standalone,
            "portable": paths.is_portable(),
            "data_dir": str(paths.data_dir()),
            "engine": eng,
            "model_presets": MODEL_PRESETS,
            "jobs": self.jobs.snapshot(),
            "cache": self.thumbs.stats(),
            "logs": self.bus.recent_logs()[-200:],
            "config": {
                "image_roots": c.image_roots,
                "recent_scan_paths": c.recent_scan_paths,
                "index_directory": c.index_directory,
                "scan_mode": c.scan_mode,
                "batch_size": c.batch_size,
                "device": c.device,
                "workers": c.workers,
                "clip_model": c.clip_model,
                "clip_pretrained": c.clip_pretrained,
                "download_cloud_files": c.download_cloud_files,
                "network_workers": c.network_workers,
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
                "gdrive_client_configured": bool(c.gdrive_client_id),
                "gdrive_client_id": c.gdrive_client_id,
                "gdrive_accounts": list(saved_gd.values()),
                "gdrive_folder_labels": c.gdrive_folder_labels,
                "gdrive_thumb_size": c.gdrive_thumb_size,
                "gdrive_workers": c.gdrive_workers,
                "startup": {
                    "start_minimized": c.get_startup("start_minimized"),
                    "start_search_server": c.get_startup("start_search_server"),
                    "auto_index_on_start": c.get_startup("auto_index_on_start"),
                    "minimize_to_tray": c.get_startup("minimize_to_tray"),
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


def create_app(cfg: Optional[Config] = None, index_dir: Optional[Path] = None,
               engine: Optional[SearchEngine] = None, window_controller=None,
               standalone: bool = False, on_notify: Optional[Callable[[str], None]] = None) -> FastAPI:
    state = AppState(cfg=cfg, index_dir=index_dir, engine=engine,
                     window_controller=window_controller, standalone=standalone,
                     on_notify=on_notify)
    app = FastAPI(title=APP_DISPLAY_NAME, version=__version__)
    app.state.app_state = state

    web_root = paths.web_dir()
    if web_root.is_dir():
        app.mount("/static", StaticFiles(directory=str(web_root)), name="static")
    assets_root = paths.bundle_dir() / "assets"
    if assets_root.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_root)), name="assets")

    @app.get("/", response_class=HTMLResponse)
    def index_page():
        idx_file = web_root / "index.html"
        if not idx_file.exists():
            return HTMLResponse("<h1>Image Finder</h1><p>Thiếu file giao diện web/index.html.</p>", status_code=500)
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
            if is_gdrive_path(image_path):
                from .gdrive import parse_uri
                acct, fid = parse_uri(image_path)
                cli = state.get_gdrive_client(acct)
                data = cli.download_image_bytes(fid, thumb_size=1024)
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

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, work)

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
                    "mtime": h.mtime,
                    "size": h.size,
                    "web_url": h.web_url,
                    "is_gdrive": h.is_gdrive,
                })
            return {
                "hits": items,
                "message": msg,
                "elapsed_ms": int((time.time() - t0) * 1000),
                "engine": state.engine.status(),
            }

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, work)

    @app.get("/api/thumb")
    async def get_thumb(path: str = Query(...), mtime: int = Query(0), size: int = Query(0),
                        max_side: int = Query(480)):
        loop = asyncio.get_running_loop()

        def work() -> bytes:
            if is_gdrive_path(path):
                from .gdrive import parse_uri
                acct, fid = parse_uri(path)
                return state.thumbs.get_or_create_gdrive(
                    path, mtime,
                    lambda: state.get_gdrive_client(acct).download_image_bytes(fid, thumb_size=max_side),
                    max_side=max_side,
                )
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
        if is_gdrive_path(path):
            from .gdrive import parse_uri
            acct, fid = parse_uri(path)
            loop = asyncio.get_running_loop()
            try:
                data = await loop.run_in_executor(
                    None, lambda: state.get_gdrive_client(acct).download_image_bytes(fid, thumb_size=2048)
                )
            except Exception as e:
                raise HTTPException(502, f"Không tải được ảnh Google Drive: {e}")
            return Response(content=data, media_type="image/jpeg")
        lp = long_path(path)
        if not os.path.exists(lp):
            raise HTTPException(404, "File không tồn tại")
        return FileResponse(lp)

    # ------------------------------------------------------------------ Actions & Dialogs
    @app.post("/api/action/open-file")
    def act_open_file(body: dict):
        return {"message": open_file(body.get("path", ""))}

    @app.post("/api/action/open-folder")
    def act_open_folder(body: dict):
        return {"message": open_in_explorer(body.get("path", ""))}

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

    # ------------------------------------------------------------------ Roots, SMB, Cloud
    @app.post("/api/roots/add")
    def add_root(body: dict):
        raw = (body.get("path") or "").strip()
        if not raw:
            raise HTTPException(400, "Đường dẫn rỗng.")
        label = (body.get("label") or "").strip()
        remap_suggested = None
        if is_gdrive_path(raw):
            d = raw
            if label:
                state.cfg.set_gdrive_folder_label(d, label)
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
        roots = state.cfg.image_roots
        if d not in roots:
            state.cfg.image_roots = roots + [d]
        state.cfg.add_recent_scan_path(d)
        state.cfg.save()
        state.bus.publish("state_changed", {})
        return {"path": d, "image_roots": state.cfg.image_roots, "remap_suggested": remap_suggested}

    @app.post("/api/roots/remove")
    def remove_root(body: dict):
        target = body.get("path") or ""
        state.cfg.image_roots = [r for r in state.cfg.image_roots if r != target]
        state.cfg.save()
        state.bus.publish("state_changed", {})
        return {"image_roots": state.cfg.image_roots}

    @app.get("/api/cloud/local")
    async def list_local_clouds():
        from .clouddrives import detect_cloud_folders

        loop = asyncio.get_running_loop()
        found = await loop.run_in_executor(None, detect_cloud_folders)
        return {"folders": [{"label": lbl, "path": p} for lbl, p in found]}

    @app.get("/api/network/mapped")
    async def list_mapped_network():
        loop = asyncio.get_running_loop()
        mapped = await loop.run_in_executor(None, netdrive.mapped_drives)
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
        if add_to_roots and folder not in state.cfg.image_roots:
            state.cfg.image_roots = state.cfg.image_roots + [folder]
            state.cfg.add_recent_scan_path(folder)
        state.cfg.save()
        state.bus.log(f"✔ Đã kết nối ổ mạng {folder}")
        state.bus.publish("state_changed", {})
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

    # ------------------------------------------------------------------ Google Drive API
    @app.get("/api/gdrive/status")
    def gdrive_status():
        from .gdrive import list_saved_accounts

        return {
            "client_configured": bool(state.cfg.gdrive_client_id),
            "client_id": state.cfg.gdrive_client_id,
            "accounts": list_saved_accounts(),
        }

    @app.post("/api/gdrive/client")
    async def gdrive_save_client(
        client_id: str = Form(default=""),
        client_secret: str = Form(default=""),
        client_json: Optional[UploadFile] = File(default=None),
        raw_json: str = Form(default=""),
    ):
        from .gdrive import GDriveError, parse_client_json

        if client_json is not None:
            raw = await client_json.read()
            try:
                cid, csec = parse_client_json(raw)
            except GDriveError as e:
                raise HTTPException(400, str(e))
        elif raw_json.strip():
            try:
                cid, csec = parse_client_json(raw_json)
            except GDriveError as e:
                raise HTTPException(400, str(e))
        else:
            cid, csec = client_id.strip(), client_secret.strip()
        if not cid:
            raise HTTPException(400, "Thiếu OAuth Client ID.")
        state.cfg.gdrive_client_id = cid
        state.cfg.gdrive_client_secret = csec
        state.cfg.save()
        state.bus.publish("state_changed", {})
        return {"client_configured": True, "client_id": cid}

    @app.post("/api/gdrive/connect")
    async def gdrive_connect():
        from .gdrive import GDriveAuthError, start_oauth

        cid = state.cfg.gdrive_client_id
        csec = state.cfg.gdrive_client_secret
        if not cid:
            raise HTTPException(400, "Chưa cấu hình Google OAuth Client ID.")

        def work():
            return start_oauth(cid, csec)

        try:
            acct = await asyncio.get_running_loop().run_in_executor(None, work)
        except GDriveAuthError as e:
            raise HTTPException(400, str(e))
        state.cfg.add_gdrive_account(acct["email"])
        state.cfg.save()
        state.bus.log(f"✔ Đã kết nối Google Drive: {acct['email']}")
        state.bus.publish("state_changed", {})
        return acct

    @app.delete("/api/gdrive/accounts/{account_id:path}")
    def gdrive_disconnect(account_id: str):
        from .gdrive import delete_token

        acct = urllib.parse.unquote(account_id).strip().lower()
        state.drop_gdrive_client(acct)
        delete_token(acct)
        state.cfg.remove_gdrive_account(acct)
        state.cfg.save()
        state.bus.log(f"Đã ngắt kết nối Google Drive: {acct}")
        state.bus.publish("state_changed", {})
        return {"ok": True}

    @app.get("/api/gdrive/folders")
    async def gdrive_folders(account: str = Query(...), parent_id: str = Query("__root_menu__")):
        from .gdrive import GDriveError

        def work():
            cli = state.get_gdrive_client(account)
            return cli.list_folders(parent_id)

        try:
            return await asyncio.get_running_loop().run_in_executor(None, work)
        except GDriveError as e:
            raise HTTPException(400, str(e))

    # ------------------------------------------------------------------ Indexer / Doctor / Legacy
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
        if action not in ("check", "repair", "verify", "remap"):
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
        state.bus.publish("state_changed", {})
        return {"ok": True, "index_dir": str(target), "has_index": info.has_index}

    # ------------------------------------------------------------------ Settings / Cache / Autostart / Logs
    @app.post("/api/settings")
    def update_settings(body: dict):
        c = state.cfg
        old_idx = c.index_directory
        old_dev = c.device
        mapping = {
            "index_directory": ("index_directory", str),
            "scan_mode": ("scan_mode", str),
            "device": ("device", str),
            "batch_size": ("batch_size", int),
            "workers": ("workers", int),
            "clip_model": ("clip_model", str),
            "clip_pretrained": ("clip_pretrained", str),
            "download_cloud_files": ("download_cloud_files", bool),
            "network_workers": ("network_workers", int),
            "det_conf": ("det_conf", float),
            "det_iou": ("det_iou", float),
            "det_imgsz": ("det_imgsz", int),
            "min_box_ratio": ("min_box_ratio", float),
            "topk": ("topk", int),
            "port": ("port", int),
            "open_browser_on_start": ("open_browser_on_start", bool),
            "theme": ("theme", str),
            "reconnect_on_start": ("reconnect_on_start", bool),
            "gdrive_thumb_size": ("gdrive_thumb_size", int),
            "gdrive_workers": ("gdrive_workers", int),
        }
        for key, (prop, cast) in mapping.items():
            if key in body and body[key] is not None:
                try:
                    setattr(c, prop, cast(body[key]))
                except (ValueError, TypeError):
                    pass
        startup = body.get("startup")
        if isinstance(startup, dict):
            for sk in ("start_minimized", "start_search_server", "auto_index_on_start", "minimize_to_tray"):
                if sk in startup:
                    c.set_startup(sk, bool(startup[sk]))
        if not c.save():
            raise HTTPException(500, f"Không ghi được cấu hình vào {c.path}")
        if c.index_directory != old_idx or c.device != old_dev:
            state.engine.set_index_root(Path(c.index_directory), c.device)
        state.bus.publish("state_changed", {})
        return {"ok": True}

    @app.post("/api/settings/reset")
    def reset_settings():
        c = state.cfg
        keep = (c.image_roots, c.index_directory, c.network_shares, c.gdrive_accounts,
                c.gdrive_client_id, c.gdrive_client_secret, c.gdrive_folder_labels)
        c.reset_to_defaults()
        c.image_roots, c.index_directory = keep[0], keep[1]
        for s in keep[2]:
            c.add_network_share(s)
        for a in keep[3]:
            c.add_gdrive_account(a)
        c.gdrive_client_id, c.gdrive_client_secret = keep[4], keep[5]
        for uri, lbl in keep[6].items():
            c.set_gdrive_folder_label(uri, lbl)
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

    return app


def start_uvicorn_background(app: FastAPI, port: int) -> Tuple[object, threading.Thread]:
    """Khởi chạy uvicorn trên luồng nền, trả về (server, thread)."""
    import uvicorn

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # chạy trong background thread / app GUI
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    deadline = time.time() + 15.0
    while not server.started and t.is_alive() and time.time() < deadline:
        time.sleep(0.05)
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

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
    server = uvicorn.Server(config)

    def _run():
        server.run()

    t = threading.Thread(target=_run, daemon=True)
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
    if open_browser:
        webbrowser.open(url)
    try:
        while t.is_alive():
            t.join(timeout=0.5)
    except KeyboardInterrupt:
        server.should_exit = True
        t.join(timeout=3)
    return 0
