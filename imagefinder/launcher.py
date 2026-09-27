"""Giao diện launcher (Tkinter) — thay launcher_gui.py / launcher_gui_safe.py /
launcher_debug.py.

* Không dùng thao tác Windows cần quyền cao; không tạo venv / pip install lúc chạy.
* Mọi cập nhật giao diện từ luồng nền đi qua hàng đợi (Tkinter không thread-safe —
  bản cũ gọi messagebox từ thread nền, có thể treo/crash).
* Tab "Khởi động": bật/tắt chạy cùng Windows (HKCU, không cần Admin), chạy thu nhỏ
  xuống khay, tự bật Web tìm kiếm, tự cập nhật index.
"""

from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Callable, List, Optional

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from . import APP_DISPLAY_NAME, __version__, autostart, paths
from .config import Config
from .winutil import SingleInstance, find_free_port, spawn, terminate_tree

MODE_LABELS = {
    "both": "Cả hai (khuyên dùng)",
    "global": "Chỉ toàn ảnh (nhanh)",
    "object": "Chỉ vật thể (YOLO)",
}


def _fmt_eta(sec: int) -> str:
    if sec < 0:
        return "--"
    h, rem = divmod(int(sec), 3600)
    m, s = divmod(rem, 60)
    return f"{h}h{m:02d}m" if h else (f"{m}m{s:02d}s" if m else f"{s}s")


def _enable_dpi_awareness() -> None:
    if os.name != "nt":
        return
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            import ctypes
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


class Job:
    """Tiến trình con (indexer / web / doctor) + luồng đọc stdout."""

    def __init__(self, name: str, proc: subprocess.Popen, on_line: Callable[[str], None],
                 on_exit: Callable[[int], None]):
        self.name = name
        self.proc = proc
        self.started = time.time()
        threading.Thread(target=self._pump, args=(on_line, on_exit), daemon=True).start()

    def _pump(self, on_line, on_exit) -> None:
        try:
            for raw in iter(self.proc.stdout.readline, b""):
                line = raw.decode("utf-8", errors="replace").rstrip()
                if line:
                    on_line(line)
        except Exception:
            pass
        on_exit(self.proc.wait())

    @property
    def running(self) -> bool:
        return self.proc.poll() is None

    def send(self, text: str) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.write((text + "\n").encode())
                self.proc.stdin.flush()
        except OSError:
            pass


class Tray:
    def __init__(self, app: "App"):
        self.app = app
        self.icon = None
        try:
            import pystray
            from PIL import Image
        except Exception:
            return
        img_path = paths.bundle_dir() / "assets" / "icon.png"
        try:
            image = Image.open(img_path) if img_path.exists() else Image.new("RGB", (64, 64), (40, 110, 220))
        except Exception:
            image = Image.new("RGB", (64, 64), (40, 110, 220))

        def call(fn):
            return lambda *_: app.post(fn)

        menu = pystray.Menu(
            pystray.MenuItem("Mở Image Finder", call(app.show_window), default=True),
            pystray.MenuItem("Mở trang tìm kiếm", call(app.open_search)),
            pystray.MenuItem("Cập nhật index", call(app.start_index)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Thoát", call(app.quit_app)),
        )
        try:
            self.icon = pystray.Icon("ImageFinder", image, APP_DISPLAY_NAME, menu)
            threading.Thread(target=self.icon.run, daemon=True).start()
        except Exception:
            self.icon = None

    @property
    def available(self) -> bool:
        return self.icon is not None

    def notify(self, msg: str) -> None:
        if self.icon is not None:
            try:
                self.icon.notify(msg, APP_DISPLAY_NAME)
            except Exception:
                pass

    def stop(self) -> None:
        if self.icon is not None:
            try:
                self.icon.stop()
            except Exception:
                pass


class App(tk.Tk):
    def __init__(self, autostarted: bool = False):
        super().__init__()
        self.cfg = Config()
        self.autostarted = autostarted
        self._queue: "queue.Queue[Callable[[], None]]" = queue.Queue()
        self.index_job: Optional[Job] = None
        self.web_job: Optional[Job] = None
        self.doctor_job: Optional[Job] = None
        self.web_url: Optional[str] = None
        self._open_browser_when_ready = False
        self._quitting = False

        self.title(f"{APP_DISPLAY_NAME} {__version__}")
        self._set_icon()
        self.minsize(820, 600)
        geo = self.cfg.window_geometry
        self.geometry(geo if geo and "x" in geo else "980x720")

        self._init_vars()
        self._build()
        self.tray = Tray(self)
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(100, self._drain_queue)
        self.after(300, self._refresh_autostart_ui)
        self.log(f"Dữ liệu & cấu hình: {paths.data_dir()}"
                 + (" (portable)" if paths.is_portable() else ""))

        if autostarted:
            self._on_autostart()
        elif not self.cfg.image_roots:
            self.after(400, self._first_run_hint)

    # ------------------------------------------------------------------ utils
    def post(self, fn: Callable[[], None]) -> None:
        """Gọi fn trên luồng giao diện (an toàn từ mọi thread)."""
        self._queue.put(fn)

    def _drain_queue(self) -> None:
        try:
            while True:
                self._queue.get_nowait()()
        except queue.Empty:
            pass
        except Exception as e:  # không để lỗi UI làm dừng vòng lặp
            self._append_log(f"[lỗi giao diện] {e}")
        if not self._quitting:
            self.after(100, self._drain_queue)

    def _set_icon(self) -> None:
        ico = paths.bundle_dir() / "assets" / "icon.ico"
        png = paths.bundle_dir() / "assets" / "icon.png"
        try:
            if os.name == "nt" and ico.exists():
                self.iconbitmap(default=str(ico))
            elif png.exists():
                self.iconphoto(True, tk.PhotoImage(file=str(png)))
        except tk.TclError:
            pass

    def log(self, msg: str) -> None:
        if threading.current_thread() is threading.main_thread():
            self._append_log(msg)
        else:
            self.post(lambda: self._append_log(msg))

    def _append_log(self, msg: str) -> None:
        self.txt.configure(state="normal")
        self.txt.insert("end", time.strftime("%H:%M:%S ") + msg + "\n")
        lines = int(self.txt.index("end-1c").split(".")[0])
        if lines > 3000:
            self.txt.delete("1.0", f"{lines - 3000}.0")
        self.txt.see("end")
        self.txt.configure(state="disabled")

    # ------------------------------------------------------------------ vars
    def _init_vars(self) -> None:
        c = self.cfg
        self.var_index = tk.StringVar(value=c.index_directory)
        self.var_mode = tk.StringVar(value=c.scan_mode)
        self.var_prune = tk.BooleanVar(value=True)
        self.var_device = tk.StringVar(value=c.device)
        self.var_batch = tk.IntVar(value=c.batch_size)
        self.var_workers = tk.IntVar(value=c.workers)
        self.var_conf = tk.DoubleVar(value=c.det_conf)
        self.var_imgsz = tk.IntVar(value=c.det_imgsz)
        self.var_topk = tk.IntVar(value=c.topk)
        self.var_port = tk.IntVar(value=c.port)
        self.var_open_browser = tk.BooleanVar(value=c.open_browser_on_start)
        self.var_autostart = tk.BooleanVar(value=False)
        self.var_start_min = tk.BooleanVar(value=c.get_startup("start_minimized"))
        self.var_start_web = tk.BooleanVar(value=c.get_startup("start_search_server"))
        self.var_start_index = tk.BooleanVar(value=c.get_startup("auto_index_on_start"))
        self.var_tray = tk.BooleanVar(value=c.get_startup("minimize_to_tray"))
        self.var_prune_repair = tk.BooleanVar(value=False)
        self.var_status = tk.StringVar(value="Sẵn sàng")
        self.var_web = tk.StringVar(value="Web tìm kiếm: đang tắt")
        self.var_progress_text = tk.StringVar(value="")

    def _save_settings(self) -> None:
        c = self.cfg
        c.image_roots = list(self.roots.get(0, "end"))
        c.index_directory = self.var_index.get()
        c.scan_mode = self.var_mode.get()
        for setter, var in ((lambda v: setattr(c, "device", v), self.var_device),
                            (lambda v: setattr(c, "batch_size", v), self.var_batch),
                            (lambda v: setattr(c, "workers", v), self.var_workers),
                            (lambda v: setattr(c, "det_conf", v), self.var_conf),
                            (lambda v: setattr(c, "det_imgsz", v), self.var_imgsz),
                            (lambda v: setattr(c, "topk", v), self.var_topk),
                            (lambda v: setattr(c, "port", v), self.var_port)):
            try:
                setter(var.get())
            except (tk.TclError, ValueError):
                pass
        c.open_browser_on_start = self.var_open_browser.get()
        c.set_startup("start_minimized", self.var_start_min.get())
        c.set_startup("start_search_server", self.var_start_web.get())
        c.set_startup("auto_index_on_start", self.var_start_index.get())
        c.set_startup("minimize_to_tray", self.var_tray.get())
        try:
            if self.state() == "normal":
                c.window_geometry = self.geometry()
        except tk.TclError:
            pass
        if not c.save():
            self.log(f"⚠ Không ghi được cấu hình vào {c.path}")

    # ------------------------------------------------------------------ layout
    def _build(self) -> None:
        style = ttk.Style(self)
        if os.name == "nt" and "vista" in style.theme_names():
            style.theme_use("vista")
        style.configure("Title.TLabel", font=("Segoe UI", 14, "bold"))
        style.configure("Hint.TLabel", foreground="#666")
        style.configure("Big.TButton", font=("Segoe UI", 10, "bold"), padding=(14, 6))

        top = ttk.Frame(self, padding=(12, 10, 12, 4))
        top.pack(fill="x")
        ttk.Label(top, text=f"🔍 {APP_DISPLAY_NAME}", style="Title.TLabel").pack(side="left")
        self.btn_open_search = ttk.Button(top, text="Mở trang tìm kiếm", style="Big.TButton",
                                          command=self.open_search)
        self.btn_open_search.pack(side="right")
        ttk.Label(top, textvariable=self.var_web, style="Hint.TLabel").pack(side="right", padx=10)

        paned = ttk.PanedWindow(self, orient="vertical")
        paned.pack(fill="both", expand=True, padx=12, pady=(4, 0))
        nb = ttk.Notebook(paned)
        self.nb = nb
        paned.add(nb, weight=4)
        nb.add(self._tab_library(nb), text="  Thư viện ảnh  ")
        nb.add(self._tab_search(nb), text="  Tìm kiếm  ")
        nb.add(self._tab_startup(nb), text="  Khởi động cùng Windows  ")
        nb.add(self._tab_settings(nb), text="  Cài đặt nâng cao  ")
        nb.add(self._tab_maintenance(nb), text="  Bảo trì index  ")

        logf = ttk.LabelFrame(paned, text="Nhật ký", padding=4)
        paned.add(logf, weight=1)
        self.txt = tk.Text(logf, height=7, wrap="word", state="disabled", font=("Consolas", 9))
        sb = ttk.Scrollbar(logf, orient="vertical", command=self.txt.yview)
        self.txt.configure(yscrollcommand=sb.set)
        self.txt.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        status = ttk.Frame(self, padding=(12, 2))
        status.pack(fill="x")
        ttk.Label(status, textvariable=self.var_status, style="Hint.TLabel").pack(side="left")
        ttk.Label(status, text=f"Dữ liệu: {paths.data_dir()}", style="Hint.TLabel").pack(side="right")

    def _tab_library(self, parent) -> ttk.Frame:
        f = ttk.Frame(parent, padding=12)
        f.columnconfigure(0, weight=1)

        box = ttk.LabelFrame(f, text="1. Thư mục chứa ảnh cần tìm", padding=8)
        box.grid(row=0, column=0, sticky="nsew")
        box.columnconfigure(0, weight=1)
        f.rowconfigure(0, weight=1)
        self.roots = tk.Listbox(box, height=6, selectmode="extended", activestyle="none")
        self.roots.grid(row=0, column=0, rowspan=4, sticky="nsew")
        box.rowconfigure(3, weight=1)
        for r in self.cfg.image_roots:
            self.roots.insert("end", r)
        ttk.Button(box, text="➕ Thêm thư mục…", command=self.on_add_root).grid(row=0, column=1, sticky="ew", padx=(8, 0))
        ttk.Button(box, text="Gỡ mục đã chọn", command=self.on_remove_root).grid(row=1, column=1, sticky="ew", padx=(8, 0), pady=4)
        self.recent_btn = ttk.Menubutton(box, text="Gần đây ▾")
        self.recent_btn.grid(row=2, column=1, sticky="ew", padx=(8, 0))
        self._refresh_recent_menu()
        ttk.Label(box, text="Có thể chọn ổ mạng (\\\\server\\share). Thư mục con được quét tự động.",
                  style="Hint.TLabel").grid(row=4, column=0, columnspan=2, sticky="w", pady=(4, 0))

        opt = ttk.LabelFrame(f, text="2. Tuỳ chọn index", padding=8)
        opt.grid(row=1, column=0, sticky="ew", pady=8)
        opt.columnconfigure(1, weight=1)
        ttk.Label(opt, text="Lưu index tại:").grid(row=0, column=0, sticky="w")
        ttk.Entry(opt, textvariable=self.var_index).grid(row=0, column=1, sticky="ew", padx=6)
        ttk.Button(opt, text="Chọn…", command=self.on_pick_index).grid(row=0, column=2)
        ttk.Label(opt, text="Loại index:").grid(row=1, column=0, sticky="w", pady=(6, 0))
        mf = ttk.Frame(opt)
        mf.grid(row=1, column=1, columnspan=2, sticky="w", pady=(6, 0))
        for val, label in MODE_LABELS.items():
            ttk.Radiobutton(mf, text=label, value=val, variable=self.var_mode).pack(side="left", padx=(6, 12))
        ttk.Checkbutton(opt, text="Gỡ khỏi index các ảnh đã bị xoá / di chuyển",
                        variable=self.var_prune).grid(row=2, column=1, columnspan=2, sticky="w", pady=(6, 0))

        run = ttk.LabelFrame(f, text="3. Tạo / cập nhật index", padding=8)
        run.grid(row=2, column=0, sticky="ew")
        run.columnconfigure(2, weight=1)
        self.btn_index = ttk.Button(run, text="▶  Cập nhật index", style="Big.TButton", command=self.start_index)
        self.btn_index.grid(row=0, column=0)
        self.btn_stop = ttk.Button(run, text="■  Dừng", command=self.stop_index, state="disabled")
        self.btn_stop.grid(row=0, column=1, padx=6)
        self.progress = ttk.Progressbar(run, mode="determinate", maximum=100)
        self.progress.grid(row=0, column=2, sticky="ew", padx=6)
        ttk.Label(run, textvariable=self.var_progress_text, width=34).grid(row=0, column=3, sticky="w")
        ttk.Label(run, text="Chỉ ảnh mới / đã sửa được xử lý. Có thể dừng bất kỳ lúc nào — "
                            "phần đã làm được giữ lại.", style="Hint.TLabel").grid(
            row=1, column=0, columnspan=4, sticky="w", pady=(6, 0))
        return f

    def _tab_search(self, parent) -> ttk.Frame:
        f = ttk.Frame(parent, padding=12)
        ttk.Label(f, text="Trang tìm kiếm chạy trên trình duyệt, chỉ trong máy này (127.0.0.1) — "
                          "không mở cổng ra mạng, không cần quyền Admin.",
                  style="Hint.TLabel", wraplength=760).grid(row=0, column=0, columnspan=4, sticky="w")
        ttk.Label(f, text="Cổng:").grid(row=1, column=0, sticky="w", pady=10)
        ttk.Spinbox(f, from_=1024, to=65535, textvariable=self.var_port, width=8).grid(row=1, column=1, sticky="w")
        ttk.Label(f, text="Số kết quả mặc định:").grid(row=2, column=0, sticky="w")
        ttk.Spinbox(f, from_=1, to=120, textvariable=self.var_topk, width=8).grid(row=2, column=1, sticky="w")
        ttk.Checkbutton(f, text="Tự mở trình duyệt khi bật", variable=self.var_open_browser).grid(
            row=3, column=0, columnspan=2, sticky="w", pady=8)
        bf = ttk.Frame(f)
        bf.grid(row=4, column=0, columnspan=4, sticky="w", pady=6)
        self.btn_web = ttk.Button(bf, text="▶  Bật Web tìm kiếm", style="Big.TButton", command=self.start_web)
        self.btn_web.pack(side="left")
        self.btn_web_stop = ttk.Button(bf, text="■  Tắt", command=self.stop_web, state="disabled")
        self.btn_web_stop.pack(side="left", padx=6)
        ttk.Button(bf, text="Mở trình duyệt", command=self.open_search).pack(side="left", padx=6)
        return f

    def _tab_startup(self, parent) -> ttk.Frame:
        f = ttk.Frame(parent, padding=16)
        f.columnconfigure(0, weight=1)
        ttk.Label(f, text="Chạy Image Finder tự động khi đăng nhập Windows",
                  font=("Segoe UI", 11, "bold")).grid(row=0, column=0, sticky="w")
        ttk.Label(f, text="Chỉ áp dụng cho tài khoản Windows hiện tại. Không cần quyền Administrator.",
                  style="Hint.TLabel").grid(row=1, column=0, sticky="w", pady=(2, 10))

        self.chk_autostart = ttk.Checkbutton(f, text="Khởi động cùng Windows", variable=self.var_autostart,
                                             command=self.on_toggle_autostart)
        self.chk_autostart.grid(row=2, column=0, sticky="w")
        self.lbl_autostart = ttk.Label(f, text="", style="Hint.TLabel")
        self.lbl_autostart.grid(row=3, column=0, sticky="w", padx=(22, 0))

        sub = ttk.LabelFrame(f, text="Khi Windows khởi động thì:", padding=10)
        sub.grid(row=4, column=0, sticky="ew", pady=12)
        self._startup_checks = [
            ttk.Checkbutton(sub, text="Chạy ẩn dưới khay hệ thống (góc phải thanh Taskbar)",
                            variable=self.var_start_min, command=self._save_settings),
            ttk.Checkbutton(sub, text="Tự bật Web tìm kiếm (mở trang tìm kiếm tức thì khi cần)",
                            variable=self.var_start_web, command=self._save_settings),
            ttk.Checkbutton(sub, text="Tự cập nhật index cho ảnh mới (chạy nền sau 1 phút)",
                            variable=self.var_start_index, command=self._save_settings),
        ]
        for i, c in enumerate(self._startup_checks):
            c.grid(row=i, column=0, sticky="w", pady=2)

        other = ttk.LabelFrame(f, text="Cửa sổ", padding=10)
        other.grid(row=5, column=0, sticky="ew")
        ttk.Checkbutton(other, text="Nút đóng (X) chỉ thu nhỏ xuống khay, Web tìm kiếm vẫn chạy",
                        variable=self.var_tray, command=self._save_settings).grid(row=0, column=0, sticky="w")

        bf = ttk.Frame(f)
        bf.grid(row=6, column=0, sticky="w", pady=12)
        ttk.Button(bf, text="Kiểm tra lại trạng thái", command=self._refresh_autostart_ui).pack(side="left")
        if os.name == "nt":
            ttk.Button(bf, text="Mở Startup apps của Windows",
                       command=lambda: self._open_uri("ms-settings:startupapps")).pack(side="left", padx=6)
        return f

    def _tab_settings(self, parent) -> ttk.Frame:
        f = ttk.Frame(parent, padding=12)
        perf = ttk.LabelFrame(f, text="Hiệu năng", padding=10)
        perf.grid(row=0, column=0, sticky="ew")
        rows = [
            ("Thiết bị xử lý:", ttk.Combobox(perf, textvariable=self.var_device, values=["auto", "cpu", "cuda"],
                                             state="readonly", width=8),
             "auto = dùng GPU NVIDIA nếu có (cần bản torch CUDA), không thì CPU"),
            ("Batch size:", ttk.Spinbox(perf, from_=1, to=512, textvariable=self.var_batch, width=8),
             "CPU: 32-64; GPU: 128-256. Lớn quá có thể thiếu RAM."),
            ("Luồng xử lý:", ttk.Spinbox(perf, from_=0, to=64, textvariable=self.var_workers, width=8),
             "0 = tự chọn (chừa 1 nhân CPU cho máy)."),
        ]
        det = ttk.LabelFrame(f, text="Nhận diện vật thể (YOLO)", padding=10)
        det.grid(row=1, column=0, sticky="ew", pady=10)
        rows2 = [
            ("Độ tin cậy tối thiểu:", ttk.Spinbox(det, from_=0.05, to=0.95, increment=0.05,
                                                  textvariable=self.var_conf, width=8),
             "Cao hơn = ít vật thể nhưng chính xác hơn (mặc định 0.25)."),
            ("Kích thước ảnh YOLO:", ttk.Combobox(det, textvariable=self.var_imgsz,
                                                  values=[480, 640, 800, 1024], width=8),
             "640 cân bằng; 1024 bắt vật thể nhỏ tốt hơn nhưng chậm ~2.5x."),
        ]
        for frame, items in ((perf, rows), (det, rows2)):
            for i, (label, widget, hint) in enumerate(items):
                ttk.Label(frame, text=label).grid(row=i, column=0, sticky="w", pady=3)
                widget.grid(row=i, column=1, sticky="w", padx=6)
                ttk.Label(frame, text=hint, style="Hint.TLabel").grid(row=i, column=2, sticky="w")
        bf = ttk.Frame(f)
        bf.grid(row=2, column=0, sticky="w")
        ttk.Button(bf, text="Lưu cài đặt", command=lambda: (self._save_settings(), self.log("Đã lưu cài đặt."))
                   ).pack(side="left")
        ttk.Button(bf, text="Mở thư mục dữ liệu", command=lambda: self._open_path(paths.data_dir())
                   ).pack(side="left", padx=6)
        ttk.Button(bf, text="Khôi phục mặc định", command=self.on_reset).pack(side="left")
        return f

    def _tab_maintenance(self, parent) -> ttk.Frame:
        f = ttk.Frame(parent, padding=12)
        ttk.Label(f, text="Index tự sửa lỗi nhất quán mỗi khi cập nhật. Các công cụ dưới đây dành cho "
                          "index cũ bị lỗi (ví dụ ảnh mới không tìm ra được).",
                  style="Hint.TLabel", wraplength=760).grid(row=0, column=0, columnspan=3, sticky="w")
        items = [
            ("Kiểm tra nhanh", "Đếm vector/metadata, phát hiện lệch.", lambda: self.run_doctor("check")),
            ("Sửa index", "Sao lưu rồi sửa lệch, dòng hỏng, trùng lặp, thông tin ổ đĩa.",
             lambda: self.run_doctor("repair")),
            ("Kiểm tra sâu & sửa", "Tính lại vài ảnh mẫu để phát hiện index lệch nội dung (mất vài phút).",
             lambda: self.run_doctor("verify")),
        ]
        for i, (text, hint, cmd) in enumerate(items, start=1):
            ttk.Button(f, text=text, command=cmd, width=22).grid(row=i, column=0, sticky="w", pady=4)
            ttk.Label(f, text=hint, style="Hint.TLabel").grid(row=i, column=1, sticky="w", padx=8)
        ttk.Checkbutton(f, text="Khi sửa: gỡ ảnh không còn tồn tại (chỉ khi ổ đĩa đang truy cập được)",
                        variable=self.var_prune_repair).grid(row=4, column=0, columnspan=2, sticky="w", pady=6)
        ttk.Button(f, text="Mở thư mục index", command=lambda: self._open_path(Path(self.var_index.get()))
                   ).grid(row=5, column=0, sticky="w", pady=6)
        return f

    # ------------------------------------------------------------------ roots
    def _refresh_recent_menu(self) -> None:
        menu = tk.Menu(self.recent_btn, tearoff=False)
        recent = self.cfg.recent_scan_paths
        for p in recent:
            menu.add_command(label=p, command=lambda p=p: self._add_root(p))
        if not recent:
            menu.add_command(label="(trống)", state="disabled")
        self.recent_btn["menu"] = menu

    def _add_root(self, d: str) -> None:
        d = os.path.normpath(d)
        if d not in self.roots.get(0, "end"):
            self.roots.insert("end", d)
        self.cfg.add_recent_scan_path(d)
        self._refresh_recent_menu()
        self._save_settings()

    def on_add_root(self) -> None:
        d = filedialog.askdirectory(title="Chọn thư mục ảnh", mustexist=True)
        if d:
            self._add_root(d)

    def on_remove_root(self) -> None:
        for i in reversed(self.roots.curselection()):
            self.roots.delete(i)
        self._save_settings()

    def on_pick_index(self) -> None:
        d = filedialog.askdirectory(title="Chọn thư mục lưu index")
        if d:
            d = os.path.normpath(d)
            if not self._writable(Path(d)):
                messagebox.showerror("Không ghi được", f"Tài khoản hiện tại không có quyền ghi vào:\n{d}\n\n"
                                     "Hãy chọn thư mục trong Documents / Desktop / ổ D:.")
                return
            self.var_index.set(d)
            self.cfg.add_recent_index_dir(d)
            self._save_settings()

    @staticmethod
    def _writable(d: Path) -> bool:
        try:
            d.mkdir(parents=True, exist_ok=True)
            t = d / ".imagefinder_write_test"
            t.write_text("ok", encoding="ascii")
            t.unlink()
            return True
        except OSError:
            return False

    def on_reset(self) -> None:
        if messagebox.askyesno("Khôi phục mặc định", "Đưa các cài đặt về mặc định? "
                               "(Danh sách thư mục ảnh và index không bị xoá)"):
            roots, idx = self.cfg.image_roots, self.cfg.index_directory
            self.cfg.reset_to_defaults()
            self.cfg.image_roots, self.cfg.index_directory = roots, idx
            self.cfg.save()
            self._init_vars_from_cfg()

    def _init_vars_from_cfg(self) -> None:
        c = self.cfg
        self.var_device.set(c.device)
        self.var_batch.set(c.batch_size)
        self.var_workers.set(c.workers)
        self.var_conf.set(c.det_conf)
        self.var_imgsz.set(c.det_imgsz)
        self.var_topk.set(c.topk)
        self.var_port.set(c.port)

    # ------------------------------------------------------------------ index
    def start_index(self) -> None:
        if self.index_job and self.index_job.running:
            self.show_window()
            return
        roots = list(self.roots.get(0, "end"))
        if not roots:
            self.show_window()
            self.nb.select(0)
            messagebox.showinfo("Chưa có thư mục ảnh", "Hãy bấm “Thêm thư mục…” để chọn thư mục chứa ảnh.")
            return
        out = self.var_index.get().strip() or str(paths.default_index_dir())
        if not self._writable(Path(out)):
            messagebox.showerror("Không ghi được", f"Không có quyền ghi vào thư mục index:\n{out}")
            return
        self._save_settings()
        c = self.cfg
        args: List[str] = []
        for r in roots:
            args += ["--root", r]
        args += ["--out", out, "--mode", c.scan_mode, "--batch-size", str(c.batch_size),
                 "--device", c.device, "--workers", str(c.workers), "--det-conf", str(c.det_conf),
                 "--det-iou", str(c.det_iou), "--det-imgsz", str(c.det_imgsz),
                 "--min-box-ratio", str(c.min_box_ratio),
                 "--clip-model", c.clip_model, "--clip-pretrained", c.clip_pretrained]
        if not self.var_prune.get():
            args.append("--no-prune")
        try:
            proc = spawn("index", args, stdin=True)
        except OSError as e:
            messagebox.showerror("Lỗi", f"Không chạy được indexer: {e}")
            return
        self.log(f"▶ Bắt đầu cập nhật index ({MODE_LABELS.get(c.scan_mode)}) → {out}")
        self.progress.configure(mode="indeterminate", value=0)
        self.progress.start(15)
        self.var_progress_text.set("Đang quét thư mục…")
        self.btn_index.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.var_status.set("Đang cập nhật index…")
        self.index_job = Job("index", proc, lambda l: self.post(lambda: self._on_index_line(l)),
                             lambda rc: self.post(lambda: self._on_index_exit(rc)))

    def _on_index_line(self, line: str) -> None:
        if not line.startswith("@@"):
            self._append_log(line)
            return
        parts = line[2:].split()
        ev, args = parts[0], parts[1:]
        if ev == "PHASE":
            text = {"scan": "Đang quét thư mục…", "load_model": "Đang nạp model…",
                    "index": "Đang xử lý ảnh…"}.get(args[0] if args else "", "")
            self.var_progress_text.set(text)
        elif ev == "TOTAL":
            total = int(args[0])
            self.progress.stop()
            self.progress.configure(mode="determinate", maximum=max(total, 1), value=0)
            self.var_progress_text.set(f"0 / {total}")
        elif ev == "PROGRESS" and len(args) >= 2:
            done, total = int(args[0]), int(args[1])
            rate = args[2] if len(args) > 2 else "?"
            eta = int(args[3]) if len(args) > 3 else -1
            self.progress.configure(value=done, maximum=max(total, 1))
            self.var_progress_text.set(f"{done} / {total} · {rate} ảnh/s · còn {_fmt_eta(eta)}")
        elif ev == "DONE":
            self.var_progress_text.set("✔ Hoàn tất")
        elif ev == "STOPPED":
            self.var_progress_text.set("Đã dừng — phần đã xử lý được lưu")
        elif ev == "FAILED":
            self.var_progress_text.set("✖ Lỗi — xem nhật ký")

    def _on_index_exit(self, rc: int) -> None:
        self.progress.stop()
        if self.progress["mode"] == "indeterminate":
            self.progress.configure(mode="determinate", value=0)
        self.btn_index.configure(state="normal")
        self.btn_stop.configure(state="disabled")
        self.index_job = None
        if rc == 0:
            self.var_status.set("Index đã cập nhật")
            self.log("✔ Indexer kết thúc.")
            if self.state() == "withdrawn":
                self.tray.notify("Đã cập nhật index xong.")
        else:
            self.var_status.set(f"Indexer lỗi (mã {rc})")
            self.log(f"✖ Indexer kết thúc với mã {rc}. Xem nhật ký phía trên.")
            if self.state() != "withdrawn":
                messagebox.showerror("Indexer lỗi", f"Indexer kết thúc với mã lỗi {rc}.\nXem chi tiết ở phần Nhật ký.")
            else:
                self.tray.notify(f"Cập nhật index lỗi (mã {rc}).")

    def stop_index(self, wait: bool = False) -> None:
        job = self.index_job
        if not job or not job.running:
            return
        self.log("■ Đang dừng — lưu phần đã xử lý…")
        self.btn_stop.configure(state="disabled")
        job.send("STOP")

        def killer():
            deadline = time.time() + 60
            while job.running and time.time() < deadline:
                time.sleep(0.2)
            if job.running:
                terminate_tree(job.proc)

        t = threading.Thread(target=killer, daemon=True)
        t.start()
        if wait:
            t.join(65)

    # ------------------------------------------------------------------ web
    def start_web(self, open_browser: Optional[bool] = None) -> None:
        if self.web_job and self.web_job.running:
            if open_browser:
                self.open_search()
            return
        idx = Path(self.var_index.get().strip() or paths.default_index_dir())
        if not ((idx / "global" / "index.faiss").exists() or (idx / "objects" / "index.faiss").exists()):
            if not self.autostarted:
                messagebox.showinfo("Chưa có index", "Chưa có index. Hãy thêm thư mục ảnh và bấm "
                                    "“Cập nhật index” trước.")
                self.nb.select(0)
            else:
                self.log("Chưa có index — bỏ qua bật Web tìm kiếm.")
            return
        self._save_settings()
        port = find_free_port(self.cfg.port)
        if port is None:
            messagebox.showerror("Lỗi", f"Không tìm được cổng trống từ {self.cfg.port}.")
            return
        self._open_browser_when_ready = self.var_open_browser.get() if open_browser is None else open_browser
        args = ["--index", str(idx), "--port", str(port), "--topk", str(self.cfg.topk),
                "--device", self.cfg.device]
        try:
            proc = spawn("search", args)
        except OSError as e:
            messagebox.showerror("Lỗi", f"Không chạy được Web tìm kiếm: {e}")
            return
        self.web_url = None
        self.var_web.set("Web tìm kiếm: đang khởi động…")
        self.btn_web.configure(state="disabled")
        self.btn_web_stop.configure(state="normal")
        self.log(f"▶ Khởi động Web tìm kiếm (cổng {port})…")
        self.web_job = Job("web", proc, lambda l: self.post(lambda: self._on_web_line(l)),
                           lambda rc: self.post(lambda: self._on_web_exit(rc)))

    def _on_web_line(self, line: str) -> None:
        if line.startswith("@@READY"):
            self.web_url = line.split()[1]
            self.var_web.set(f"Web tìm kiếm: {self.web_url}")
            self.log(f"✔ Web tìm kiếm sẵn sàng: {self.web_url}")
            if self._open_browser_when_ready:
                self._open_browser_when_ready = False
                webbrowser.open(self.web_url)
        elif not line.startswith("@@"):
            self._append_log("[web] " + line)

    def _on_web_exit(self, rc: int) -> None:
        self.web_job = None
        self.web_url = None
        self.var_web.set("Web tìm kiếm: đang tắt")
        self.btn_web.configure(state="normal")
        self.btn_web_stop.configure(state="disabled")
        if rc not in (0, 1, -15, 15) and not self._quitting:
            self.log(f"✖ Web tìm kiếm dừng với mã {rc}.")

    def stop_web(self) -> None:
        if self.web_job:
            terminate_tree(self.web_job.proc)

    def open_search(self) -> None:
        if self.web_url:
            webbrowser.open(self.web_url)
        else:
            self.start_web(open_browser=True)

    # ------------------------------------------------------------------ doctor
    def run_doctor(self, action: str) -> None:
        if self.doctor_job and self.doctor_job.running:
            return
        if self.index_job and self.index_job.running and action != "check":
            messagebox.showwarning("Đang index", "Hãy dừng việc cập nhật index trước.")
            return
        idx = self.var_index.get().strip()
        if not idx or not Path(idx).exists():
            messagebox.showwarning("Chưa có index", "Thư mục index chưa tồn tại.")
            return
        args = [action, "--index", idx]
        if action == "repair" and self.var_prune_repair.get():
            args.append("--prune-missing")
        if action == "verify":
            if not messagebox.askyesno("Kiểm tra sâu", "Kiểm tra sâu sẽ nạp model và tính lại vài chục ảnh.\n"
                                       "Nếu phát hiện lệch sẽ sao lưu rồi cắt phần lệch (ảnh đó được index "
                                       "lại ở lần cập nhật sau).\n\nTiếp tục?"):
                return
            args += ["--fix", "--device", self.cfg.device]
        try:
            proc = spawn("doctor", args)
        except OSError as e:
            messagebox.showerror("Lỗi", str(e))
            return
        self.log(f"▶ Bảo trì: {action}")
        self.var_status.set("Đang bảo trì index…")
        self.doctor_job = Job("doctor", proc,
                              lambda l: self.post(lambda: None if l.startswith("@@") else self._append_log(l)),
                              lambda rc: self.post(lambda: self._on_doctor_exit(action, rc)))

    def _on_doctor_exit(self, action: str, rc: int) -> None:
        self.doctor_job = None
        self.var_status.set("Sẵn sàng")
        if action == "check":
            self.log("✔ Index nhất quán." if rc == 0 else "⚠ Index có vấn đề — dùng “Sửa index”.")
        else:
            self.log("✔ Bảo trì xong." if rc == 0 else f"✖ Bảo trì lỗi (mã {rc}).")

    # ------------------------------------------------------------------ autostart
    def _refresh_autostart_ui(self) -> None:
        if os.name != "nt":
            self.chk_autostart.configure(state="disabled")
            self.lbl_autostart.configure(text="Chỉ hỗ trợ trên Windows.")
            self._set_startup_checks(False)
            return
        try:
            st = autostart.status()
        except OSError as e:
            self.lbl_autostart.configure(text=f"Không đọc được trạng thái: {e}")
            return
        self.var_autostart.set(st.effective)
        if st.enabled and st.disabled_by_user:
            text = "⚠ Đang bị tắt trong Task Manager / Settings › Startup apps. Tích chọn để bật lại."
        elif st.enabled and not st.points_here:
            text = "⚠ Mục khởi động đang trỏ tới bản cài khác. Tích lại để trỏ về bản này."
        elif st.enabled:
            text = "✔ Đang bật" + (" (registry của user)" if st.method == "registry" else " (thư mục Startup)")
        else:
            text = "Đang tắt."
        self.lbl_autostart.configure(text=text)
        self._set_startup_checks(st.effective)

    def _set_startup_checks(self, on: bool) -> None:
        for c in self._startup_checks:
            c.configure(state="normal" if on else "disabled")

    def on_toggle_autostart(self) -> None:
        want = self.var_autostart.get()
        try:
            if want:
                autostart.enable()
                self.log("✔ Đã bật khởi động cùng Windows.")
            else:
                autostart.disable()
                self.log("Đã tắt khởi động cùng Windows.")
        except OSError as e:
            messagebox.showerror("Không thay đổi được", str(e))
        self._save_settings()
        self._refresh_autostart_ui()

    def _on_autostart(self) -> None:
        c = self.cfg
        if c.get_startup("start_minimized") and self.tray.available:
            self.withdraw()
        if c.get_startup("start_search_server"):
            self.after(4000, lambda: self.start_web(open_browser=False))
        if c.get_startup("auto_index_on_start") and c.image_roots:
            self.after(60000, self.start_index)

    def _first_run_hint(self) -> None:
        self.log("Chào bạn! Bước 1: “Thêm thư mục…” chứa ảnh. Bước 2: “Cập nhật index”. "
                 "Bước 3: “Mở trang tìm kiếm”.")

    # ------------------------------------------------------------------ window
    def show_window(self) -> None:
        self.deiconify()
        self.state("normal")
        self.lift()
        self.focus_force()
        self.attributes("-topmost", True)
        self.after(200, lambda: self.attributes("-topmost", False))

    def _open_path(self, p: Path) -> None:
        try:
            p.mkdir(parents=True, exist_ok=True)
            if os.name == "nt":
                os.startfile(str(p))  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["xdg-open", str(p)])
        except OSError as e:
            messagebox.showerror("Lỗi", str(e))

    def _open_uri(self, uri: str) -> None:
        try:
            os.startfile(uri)  # type: ignore[attr-defined]
        except OSError as e:
            messagebox.showerror("Lỗi", str(e))

    def on_close(self) -> None:
        self._save_settings()
        if self.var_tray.get() and self.tray.available:
            self.withdraw()
            if not getattr(self, "_tray_hinted", False):
                self._tray_hinted = True
                self.tray.notify("Image Finder vẫn chạy dưới khay hệ thống. Chuột phải vào biểu tượng để thoát.")
            return
        self.quit_app()

    def quit_app(self) -> None:
        busy = self.index_job and self.index_job.running
        if busy:
            self.show_window()
            if not messagebox.askyesno("Thoát", "Đang cập nhật index. Dừng (lưu phần đã làm) và thoát?"):
                return
        self._save_settings()
        self._quitting = True
        self.var_status.set("Đang thoát…")
        self.update_idletasks()
        if busy:
            self.stop_index(wait=True)
        for job in (self.web_job, self.doctor_job):
            if job:
                terminate_tree(job.proc, timeout=3)
        self.tray.stop()
        self.destroy()


def main(argv: Optional[List[str]] = None) -> int:
    paths.fix_console_encoding()
    argv = list(sys.argv[1:] if argv is None else argv)
    auto = autostart.is_autostart_launch(argv)
    inst = SingleInstance()
    if not inst.acquire():
        if not auto:
            inst.signal_existing()
        return 0
    _enable_dpi_awareness()
    try:
        app = App(autostarted=auto)
    except tk.TclError as e:
        print(f"Không mở được giao diện: {e}", file=sys.stderr)
        return 1
    inst.listen(lambda: app.post(app.show_window))
    try:
        app.mainloop()
    finally:
        inst.release()
    return 0
