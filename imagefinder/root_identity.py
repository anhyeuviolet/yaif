"""Định danh máy, thông tin ổ đĩa và nhận diện nguồn ảnh kép (Chữ cái ổ ↔ Path NAS/Local).

Phục vụ kiến trúc Sharded Index v3:
  * Định danh máy ổn định (``get_machine_id``) dựa trên Windows MachineGuid (chỉ đọc,
    không cần Admin) hoặc file UUID trong thư mục dữ liệu người dùng (không nằm trong ``index/``).
  * Quy đổi song phương giữa ổ mạng gắn chữ cái (``Z:\\...``) và đường dẫn UNC IP
    (``\\\\192.168.1.50\\Share\\...``) để cả hai máy tạo cùng một ``shard_id``.
  * Đọc ``Volume Serial Number`` (``GetVolumeInformationW``) cho ổ Local nhằm:
    - Tự nhận ra ổ cứng rời khi đổi chữ cái ổ đĩa (``E:\\Archive`` → ``F:\\Archive``).
    - Cách ly an toàn hai ổ đĩa nội bộ cùng chữ cái ``D:\\`` trên hai máy khác nhau.
"""

from __future__ import annotations

import hashlib
import os
import platform
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from . import netdrive, paths
from .cloud import CloudURI, cloud_drive, drive_label, is_cloud, root_label, strip_label
from .drives import canonical_drive

_DRIVE_LETTER_RE = re.compile(r"^([A-Za-z]):(.*)$")

DRIVE_UNKNOWN = 0
DRIVE_NO_ROOT_DIR = 1
DRIVE_REMOVABLE = 2
DRIVE_FIXED = 3
DRIVE_REMOTE = 4
DRIVE_CDROM = 5
DRIVE_RAMDISK = 6


def _slug(text: str, max_len: int = 24) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "-", str(text or "")).strip("-").lower()
    return (s[:max_len].strip("-") or "root")


def _short_hash(text: str, n: int = 10) -> str:
    return hashlib.sha1(text.encode("utf-8", errors="replace")).hexdigest()[:n]


def _host_prefix() -> str:
    raw = platform.node() or os.environ.get("COMPUTERNAME") or "PC"
    s = re.sub(r"[^A-Za-z0-9]+", "-", raw).strip("-")
    return (s[:14].strip("-") or "PC")


def _read_windows_machine_guid() -> str:
    if os.name != "nt":
        return ""
    try:
        import winreg

        flags = winreg.KEY_READ | getattr(winreg, "KEY_WOW64_64KEY", 0)
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Cryptography",
            0,
            flags,
        ) as k:
            val, _ = winreg.QueryValueEx(k, "MachineGuid")
            return str(val or "").strip()
    except OSError:
        return ""


def _fallback_machine_guid() -> str:
    try:
        data_root = paths._user_data_root()
        data_root.mkdir(parents=True, exist_ok=True)
        marker = data_root / "machine_id.txt"
        if marker.is_file():
            existing = marker.read_text(encoding="utf-8", errors="replace").strip()
            if existing:
                return existing
        uid = str(uuid.uuid4())
        marker.write_text(uid, encoding="utf-8")
        return uid
    except OSError:
        return f"{platform.node()}-{uuid.getnode()}"


def get_machine_id() -> str:
    """Định danh ổn định của máy hiện tại, không phụ thuộc thư mục index/portable."""
    override = (os.environ.get("IMAGEFINDER_MACHINE_ID") or "").strip()
    if override:
        cleaned = re.sub(r"[^A-Za-z0-9_-]", "-", override).strip("-")
        if cleaned:
            return cleaned[:40]
    guid = _read_windows_machine_guid() or _fallback_machine_guid()
    digest = hashlib.sha256(guid.encode("utf-8", errors="replace")).hexdigest()[:8]
    return f"{_host_prefix()}-{digest}"


def win_volume_info(path_str: str) -> Tuple[str, str, int]:
    """Trả về ``(vol_serial_hex_8, vol_label, drive_type)`` cho đường dẫn ổ chữ cái.

    Trả về ``("", "", 0)`` nếu không phải Windows, là đường dẫn mạng/cloud, hoặc ổ không đọc được.
    """
    if os.name != "nt":
        return "", "", 0
    s = str(path_str or "").strip()
    if not s or is_cloud(s) or s.startswith("\\\\") or s.startswith("//"):
        return "", "", 0
    m = _DRIVE_LETTER_RE.match(s)
    if not m:
        return "", "", 0
    root = f"{m.group(1).upper()}:\\"
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
        k32.GetDriveTypeW.restype = wintypes.UINT
        k32.GetVolumeInformationW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPWSTR,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
            wintypes.LPWSTR,
            wintypes.DWORD,
        ]
        k32.GetVolumeInformationW.restype = wintypes.BOOL

        dtype = int(k32.GetDriveTypeW(root))
        if dtype in (DRIVE_UNKNOWN, DRIVE_NO_ROOT_DIR, DRIVE_REMOTE):
            return "", "", dtype

        vol_buf = ctypes.create_unicode_buffer(261)
        serial = wintypes.DWORD(0)
        ok = k32.GetVolumeInformationW(
            root,
            vol_buf,
            261,
            ctypes.byref(serial),
            None,
            None,
            None,
            0,
        )
        if not ok:
            return "", "", dtype
        return f"{int(serial.value):08X}", str(vol_buf.value or ""), dtype
    except Exception:
        return "", "", 0


def list_local_volumes() -> Dict[str, Tuple[str, str, int]]:
    """Quét các ổ đĩa local (FIXED / REMOVABLE): ``{vol_serial: ('D:', label, dtype)}``."""
    out: Dict[str, Tuple[str, str, int]] = {}
    if os.name != "nt":
        return out
    try:
        import ctypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetLogicalDrives.restype = ctypes.c_uint32
        mask = int(k32.GetLogicalDrives())
    except Exception:
        return out
    for i in range(26):
        if not (mask & (1 << i)):
            continue
        letter = f"{chr(65 + i)}:"
        serial, label, dtype = win_volume_info(letter + "\\")
        if serial and dtype in (DRIVE_REMOVABLE, DRIVE_FIXED):
            out[serial] = (letter, label, dtype)
    return out


def normalize_root_path(raw: str) -> str:
    """Chuẩn hoá đường dẫn gốc Local/UNC để lưu binding/so khớp."""
    s = str(raw or "").strip()
    if not s or is_cloud(s):
        return s
    if s.startswith("//") and not s.lower().startswith("//?/"):
        s = "\\\\" + s[2:].replace("/", "\\")
    if s.startswith("\\\\?\\UNC\\"):
        s = "\\\\" + s[8:]
    elif s.startswith("\\\\?\\"):
        s = s[4:]
    p = os.path.normpath(s)
    m = _DRIVE_LETTER_RE.match(p)
    if m:
        letter = m.group(1).upper()
        rest = m.group(2).lstrip("\\/")
        return f"{letter}:\\{rest}" if rest else f"{letter}:\\"
    if p.startswith("\\\\"):
        return p.rstrip("\\")
    return p


def _unc_parts(unc: str) -> Tuple[str, str, str]:
    """Tách ``\\\\server\\share\\sub\\dir`` -> ``(server, share, sub)``."""
    s = normalize_root_path(unc)
    segs = [x for x in s.lstrip("\\").split("\\") if x]
    if not segs:
        return "", "", ""
    srv = segs[0]
    shr = segs[1] if len(segs) >= 2 else ""
    sub = "\\".join(segs[2:]) if len(segs) > 2 else ""
    return srv, shr, sub


def unc_to_canonical_uri(unc: str) -> str:
    srv, shr, sub = _unc_parts(unc)
    if not srv:
        return ""
    base = f"smb://{srv.lower()}"
    if shr:
        base += f"/{shr.lower()}"
    if sub:
        base += "/" + sub.replace("\\", "/").lower()
    return base


def _reverse_mapped_letter(
    unc: str, mapped: Sequence[Tuple[str, str]]
) -> Tuple[str, str]:
    """Từ ``\\\\192.168.1.50\\Share\\Sub`` tìm ngược chữ cái ổ map ``('Z:', 'Z:\\\\Sub')`` nếu có."""
    unc_norm = normalize_root_path(unc)
    unc_k = os.path.normcase(unc_norm)
    best_len = -1
    best = ("", "")
    for letter, remote in mapped or ():
        rem_norm = normalize_root_path(remote)
        if not rem_norm.startswith("\\\\"):
            continue
        rem_k = os.path.normcase(rem_norm).rstrip("\\")
        if unc_k == rem_k or unc_k.startswith(rem_k + "\\"):
            if len(rem_k) > best_len:
                best_len = len(rem_k)
                rest = unc_norm[len(rem_norm.rstrip("\\")):].lstrip("\\/")
                ltr = str(letter).strip().rstrip("\\/")[:2].upper()
                if len(ltr) == 1:
                    ltr += ":"
                best = (ltr, f"{ltr}\\{rest}" if rest else f"{ltr}\\")
    return best


def _forward_mapped_unc(
    local_path: str, mapped: Sequence[Tuple[str, str]], to_unc_fn: Callable[[str], Optional[str]]
) -> Optional[str]:
    unc = to_unc_fn(local_path)
    if unc:
        return normalize_root_path(unc)
    m = _DRIVE_LETTER_RE.match(local_path)
    if not m:
        return None
    ltr = f"{m.group(1).upper()}:"
    rest = m.group(2).lstrip("\\/")
    for ml, remote in mapped or ():
        ml_norm = str(ml).strip().rstrip("\\/")[:2].upper()
        if len(ml_norm) == 1:
            ml_norm += ":"
        if ml_norm == ltr and remote:
            rem = normalize_root_path(remote).rstrip("\\")
            return f"{rem}\\{rest}" if rest else rem
    return None


@dataclass(frozen=True)
class RootIdentity:
    kind: str               # "smb" | "local" | "cloud"
    raw: str
    configured_root: str
    resolved_root: str
    canonical_uri: str
    unc_root: str
    drive_letter: str
    letter_path: str
    vol_serial: str
    vol_label: str
    rel_root: str
    shard_id: str
    display_label: str


def inspect_path(
    raw_path: str,
    *,
    mapped: Optional[Sequence[Tuple[str, str]]] = None,
    vol_info_fn: Optional[Callable[[str], Tuple[str, str, int]]] = None,
    to_unc_fn: Optional[Callable[[str], Optional[str]]] = None,
) -> RootIdentity:
    """Phân tích một đường dẫn nguồn ảnh thành danh tính kép (Chữ cái ổ ↔ Path/UNC)."""
    raw = str(raw_path or "").strip()
    if is_cloud(raw):
        base = strip_label(raw)
        try:
            u = CloudURI.parse(base)
            canon = f"{u.scheme}://{u.account.lower()}/{u.root_ref}" if u.root_ref else f"{u.scheme}://{u.account.lower()}"
            lbl = root_label(raw) or u.root_ref or u.account
            disp = f"☁ {drive_label(u.drive)} · {lbl}"
        except ValueError:
            canon = base
            disp = raw
        sid = f"cloud_{_slug(canon.split('://', 1)[-1], 20)}_{_short_hash(canon, 10)}"
        return RootIdentity(
            kind="cloud",
            raw=raw,
            configured_root=raw,
            resolved_root=base,
            canonical_uri=canon,
            unc_root="",
            drive_letter="",
            letter_path="",
            vol_serial="",
            vol_label="",
            rel_root="",
            shard_id=sid,
            display_label=disp,
        )

    mapped_list = list(mapped) if mapped is not None else list(netdrive.mapped_drives())
    unc_fn = to_unc_fn if to_unc_fn is not None else netdrive.to_unc
    v_fn = vol_info_fn if vol_info_fn is not None else win_volume_info

    norm = normalize_root_path(raw)
    if norm.startswith("\\\\"):
        canon = unc_to_canonical_uri(norm)
        srv, shr, sub = _unc_parts(norm)
        ltr, lpath = _reverse_mapped_letter(norm, mapped_list)
        slug_src = f"{srv}_{shr}_{sub}".strip("_")
        sid = f"smb_{_slug(slug_src, 28)}_{_short_hash(canon, 10)}"
        disp = f"🌐 {ltr} · {norm}" if ltr else f"🌐 {norm}"
        return RootIdentity(
            kind="smb",
            raw=raw,
            configured_root=norm,
            resolved_root=norm,
            canonical_uri=canon,
            unc_root=norm,
            drive_letter=ltr,
            letter_path=lpath,
            vol_serial="",
            vol_label="",
            rel_root=sub,
            shard_id=sid,
            display_label=disp,
        )

    m = _DRIVE_LETTER_RE.match(norm)
    if m:
        ltr = f"{m.group(1).upper()}:"
        rest = m.group(2).lstrip("\\/")
        unc = _forward_mapped_unc(norm, mapped_list, unc_fn)
        if unc and unc.startswith("\\\\"):
            canon = unc_to_canonical_uri(unc)
            srv, shr, sub = _unc_parts(unc)
            slug_src = f"{srv}_{shr}_{sub}".strip("_")
            sid = f"smb_{_slug(slug_src, 28)}_{_short_hash(canon, 10)}"
            return RootIdentity(
                kind="smb",
                raw=raw,
                configured_root=norm,
                resolved_root=norm,
                canonical_uri=canon,
                unc_root=unc,
                drive_letter=ltr,
                letter_path=norm,
                vol_serial="",
                vol_label="",
                rel_root=sub,
                shard_id=sid,
                display_label=f"🌐 {ltr} · {unc}",
            )

        serial, vlabel, _dtype = v_fn(ltr + "\\")
        rel_root = rest
        if serial:
            canon = f"local://{serial.lower()}/" + rel_root.replace("\\", "/").lower()
        else:
            canon = f"local://path/{norm.replace(chr(92), '/').lower()}"
        if not rel_root:
            seed = f"localvol:{serial or norm.lower()}"
            sid = f"local_{ltr[0].lower()}_{_short_hash(seed, 10)}"
            disp = f"💾 {ltr}\\ ({vlabel})" if vlabel else f"💾 {ltr}\\"
        else:
            seed = f"local:{serial}:{norm.lower()}"
            sid = f"local_{_slug(Path(norm).name, 22)}_{_short_hash(seed, 10)}"
            disp = f"📁 {norm}"
        return RootIdentity(
            kind="local",
            raw=raw,
            configured_root=norm,
            resolved_root=norm,
            canonical_uri=canon,
            unc_root="",
            drive_letter=ltr,
            letter_path=norm,
            vol_serial=serial,
            vol_label=vlabel,
            rel_root=rel_root,
            shard_id=sid,
            display_label=disp,
        )

    abs_p = os.path.abspath(norm)
    canon = f"local://path/{abs_p.replace(chr(92), '/').lower()}"
    rel_root = Path(abs_p).name or abs_p
    sid = f"local_{_slug(rel_root, 22)}_{_short_hash(abs_p.lower(), 10)}"
    return RootIdentity(
        kind="local",
        raw=raw,
        configured_root=abs_p,
        resolved_root=abs_p,
        canonical_uri=canon,
        unc_root="",
        drive_letter="",
        letter_path="",
        vol_serial="",
        vol_label="",
        rel_root=rel_root,
        shard_id=sid,
        display_label=f"📁 {abs_p}",
    )


def rel_path_of(file_path: str, root_path: str, cloud_root: Optional[bool] = None) -> str:
    """Tính đường dẫn tương đối chuẩn bên trong Shard từ ``file_path`` và ``root_path``."""
    is_cl = is_cloud(file_path) if cloud_root is None else cloud_root
    if is_cl:
        base = strip_label(root_path).rstrip("/") + "/"
        s = str(file_path)
        if s.startswith(base):
            return s[len(base):]
        try:
            u = CloudURI.parse(s)
            if u.item_ref and u.name:
                return f"{u.item_ref}/{u.name}"
            return "/".join(u.parts[1:]) if len(u.parts) > 1 else s
        except ValueError:
            return s
    r_norm = normalize_root_path(root_path).rstrip("\\/")
    f_norm = normalize_root_path(file_path)
    rk = os.path.normcase(r_norm)
    fk = os.path.normcase(f_norm)
    if fk == rk:
        return ""
    if fk.startswith(rk + os.sep) or (r_norm.endswith(":\\") and fk.startswith(os.path.normcase(r_norm))):
        offset = len(r_norm) if r_norm.endswith(":\\") else len(r_norm) + 1
        return f_norm[offset:].lstrip("\\/")
    try:
        return os.path.relpath(f_norm, r_norm)
    except ValueError:
        return Path(f_norm).name


def rel_path_key(rel_path: str, is_cloud_shard: bool = False) -> str:
    s = str(rel_path or "")
    if is_cloud_shard:
        return s
    return os.path.normcase(s.replace("/", "\\").lstrip("\\"))


def join_root_rel(root_path: str, rel_path: str, cloud_root: Optional[bool] = None) -> str:
    is_cl = is_cloud(root_path) if cloud_root is None else cloud_root
    if is_cl:
        base = strip_label(root_path).rstrip("/")
        rel = str(rel_path or "").lstrip("/")
        return f"{base}/{rel}" if rel else base
    base = normalize_root_path(root_path).rstrip("\\")
    rel = str(rel_path or "").replace("/", "\\").lstrip("\\")
    if _DRIVE_LETTER_RE.match(base + "\\") and len(base) == 2:
        base = base + "\\"
    if not rel:
        return base
    return (base + rel) if base.endswith("\\") else f"{base}\\{rel}"


def canonical_file_id(file_path: str, root_id: RootIdentity, rel_path: str) -> str:
    """Khoá nhận diện duy nhất một file ảnh bất kể đang truy cập qua ổ map hay UNC, cha hay con."""
    if root_id.kind == "cloud" or is_cloud(file_path):
        try:
            u = CloudURI.parse(file_path)
            if u.item_ref:
                return f"{u.scheme}://{u.account.lower()}/{u.item_ref}"
        except ValueError:
            pass
        return str(file_path)
    rel_fwd = str(rel_path or "").replace("\\", "/").lstrip("/").lower()
    if root_id.kind == "smb" and root_id.canonical_uri:
        base = root_id.canonical_uri.rstrip("/")
        return f"{base}/{rel_fwd}" if rel_fwd else base
    if root_id.kind == "local" and root_id.vol_serial:
        base_rel = root_id.rel_root.replace("\\", "/").strip("/").lower()
        full_rel = "/".join(p for p in (base_rel, rel_fwd) if p)
        return f"vol://{root_id.vol_serial.lower()}/{full_rel}"
    return f"path://{os.path.normcase(normalize_root_path(file_path))}"


def expand_folder_query_variants(
    folder_q: str, mapped: Optional[Sequence[Tuple[str, str]]] = None
) -> List[str]:
    """Quy đổi từ khoá lọc thư mục giữa chữ cái ổ map (``Z:\\...``) và UNC (``\\\\ip\\share\\...``)."""
    raw = (folder_q or "").strip()
    if not raw:
        return []
    q_norm = raw.replace("/", "\\").lower()
    variants = [q_norm]
    mapped_list = list(mapped) if mapped is not None else list(netdrive.mapped_drives())

    # 1. Nếu gõ tiền tố chữ cái ổ map (vd Z:\d10 hoặc Z:) -> thêm dạng \\192.168.x.y\share\d10
    m = _DRIVE_LETTER_RE.match(raw.replace("/", "\\"))
    if m:
        ltr = f"{m.group(1).upper()}:"
        rest = m.group(2).lstrip("\\").lower()
        for ml, remote in mapped_list:
            ml_norm = str(ml).strip().rstrip("\\/")[:2].upper()
            if len(ml_norm) == 1:
                ml_norm += ":"
            if ml_norm == ltr and remote:
                rem = normalize_root_path(remote).rstrip("\\").lower()
                variants.append(f"{rem}\\{rest}" if rest else rem)

    # 2. Nếu gõ đường dẫn UNC (vd \\192.168.1.50\Share\d10) -> thêm dạng Z:\d10
    if q_norm.startswith("\\\\"):
        for ml, remote in mapped_list:
            rem = normalize_root_path(remote).rstrip("\\").lower()
            if rem and (q_norm == rem or q_norm.startswith(rem + "\\")):
                ltr = str(ml).strip().rstrip("\\/")[:2].lower()
                if len(ltr) == 1:
                    ltr += ":"
                rest = q_norm[len(rem):].lstrip("\\")
                variants.append(f"{ltr}\\{rest}" if rest else ltr)

    # 3. Hỗ trợ gõ IP/share thiếu dấu \\ đầu (vd 192.168.1.50\Design)
    if not q_norm.startswith("\\\\") and re.match(r"^(?:\d{1,3}\.){3}\d{1,3}\\", q_norm):
        variants.extend(expand_folder_query_variants("\\\\" + q_norm, mapped_list))

    return list(dict.fromkeys(v for v in variants if v))


def path_display_for_drive(drive: str, mapped: Optional[Sequence[Tuple[str, str]]] = None) -> str:
    """Tạo nhãn hiển thị kép cho chip nguồn: ``Z: · \\\\192.168.1.50\\Share`` hoặc ``Google Drive · ...``."""
    d = str(drive or "")
    if is_cloud(d):
        return drive_label(d)
    if d.startswith("\\\\"):
        mapped_list = list(mapped) if mapped is not None else list(netdrive.mapped_drives())
        ltr, _ = _reverse_mapped_letter(d, mapped_list)
        return f"🌐 {ltr} · {d}" if ltr else f"🌐 {d}"
    return d
