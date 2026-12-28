"""Tiện ích tiến trình / Windows không cần quyền Admin."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
from pathlib import Path
from typing import Callable, List, Optional

from . import APP_NAME, CUDA_VISIBLE_AT_START, paths

WORKER_EXE = "ImageFinderWorker.exe"


def hidden_popen_kwargs() -> dict:
    """Chạy tiến trình con không hiện cửa sổ console."""
    if os.name != "nt":
        return {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = subprocess.SW_HIDE
    return {"startupinfo": si, "creationflags": subprocess.CREATE_NO_WINDOW}


def worker_command(subcommand: str, args: List[str]) -> List[str]:
    """Lệnh chạy indexer / web UI / doctor dưới dạng tiến trình con.

    * Bản đóng gói: ImageFinderWorker.exe (console app, stdout đáng tin cậy).
    * Chạy source: python -m imagefinder <subcommand>.
    """
    if paths.is_frozen():
        exe = Path(sys.executable).resolve().with_name(WORKER_EXE)
        if exe.exists():
            return [str(exe), subcommand, *args]
        return [str(Path(sys.executable).resolve()), subcommand, *args]
    py = Path(sys.executable)
    # pythonw không có stdout -> dùng python.exe cùng thư mục cho tiến trình con.
    if py.name.lower() == "pythonw.exe" and py.with_name("python.exe").exists():
        py = py.with_name("python.exe")
    return [str(py), "-X", "utf8", "-u", "-m", "imagefinder", subcommand, *args]


def child_env(subcommand: str = "") -> dict:
    env = os.environ.copy()
    env.pop("CUDA_VISIBLE_DEVICES", None)
    if CUDA_VISIBLE_AT_START is not None and subcommand != "gpu":
        env["CUDA_VISIBLE_DEVICES"] = CUDA_VISIBLE_AT_START
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    return env


def spawn(subcommand: str, args: List[str], stdin: bool = False) -> subprocess.Popen:
    return subprocess.Popen(
        worker_command(subcommand, args),
        cwd=str(paths.app_dir()),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
        env=child_env(subcommand),
        **hidden_popen_kwargs(),
    )


def terminate_tree(proc: subprocess.Popen, timeout: float = 5.0) -> None:
    """Dừng tiến trình con (và con của nó) — chỉ tiến trình của chính user."""
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=timeout)
        return
    except subprocess.TimeoutExpired:
        pass
    except OSError:
        return
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           capture_output=True, timeout=10, **hidden_popen_kwargs())
        except (OSError, subprocess.TimeoutExpired):
            pass
    try:
        proc.kill()
        proc.wait(timeout=3)
    except Exception:
        pass


def port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def find_free_port(start: int, span: int = 50) -> Optional[int]:
    for p in range(start, min(65535, start + span)):
        if port_free(p):
            return p
    return None


# ---------------------------------------------------------------------------
# Single instance
# ---------------------------------------------------------------------------
class SingleInstance:
    """Chỉ cho 1 launcher chạy / user. Lần mở thứ 2 sẽ gọi cửa sổ đang chạy lên.

    Dùng mutex "Local\\" (phạm vi phiên đăng nhập, không cần quyền đặc biệt) và
    một socket 127.0.0.1 (không kích hoạt hộp thoại Firewall).
    """

    def __init__(self, name: str = APP_NAME):
        self.name = name
        self._mutex = None
        self._quit_event = None
        self._quit_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._server: Optional[socket.socket] = None
        self._port_file = paths.data_dir() / f".{name.lower()}.port"
        self._lock_fh = None

    def quit_event_name(self) -> str:
        user = os.environ.get("USERNAME", "user")
        return f"Local\\{self.name}-Quit-{user}"

    def acquire(self) -> bool:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
            kernel32.CreateMutexW.restype = wintypes.HANDLE
            user = os.environ.get("USERNAME", "user")
            self._mutex = kernel32.CreateMutexW(None, False, f"Local\\{self.name}-{user}")
            if not self._mutex:
                return True  # không tạo được mutex -> không chặn người dùng
            return ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS
        try:
            import fcntl

            self._lock_fh = open(paths.data_dir() / f".{self.name.lower()}.lock", "w")
            fcntl.flock(self._lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def listen(self, on_show: Callable[[], None],
               on_quit: Optional[Callable[[], bool]] = None) -> None:
        self._stop_event.clear()
        try:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.bind(("127.0.0.1", 0))
            srv.listen(2)
            self._server = srv
            self._port_file.write_text(str(srv.getsockname()[1]), encoding="ascii")
        except OSError:
            srv = None

        if srv is not None:
            def loop():
                while True:
                    try:
                        conn, _ = srv.accept()
                    except OSError:
                        return
                    with conn:
                        try:
                            cmd = conn.recv(16)
                            if cmd.startswith(b"SHOW"):
                                on_show()
                            elif cmd.startswith(b"QUIT"):
                                if on_quit is None:
                                    conn.sendall(b"UNSUPPORTED\n")
                                else:
                                    accepted = False
                                    try:
                                        accepted = bool(on_quit())
                                    except Exception:
                                        accepted = False
                                    conn.sendall(b"OK\n" if accepted else b"BUSY\n")
                        except OSError:
                            pass

            threading.Thread(target=loop, daemon=True, name="single-instance-ipc").start()

        if os.name == "nt" and on_quit is not None:
            self._start_win_quit_event(on_quit)

    def _start_win_quit_event(self, on_quit: Callable[[], bool]) -> None:
        try:
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
            k32.CreateEventW.restype = wintypes.HANDLE
            k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            k32.WaitForSingleObject.restype = wintypes.DWORD
            k32.ResetEvent.argtypes = [wintypes.HANDLE]
            k32.ResetEvent.restype = wintypes.BOOL
            ev = k32.CreateEventW(None, False, False, self.quit_event_name())
            if not ev:
                return
            # Chương trình gửi lệnh còn giữ sự kiện thì tín hiệu dành cho bản vừa thoát vẫn còn đó: bỏ đi.
            k32.ResetEvent(ev)
            self._quit_event = ev

            def watcher():
                while not self._stop_event.is_set():
                    rc = k32.WaitForSingleObject(ev, 500)
                    if self._stop_event.is_set():
                        return
                    if rc == 0:  # WAIT_OBJECT_0
                        try:
                            if on_quit():
                                return
                        except Exception:
                            pass

            t = threading.Thread(target=watcher, daemon=True, name="single-instance-quit-ev")
            self._quit_thread = t
            t.start()
        except Exception:
            pass

    def signal_existing(self) -> bool:
        try:
            port = int(self._port_file.read_text(encoding="ascii").strip())
            with socket.create_connection(("127.0.0.1", port), timeout=2) as c:
                c.sendall(b"SHOW")
            return True
        except (OSError, ValueError):
            return False

    def request_quit(self, timeout: float = 2.0) -> str:
        """Yêu cầu phiên bản đang chạy thoát êm qua socket cục bộ.

        Trả về: ``"ok"`` | ``"busy"`` | ``"unsupported"`` | ``"unreachable"``.
        """
        try:
            port = int(self._port_file.read_text(encoding="ascii").strip())
            with socket.create_connection(("127.0.0.1", port), timeout=timeout) as c:
                c.settimeout(timeout)
                c.sendall(b"QUIT")
                reply = c.recv(32).decode("ascii", errors="ignore").strip().lower()
                if reply in ("ok", "busy", "unsupported"):
                    return reply
                return "unsupported"
        except (OSError, ValueError):
            return "unreachable"

    def signal_quit_event(self) -> bool:
        """Bật Win32 Named Event ``Local\\<name>-Quit-<user>`` để báo app đang chạy thoát êm."""
        if os.name != "nt":
            return False
        try:
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
            k32.OpenEventW.restype = wintypes.HANDLE
            k32.SetEvent.argtypes = [wintypes.HANDLE]
            k32.SetEvent.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            EVENT_MODIFY_STATE = 0x0002
            h = k32.OpenEventW(EVENT_MODIFY_STATE, False, self.quit_event_name())
            if not h:
                return False
            try:
                return bool(k32.SetEvent(h))
            finally:
                k32.CloseHandle(h)
        except Exception:
            return False

    def release(self) -> None:
        self._stop_event.set()
        if self._server:
            try:
                self._server.close()
            except OSError:
                pass
            self._server = None
        if os.name == "nt" and self._quit_event:
            try:
                import ctypes
                from ctypes import wintypes

                k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                k32.SetEvent.argtypes = [wintypes.HANDLE]
                k32.SetEvent.restype = wintypes.BOOL
                k32.CloseHandle.argtypes = [wintypes.HANDLE]
                k32.CloseHandle.restype = wintypes.BOOL
                k32.SetEvent(self._quit_event)
                if self._quit_thread is not None and self._quit_thread.is_alive():
                    self._quit_thread.join(timeout=1.5)
                k32.CloseHandle(self._quit_event)
            except Exception:
                pass
            self._quit_event = None
            self._quit_thread = None
        if os.name == "nt" and self._mutex:
            try:
                import ctypes
                from ctypes import wintypes

                k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                k32.CloseHandle.argtypes = [wintypes.HANDLE]
                k32.CloseHandle.restype = wintypes.BOOL
                k32.CloseHandle(self._mutex)
            except Exception:
                pass
            self._mutex = None
        try:
            self._port_file.unlink()
        except OSError:
            pass
