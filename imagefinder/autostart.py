"""Khởi động cùng Windows — chỉ dùng vùng của user hiện tại, KHÔNG cần Admin.

Cách chính: giá trị trong ``HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run``.
Nếu registry bị chặn bởi chính sách, dùng shortcut trong thư mục Startup của user
(``%APPDATA%\\Microsoft\\Windows\\Start Menu\\Programs\\Startup``).

Windows (Task Manager > Startup apps) có thể "Disable" một mục khởi động bằng cách
ghi vào ``...\\Explorer\\StartupApproved\\Run``. Khi user bật lại trong app, ta
xoá cờ disable đó (cũng nằm trong HKCU).
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from . import APP_NAME, paths

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APPROVED_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
APPROVED_FOLDER_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\StartupFolder"
AUTOSTART_ARG = "--autostart"


def _is_windows() -> bool:
    return os.name == "nt"


def _winreg():
    if not _is_windows():
        return None
    import winreg
    return winreg


def launch_command() -> List[str]:
    """Lệnh để Windows chạy app khi đăng nhập (đường dẫn tuyệt đối)."""
    if paths.is_frozen():
        return [str(Path(sys.executable).resolve()), AUTOSTART_ARG]
    exe = Path(sys.executable).resolve()
    pyw = exe.with_name("pythonw.exe")
    if pyw.exists():
        exe = pyw
    script = paths.app_dir() / "ImageFinder.pyw"
    return [str(exe), str(script), AUTOSTART_ARG]


def _quote(cmd: List[str]) -> str:
    return subprocess.list2cmdline(cmd)


def startup_folder() -> Optional[Path]:
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return None
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def _shortcut_path() -> Optional[Path]:
    f = startup_folder()
    return f / f"{APP_NAME}.lnk" if f else None


@dataclass
class Status:
    enabled: bool             # có mục khởi động (registry hoặc shortcut)
    method: str               # "registry" | "shortcut" | ""
    disabled_by_user: bool    # bị tắt trong Task Manager
    command: str = ""
    points_here: bool = True  # mục khởi động trỏ đúng bản đang chạy

    @property
    def effective(self) -> bool:
        return self.enabled and not self.disabled_by_user


def _read_run_value() -> Optional[str]:
    winreg = _winreg()
    if not winreg:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            v, _ = winreg.QueryValueEx(k, APP_NAME)
            return str(v)
    except OSError:
        return None


def _approved_disabled(key: str, name: str) -> bool:
    winreg = _winreg()
    if not winreg:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            v, _ = winreg.QueryValueEx(k, name)
            # Byte đầu: 0x02/0x06 = bật, 0x03/0x07... (số lẻ) = bị tắt.
            return bool(v) and (v[0] & 0x01) == 1
    except OSError:
        return False


def _clear_approved(key: str, name: str) -> None:
    winreg = _winreg()
    if not winreg:
        return
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, name)
    except OSError:
        pass


def status() -> Status:
    if not _is_windows():
        return Status(False, "", False)
    cmd = launch_command()
    val = _read_run_value()
    if val:
        here = os.path.normcase(cmd[0]) in os.path.normcase(val) or \
            os.path.normcase(str(paths.app_dir())) in os.path.normcase(val)
        return Status(True, "registry", _approved_disabled(APPROVED_KEY, APP_NAME), val, here)
    lnk = _shortcut_path()
    if lnk and lnk.exists():
        return Status(True, "shortcut", _approved_disabled(APPROVED_FOLDER_KEY, lnk.name), str(lnk))
    return Status(False, "", False)


def enable() -> Status:
    """Bật khởi động cùng Windows cho user hiện tại. Raise OSError nếu thất bại."""
    if not _is_windows():
        raise OSError("Chỉ hỗ trợ Windows")
    cmd = launch_command()
    winreg = _winreg()
    err: Optional[Exception] = None
    try:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, _quote(cmd))
        _clear_approved(APPROVED_KEY, APP_NAME)
        _remove_shortcut()
        return status()
    except OSError as e:
        err = e
    # Registry bị chặn -> thử shortcut trong thư mục Startup.
    try:
        _create_shortcut(cmd)
        lnk = _shortcut_path()
        if lnk:
            _clear_approved(APPROVED_FOLDER_KEY, lnk.name)
        return status()
    except OSError as e2:
        raise OSError(f"Không bật được khởi động cùng Windows: {err}; {e2}") from e2


def disable() -> Status:
    winreg = _winreg()
    if winreg:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
                winreg.DeleteValue(k, APP_NAME)
        except OSError:
            pass
        _clear_approved(APPROVED_KEY, APP_NAME)
    _remove_shortcut()
    return status()


def _remove_shortcut() -> None:
    lnk = _shortcut_path()
    if lnk and lnk.exists():
        try:
            lnk.unlink()
        except OSError:
            pass


def _create_shortcut(cmd: List[str]) -> None:
    lnk = _shortcut_path()
    if not lnk:
        raise OSError("Không xác định được thư mục Startup")
    lnk.parent.mkdir(parents=True, exist_ok=True)
    target, args = cmd[0], _quote(cmd[1:])

    def ps_quote(s: str) -> str:
        return "'" + s.replace("'", "''") + "'"

    script = (
        "$s=(New-Object -ComObject WScript.Shell).CreateShortcut(" + ps_quote(str(lnk)) + ");"
        "$s.TargetPath=" + ps_quote(target) + ";"
        "$s.Arguments=" + ps_quote(args) + ";"
        "$s.WorkingDirectory=" + ps_quote(str(Path(target).parent)) + ";"
        "$s.WindowStyle=7;$s.Save()"
    )
    from .winutil import hidden_popen_kwargs

    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                       capture_output=True, timeout=30, **hidden_popen_kwargs())
    if r.returncode != 0 or not lnk.exists():
        raise OSError((r.stderr or b"").decode(errors="replace").strip() or "PowerShell lỗi")


def is_autostart_launch(argv: Optional[List[str]] = None) -> bool:
    return AUTOSTART_ARG in (argv if argv is not None else sys.argv[1:])
