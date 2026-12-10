"""Chuẩn hoá ổ đĩa / share mạng — nguồn duy nhất cho toàn bộ ứng dụng.

Trước đây hàm ``canonical_drive`` bị copy ở 4-5 file (app, indexer, tool...),
lệch nhau là index bị chia shard sai. Giữ nguyên logic cũ để tương thích với
trường ``drive`` đã ghi trong index hiện có.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable, List, Optional, Set, Tuple

_SEP = re.compile(r"[\\/]+")
_IP = re.compile(r"(?:\d{1,3}\.){3}\d{1,3}")


def is_gdrive_path(path_str) -> bool:
    return str(path_str or "").strip().lower().startswith("gdrive://")


def canonical_drive(path_str) -> str:
    """Trả về gốc ổ đĩa/share của một đường dẫn.

      - 'C:\\folder'                 -> 'C:'
      - '\\\\server\\share\\dir\\f'  -> '\\\\server\\share'
      - '\\\\server\\dir'            -> '\\\\server'  (khi chỉ có 1 cấp)
      - '/mnt/name/x'                -> '/mnt/name'
      - 'smb://server/share/..'      -> '\\\\server\\share'
    """
    s = str(path_str or "").strip()
    if not s:
        return ""
    lower = s.lower()

    # Google Drive API URI: gdrive://<account>/<id> -> gdrive://<account>
    if lower.startswith("gdrive://"):
        rest = s[len("gdrive://"):].strip("/")
        account = rest.split("/", 1)[0] if rest else ""
        return f"gdrive://{account.lower()}" if account else "gdrive://"

    # Đường dẫn UNC viết bằng '/' ('//server/share') -> đổi sang '\\'.
    if s.startswith("//") and not lower.startswith("//?/"):
        s = "\\\\" + s[2:].replace("/", "\\")

    if s.startswith("\\\\"):
        parts = s.split("\\")
        if len(parts) >= 4 and parts[2] and parts[3]:
            return f"\\\\{parts[2]}\\{parts[3]}"
        if len(parts) >= 3 and parts[2]:
            return f"\\\\{parts[2]}"
        return s

    for scheme in ("smb://", "nfs://", "ftp://", "sftp://"):
        if lower.startswith(scheme):
            segs = [p for p in _SEP.split(s[len(scheme):]) if p]
            if len(segs) >= 2:
                return f"\\\\{segs[0]}\\{segs[1]}"
            if segs:
                return f"\\\\{segs[0]}"
            return s

    if lower.startswith("/mnt/") or lower.startswith("/media/"):
        parts = s.split("/")
        if len(parts) >= 3 and parts[2]:
            return f"/{parts[1]}/{parts[2]}"

    m = re.match(r"^[A-Za-z]:", s)
    if m:
        return m.group(0).upper()

    ip = _IP.search(s)
    if ip:
        segs = [p for p in _SEP.split(s[ip.end():]) if p]
        if segs:
            return f"\\\\{ip.group(0)}\\{segs[0]}"
        return f"\\\\{ip.group(0)}"

    try:
        anchor = str(Path(s).anchor)
        if anchor.rstrip("\\/"):
            return anchor.rstrip("\\/")
        if anchor == "/":
            return "/"
    except Exception:
        pass
    return s


def unc_server_share(drive: str) -> Tuple[Optional[str], Optional[str]]:
    """(server, share|None) nếu drive là UNC; ngược lại (None, None)."""
    if isinstance(drive, str) and drive.startswith("\\\\"):
        parts = drive.split("\\")
        server = parts[2] if len(parts) >= 3 and parts[2] else None
        share = parts[3] if len(parts) >= 4 and parts[3] else None
        return server, share
    return None, None


def condense_drives(drives: Iterable[str]) -> List[str]:
    """Bỏ trùng; nếu đã có '\\\\server\\share' thì ẩn '\\\\server' trần."""
    ds = {d for d in (drives or []) if d}
    servers_with_share = set()
    for d in ds:
        srv, shr = unc_server_share(d)
        if srv and shr:
            servers_with_share.add(srv.lower())
    hidden = set()
    for d in ds:
        srv, shr = unc_server_share(d)
        if srv and shr is None and srv.lower() in servers_with_share:
            hidden.add(d)
    # Ổ cục bộ trước, ổ mạng sau, cloud URI cuối cùng.
    return sorted(ds - hidden, key=lambda x: (is_gdrive_path(x), x.startswith("\\"), x.lower()))


def drive_matches(candidate: str, selected: Set[str]) -> bool:
    """So khớp mềm: '\\\\server' <-> '\\\\server\\share' cùng server."""
    cand = canonical_drive(candidate)
    if cand in selected:
        return True
    if is_gdrive_path(cand):
        cand_l = cand.lower()
        return any(is_gdrive_path(s) and canonical_drive(s).lower() == cand_l for s in selected)
    c_srv, c_shr = unc_server_share(cand)
    if not c_srv:
        return False
    for sel in selected:
        s_srv, s_shr = unc_server_share(sel)
        if not s_srv or s_srv.lower() != c_srv.lower():
            continue
        if c_shr is None and s_shr:
            return True
        if c_shr is not None and s_shr is None:
            return True
        if c_shr and s_shr and c_shr.lower() == s_shr.lower():
            return True
    return False
