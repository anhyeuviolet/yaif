"""Vị trí thư mục chương trình và dữ liệu.

Nguyên tắc để chạy được với tài khoản User thường (không quyền Admin):

* Thư mục cài đặt (``app_dir``) coi như CHỈ ĐỌC. Bản cài bằng installer nằm ở
  ``%LOCALAPPDATA%\\Programs\\ImageFinder`` nhưng có thể bị copy sang nơi khác
  (kể cả ``Program Files``) nên không bao giờ ghi vào đó, trừ chế độ portable.
* Mọi dữ liệu ghi được (config, index, model tải về, log, file tạm) nằm ở
  ``data_dir``:
    - Bản cài đặt: ``%LOCALAPPDATA%\\ImageFinder``.
    - Chế độ portable (chạy từ source, hoặc có file ``portable.txt`` /
      ``imagefinder_config.ini`` cạnh chương trình và thư mục ghi được):
      chính ``app_dir`` — giữ tương thích với bản portable cũ.
"""

from __future__ import annotations

import os
import sys
import tempfile
from functools import lru_cache
from pathlib import Path

from . import APP_NAME

CONFIG_FILENAME = "imagefinder_config.ini"
PORTABLE_MARKER = "portable.txt"
_DESKTOP_LOG_MAX_BYTES = 2 * 1024 * 1024
_LOG_STREAM = None


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


@lru_cache(maxsize=None)
def app_dir() -> Path:
    """Thư mục chứa chương trình (exe khi đóng gói, thư mục repo khi chạy source)."""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def bundle_dir() -> Path:
    """Thư mục chứa dữ liệu đóng gói kèm (PyInstaller _MEIPASS / _internal)."""
    if is_frozen():
        return Path(getattr(sys, "_MEIPASS", app_dir()))
    return app_dir()


def _dir_writable(d: Path) -> bool:
    try:
        d.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".wtest_", dir=str(d))
        os.close(fd)
        os.unlink(name)
        return True
    except OSError:
        return False


def _user_data_root() -> Path:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        if base:
            return Path(base) / APP_NAME
        return Path.home() / "AppData" / "Local" / APP_NAME
    base = os.environ.get("XDG_DATA_HOME")
    return (Path(base) if base else Path.home() / ".local" / "share") / APP_NAME


@lru_cache(maxsize=None)
def is_portable() -> bool:
    env = os.environ.get("IMAGEFINDER_PORTABLE")
    if env is not None:
        return env.strip().lower() in ("1", "true", "yes")
    ad = app_dir()
    if not is_frozen():
        # Chạy từ source (run_portable.bat): giữ hành vi cũ, dữ liệu cạnh code.
        return _dir_writable(ad)
    if (ad / PORTABLE_MARKER).exists() or (ad / CONFIG_FILENAME).exists():
        return _dir_writable(ad)
    return False


@lru_cache(maxsize=None)
def data_dir() -> Path:
    override = os.environ.get("IMAGEFINDER_DATA_DIR")
    if override:
        d = Path(override).expanduser()
    elif is_portable():
        d = app_dir()
    else:
        d = _user_data_root()
    d.mkdir(parents=True, exist_ok=True)
    return d


def config_path() -> Path:
    return data_dir() / CONFIG_FILENAME


def legacy_marker_path() -> Path:
    """Installer ghi thư mục bản portable cũ (UTF-8) vào đây; launcher nhập rồi xoá."""
    return data_dir() / "legacy_import.txt"


def default_index_dir() -> Path:
    return data_dir() / "index"


def models_dir() -> Path:
    """Model tải về lúc chạy (ghi được)."""
    d = data_dir() / "models"
    d.mkdir(parents=True, exist_ok=True)
    return d


def bundled_models_dir() -> Path:
    """Model đóng gói sẵn kèm chương trình (chỉ đọc)."""
    return app_dir() / "models"


def logs_dir() -> Path:
    d = data_dir() / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def thumbs_dir() -> Path:
    d = data_dir() / "cache" / "thumbs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def web_dir() -> Path:
    """Thư mục chứa giao diện web tĩnh (HTML/CSS/JS)."""
    local = Path(__file__).resolve().parent / "web"
    if local.is_dir():
        return local
    return bundle_dir() / "imagefinder" / "web"


def temp_dir() -> Path:
    d = data_dir() / "tmp"
    d.mkdir(parents=True, exist_ok=True)
    return d


def setup_runtime_env() -> None:
    """Đặt biến môi trường để thư viện bên thứ ba chỉ ghi vào thư mục của user.

    Gọi càng sớm càng tốt, trước khi import torch / ultralytics.
    """
    env = os.environ
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    env.setdefault("DO_NOT_TRACK", "1")
    # Ultralytics: không tự pip install (cần mạng/quyền), không ghi settings ra ngoài.
    env.setdefault("YOLO_AUTOINSTALL", "false")
    env.setdefault("YOLO_VERBOSE", "false")
    env.setdefault("YOLO_CONFIG_DIR", str(data_dir() / "ultralytics"))
    env.setdefault("MPLCONFIGDIR", str(temp_dir() / "matplotlib"))
    if is_frozen():
        # Bản cài đặt: cache model nằm trong data_dir để dễ quản lý/gỡ bỏ.
        env.setdefault("HF_HOME", str(models_dir() / "huggingface"))
        env.setdefault("TORCH_HOME", str(models_dir() / "torch"))
    for key in ("YOLO_CONFIG_DIR", "MPLCONFIGDIR"):
        try:
            Path(env[key]).mkdir(parents=True, exist_ok=True)
        except OSError:
            pass


def _open_desktop_log():
    """Mở file log UTF-8 khi chạy không có console (pythonw / PyInstaller GUI)."""
    try:
        log_path = logs_dir() / "desktop.log"
        if log_path.exists() and log_path.stat().st_size > _DESKTOP_LOG_MAX_BYTES:
            rotated = log_path.with_name("desktop.log.1")
            try:
                log_path.replace(rotated)
            except OSError:
                pass
        return open(log_path, "a", encoding="utf-8", errors="replace", buffering=1)
    except OSError:
        return open(os.devnull, "w", encoding="utf-8", errors="replace")


def fix_console_encoding() -> None:
    """Đảm bảo có stdout/stderr hợp lệ (UTF-8) kể cả khi chạy bằng pythonw/GUI."""
    global _LOG_STREAM
    if sys.stdout is None or sys.stderr is None:
        if _LOG_STREAM is not None and _LOG_STREAM not in (sys.stdout, sys.stderr):
            try:
                _LOG_STREAM.close()
            except OSError:
                pass
        stream = _open_desktop_log()
        _LOG_STREAM = stream
        if sys.stdout is None:
            sys.stdout = stream
        if sys.stderr is None:
            sys.stderr = stream
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
