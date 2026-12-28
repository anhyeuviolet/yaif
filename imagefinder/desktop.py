"""Vỏ Desktop App gốc cho Yet Another Image Finder (pywebview / Edge App Mode + Khay hệ thống).

* Không cần quyền Admin; chạy trong 1 tiến trình chính duy nhất (UI + FastAPI).
* Ưu tiên ``pywebview`` (WebView2 native trên Windows 10/11). Nếu thiếu hoặc lỗi
  khởi tạo, tự động dùng Microsoft Edge / Chrome chế độ ``--app=`` (cửa sổ app
  độc lập, không thanh địa chỉ) hoặc trình duyệt mặc định.
* Hỗ trợ đầy đủ ``--autostart``, khay hệ thống (``pystray``), kết nối lại SMB
  lúc khởi động và kế thừa dữ liệu bản portable cũ.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import List, Optional

from . import APP_DISPLAY_NAME, __version__, autostart, netdrive, paths
from .config import Config
from .server import create_app, start_uvicorn_background
from .winutil import SingleInstance, find_free_port


_WIN_HICONS: List[int] = []


def _set_windows_app_id() -> None:
    """Gán AppUserModelID riêng để taskbar/mini-taskbar nhóm đúng cửa sổ và icon."""
    if os.name != "nt":
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("YetAnotherImageFinder.Desktop")
    except Exception:
        pass


def _apply_windows_icon(win, ico_path: Path) -> None:
    """Áp icon cho cửa sổ pywebview (WinForms Form.Icon + Win32 WM_SETICON)."""
    if os.name != "nt" or not ico_path.is_file():
        return
    form = None
    for _ in range(100):
        form = getattr(win, "native", None)
        if form is not None:
            try:
                if form.Handle.ToInt64() != 0:
                    break
            except Exception:
                break
        time.sleep(0.05)
    if form is None:
        return

    def apply_on_ui() -> None:
        try:
            import clr
            clr.AddReference("System.Drawing")
            from System.Drawing import Icon as NetIcon

            form.ShowIcon = True
            form.Icon = NetIcon(str(ico_path))
        except Exception:
            pass
        try:
            import ctypes
            from ctypes import wintypes

            u32 = ctypes.WinDLL("user32", use_last_error=True)
            u32.GetSystemMetrics.argtypes = [ctypes.c_int]
            u32.GetSystemMetrics.restype = ctypes.c_int
            u32.LoadImageW.argtypes = [
                wintypes.HINSTANCE,
                wintypes.LPCWSTR,
                wintypes.UINT,
                ctypes.c_int,
                ctypes.c_int,
                wintypes.UINT,
            ]
            u32.LoadImageW.restype = wintypes.HANDLE
            u32.SendMessageW.argtypes = [
                wintypes.HWND,
                wintypes.UINT,
                wintypes.WPARAM,
                wintypes.LPARAM,
            ]
            u32.SendMessageW.restype = wintypes.LPARAM

            hwnd = wintypes.HWND(form.Handle.ToInt64())
            if not _WIN_HICONS:
                for sm_x, sm_y in ((49, 50), (11, 12)):  # SM_CXSMICON=49,50; SM_CXICON=11,12
                    cx = u32.GetSystemMetrics(sm_x)
                    cy = u32.GetSystemMetrics(sm_y)
                    hicon = u32.LoadImageW(None, str(ico_path), 1, cx, cy, 0x0010)
                    _WIN_HICONS.append(int(hicon) if hicon else 0)
            for icon_type, hicon in enumerate(_WIN_HICONS):
                if hicon:
                    u32.SendMessageW(hwnd, 0x0080, icon_type, hicon)
        except Exception:
            pass

    try:
        if getattr(form, "InvokeRequired", False):
            import System
            form.Invoke(System.Action(apply_on_ui))
        else:
            apply_on_ui()
    except Exception:
        apply_on_ui()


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


def _find_edge_or_chrome() -> Optional[str]:
    if os.name == "nt":
        pf86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
        pf = os.environ.get("PROGRAMFILES", r"C:\Program Files")
        local = os.environ.get("LOCALAPPDATA", "")
        candidates = [
            os.path.join(pf86, "Microsoft", "Edge", "Application", "msedge.exe"),
            os.path.join(pf, "Microsoft", "Edge", "Application", "msedge.exe"),
            os.path.join(pf, "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(pf86, "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(local, "Google", "Chrome", "Application", "chrome.exe") if local else "",
        ]
        for c in candidates:
            if c and os.path.isfile(c):
                return c
    for name in ("microsoft-edge", "google-chrome", "chromium"):
        found = shutil.which(name)
        if found:
            return found
    return None


class TrayController:
    def __init__(self, on_show, on_index, on_quit):
        self.icon = None
        try:
            import pystray
            from PIL import Image
        except Exception:
            return
        img_path = paths.bundle_dir() / "assets" / "icon.png"
        try:
            image = Image.open(img_path) if img_path.exists() else Image.new("RGB", (64, 64), (245, 158, 11))
        except Exception:
            image = Image.new("RGB", (64, 64), (245, 158, 11))

        menu = pystray.Menu(
            pystray.MenuItem("Mở Yet Another Image Finder", lambda *_: on_show(), default=True),
            pystray.MenuItem("Cập nhật index", lambda *_: on_index()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Thoát", lambda *_: on_quit()),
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


def _seed_browser_profile(profile: Path) -> None:
    """Hồ sơ trắng khiến Chrome / Edge thử đăng nhập Windows bằng mật khẩu rỗng (dồn lại thì khoá tài khoản).

    Mốc năm 2100 làm trình duyệt luôn bỏ qua bước thử đó. Các mục khác trong tệp giữ nguyên."""
    f = profile / "Local State"
    try:
        data = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
        data.setdefault("password_manager", {}).update(
            os_password_blank=False, os_password_last_changed="15746918400000000")
        f.write_text(json.dumps(data), encoding="utf-8")
    except (OSError, ValueError, AttributeError):
        pass


class DesktopController:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.window = None
        self.app_state = None
        self.tray: Optional[TrayController] = None
        self.server = None
        self._quitting = threading.Event()
        self._tray_hinted = False
        self._edge_proc: Optional[subprocess.Popen] = None
        self._edge_exe: Optional[str] = None
        self.url: str = ""

    def show_window(self) -> None:
        if self.window is not None:
            try:
                self.window.show()
                self.window.restore()
            except Exception:
                pass
            return
        if self._edge_exe and self.url:
            if self._edge_proc is None or self._edge_proc.poll() is not None:
                self._launch_edge_window()
            return
        if self.url:
            webbrowser.open(self.url)

    def _launch_edge_window(self) -> None:
        if not self._edge_exe or not self.url:
            return
        profile = paths.data_dir() / "app_profile"
        profile.mkdir(parents=True, exist_ok=True)
        _seed_browser_profile(profile)
        args = [
            self._edge_exe,
            f"--app={self.url}",
            f"--user-data-dir={profile}",
            "--window-size=1360,860",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-features=Translate,TranslateUI,msEdgeTranslate",
        ]
        self._edge_proc = subprocess.Popen(args)

    def pick_folder(self, title: str = "Chọn thư mục", initialdir: str = "") -> str:
        if self.window is not None:
            try:
                import webview
                kw = {"directory": initialdir} if (initialdir and os.path.isdir(initialdir)) else {}
                dlg = webview.FileDialog.FOLDER if hasattr(webview, "FileDialog") else webview.FOLDER_DIALOG
                res = self.window.create_file_dialog(dlg, **kw)
                if res and len(res) > 0:
                    return str(res[0])
                return ""
            except Exception:
                pass
        from .server import _pick_folder_tk
        return _pick_folder_tk(title, initialdir)

    def drag_files(self, paths: List[str]) -> bool:
        """Bắt đầu kéo thả của Windows từ cửa sổ app. False: không phải cửa sổ gốc nên không kéo ra ngoài được.

        Chỉ cho chép hoặc tạo lối tắt: kéo sang chỗ khác trên cùng ổ, Windows mặc định là DỜI tệp gốc."""
        form = getattr(self.window, "native", None)
        if form is None or os.name != "nt":
            return False
        import ctypes

        from System import Action
        from System.Collections.Specialized import StringCollection
        from System.Windows.Forms import DataObject, DragAction, DragDropEffects, QueryContinueDragEventHandler

        user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32

        def held(keys=((1, 1), (2, 2))) -> int:
            """Các nút đang giữ, ghi theo kiểu cờ MK_* của Windows."""
            return sum(flag for vk, flag in keys if user32.GetAsyncKeyState(vk) & 0x8000)

        def go() -> None:
            first, done, heard = [True], threading.Event(), [time.monotonic()]

            def ask(_sender, e) -> None:
                was_first, first[0], heard[0] = first[0], False, time.monotonic()
                if e.EscapePressed:
                    return
                if held():
                    e.Action = DragAction.Continue  # Windows có thể không thấy nút đang giữ và tưởng là đã thả
                    return
                # Nhả chuột trước khi kéo kịp bắt đầu thì bỏ, không thả tệp vào chỗ con trỏ tình cờ đang đứng.
                e.Action = DragAction.Cancel if was_first else DragAction.Drop

            def tick(thread_id: int) -> None:
                # Cú nhấn chuột thuộc về tiến trình trình duyệt nhúng, nên vòng kéo của Windows có thể không nhận
                # được chuyển động chuột và đứng chờ mãi: im quá lâu thì đánh thức nó. Windows lấy trạng thái nút
                # từ chính tin này, nên phải ghi đúng nút và phím đang giữ; ghi 0 thì nơi nhận tưởng vừa buông
                # chuột và con trỏ nháy liên tục giữa "thả được" và "không thả được".
                while not done.wait(0.03):
                    if time.monotonic() - heard[0] > 0.1:
                        user32.PostThreadMessageW(thread_id, 0x0200, held(((1, 1), (2, 2), (16, 4), (17, 8))), 0)

            watch = QueryContinueDragEventHandler(ask)
            try:
                if not held():
                    return
                names = StringCollection()
                for p in paths:
                    names.Add(p)
                data = DataObject()
                data.SetFileDropList(names)
                form.QueryContinueDrag += watch
                threading.Thread(target=tick, args=(kernel32.GetCurrentThreadId(),), daemon=True, name="drag-tick").start()
                try:
                    form.DoDragDrop(data, DragDropEffects.Copy | DragDropEffects.Link)
                finally:
                    done.set()
                    form.QueryContinueDrag -= watch
            except Exception as e:  # lỗi trong luồng giao diện sẽ làm sập cửa sổ
                if self.app_state is not None:
                    self.app_state.bus.log(f"Không kéo thả được: {e}")

        form.BeginInvoke(Action(go))
        return True

    def pick_file(self, title: str = "Chọn file") -> str:
        if self.window is not None:
            try:
                import webview
                dlg = webview.FileDialog.OPEN if hasattr(webview, "FileDialog") else webview.OPEN_DIALOG
                res = self.window.create_file_dialog(
                    dlg,
                    allow_multiple=False,
                    file_types=("JSON (*.json)", "All files (*.*)"),
                )
                if res and len(res) > 0:
                    return str(res[0])
                return ""
            except Exception:
                pass
        from .server import _pick_file_tk
        return _pick_file_tk(title)

    def trigger_index(self) -> None:
        if self.app_state is None:
            return
        try:
            self.app_state.jobs.start_index(self.cfg, prune=True)
        except Exception as e:
            self.app_state.bus.log(f"Không bắt đầu index được: {e}")
            self.show_window()

    def is_busy(self) -> bool:
        if self.app_state is None:
            return False
        jobs = self.app_state.jobs.snapshot()
        return bool(jobs["index"]["running"] or jobs["doctor"]["running"])

    def request_graceful_quit(self) -> bool:
        """Thoát êm khi bộ cài yêu cầu — từ chối nếu đang index hoặc bảo trì index."""
        if self.is_busy():
            if self.app_state is not None:
                self.app_state.bus.log("⚠ Bỏ qua yêu cầu thoát từ bộ cài vì đang có tác vụ index hoặc bảo trì.")
            return False
        if self.app_state is not None:
            self.app_state.bus.log("ℹ Đang thoát êm theo yêu cầu từ bộ cài…")
        threading.Thread(target=self.quit_app, daemon=True, name="graceful-quit").start()
        return True

    def quit_app(self) -> None:
        if self._quitting.is_set():
            return
        self._quitting.set()
        if self.app_state is not None:
            try:
                self.app_state.shutdown()
            except Exception:
                pass
        if self.server is not None:
            try:
                self.server.should_exit = True
            except Exception:
                pass
        if self._edge_proc and self._edge_proc.poll() is None:
            try:
                self._edge_proc.terminate()
            except OSError:
                pass
        if self.tray is not None:
            self.tray.stop()
        if self.window is not None:
            try:
                self.window.destroy()
            except Exception:
                pass


def _startup_background(ctrl: DesktopController, autostarted: bool) -> None:
    cfg = ctrl.cfg
    state = ctrl.app_state
    if state is None:
        return
    # 1. Kết nối lại ổ mạng SMB đã lưu
    if cfg.network_shares and cfg.reconnect_on_start and netdrive.IS_WINDOWS:
        results = netdrive.reconnect(cfg.network_shares)
        failed = [(s, e) for s, e in results if e]
        for s, e in results:
            state.bus.log(f"✔ Đã kết nối {s}" if not e else f"⚠ Không kết nối được {s}: {e}")
        if failed and ctrl.tray:
            ctrl.tray.notify("Không kết nối được ổ mạng: " + ", ".join(s for s, _ in failed))

    # Danh mục tệp: chạy sau khi ổ mạng đã nối lại để khỏi báo mất kết nối oan.
    if not ctrl._quitting.is_set():
        state.start_background()

    # 2. Nhập bản portable cũ nếu installer có đánh dấu
    from .legacy import LegacyError, take_pending_marker, import_legacy
    pending = take_pending_marker()
    if pending:
        state.bus.log(f"Nhập dữ liệu bản portable cũ đã chọn khi cài đặt: {pending}")
        try:
            info, _ = import_legacy(pending, cfg, copy=False, log=state.bus.log)
            state.engine.set_index_root(Path(cfg.index_directory), cfg.device)
            state.roots_changed()
            if info.has_index:
                state.jobs.start_doctor("check", Path(cfg.index_directory))
        except (LegacyError, OSError) as e:
            state.bus.log(f"⚠ Không nhập tự động được bản cũ: {e}")

    # 3. Kiểm tra bản cập nhật mới sau khi giao diện đã mở ổn định (~12s), rồi định kỳ khi app còn chạy
    threading.Thread(target=state.updater.watch, daemon=True, name="update-watch",
                     args=(ctrl._quitting, lambda: cfg.get_startup("auto_check_updates"))).start()

    # 4. Tự cập nhật index khi khởi động cùng Windows
    if autostarted and cfg.get_startup("auto_index_on_start") and cfg.image_roots:
        for _ in range(60):
            if ctrl._quitting.is_set():
                return
            time.sleep(1.0)
        ctrl.trigger_index()


def main(argv: Optional[List[str]] = None) -> int:
    paths.fix_console_encoding()
    paths.setup_runtime_env()
    argv = list(sys.argv[1:] if argv is None else argv)
    auto = autostart.is_autostart_launch(argv)
    force_browser = "--browser" in argv
    force_edge = "--app-mode" in argv

    inst = SingleInstance()
    if not inst.acquire():
        if not auto:
            inst.signal_existing()
        return 0

    _set_windows_app_id()
    _enable_dpi_awareness()
    cfg = Config()
    port = find_free_port(cfg.port)
    if port is None:
        port = find_free_port(18000, span=200) or 18760

    ctrl = DesktopController(cfg)
    tray = TrayController(
        on_show=ctrl.show_window,
        on_index=ctrl.trigger_index,
        on_quit=ctrl.quit_app,
    )
    ctrl.tray = tray

    app = create_app(
        cfg=cfg,
        window_controller=ctrl,
        standalone=False,
        on_notify=tray.notify if tray.available else None,
    )
    ctrl.app_state = app.state.app_state
    server, _srv_thread = start_uvicorn_background(app, port)
    ctrl.server = server
    ctrl.url = f"http://127.0.0.1:{port}"

    inst.listen(ctrl.show_window, on_quit=ctrl.request_graceful_quit)
    threading.Thread(target=_startup_background, args=(ctrl, auto), daemon=True).start()

    start_hidden = auto and cfg.get_startup("start_minimized") and tray.available

    try:
        if not force_browser and not force_edge:
            try:
                import webview

                win = webview.create_window(
                    f"{APP_DISPLAY_NAME} {__version__}",
                    ctrl.url,
                    width=1360,
                    height=860,
                    min_size=(960, 620),
                    hidden=start_hidden,
                    confirm_close=False,
                )
                ctrl.window = win
                if ctrl._quitting.is_set():  # lệnh thoát tới trước khi có cửa sổ: server đã tắt, đừng mở cửa sổ trống
                    return 0

                def on_closing():
                    if ctrl._quitting.is_set():
                        return True
                    if cfg.get_startup("minimize_to_tray") and tray.available:
                        try:
                            win.hide()
                        except Exception:
                            pass
                        if not ctrl._tray_hinted:
                            ctrl._tray_hinted = True
                            tray.notify("Yet Another Image Finder vẫn chạy dưới khay hệ thống. Chuột phải để thoát.")
                        return False
                    ctrl.quit_app()
                    return True

                win.events.closing += on_closing
                ico = paths.bundle_dir() / "assets" / "icon.ico"
                if os.name == "nt" and ico.is_file():
                    win.events.shown += lambda: _apply_windows_icon(win, ico)
                    webview.start(func=lambda: _apply_windows_icon(win, ico))
                else:
                    start_kw = {"icon": str(ico)} if ico.is_file() else {}
                    webview.start(**start_kw)
                ctrl.quit_app()
                return 0
            except Exception as e:
                ctrl.window = None
                ctrl.app_state.bus.log(f"Không dùng được WebView2 native ({e}), chuyển sang chế độ App Mode.")

        edge_exe = None if force_browser else _find_edge_or_chrome()
        if edge_exe:
            ctrl._edge_exe = edge_exe
            if not start_hidden:
                ctrl._launch_edge_window()
            while not ctrl._quitting.is_set():
                if ctrl._edge_proc is not None and ctrl._edge_proc.poll() is not None:
                    if not (cfg.get_startup("minimize_to_tray") and tray.available):
                        break
                    ctrl._edge_proc = None
                time.sleep(0.5)
            ctrl.quit_app()
            return 0

        if not start_hidden:
            webbrowser.open(ctrl.url)
        while not ctrl._quitting.is_set():
            time.sleep(0.5)
        ctrl.quit_app()
        return 0
    finally:
        inst.release()
