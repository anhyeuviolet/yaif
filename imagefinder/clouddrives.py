"""Thư mục đồng bộ đám mây (OneDrive / Google Drive for desktop / Dropbox).

* ``detect_cloud_folders()`` dò đường dẫn thư mục đồng bộ của user hiện tại
  (biến môi trường, registry HKCU, file cấu hình của client) — không cần quyền Admin.
* ``is_placeholder()`` nhận diện file "chỉ có trên mây" (Files On-Demand /
  Cloud Files API): mở file đó để đọc sẽ khiến client tải cả file về máy.
"""

from __future__ import annotations

import json
import os
import string
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Tuple

FILE_ATTRIBUTE_OFFLINE = 0x1000
FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x40000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x400000
PLACEHOLDER_MASK = FILE_ATTRIBUTE_OFFLINE | FILE_ATTRIBUTE_RECALL_ON_OPEN | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS

# Tên thư mục gốc của Google Drive for desktop trên ổ ảo (theo ngôn ngữ).
_GDRIVE_ROOT_NAMES = ("My Drive", "Drive của tôi")


def is_placeholder(st) -> bool:
    """st: kết quả os.stat / DirEntry.stat(). Chỉ Windows có st_file_attributes."""
    return bool(getattr(st, "st_file_attributes", 0) & PLACEHOLDER_MASK)


# ---------------------------------------------------------------------------
# Dò thư mục
# ---------------------------------------------------------------------------
RegReader = Callable[[str], Dict[str, Dict[str, str]]]


def _read_reg_tree(path: str) -> Dict[str, Dict[str, str]]:
    """{tên khoá con ('' = chính khoá): {tên giá trị: dữ liệu chuỗi}} dưới HKCU\\path."""
    out: Dict[str, Dict[str, str]] = {}
    try:
        import winreg
    except ImportError:
        return out

    def values(key) -> Dict[str, str]:
        vals = {}
        i = 0
        while True:
            try:
                name, data, _ = winreg.EnumValue(key, i)
            except OSError:
                break
            if isinstance(data, str):
                vals[name] = data
            i += 1
        return vals

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as k:
            out[""] = values(k)
            i = 0
            while True:
                try:
                    sub = winreg.EnumKey(k, i)
                except OSError:
                    break
                try:
                    with winreg.OpenKey(k, sub) as sk:
                        out[sub] = values(sk)
                except OSError:
                    pass
                i += 1
    except OSError:
        pass
    return out


def _local_letters() -> List[str]:
    """Ký tự ổ cục bộ (bỏ ổ mạng / CD để không bị treo khi kiểm tra)."""
    if os.name != "nt":
        return []
    import ctypes

    k = ctypes.windll.kernel32
    mask = k.GetLogicalDrives()
    out = []
    for i, ch in enumerate(string.ascii_uppercase):
        if mask & (1 << i) and ch not in "AB":
            if k.GetDriveTypeW(f"{ch}:\\") == 3:  # DRIVE_FIXED (Google Drive là ổ ảo kiểu này)
                out.append(f"{ch}:")
    return out


def _find_mount_points(obj) -> Iterable[str]:
    """Tìm giá trị của các khoá có chữ 'mount_point' trong JSON (cấu trúc DriveFS thay đổi theo bản)."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if "mount_point" in str(k).lower() and isinstance(v, str) and v:
                yield v
            else:
                yield from _find_mount_points(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _find_mount_points(v)


def _gdrive_candidates(mount: str) -> List[str]:
    m = mount.strip()
    if len(m) == 1 and m.isalpha():
        m += ":"
    if len(m) == 2 and m[1] == ":":
        m += "\\"
    return [os.path.join(m, n) for n in _GDRIVE_ROOT_NAMES] + [m]


def detect_cloud_folders(env: Optional[Mapping[str, str]] = None,
                         reg: Optional[RegReader] = None,
                         isdir: Callable[[str], bool] = os.path.isdir,
                         letters: Optional[Callable[[], List[str]]] = None) -> List[Tuple[str, str]]:
    """[(nhãn, đường dẫn)] các thư mục đồng bộ tìm thấy, không trùng."""
    env = os.environ if env is None else env
    reg = reg or _read_reg_tree
    letters = letters or _local_letters
    found: List[Tuple[str, str]] = []
    seen = set()

    def add(label: str, p: Optional[str]) -> bool:
        if not p:
            return False
        p = os.path.normpath(os.path.expandvars(p))
        k = os.path.normcase(p)
        if k in seen or not isdir(p):
            return False
        seen.add(k)
        found.append((label, p))
        return True

    # ---- OneDrive ----
    for var in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        p = env.get(var)
        if p:
            add(f"OneDrive ({Path(p).name})" if var == "OneDriveCommercial" else "OneDrive", p)
    for sub, vals in reg(r"Software\Microsoft\OneDrive\Accounts").items():
        if sub:
            p = vals.get("UserFolder")
            if p:
                add("OneDrive" if sub.lower() == "personal" else f"OneDrive ({Path(p).name})", p)

    # ---- Google Drive for desktop ----
    gd = False
    for vals in reg(r"Software\Google\DriveFS").values():
        for name, data in vals.items():
            mounts: List[str] = []
            if "mount_point" in name.lower():
                mounts.append(data)
            elif data.strip().startswith(("{", "[")):
                try:
                    mounts += list(_find_mount_points(json.loads(data)))
                except ValueError:
                    pass
            for m in mounts:
                for c in _gdrive_candidates(m):
                    if add("Google Drive", c):
                        gd = True
                        break
    if not gd:
        home = env.get("USERPROFILE") or str(Path.home())
        for c in [os.path.join(home, "Google Drive"), os.path.join(home, "My Drive")]:
            gd = add("Google Drive", c) or gd
        for letter in letters():
            for n in _GDRIVE_ROOT_NAMES:
                add("Google Drive", os.path.join(letter + "\\", n))

    # ---- Dropbox ----
    for base in (env.get("APPDATA"), env.get("LOCALAPPDATA")):
        if not base:
            continue
        info = os.path.join(base, "Dropbox", "info.json")
        try:
            with open(info, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        for kind in ("personal", "business"):
            p = (data.get(kind) or {}).get("path") if isinstance(data, dict) else None
            add("Dropbox" if kind == "personal" else "Dropbox (business)", p)
    return found
