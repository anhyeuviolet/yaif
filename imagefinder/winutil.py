"""Tiện ích tiến trình / Windows không cần quyền Admin."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
from pathlib import Path
from typing import Callable, List, Optional

from . import APP_NAME, paths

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


def child_env() -> dict:
    env = os.environ.copy()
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
        env=child_env(),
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
        self._server: Optional[socket.socket] = None
        self._port_file = paths.data_dir() / f".{name.lower()}.port"
        self._lock_fh = None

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

    def listen(self, on_show: Callable[[], None]) -> None:
        try:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.bind(("127.0.0.1", 0))
            srv.listen(2)
            self._server = srv
            self._port_file.write_text(str(srv.getsockname()[1]), encoding="ascii")
        except OSError:
            return

        def loop():
            while True:
                try:
                    conn, _ = srv.accept()
                except OSError:
                    return
                with conn:
                    try:
                        if conn.recv(16).startswith(b"SHOW"):
                            on_show()
                    except OSError:
                        pass

        threading.Thread(target=loop, daemon=True).start()

    def signal_existing(self) -> bool:
        try:
            port = int(self._port_file.read_text(encoding="ascii").strip())
            with socket.create_connection(("127.0.0.1", port), timeout=2) as c:
                c.sendall(b"SHOW")
            return True
        except (OSError, ValueError):
            return False

    def release(self) -> None:
        if self._server:
            try:
                self._server.close()
            except OSError:
                pass
        try:
            self._port_file.unlink()
        except OSError:
            pass
