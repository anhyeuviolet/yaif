"""Giao diện launcher (Tkinter) — thay launcher_gui.py / launcher_gui_safe.py /
launcher_debug.py.

* Không dùng thao tác Windows cần quyền cao; không tạo venv / pip install lúc chạy.
* Mọi cập nhật giao diện từ luồng nền đi qua hàng đợi (Tkinter không thread-safe —
  bản cũ gọi messagebox từ thread nền, có thể treo/crash).
* Tab "Khởi động": bật/tắt chạy cùng Windows (HKCU, không cần Admin), chạy thu nhỏ
  xuống khay, tự bật Web tìm kiếm, tự cập nhật index.
* Thêm ổ mạng SMB (mật khẩu lưu trong Credential Manager của user, tự kết nối lại
  khi khởi động), thư mục OneDrive / Google Drive / Dropbox, nhập dữ liệu bản
  portable cũ.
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
from typing import Callable, Dict, List, Optional, Tuple

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from . import APP_DISPLAY_NAME, __version__, autostart, cloud, netdrive, paths
from .config import Config
from .winutil import SingleInstance, find_free_port, spawn, terminate_tree

MODE_LABELS = {
    "both": "Cả hai (khuyên dùng)",
    "global": "Chỉ toàn ảnh (nhanh)",
    "object": "Chỉ vật thể (YOLO)",
}


def root_display(value: str) -> str:
    """Chuỗi hiển thị trong danh sách thư mục ảnh.

    Thư mục thường giữ nguyên; root đám mây ``gdrive://a@b.com/<id>#My Drive › Ảnh``
    -> ``☁ Google Drive · a@b.com › My Drive › Ảnh``. Giá trị lưu vẫn là URI gốc.
    """
    s = str(value or "")
    if not cloud.is_cloud(s):
        return s
    try:
        u = cloud.CloudURI.parse(s)
    except ValueError:
        return s
    label = cloud.root_label(s) or u.root_ref or "?"
    return f"☁ {cloud.PROVIDER_LABELS.get(u.scheme, u.scheme)} · {u.account} › {label}"


def cloud_account_of(value: str) -> Optional[Tuple[str, str]]:
    """(scheme, account) của một root đám mây; None nếu là thư mục thường."""
    if not cloud.is_cloud(value):
        return None
    try:
        u = cloud.CloudURI.parse(value)
    except ValueError:
        return None
    return u.scheme, u.account.lower()


def same_root(a: str, b: str) -> bool:
    """So khớp root (bỏ phần ``#tên hiển thị`` của root đám mây)."""
    if cloud.is_cloud(a) or cloud.is_cloud(b):
        return cloud.strip_label(a) == cloud.strip_label(b)
    return a == b


def nested_cloud_root(new: str, existing: List[str]) -> Optional[Tuple[str, bool]]:
    """Root đám mây đã thêm (cùng tài khoản) lồng với ``new`` theo nhãn đường dẫn
    (``A › B`` nằm trong ``A``): ``(root đó, new_nằm_trong_nó)``; không có -> None."""
    acct = cloud_account_of(new)
    segs = cloud.root_label(new).split(" › ")
    if acct is None or not segs[0]:
        return None
    for old in existing:
        if cloud_account_of(old) != acct or same_root(old, new):
            continue
        o = cloud.root_label(old).split(" › ")
        if not o[0] or len(o) == len(segs):
            continue
        n = min(len(o), len(segs))
        if o[:n] == segs[:n]:
            return old, len(o) < len(segs)
    return None


def _provider_class(scheme: str):
    """Lớp Provider của dịch vụ (import muộn — module có thể chưa có)."""
    if scheme == "gdrive":
        from .cloud.gdrive import GoogleDriveProvider
        return GoogleDriveProvider
    if scheme == "onedrive":
        from .cloud.onedrive import OneDriveProvider
        return OneDriveProvider
    raise ValueError(scheme)


GOOGLE_CONSOLE_URL = "https://console.cloud.google.com/apis/credentials"
ENTRA_CONSOLE_URL = "https://entra.microsoft.com/#view/Microsoft_AAD_RegisteredApps/ApplicationsListBlade"

GOOGLE_SETUP_TEXT = (
    "Để đọc ảnh trực tiếp từ Google Drive (không cần cài Google Drive cho máy tính), "
    "bạn cần tự tạo một OAuth client miễn phí trong Google Cloud Console:\n\n"
    "1. Mở Google Cloud Console, tạo (hoặc chọn) một project.\n"
    "2. APIs & Services › Library: bật “Google Drive API”.\n"
    "3. OAuth consent screen: User type “External”, thêm scope "
    "…/auth/drive.readonly, thêm email của bạn vào “Test users”.\n"
    "4. Credentials › Create credentials › OAuth client ID › Application type "
    "“Desktop app” › Create › Download JSON (file client_secret_….json).\n"
    "5. Bấm “Chọn file client_secret….json…” bên dưới.\n\n"
    "Lưu ý:\n"
    "• Ở chế độ “Testing”, Google cho token hết hạn sau 7 ngày (phải đăng nhập lại). "
    "Nên chuyển Publishing status sang “In production” (không cần xác minh khi chỉ "
    "mình bạn dùng).\n"
    "• Ứng dụng chưa xác minh sẽ hiện cảnh báo “Google hasn't verified this app” — "
    "bấm Advanced › Go to … (unsafe) để tiếp tục. Ứng dụng chỉ xin quyền ĐỌC Drive."
)

MICROSOFT_SETUP_TEXT = (
    "Để đọc ảnh trực tiếp từ OneDrive (không cần cài OneDrive / không cần đồng bộ), "
    "bạn cần đăng ký một ứng dụng (miễn phí) trong Microsoft Entra admin center:\n\n"
    "1. App registrations › New registration. Supported account types: “Accounts in any "
    "organizational directory and personal Microsoft accounts”.\n"
    "2. Redirect URI: platform “Mobile and desktop applications”, nhập http://localhost\n"
    "3. Authentication › Allow public client flows = Yes › Save.\n"
    "4. API permissions › Add › Microsoft Graph › Delegated: Files.Read, User.Read, "
    "offline_access.\n"
    "5. Chép “Application (client) ID” ở trang Overview vào ô bên dưới.\n\n"
    "Tenant: để “common” (cả tài khoản cá nhân và công ty/trường học); hoặc nhập "
    "“consumers” / “organizations” / ID tenant của công ty."
)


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


def _index_mentions_drive(index_root: Path, letter: str) -> bool:
    """Index có bản ghi nào trên ổ letter ('Z:') không — quét nhanh file JSONL."""
    import re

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


class NetworkDialog(tk.Toplevel):
    """Thêm share SMB: \\\\server\\share (hoặc chọn từ ổ đã map), tài khoản tuỳ chọn."""

    def __init__(self, app: "App"):
        super().__init__(app)
        self.app = app
        self.title("Thêm ổ mạng (SMB / NAS)")
        self.transient(app)
        self.resizable(False, False)
        self.var_share = tk.StringVar()
        self.var_user = tk.StringVar()
        self.var_pass = tk.StringVar()
        self.var_save = tk.BooleanVar(value=True)
        self.var_msg = tk.StringVar()

        f = ttk.Frame(self, padding=14)
        f.pack(fill="both", expand=True)
        f.columnconfigure(1, weight=1)
        ttk.Label(f, text="Đường dẫn share:").grid(row=0, column=0, sticky="w")
        mapped = [f"{letter}  →  {remote}" for letter, remote in netdrive.mapped_drives()]
        self.cb = ttk.Combobox(f, textvariable=self.var_share, values=mapped, width=46)
        self.cb.grid(row=0, column=1, sticky="ew", padx=6)
        self.cb.bind("<<ComboboxSelected>>", self._on_pick_mapped)
        ttk.Label(f, text="Ví dụ: \\\\nas\\photos hoặc \\\\192.168.1.10\\Anh"
                          + ("  (danh sách: ổ đã map)" if mapped else ""),
                  style="Hint.TLabel").grid(row=1, column=1, sticky="w", padx=6)
        ttk.Label(f, text="Tên đăng nhập:").grid(row=2, column=0, sticky="w", pady=(10, 0))
        ttk.Entry(f, textvariable=self.var_user).grid(row=2, column=1, sticky="ew", padx=6, pady=(10, 0))
        ttk.Label(f, text="Mật khẩu:").grid(row=3, column=0, sticky="w", pady=4)
        ttk.Entry(f, textvariable=self.var_pass, show="•").grid(row=3, column=1, sticky="ew", padx=6, pady=4)
        ttk.Label(f, text="Để trống nếu share không cần mật khẩu hoặc Windows đã lưu sẵn.",
                  style="Hint.TLabel").grid(row=4, column=1, sticky="w", padx=6)
        ttk.Checkbutton(f, text="Lưu mật khẩu vào Windows Credential Manager (tự kết nối lại khi khởi động)",
                        variable=self.var_save).grid(row=5, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Label(f, textvariable=self.var_msg, foreground="#b00", wraplength=460).grid(
            row=6, column=0, columnspan=2, sticky="w", pady=(8, 0))
        bf = ttk.Frame(f)
        bf.grid(row=7, column=0, columnspan=2, sticky="e", pady=(10, 0))
        self.btn_ok = ttk.Button(bf, text="Kết nối & thêm", command=self._on_ok)
        self.btn_ok.pack(side="left", padx=6)
        ttk.Button(bf, text="Huỷ", command=self.destroy).pack(side="left")
        self.bind("<Return>", lambda _e: self._on_ok())
        self.bind("<Escape>", lambda _e: self.destroy())
        self.grab_set()
        self.cb.focus_set()

    def _on_pick_mapped(self, _e=None) -> None:
        v = self.var_share.get()
        if "→" in v:
            self.var_share.set(v.split("→", 1)[1].strip())

    def _on_ok(self) -> None:
        raw = self.var_share.get()
        if "→" in raw:
            raw = raw.split("→", 1)[1]
        folder = netdrive.normalize_share(raw)
        if not netdrive.valid_share(folder):
            self.var_msg.set("Nhập đường dẫn dạng \\\\server\\share.")
            return
        share = netdrive.share_root(folder) or folder
        user, pwd, save = self.var_user.get().strip(), self.var_pass.get(), self.var_save.get()
        self.btn_ok.configure(state="disabled")
        self.var_msg.set("Đang kết nối…")

        def work():
            try:
                netdrive.connect(share, user or None, pwd or None)
                if save and user:
                    netdrive.save_credential(netdrive.server_of(share), user, pwd)
                if not os.path.isdir(folder + "\\"):
                    raise OSError(f"Đã kết nối nhưng không mở được thư mục {folder}")
            except OSError as e:
                msg = str(e)
                self.app.post(lambda: self._failed(msg))
                return
            self.app.post(lambda: self._done(share, folder))

        threading.Thread(target=work, daemon=True).start()

    def _failed(self, msg: str) -> None:
        if self.winfo_exists():
            self.var_msg.set(msg)
            self.btn_ok.configure(state="normal")

    def _done(self, share: str, folder: str) -> None:
        if self.winfo_exists():
            self.destroy()
        self.app._network_connected(share, folder)


class ImportDialog(tk.Toplevel):
    """Xem trước bản portable cũ, chọn dùng tại chỗ hay sao chép."""

    def __init__(self, app: "App", info):
        from .legacy import fmt_size, free_space, model_warnings

        super().__init__(app)
        self.app = app
        self.info = info
        self.cancelled = threading.Event()
        self.title("Nhập dữ liệu từ bản portable cũ")
        self.transient(app)
        self.minsize(560, 380)

        f = ttk.Frame(self, padding=14)
        f.pack(fill="both", expand=True)
        f.columnconfigure(0, weight=1)
        f.rowconfigure(0, weight=1)
        txt = tk.Text(f, height=14, wrap="word", font=("Consolas", 9))
        txt.insert("1.0", info.summary())
        warns = model_warnings(info, app.cfg.clip_model, app.cfg.clip_pretrained)
        if warns:
            txt.insert("end", "\n\n⚠ " + "\n⚠ ".join(warns))
        txt.configure(state="disabled")
        txt.grid(row=0, column=0, sticky="nsew")

        self.var_mode = tk.StringVar(value="inplace")
        self.var_settings = tk.BooleanVar(value=True)
        opt = ttk.LabelFrame(f, text="Cách dùng index cũ", padding=8)
        opt.grid(row=1, column=0, sticky="ew", pady=8)
        dst = paths.default_index_dir()
        free = free_space(dst)
        ttk.Radiobutton(opt, text=f"Dùng tại chỗ — trỏ tới {info.index_dir}", value="inplace",
                        variable=self.var_mode).grid(row=0, column=0, sticky="w")
        ttk.Radiobutton(opt, text=f"Sao chép sang {dst}  (cần {fmt_size(info.size_bytes)}"
                                  + (f", còn trống {fmt_size(free)})" if free is not None else ")"),
                        value="copy", variable=self.var_mode).grid(row=1, column=0, sticky="w")
        ttk.Checkbutton(opt, text="Nhập cả danh sách thư mục ảnh và cài đặt (YOLO, thiết bị, batch…)",
                        variable=self.var_settings).grid(row=2, column=0, sticky="w", pady=(6, 0))
        if not info.has_index:
            self.var_mode.set("inplace")
            for w in opt.winfo_children()[:2]:
                w.configure(state="disabled")

        self.progress = ttk.Progressbar(f, mode="determinate", maximum=100)
        self.progress.grid(row=2, column=0, sticky="ew")
        self.var_msg = tk.StringVar()
        ttk.Label(f, textvariable=self.var_msg, wraplength=540).grid(row=3, column=0, sticky="w", pady=4)
        bf = ttk.Frame(f)
        bf.grid(row=4, column=0, sticky="e")
        self.btn_ok = ttk.Button(bf, text="Nhập", command=self._on_ok)
        self.btn_ok.pack(side="left", padx=6)
        ttk.Button(bf, text="Huỷ", command=self._on_cancel).pack(side="left")
        self.protocol("WM_DELETE_WINDOW", self._on_cancel)
        self.grab_set()

    def _on_ok(self) -> None:
        self.btn_ok.configure(state="disabled")
        self.var_msg.set("Đang nhập…")
        self.app._run_import(self.info, self.var_mode.get() == "copy", self.var_settings.get(), self)

    def _on_cancel(self) -> None:
        if str(self.btn_ok["state"]) == "disabled" and not self.cancelled.is_set():
            self.cancelled.set()  # đang chép -> dừng, dọn thư mục tạm
            self.var_msg.set("Đang huỷ…")
            return
        self.destroy()

    def set_progress(self, done: int, total: int) -> None:
        from .legacy import fmt_size

        if self.winfo_exists():
            self.progress.configure(maximum=max(total, 1), value=done)
            self.var_msg.set(f"Đang sao chép {fmt_size(done)} / {fmt_size(total)}")

    def failed(self, msg: str) -> None:
        if not self.winfo_exists():
            return
        if self.cancelled.is_set():
            self.destroy()
            return
        self.var_msg.set("✖ " + msg)
        self.btn_ok.configure(state="normal")


class CloudDialog(tk.Toplevel):
    """Kết nối Google Drive / OneDrive qua API: cấu hình OAuth client, đăng nhập,
    duyệt và chọn thư mục ảnh trên mây."""

    PLACEHOLDER = "…"

    def __init__(self, app: "App", scheme: str, provider_cls):
        super().__init__(app)
        self.app = app
        self.scheme = scheme
        self.cls = provider_cls
        self.label = cloud.PROVIDER_LABELS.get(scheme, scheme)
        self.title(f"Kết nối {self.label}")
        self.transient(app)
        self.minsize(620, 480)
        self.geometry("720x560")
        self.var_msg = tk.StringVar()
        self.var_account = tk.StringVar()
        self._login_cancel: Optional[threading.Event] = None
        self._gen = 0                       # tăng khi đổi tài khoản -> bỏ kết quả cũ
        self._prov = None
        self._nodes: Dict[str, Tuple[str, Tuple[str, ...]]] = {}  # iid -> (ref, các đoạn đường dẫn)
        self._loading: set = set()
        self._loaded: set = set()
        self.body = ttk.Frame(self, padding=14)
        self.body.pack(fill="both", expand=True)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.bind("<Escape>", lambda _e: self._on_close())
        if self._configured():
            self._show_main()
        else:
            self._show_setup()

    # ------------------------------------------------------------ chung
    def _configured(self) -> bool:
        try:
            return bool(self.cls.configured())
        except Exception:
            return False

    def _clear(self) -> None:
        for w in self.body.winfo_children():
            w.destroy()
        for i in range(8):
            self.body.rowconfigure(i, weight=0)
            self.body.columnconfigure(i, weight=0)

    def _alive(self) -> bool:
        try:
            return bool(self.winfo_exists())
        except tk.TclError:
            return False

    def _post(self, fn: Callable[[], None]) -> None:
        """Từ luồng nền: gọi fn trên luồng giao diện nếu cửa sổ còn mở."""
        self.app.post(lambda: fn() if self._alive() else None)

    def _on_close(self) -> None:
        if self._login_cancel is not None:
            self._login_cancel.set()
        self._gen += 1
        self.destroy()

    # ------------------------------------------------------------ cấu hình client
    def _show_setup(self) -> None:
        self._clear()
        f = self.body
        f.columnconfigure(0, weight=1)
        f.rowconfigure(1, weight=1)
        ttk.Label(f, text=f"Cấu hình {self.label} (một lần)", font=("Segoe UI", 11, "bold")).grid(
            row=0, column=0, sticky="w")
        txt = tk.Text(f, height=14, wrap="word", font=("Segoe UI", 9), relief="flat",
                      background=self.cget("background"))
        txt.insert("1.0", GOOGLE_SETUP_TEXT if self.scheme == "gdrive" else MICROSOFT_SETUP_TEXT)
        txt.configure(state="disabled")
        txt.grid(row=1, column=0, sticky="nsew", pady=(6, 6))
        bf = ttk.Frame(f)
        bf.grid(row=3, column=0, sticky="ew", pady=(6, 0))
        if self.scheme == "gdrive":
            ttk.Button(bf, text="Mở Google Cloud Console",
                       command=lambda: webbrowser.open(GOOGLE_CONSOLE_URL)).pack(side="left")
            ttk.Button(bf, text="Chọn file client_secret….json…", command=self._pick_google_json).pack(
                side="left", padx=6)
        else:
            form = ttk.Frame(f)
            form.grid(row=2, column=0, sticky="ew")
            form.columnconfigure(1, weight=1)
            self.var_ms_id = tk.StringVar(value=self._cfg_get("microsoft_client_id", ""))
            self.var_ms_tenant = tk.StringVar(value=self._cfg_get("microsoft_tenant", "") or "common")
            ttk.Label(form, text="Application (client) ID:").grid(row=0, column=0, sticky="w")
            ent = ttk.Entry(form, textvariable=self.var_ms_id)
            ent.grid(row=0, column=1, sticky="ew", padx=6)
            ttk.Label(form, text="Tenant:").grid(row=1, column=0, sticky="w", pady=4)
            ttk.Entry(form, textvariable=self.var_ms_tenant, width=24).grid(row=1, column=1, sticky="w",
                                                                            padx=6, pady=4)
            ttk.Button(bf, text="Mở Microsoft Entra admin center",
                       command=lambda: webbrowser.open(ENTRA_CONSOLE_URL)).pack(side="left")
            ttk.Button(bf, text="Lưu", command=self._save_microsoft).pack(side="left", padx=6)
            ent.focus_set()
        if self._configured():
            ttk.Button(bf, text="Quay lại", command=self._show_main).pack(side="right")
        else:
            ttk.Button(bf, text="Đóng", command=self._on_close).pack(side="right")
        ttk.Label(f, textvariable=self.var_msg, foreground="#b00", wraplength=660).grid(
            row=4, column=0, sticky="w", pady=(6, 0))

    def _cfg_get(self, key: str, default: str = "") -> str:
        getter = getattr(self.app.cfg, "get_cloud", None)
        if getter is None:
            return default
        try:
            v = getter(key)
        except Exception:
            return default
        return default if v is None else str(v)

    def _store_client(self, values: Dict[str, str], fallback: Callable[[], None]) -> None:
        """Ghi client vào cấu hình. Dùng self.app.cfg (để _save_settings sau này không ghi
        đè mất); Config cũ chưa có set_cloud -> hàm của cloud.clients rồi nạp lại file."""
        c = self.app.cfg
        if hasattr(c, "set_cloud"):
            for k, v in values.items():
                c.set_cloud(k, v)
            if not c.save():
                raise OSError(f"Không ghi được cấu hình vào {c.path}")
        else:
            fallback()
            c.load()

    def _pick_google_json(self) -> None:
        path = filedialog.askopenfilename(
            parent=self, title="Chọn file client_secret….json tải từ Google Cloud Console",
            filetypes=[("JSON", "*.json"), ("Tất cả", "*.*")])
        if not path:
            return
        try:
            from .cloud import clients
            cid, secret = clients.parse_google_client_json(path)
            self._store_client({"google_client_id": cid, "google_client_secret": secret},
                               lambda: clients.save_google_client(cid, secret))
        except ValueError as e:
            messagebox.showerror("File không hợp lệ", f"Không đọc được OAuth client từ file:\n{e}\n\n"
                                 "Hãy tải file JSON của client loại “Desktop app”.", parent=self)
            return
        except Exception as e:
            messagebox.showerror("Lỗi", str(e), parent=self)
            return
        self.app.log(f"✔ Đã lưu OAuth client cho {self.label}.")
        self._show_main()

    def _save_microsoft(self) -> None:
        import re

        cid = self.var_ms_id.get().strip()
        tenant = self.var_ms_tenant.get().strip() or "common"
        if not re.fullmatch(r"[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}", cid):
            self.var_msg.set("Application (client) ID có dạng xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx.")
            return
        try:
            from .cloud import clients
            self._store_client({"microsoft_client_id": cid, "microsoft_tenant": tenant},
                               lambda: clients.save_microsoft_client(cid, tenant))
        except Exception as e:
            messagebox.showerror("Lỗi", str(e), parent=self)
            return
        self.app.log(f"✔ Đã lưu cấu hình ứng dụng cho {self.label}.")
        self._show_main()

    # ------------------------------------------------------------ màn chính
    def _show_main(self) -> None:
        self._clear()
        self.var_msg.set("")
        f = self.body
        f.columnconfigure(0, weight=1)
        f.rowconfigure(2, weight=1)

        acc = ttk.Frame(f)
        acc.grid(row=0, column=0, sticky="ew")
        acc.columnconfigure(1, weight=1)
        ttk.Label(acc, text="Tài khoản:").grid(row=0, column=0, sticky="w")
        self.cb_account = ttk.Combobox(acc, textvariable=self.var_account, state="readonly", width=36)
        self.cb_account.grid(row=0, column=1, sticky="ew", padx=6)
        self.cb_account.bind("<<ComboboxSelected>>", lambda _e: self._load_roots())
        self.btn_login = ttk.Button(acc, text="Đăng nhập tài khoản khác…", command=self._on_login)
        self.btn_login.grid(row=0, column=2, padx=(0, 6))
        self.btn_logout = ttk.Button(acc, text="Đăng xuất", command=self._on_logout)
        self.btn_logout.grid(row=0, column=3)

        st = ttk.Frame(f)
        st.grid(row=1, column=0, sticky="ew", pady=(8, 4))
        st.columnconfigure(0, weight=1)
        ttk.Label(st, textvariable=self.var_msg, wraplength=560).grid(row=0, column=0, sticky="w")
        self.btn_cancel = ttk.Button(st, text="Huỷ", command=self._cancel_login)

        tf = ttk.Frame(f)
        tf.grid(row=2, column=0, sticky="nsew")
        tf.columnconfigure(0, weight=1)
        tf.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(tf, show="tree", selectmode="extended")
        sb = ttk.Scrollbar(tf, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<<TreeviewOpen>>", self._on_open_node)

        bf = ttk.Frame(f)
        bf.grid(row=3, column=0, sticky="ew", pady=(8, 0))
        self.btn_add = ttk.Button(bf, text="Thêm thư mục đã chọn", command=self._on_add, style="Big.TButton")
        self.btn_add.pack(side="left")
        ttk.Button(bf, text="Đóng", command=self._on_close).pack(side="right")
        ttk.Button(bf, text="Cấu hình ứng dụng…", command=self._show_setup).pack(side="right", padx=6)
        ttk.Label(f, text="Thư mục con được quét tự động. Ảnh được đọc thẳng qua API (chỉ quyền đọc), "
                          "không tải cả thư viện về máy.", style="Hint.TLabel", wraplength=660).grid(
            row=4, column=0, sticky="w", pady=(6, 0))
        self._refresh_accounts()

    def _accounts(self) -> List[str]:
        try:
            return list(self.cls.accounts())
        except Exception as e:
            self.app.log(f"⚠ Không đọc được danh sách tài khoản {self.label}: {e}")
            return []

    def _refresh_accounts(self, select: Optional[str] = None) -> None:
        accts = self._accounts()
        self.cb_account.configure(values=accts)
        cur = select or self.var_account.get()
        if cur not in accts:
            cur = accts[0] if accts else ""
        self.var_account.set(cur)
        self.btn_logout.configure(state="normal" if cur else "disabled")
        self.btn_login.configure(text="Đăng nhập tài khoản khác…" if accts else "Đăng nhập…")
        if cur:
            self._load_roots()
        else:
            self._reset_tree()
            self.var_msg.set(f"Chưa đăng nhập. Bấm “Đăng nhập…” để mở trình duyệt và đăng nhập {self.label}.")

    # ------------------------------------------------------------ đăng nhập
    def _set_busy_login(self, busy: bool) -> None:
        if not self._alive():
            return
        state = "disabled" if busy else "normal"
        self.btn_login.configure(state=state)
        self.cb_account.configure(state="disabled" if busy else "readonly")
        self.btn_logout.configure(state="disabled" if busy or not self.var_account.get() else "normal")
        if busy:
            self.btn_cancel.grid(row=0, column=1, sticky="e")
        else:
            self.btn_cancel.grid_remove()

    def _on_login(self) -> None:
        if self._login_cancel is not None:
            return
        cancel = threading.Event()
        self._login_cancel = cancel
        self._set_busy_login(True)
        self.var_msg.set("Đang chờ đăng nhập trong trình duyệt…")
        cls = self.cls

        def work():
            try:
                acct = cls.login(cancel=cancel)
            except Exception as e:  # CloudAuthError / CloudOffline / CloudError / khác
                err = str(e) or e.__class__.__name__
                self._post(lambda: self._login_failed(err, cancel.is_set()))
                return
            self._post(lambda: self._login_done(acct))

        threading.Thread(target=work, daemon=True).start()

    def _cancel_login(self) -> None:
        if self._login_cancel is not None:
            self._login_cancel.set()
            self.var_msg.set("Đang huỷ…")

    def _login_failed(self, err: str, cancelled: bool) -> None:
        self._login_cancel = None
        self._set_busy_login(False)
        if cancelled:
            self.var_msg.set("Đã huỷ đăng nhập.")
            return
        self.var_msg.set("✖ Đăng nhập không thành công.")
        messagebox.showerror(f"Đăng nhập {self.label}", err, parent=self)

    def _login_done(self, acct: str) -> None:
        self._login_cancel = None
        self._set_busy_login(False)
        acct = (acct or "").lower()
        self.app.log(f"✔ Đã đăng nhập {self.label}: {acct}")
        self._refresh_accounts(select=acct)

    def _on_logout(self) -> None:
        acct = self.var_account.get()
        if not acct:
            return
        if not messagebox.askyesno("Đăng xuất", f"Đăng xuất {self.label} ({acct})?\n\n"
                                   "Token đăng nhập lưu trên máy sẽ bị xoá.", parent=self):
            return
        has_roots = any(cloud_account_of(r) == (self.scheme, acct.lower()) for r in self.app.root_values())
        remove = has_roots and messagebox.askyesno(
            "Gỡ thư mục", f"Gỡ luôn các thư mục của {acct} khỏi danh sách thư mục ảnh?\n\n"
            "(Chọn “No” để giữ lại — đăng nhập lại sau là index tiếp được.)", parent=self)
        self.btn_logout.configure(state="disabled")
        self.var_msg.set("Đang đăng xuất…")
        cls = self.cls

        def work():
            err = ""
            try:
                cls.logout(acct)
            except Exception as e:
                err = str(e) or e.__class__.__name__

            def done():
                if remove:
                    self.app.remove_cloud_account_roots(self.scheme, acct)
                if err:
                    messagebox.showerror("Đăng xuất", err, parent=self)
                else:
                    self.app.log(f"Đã đăng xuất {self.label}: {acct}")
                self._refresh_accounts()

            self._post(done)

        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------------ cây thư mục
    def _reset_tree(self) -> None:
        self._gen += 1
        self._prov = None
        self._nodes.clear()
        self._loading.clear()
        self._loaded.clear()
        self.tree.delete(*self.tree.get_children())

    def _load_roots(self) -> None:
        acct = self.var_account.get()
        self._reset_tree()
        if not acct:
            return
        gen = self._gen
        cls = self.cls
        self.btn_logout.configure(state="normal")
        self.var_msg.set(f"Đang tải danh sách thư mục của {acct}…")

        def work():
            try:
                prov = cls.for_account(acct)
                if prov is None:
                    raise cloud.CloudAuthError(f"Chưa đăng nhập {acct} (token không còn) — hãy đăng nhập lại.")
                folders = prov.root_folders()
            except Exception as e:
                err = str(e) or e.__class__.__name__
                self._post(lambda: self._roots_failed(gen, err))
                return
            self._post(lambda: self._roots_loaded(gen, prov, folders))

        threading.Thread(target=work, daemon=True).start()

    def _roots_failed(self, gen: int, err: str) -> None:
        if gen != self._gen:
            return
        self.var_msg.set(f"✖ Không tải được thư mục: {err}")
        messagebox.showerror(self.label, f"Không tải được danh sách thư mục:\n{err}", parent=self)

    def _roots_loaded(self, gen: int, prov, folders) -> None:
        if gen != self._gen:
            return
        self._prov = prov
        for fo in folders:
            segs = tuple(s for s in (fo.path or fo.name or fo.ref).split("/") if s)
            self._insert_node("", fo, segs)
        self.var_msg.set("Mở rộng (▸) để xem thư mục con; chọn một hoặc nhiều thư mục rồi bấm "
                         "“Thêm thư mục đã chọn”.")

    def _insert_node(self, parent: str, fo, segs: Tuple[str, ...]) -> None:
        iid = self.tree.insert(parent, "end", text="📁 " + (fo.name or fo.ref))
        self._nodes[iid] = (fo.ref, segs)
        self.tree.insert(iid, "end", text=self.PLACEHOLDER)

    def _on_open_node(self, _e=None) -> None:
        iid = self.tree.focus()
        if (iid not in self._nodes or iid in self._loading or iid in self._loaded
                or self._prov is None):
            return
        kids = self.tree.get_children(iid)
        if not (len(kids) == 1 and kids[0] not in self._nodes):
            return
        ph = kids[0]
        self.tree.item(ph, text="Đang tải…")
        self._loading.add(iid)
        ref, segs = self._nodes[iid]
        prov, gen = self._prov, self._gen

        def work():
            try:
                subs = prov.list_subfolders(ref)
            except Exception as e:
                err = str(e) or e.__class__.__name__
                self._post(lambda: self._sub_failed(gen, iid, ph, err))
                return
            self._post(lambda: self._sub_loaded(gen, iid, ph, segs, subs))

        threading.Thread(target=work, daemon=True).start()

    def _sub_failed(self, gen: int, iid: str, ph: str, err: str) -> None:
        if gen != self._gen:
            return
        self._loading.discard(iid)
        if self.tree.exists(ph):
            # giữ placeholder -> đóng / mở lại để thử lại
            self.tree.item(ph, text=f"⚠ Lỗi: {err} (thu gọn rồi mở lại để thử lại)")
        self.var_msg.set(f"✖ Không tải được thư mục con: {err}")

    def _sub_loaded(self, gen: int, iid: str, ph: str, segs: Tuple[str, ...], subs) -> None:
        if gen != self._gen:
            return
        self._loading.discard(iid)
        self._loaded.add(iid)
        if self.tree.exists(ph):
            self.tree.delete(ph)
        for fo in subs:
            self._insert_node(iid, fo, segs + (fo.name or fo.ref,))
        if not subs:
            self.tree.insert(iid, "end", text="(không có thư mục con)")

    def _on_add(self) -> None:
        acct = self.var_account.get()
        sel = [i for i in self.tree.selection() if i in self._nodes]
        if not acct or not sel:
            messagebox.showinfo(self.label, "Hãy chọn (bấm vào) một hoặc nhiều thư mục trong danh sách.",
                                parent=self)
            return
        for iid in sel:
            ref, segs = self._nodes[iid]
            label = " › ".join(segs)
            uri = cloud.root_uri(self.scheme, acct.lower(), ref, label=label)
            nested = nested_cloud_root(uri, self.app._root_values)
            if nested:
                rel = "nằm trong" if nested[1] else "chứa"
                self.app.log(f"⚠ Thư mục {root_display(uri)} {rel} thư mục đã thêm "
                             f"{root_display(nested[0])} — ảnh chỉ được index một lần.")
            self.app._add_root(uri)
            self.app.log(f"✔ Đã thêm {root_display(uri)}")
        self.var_msg.set(f"✔ Đã thêm {len(sel)} thư mục. Bấm “Cập nhật index” ở cửa sổ chính để index.")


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
        self._root_values: List[str] = []   # giá trị thật; Listbox chỉ hiển thị root_display()
        self._cloud_dialogs: Dict[str, "CloudDialog"] = {}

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

        self._net_ready = threading.Event()
        self._reconnect_shares()
        self._check_cloud_logins()
        from .legacy import take_pending_marker
        pending = take_pending_marker()
        if pending:
            self.after(600, lambda: self._pending_legacy_import(pending))
        if autostarted:
            self._on_autostart()
        elif not self.cfg.image_roots and not pending:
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
        self.var_cloud = tk.BooleanVar(value=c.download_cloud_files)
        self.var_cloud_size = tk.IntVar(value=int(getattr(c, "cloud_index_size", 1024) or 1024))
        self.var_status = tk.StringVar(value="Sẵn sàng")
        self.var_web = tk.StringVar(value="Web tìm kiếm: đang tắt")
        self.var_progress_text = tk.StringVar(value="")

    def _save_settings(self) -> None:
        c = self.cfg
        c.image_roots = self.root_values()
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
        c.download_cloud_files = self.var_cloud.get()
        if hasattr(c, "set_cloud"):
            try:
                c.set_cloud("index_image_size", max(256, min(2048, int(self.var_cloud_size.get()))))
            except (tk.TclError, ValueError, KeyError):
                pass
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
        self.roots.grid(row=0, column=0, rowspan=7, sticky="nsew")
        box.rowconfigure(6, weight=1)
        self._set_roots(self.cfg.image_roots)
        pad = {"sticky": "ew", "padx": (8, 0), "pady": (0, 4)}
        ttk.Button(box, text="➕ Thêm thư mục…", command=self.on_add_root).grid(row=0, column=1, **pad)
        ttk.Button(box, text="🌐 Thêm ổ mạng…", command=self.on_add_network).grid(row=1, column=1, **pad)
        self.cloud_btn = ttk.Menubutton(box, text="☁ OneDrive / Google Drive ▾")
        self.cloud_btn.grid(row=2, column=1, **pad)
        self.cloud_btn.bind("<Button-1>", lambda _e: self._refresh_cloud_menu(), add="+")
        self._refresh_cloud_menu()
        ttk.Button(box, text="Gỡ mục đã chọn", command=self.on_remove_root).grid(row=3, column=1, **pad)
        self.recent_btn = ttk.Menubutton(box, text="Gần đây ▾")
        self.recent_btn.grid(row=4, column=1, **pad)
        self._refresh_recent_menu()
        ttk.Button(box, text="📦 Nhập từ bản cũ…", command=self.on_import_legacy).grid(row=5, column=1, **pad)
        ttk.Label(box, text="Có thể chọn ổ mạng (\\\\server\\share), thư mục OneDrive / Google Drive đã "
                            "đồng bộ, hoặc kết nối thẳng Google Drive / OneDrive (☁). "
                            "Thư mục con được quét tự động.",
                  style="Hint.TLabel").grid(row=7, column=0, columnspan=2, sticky="w", pady=(4, 0))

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
        cloud = ttk.LabelFrame(f, text="Thư mục đám mây (OneDrive / Google Drive / Dropbox)", padding=10)
        cloud.grid(row=2, column=0, sticky="ew", pady=(0, 10))
        ttk.Checkbutton(cloud, text="Cho phép tải về các file chỉ có trên mây khi index",
                        variable=self.var_cloud, command=self._on_toggle_cloud).grid(row=0, column=0, sticky="w")
        ttk.Label(cloud, text="Mặc định: bỏ qua file chưa tải về máy (không tốn dung lượng/băng thông, "
                              "không bị coi là đã xoá). Bật lên: client đồng bộ sẽ tải từng file về khi index.",
                  style="Hint.TLabel", wraplength=720).grid(row=1, column=0, sticky="w")
        api = ttk.LabelFrame(f, text="Google Drive / OneDrive kết nối trực tiếp (☁)", padding=10)
        api.grid(row=3, column=0, sticky="ew", pady=(0, 10))
        ttk.Label(api, text="Cỡ ảnh tải từ mây khi index (px):").grid(row=0, column=0, sticky="w")
        ttk.Spinbox(api, from_=256, to=2048, increment=128, textvariable=self.var_cloud_size,
                    width=8).grid(row=0, column=1, sticky="w", padx=6)
        ttk.Label(api, text="Cạnh dài của ảnh thu nhỏ tải về để index. 1024 là đủ; nhỏ hơn = nhanh, "
                            "ít băng thông; lớn hơn giúp YOLO bắt vật thể nhỏ.",
                  style="Hint.TLabel", wraplength=480).grid(row=0, column=2, sticky="w")
        bf = ttk.Frame(f)
        bf.grid(row=4, column=0, sticky="w")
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
        ttk.Button(f, text="Nhập từ bản cũ…", command=self.on_import_legacy, width=22).grid(
            row=6, column=0, sticky="w", pady=4)
        ttk.Label(f, text="Dùng tiếp index + cài đặt của bản portable cũ (không phải index lại).",
                  style="Hint.TLabel").grid(row=6, column=1, sticky="w", padx=8)
        return f

    # ------------------------------------------------------------------ roots
    def _refresh_recent_menu(self) -> None:
        menu = tk.Menu(self.recent_btn, tearoff=False)
        recent = self.cfg.recent_scan_paths
        for p in recent:
            menu.add_command(label=root_display(p), command=lambda p=p: self._add_root(p))
        if not recent:
            menu.add_command(label="(trống)", state="disabled")
        self.recent_btn["menu"] = menu

    # Listbox self.roots hiển thị root_display(); giá trị thật nằm ở self._root_values
    # (cùng thứ tự) — không bao giờ đọc self.roots.get() làm đường dẫn.
    def root_values(self) -> List[str]:
        return list(self._root_values)

    def _set_roots(self, values) -> None:
        self._root_values = []
        self.roots.delete(0, "end")
        for v in values:
            self._append_root(v)

    def _append_root(self, v: str) -> bool:
        if not v or any(same_root(v, x) for x in self._root_values):
            return False
        self._root_values.append(v)
        self.roots.insert("end", root_display(v))
        return True

    def _remove_root_at(self, i: int) -> None:
        if 0 <= i < len(self._root_values):
            del self._root_values[i]
            self.roots.delete(i)

    def _add_root(self, d: str) -> None:
        if not cloud.is_cloud(d):
            d = os.path.normpath(d)
            unc = netdrive.to_unc(d)
            if unc:
                # Ổ map (Z:) -> lưu UNC gốc: index không phụ thuộc ký tự ổ.
                self.log(f"{d} là ổ mạng đã map → dùng đường dẫn gốc {unc}")
                self._offer_remap(d, unc)
                d = unc
        self._append_root(d)
        self.cfg.add_recent_scan_path(d)
        self._refresh_recent_menu()
        self._save_settings()

    def on_add_root(self) -> None:
        d = filedialog.askdirectory(title="Chọn thư mục ảnh", mustexist=True)
        if d:
            self._add_root(d)

    def on_remove_root(self) -> None:
        for i in sorted(self.roots.curselection(), reverse=True):
            self._remove_root_at(int(i))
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

    # ------------------------------------------------------------------ network
    def _reconnect_shares(self) -> None:
        """Kết nối lại các share đã lưu (nền) — mật khẩu lấy từ Credential Manager."""
        shares = self.cfg.network_shares
        if not shares or not self.cfg.reconnect_on_start or not netdrive.IS_WINDOWS:
            self._net_ready.set()
            return

        def work():
            try:
                results = netdrive.reconnect(shares)
            finally:
                self._net_ready.set()
            failed = [(s, e) for s, e in results if e]
            for s, e in results:
                self.log(f"✔ Đã kết nối {s}" if not e else f"⚠ Không kết nối được {s}: {e}")
            if failed:
                self.post(lambda: self.tray.notify(
                    "Không kết nối được ổ mạng: " + ", ".join(s for s, _ in failed)))

        threading.Thread(target=work, daemon=True).start()

    def _after_network(self, fn: Callable[[], None], timeout: float = 90.0) -> None:
        """Gọi fn (trên luồng giao diện) khi đã thử kết nối lại ổ mạng xong."""
        def wait():
            self._net_ready.wait(timeout)
            self.post(fn)
        threading.Thread(target=wait, daemon=True).start()

    def on_add_network(self) -> None:
        if not netdrive.IS_WINDOWS:
            messagebox.showinfo("Ổ mạng", "Kết nối ổ mạng chỉ hỗ trợ trên Windows. "
                                "Hãy mount share rồi dùng “Thêm thư mục…”.")
            return
        NetworkDialog(self)

    def _network_connected(self, share: str, folder: str) -> None:
        self.cfg.add_network_share(share)
        self._add_root(folder)
        self.log(f"✔ Đã thêm ổ mạng {folder}")

    def _offer_remap(self, old_prefix: str, unc: str) -> None:
        """Index cũ có đường dẫn theo ổ map -> đề nghị đổi sang UNC để khỏi index lại."""
        idx = Path(self.var_index.get().strip() or paths.default_index_dir())
        letter = old_prefix[:2].upper()
        new_prefix = (netdrive.to_unc(letter + "\\") or "").rstrip("\\")
        if not new_prefix or not _index_mentions_drive(idx, letter):
            return
        if not messagebox.askyesno(
                "Đổi đường dẫn trong index",
                f"Index hiện có ảnh trên ổ {letter} (ổ mạng đã map tới {new_prefix}).\n\n"
                f"Đổi các đường dẫn {letter}\\… trong index thành {new_prefix}\\… để không phải index "
                "lại? (Index được sao lưu trước khi đổi.)"):
            return
        if self.index_job and self.index_job.running:
            messagebox.showwarning("Đang index", "Hãy dừng việc cập nhật index rồi thêm lại thư mục.")
            return
        self.run_doctor("remap", ["--from", letter + "\\", "--to", new_prefix])

    # ------------------------------------------------------------------ cloud
    def _refresh_cloud_menu(self) -> None:
        from .clouddrives import detect_cloud_folders

        menu = tk.Menu(self.cloud_btn, tearoff=False)
        try:
            found = detect_cloud_folders()
        except Exception as e:  # registry/ổ lạ không được làm hỏng giao diện
            found = []
            self.log(f"Không dò được thư mục đám mây: {e}")
        for label, p in found:
            menu.add_command(label=f"{label}: {p}", command=lambda p=p: self._pick_cloud_folder(p))
        if not found:
            menu.add_command(label="(không tìm thấy thư mục đồng bộ OneDrive / Google Drive / Dropbox)",
                             state="disabled")
        menu.add_separator()
        menu.add_command(label="Kết nối Google Drive (không cần cài app)…",
                         command=lambda: self.open_cloud_dialog("gdrive"))
        menu.add_command(label="Kết nối OneDrive (không cần cài app)…",
                         command=lambda: self.open_cloud_dialog("onedrive"))
        self.cloud_btn["menu"] = menu

    def open_cloud_dialog(self, scheme: str) -> None:
        dlg = self._cloud_dialogs.get(scheme)
        try:
            if dlg is not None and dlg.winfo_exists():
                dlg.deiconify()
                dlg.lift()
                dlg.focus_force()
                return
        except tk.TclError:
            pass
        label = cloud.PROVIDER_LABELS.get(scheme, scheme)
        try:
            cls = _provider_class(scheme)
        except Exception as e:  # module chưa có / lỗi import
            messagebox.showerror(label, f"Chưa hỗ trợ kết nối {label} trong bản này:\n{e}")
            return
        self._cloud_dialogs[scheme] = CloudDialog(self, scheme, cls)

    def remove_cloud_account_roots(self, scheme: str, account: str) -> None:
        key = (scheme, (account or "").lower())
        idx = [i for i, r in enumerate(self._root_values) if cloud_account_of(r) == key]
        for i in reversed(idx):
            self._remove_root_at(i)
        if idx:
            self.log(f"Đã gỡ {len(idx)} thư mục của {cloud.PROVIDER_LABELS.get(scheme, scheme)} · {account}.")
            self._save_settings()

    def _check_cloud_logins(self) -> None:
        """Mỗi root đám mây phải có token đã lưu; thiếu -> cảnh báo (không chặn)."""
        need: Dict[Tuple[str, str], str] = {}
        for r in self.root_values():
            key = cloud_account_of(r)
            if key and key not in need:
                need[key] = cloud.drive_label(f"{key[0]}://{key[1]}")
        if not need:
            return

        def work():
            known: Dict[str, Optional[set]] = {}
            missing: List[str] = []
            for (scheme, acct), label in need.items():
                if scheme not in known:
                    try:
                        known[scheme] = {a.lower() for a in _provider_class(scheme).accounts()}
                    except Exception:
                        known[scheme] = set()
                if acct not in known[scheme]:
                    missing.append(label)
            if not missing:
                return

            def report():
                for label in missing:
                    self._append_log(f"⚠ Chưa đăng nhập {label} — ảnh trên mây sẽ không được cập nhật")
                self.tray.notify("Chưa đăng nhập: " + ", ".join(missing)
                                 + ". Mở ☁ OneDrive / Google Drive để đăng nhập lại.")

            self.post(report)

        threading.Thread(target=work, daemon=True).start()

    def _pick_cloud_folder(self, base: str) -> None:
        d = filedialog.askdirectory(title="Chọn thư mục ảnh trong thư mục đồng bộ", initialdir=base,
                                    mustexist=True)
        if not d:
            return
        self._add_root(d)
        if not self.cfg.download_cloud_files:
            self.log("☁ File chỉ có trên mây (chưa tải về máy) sẽ được bỏ qua khi index. "
                     "Đổi trong Cài đặt nâng cao nếu muốn index cả chúng.")

    def _on_toggle_cloud(self) -> None:
        if self.var_cloud.get() and not messagebox.askyesno(
                "Tải file từ đám mây",
                "Khi index, client đồng bộ (OneDrive / Google Drive…) sẽ tải về máy từng file chỉ có "
                "trên mây — có thể tốn nhiều dung lượng ổ đĩa và băng thông.\n\nVẫn bật?"):
            self.var_cloud.set(False)
        self._save_settings()

    # ------------------------------------------------------------------ legacy import
    def on_import_legacy(self) -> None:
        if (self.index_job and self.index_job.running) or (self.doctor_job and self.doctor_job.running):
            messagebox.showwarning("Đang bận", "Hãy đợi cập nhật index / bảo trì xong.")
            return
        d = filedialog.askdirectory(title="Chọn thư mục bản portable cũ (có run_portable.bat)", mustexist=True)
        if d:
            self._show_import_dialog(d)

    def _show_import_dialog(self, folder: str, silent: bool = False) -> None:
        from .legacy import LegacyError, detect

        try:
            info = detect(folder)
        except (LegacyError, OSError) as e:
            if silent:
                self.log(f"⚠ Không nhập được bản cũ: {e}")
            else:
                messagebox.showerror("Không nhận ra bản cũ", str(e))
            return
        ImportDialog(self, info)

    def _pending_legacy_import(self, folder: str) -> None:
        """Installer đã ghi thư mục bản cũ -> nhập cài đặt, dùng index tại chỗ."""
        from .legacy import LegacyError, import_legacy

        self.log(f"Nhập dữ liệu bản portable cũ đã chọn khi cài đặt: {folder}")
        try:
            info, target = import_legacy(folder, self.cfg, copy=False, log=self.log)
        except (LegacyError, OSError) as e:
            self.log(f"⚠ Không dùng tại chỗ được: {e}")
            self._show_import_dialog(folder, silent=True)
            return
        self._reload_from_cfg()
        if info.has_index:
            self._post_import_check()

    def _run_import(self, info, copy: bool, settings: bool, dlg: "ImportDialog") -> None:
        from .legacy import LegacyError, import_legacy

        self.var_status.set("Đang nhập dữ liệu bản cũ…")

        def progress(done: int, total: int) -> None:
            self.post(lambda: dlg.set_progress(done, total))

        def work():
            try:
                _, target = import_legacy(info.folder, self.cfg, copy, settings=settings, progress=progress,
                                          cancelled=dlg.cancelled.is_set, log=self.log)
            except (LegacyError, OSError) as e:
                err = str(e)
                self.post(lambda: (dlg.failed(err), self.var_status.set("Sẵn sàng")))
                return

            def done():
                dlg.destroy()
                self.var_status.set("Sẵn sàng")
                self._reload_from_cfg()
                self.log(f"✔ Đã nhập bản cũ. Index: {target}")
                if info.has_index:
                    self._post_import_check()

            self.post(done)

        threading.Thread(target=work, daemon=True).start()

    def _reload_from_cfg(self) -> None:
        self._set_roots(self.cfg.image_roots)
        self.var_index.set(self.cfg.index_directory)
        self.var_mode.set(self.cfg.scan_mode)
        self._init_vars_from_cfg()
        self._refresh_recent_menu()

    def _post_import_check(self) -> None:
        def after_check(rc: int) -> None:
            if rc == 0:
                messagebox.showinfo("Nhập xong", "Index cũ nhất quán — có thể tìm kiếm ngay.\n\n"
                                    "“Cập nhật index” sẽ chỉ xử lý ảnh mới.")
                return
            if messagebox.askyesno("Index cũ có lỗi",
                                   "Index cũ bị lệch (thường do bản cũ ghi đè chunk).\n\n"
                                   "Chạy “Sửa index” ngay? (Có sao lưu trước khi sửa.)"):
                self.run_doctor("repair", on_done=after_repair)

        def after_repair(rc: int) -> None:
            if rc == 0 and messagebox.askyesno(
                    "Kiểm tra sâu",
                    "Đã sửa lệch số lượng. Index cũ còn có thể bị lệch nội dung (ảnh mới tìm không ra).\n\n"
                    "Chạy “Kiểm tra sâu & sửa” ngay? (Nạp model, mất vài phút.)"):
                self.run_doctor("verify", confirm=False)

        self.run_doctor("check", on_done=after_check)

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
        self.var_cloud_size.set(int(getattr(c, "cloud_index_size", 1024) or 1024))

    # ------------------------------------------------------------------ index
    def start_index(self) -> None:
        if self.index_job and self.index_job.running:
            self.show_window()
            return
        roots = self.root_values()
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
        if c.download_cloud_files:
            args.append("--download-cloud")
        args += ["--net-workers", str(c.network_workers)]
        args += ["--cloud-size", str(getattr(c, "cloud_index_size", 1024)),
                 "--cloud-workers", str(getattr(c, "network_workers", 4))]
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
    def run_doctor(self, action: str, extra: Optional[List[str]] = None,
                   on_done: Optional[Callable[[int], None]] = None, confirm: bool = True) -> None:
        if self.doctor_job and self.doctor_job.running:
            messagebox.showinfo("Đang bảo trì", "Đang có tác vụ bảo trì chạy, hãy đợi xong.")
            return
        if self.index_job and self.index_job.running and action != "check":
            messagebox.showwarning("Đang index", "Hãy dừng việc cập nhật index trước.")
            return
        idx = self.var_index.get().strip()
        if not idx or not Path(idx).exists():
            messagebox.showwarning("Chưa có index", "Thư mục index chưa tồn tại.")
            return
        args = [action, "--index", idx] + list(extra or [])
        if action == "repair" and self.var_prune_repair.get():
            args.append("--prune-missing")
        if action == "verify":
            if confirm and not messagebox.askyesno("Kiểm tra sâu", "Kiểm tra sâu sẽ nạp model và tính lại vài chục ảnh.\n"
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
                              lambda rc: self.post(lambda: self._on_doctor_exit(action, rc, on_done)))

    def _on_doctor_exit(self, action: str, rc: int, on_done: Optional[Callable[[int], None]] = None) -> None:
        self.doctor_job = None
        self.var_status.set("Sẵn sàng")
        if action == "check":
            self.log("✔ Index nhất quán." if rc == 0 else "⚠ Index có vấn đề — dùng “Sửa index”.")
        else:
            self.log("✔ Bảo trì xong." if rc == 0 else f"✖ Bảo trì lỗi (mã {rc}).")
        if on_done:
            on_done(rc)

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

        def go() -> None:
            # Chỉ bật web / index sau khi đã thử kết nối lại các ổ mạng.
            if c.get_startup("start_search_server"):
                self.after(4000, lambda: self.start_web(open_browser=False))
            if c.get_startup("auto_index_on_start") and c.image_roots:
                self.after(60000, self.start_index)

        self._after_network(go)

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
