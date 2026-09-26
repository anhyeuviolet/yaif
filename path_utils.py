"""Shared path/drive canonicalization utilities.

Single source of truth for canonical_drive(). Previously duplicated across
app.py, indexer.py, migrate_drive_info.py, and fix_object_boundaries.py — drift
between copies could silently mis-shard the index.
"""

import os
import re
from pathlib import Path


def canonical_drive(path_str: str) -> str:
    """Normalize a path to its canonical drive/share root.

      - 'C:\\folder'                 -> 'C:'
      - '\\\\server\\share\\dir\\f'  -> '\\\\server\\share'
      - '\\\\server\\dir'            -> '\\\\server'
      - '/mnt/name/x'                -> '/mnt/name'
      - 'smb://server/share/..'      -> '\\\\server\\share'
    """
    s = str(path_str or '').strip()
    if not s:
        return ''
    lower = s.lower()

    # UNC (Windows)
    if s.startswith('\\\\'):
        parts = s.split('\\')
        if len(parts) >= 4 and parts[2] and parts[3]:
            return f"\\\\{parts[2]}\\{parts[3]}"
        if len(parts) >= 3 and parts[2]:
            return f"\\\\{parts[2]}"
        return s

    # smb://server/share/...
    if lower.startswith('smb://'):
        rest = s[6:]
        segs = [p for p in re.split(r'[\\/]+', rest) if p]
        if len(segs) >= 2:
            return f"\\\\{segs[0]}\\{segs[1]}"
        if segs:
            return f"\\\\{segs[0]}"

    # nfs/ftp/sftp
    for scheme in ('nfs://', 'ftp://', 'sftp://'):
        if lower.startswith(scheme):
            rest = s[len(scheme):]
            segs = [p for p in re.split(r'[\\/]+', rest) if p]
            if len(segs) >= 2:
                return f"\\\\{segs[0]}\\{segs[1]}"
            if segs:
                return f"\\\\{segs[0]}"

    # Unix mounts
    if lower.startswith('/mnt/') or lower.startswith('/media/'):
        parts = s.split('/')
        if len(parts) >= 3 and parts[2]:
            return f"/{parts[1]}/{parts[2]}"

    # Windows drive letter
    m = re.match(r'^[A-Za-z]:', s)
    if m:
        return m.group(0).upper()

    # IP/share detection
    ip = re.search(r'(?:\d{1,3}\.){3}\d{1,3}', s)
    if ip:
        after = s[ip.end():]
        segs = [p for p in re.split(r'[\\/]+', after) if p]
        if segs:
            return f"\\\\{ip.group(0)}\\{segs[0]}"
        return f"\\\\{ip.group(0)}"

    # Fallback anchor
    try:
        anchor = str(Path(s).anchor).rstrip('\\/')
        if anchor:
            return anchor
    except Exception:
        pass
    return s


def get_drive_from_path(path_str: str) -> str:
    """Alias for canonical_drive (backwards-compat)."""
    return canonical_drive(path_str)


def detect_network_path(path_str: str) -> str:
    """Alias for canonical_drive (backwards-compat)."""
    return canonical_drive(path_str)
