"""Cấu hình (INI) — thay cho 2 bản ConfigManager trùng lặp trước đây."""

from __future__ import annotations

import configparser
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import paths

DEFAULT_CLIP_MODEL = "ViT-B-32"
DEFAULT_CLIP_PRETRAINED = "laion2b_s34b_b79k"

DEFAULTS: Dict[str, Dict[str, str]] = {
    "SCAN": {
        "image_roots": "",
        "index_directory": "",  # rỗng = <data_dir>/index
        "last_scan_mode": "both",
        "batch_size": "64",
        "device": "auto",
        "workers": "0",  # 0 = tự chọn theo số nhân CPU
        "clip_model": DEFAULT_CLIP_MODEL,
        "clip_pretrained": DEFAULT_CLIP_PRETRAINED,
        # File "chỉ có trên mây" (OneDrive Files On-Demand...): mặc định bỏ qua để
        # không kéo cả thư viện về máy.
        "download_cloud_files": "false",
        "network_workers": "4",  # số luồng đọc ảnh đồng thời trên mỗi lần quét ổ mạng
    },
    "DETECTION": {
        "confidence": "0.25",
        "iou_threshold": "0.45",
        "image_size": "640",
        "min_box_ratio": "0.02",
    },
    "UI": {
        "default_topk": "24",
        "port": "7860",
        "window_geometry": "",
        "open_browser_on_start": "true",
        "theme": "dark",
    },
    "STARTUP": {
        # Giá trị thực của "khởi động cùng Windows" nằm trong registry HKCU;
        # các khoá dưới đây quyết định launcher làm gì khi được Windows mở.
        "start_minimized": "true",
        "start_search_server": "true",
        "auto_index_on_start": "false",
        "minimize_to_tray": "true",
    },
    "RECENT": {
        "recent_scan_paths": "",
        "recent_index_dirs": "",
    },
    "NETWORK": {
        # Share SMB đã thêm (\\server\share|...). Mật khẩu nằm trong Windows
        # Credential Manager của user, không bao giờ nằm trong INI.
        "shares": "",
        "reconnect_on_start": "true",
    },
    "GDRIVE": {
        "client_id": "",
        "client_secret": "",
        "accounts": "",
        "folder_labels": "{}",
        "thumb_size": "1024",
        "workers": "4",
    },
}

SCAN_MODES = ("global", "object", "both")
DEVICES = ("auto", "cpu", "cuda")


class Config:
    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path else paths.config_path()
        self.cp = configparser.ConfigParser(interpolation=None)
        self.reset_to_defaults()
        self.load()

    # ---------------- I/O ----------------
    def reset_to_defaults(self) -> None:
        self.cp.clear()
        for section, values in DEFAULTS.items():
            self.cp[section] = dict(values)

    def load(self, path: Optional[Path] = None) -> bool:
        p = Path(path) if path else self.path
        if not p.exists():
            return False
        try:
            raw = configparser.ConfigParser(interpolation=None)
            raw.read(p, encoding="utf-8")
            self.cp.read_dict(raw)
            self._migrate_legacy(raw)
            return True
        except (configparser.Error, OSError, UnicodeDecodeError):
            return False

    def _migrate_legacy(self, raw: configparser.ConfigParser) -> None:
        ui = self.cp["UI"]
        # Bản cũ dùng port_range_start / server_port.
        if not raw.has_option("UI", "port"):
            for old in ("port_range_start", "server_port"):
                if raw.has_option("UI", old):
                    ui["port"] = raw.get("UI", old)
                    break
        for old in ("port_range_start", "port_range_end", "server_port", "remember_window_size"):
            ui.pop(old, None)
        self.cp.remove_section("MIGRATION")

    def save(self, path: Optional[Path] = None) -> bool:
        p = Path(path) if path else self.path
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(p.suffix + ".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                self.cp.write(f)
            tmp.replace(p)
            return True
        except OSError:
            return False

    # ---------------- helpers ----------------
    def _get(self, section: str, key: str) -> str:
        return self.cp.get(section, key, fallback=DEFAULTS[section][key])

    def _int(self, section: str, key: str, lo: int, hi: int) -> int:
        try:
            v = int(float(self._get(section, key)))
        except ValueError:
            v = int(DEFAULTS[section][key])
        return max(lo, min(hi, v))

    def _float(self, section: str, key: str, lo: float, hi: float) -> float:
        try:
            v = float(self._get(section, key))
        except ValueError:
            v = float(DEFAULTS[section][key])
        return max(lo, min(hi, v))

    def _bool(self, section: str, key: str) -> bool:
        return self._get(section, key).strip().lower() in ("1", "true", "yes", "on")

    def _set(self, section: str, key: str, value: Any) -> None:
        if isinstance(value, bool):
            value = "true" if value else "false"
        self.cp.set(section, key, str(value))

    @staticmethod
    def _split(s: str) -> List[str]:
        return [p.strip() for p in (s or "").split("|") if p.strip()]

    # ---------------- SCAN ----------------
    @property
    def image_roots(self) -> List[str]:
        return self._split(self._get("SCAN", "image_roots"))

    @image_roots.setter
    def image_roots(self, roots: List[str]) -> None:
        self._set("SCAN", "image_roots", "|".join(dict.fromkeys(r for r in roots if r)))

    @property
    def index_directory(self) -> str:
        v = self._get("SCAN", "index_directory").strip()
        return v or str(paths.default_index_dir())

    @index_directory.setter
    def index_directory(self, v: str) -> None:
        v = (v or "").strip()
        self._set("SCAN", "index_directory", "" if v == str(paths.default_index_dir()) else v)

    @property
    def scan_mode(self) -> str:
        v = self._get("SCAN", "last_scan_mode")
        return v if v in SCAN_MODES else "both"

    @scan_mode.setter
    def scan_mode(self, v: str) -> None:
        if v in SCAN_MODES:
            self._set("SCAN", "last_scan_mode", v)

    @property
    def batch_size(self) -> int:
        return self._int("SCAN", "batch_size", 1, 1024)

    @batch_size.setter
    def batch_size(self, v: int) -> None:
        self._set("SCAN", "batch_size", max(1, min(1024, int(v))))

    @property
    def device(self) -> str:
        v = self._get("SCAN", "device")
        return v if v in DEVICES else "auto"

    @device.setter
    def device(self, v: str) -> None:
        if v in DEVICES:
            self._set("SCAN", "device", v)

    @property
    def workers(self) -> int:
        return self._int("SCAN", "workers", 0, 64)

    @workers.setter
    def workers(self, v: int) -> None:
        self._set("SCAN", "workers", max(0, min(64, int(v))))

    @property
    def clip_model(self) -> str:
        return self._get("SCAN", "clip_model").strip() or DEFAULT_CLIP_MODEL

    @clip_model.setter
    def clip_model(self, v: str) -> None:
        v = (v or "").strip()
        if v:
            self._set("SCAN", "clip_model", v)

    @property
    def clip_pretrained(self) -> str:
        return self._get("SCAN", "clip_pretrained").strip() or DEFAULT_CLIP_PRETRAINED

    @clip_pretrained.setter
    def clip_pretrained(self, v: str) -> None:
        v = (v or "").strip()
        if v:
            self._set("SCAN", "clip_pretrained", v)

    @property
    def download_cloud_files(self) -> bool:
        return self._bool("SCAN", "download_cloud_files")

    @download_cloud_files.setter
    def download_cloud_files(self, v: bool) -> None:
        self._set("SCAN", "download_cloud_files", bool(v))

    @property
    def network_workers(self) -> int:
        return self._int("SCAN", "network_workers", 1, 32)

    @network_workers.setter
    def network_workers(self, v: int) -> None:
        self._set("SCAN", "network_workers", max(1, min(32, int(v))))

    # ---------------- DETECTION ----------------
    @property
    def det_conf(self) -> float:
        return self._float("DETECTION", "confidence", 0.01, 0.99)

    @det_conf.setter
    def det_conf(self, v: float) -> None:
        self._set("DETECTION", "confidence", round(float(v), 3))

    @property
    def det_iou(self) -> float:
        return self._float("DETECTION", "iou_threshold", 0.05, 0.95)

    @det_iou.setter
    def det_iou(self, v: float) -> None:
        self._set("DETECTION", "iou_threshold", round(float(v), 3))

    @property
    def det_imgsz(self) -> int:
        return self._int("DETECTION", "image_size", 160, 1920)

    @det_imgsz.setter
    def det_imgsz(self, v: int) -> None:
        self._set("DETECTION", "image_size", max(160, min(1920, int(v))))

    @property
    def min_box_ratio(self) -> float:
        return self._float("DETECTION", "min_box_ratio", 0.0, 0.5)

    @min_box_ratio.setter
    def min_box_ratio(self, v: float) -> None:
        self._set("DETECTION", "min_box_ratio", round(max(0.0, min(0.5, float(v))), 4))

    # ---------------- UI ----------------
    @property
    def topk(self) -> int:
        return self._int("UI", "default_topk", 1, 200)

    @topk.setter
    def topk(self, v: int) -> None:
        self._set("UI", "default_topk", max(1, min(200, int(v))))

    @property
    def port(self) -> int:
        return self._int("UI", "port", 1024, 65535)

    @port.setter
    def port(self, v: int) -> None:
        self._set("UI", "port", max(1024, min(65535, int(v))))

    @property
    def window_geometry(self) -> str:
        return self._get("UI", "window_geometry")

    @window_geometry.setter
    def window_geometry(self, v: str) -> None:
        self._set("UI", "window_geometry", v)

    @property
    def open_browser_on_start(self) -> bool:
        return self._bool("UI", "open_browser_on_start")

    @open_browser_on_start.setter
    def open_browser_on_start(self, v: bool) -> None:
        self._set("UI", "open_browser_on_start", bool(v))

    @property
    def theme(self) -> str:
        v = self._get("UI", "theme").strip().lower()
        return v if v in ("dark", "light") else "dark"

    @theme.setter
    def theme(self, v: str) -> None:
        v = (v or "").strip().lower()
        if v in ("dark", "light"):
            self._set("UI", "theme", v)

    # ---------------- STARTUP ----------------
    def get_startup(self, key: str) -> bool:
        return self._bool("STARTUP", key)

    def set_startup(self, key: str, v: bool) -> None:
        if key not in DEFAULTS["STARTUP"]:
            raise KeyError(key)
        self._set("STARTUP", key, bool(v))

    # ---------------- NETWORK ----------------
    @property
    def network_shares(self) -> List[str]:
        return self._split(self._get("NETWORK", "shares"))

    def add_network_share(self, share: str) -> None:
        items = [x for x in self.network_shares if x.lower() != share.lower()]
        self._set("NETWORK", "shares", "|".join(items + [share]))

    def remove_network_share(self, share: str) -> None:
        items = [x for x in self.network_shares if x.lower() != share.lower()]
        self._set("NETWORK", "shares", "|".join(items))

    @property
    def reconnect_on_start(self) -> bool:
        return self._bool("NETWORK", "reconnect_on_start")

    # ---------------- GDRIVE ----------------
    @property
    def gdrive_client_id(self) -> str:
        return self._get("GDRIVE", "client_id").strip()

    @gdrive_client_id.setter
    def gdrive_client_id(self, v: str) -> None:
        self._set("GDRIVE", "client_id", (v or "").strip())

    @property
    def gdrive_client_secret(self) -> str:
        return self._get("GDRIVE", "client_secret").strip()

    @gdrive_client_secret.setter
    def gdrive_client_secret(self, v: str) -> None:
        self._set("GDRIVE", "client_secret", (v or "").strip())

    @property
    def gdrive_accounts(self) -> List[str]:
        return self._split(self._get("GDRIVE", "accounts"))

    def add_gdrive_account(self, account: str) -> None:
        account = (account or "").strip()
        if not account:
            return
        items = [x for x in self.gdrive_accounts if x.lower() != account.lower()]
        self._set("GDRIVE", "accounts", "|".join(items + [account]))

    def remove_gdrive_account(self, account: str) -> None:
        items = [x for x in self.gdrive_accounts if x.lower() != (account or "").lower()]
        self._set("GDRIVE", "accounts", "|".join(items))

    @property
    def gdrive_folder_labels(self) -> Dict[str, str]:
        try:
            v = json.loads(self._get("GDRIVE", "folder_labels") or "{}")
            return v if isinstance(v, dict) else {}
        except ValueError:
            return {}

    def set_gdrive_folder_label(self, uri: str, label: str) -> None:
        labels = self.gdrive_folder_labels
        if label:
            labels[uri] = label
        else:
            labels.pop(uri, None)
        self._set("GDRIVE", "folder_labels", json.dumps(labels, ensure_ascii=False))

    @property
    def gdrive_thumb_size(self) -> int:
        return self._int("GDRIVE", "thumb_size", 256, 4096)

    @gdrive_thumb_size.setter
    def gdrive_thumb_size(self, v: int) -> None:
        self._set("GDRIVE", "thumb_size", max(256, min(4096, int(v))))

    @property
    def gdrive_workers(self) -> int:
        return self._int("GDRIVE", "workers", 1, 16)

    @gdrive_workers.setter
    def gdrive_workers(self, v: int) -> None:
        self._set("GDRIVE", "workers", max(1, min(16, int(v))))

    # ---------------- RECENT ----------------
    @property
    def recent_scan_paths(self) -> List[str]:
        return self._split(self._get("RECENT", "recent_scan_paths"))

    def add_recent_scan_path(self, p: str) -> None:
        self._push_recent("recent_scan_paths", p, 10)

    @property
    def recent_index_dirs(self) -> List[str]:
        return self._split(self._get("RECENT", "recent_index_dirs"))

    def add_recent_index_dir(self, p: str) -> None:
        self._push_recent("recent_index_dirs", p, 5)

    def _push_recent(self, key: str, p: str, limit: int) -> None:
        if not p:
            return
        items = [x for x in self._split(self._get("RECENT", key)) if x != p]
        items.insert(0, p)
        self._set("RECENT", key, "|".join(items[:limit]))
