"""Điểm vào GUI Launcher — mở Desktop App thống nhất + helper hiển thị root đám mây."""

from __future__ import annotations

from typing import List, Optional, Tuple

from . import cloud


def root_display(value: str) -> str:
    """Chuỗi hiển thị trong danh sách thư mục ảnh.

    Thư mục thường giữ nguyên; root đám mây ``gdrive://a@b.com/<id>#My Drive › Ảnh``
    -> ``☁ Google Drive · a@b.com › My Drive › Ảnh``. Giá trị lưu vẫn là URI gốc.
    """
    s = str(value or "")
    if not cloud.is_cloud(s):
        return s
    try:
        u = cloud.CloudURI.parse(s)
    except ValueError:
        return s
    label = cloud.root_label(s) or u.root_ref or "?"
    return f"☁ {cloud.PROVIDER_LABELS.get(u.scheme, u.scheme)} · {u.account} › {label}"


def cloud_account_of(value: str) -> Optional[Tuple[str, str]]:
    """(scheme, account) của một root đám mây; None nếu là thư mục thường."""
    if not cloud.is_cloud(value):
        return None
    try:
        u = cloud.CloudURI.parse(value)
    except ValueError:
        return None
    return u.scheme, u.account.lower()


def same_root(a: str, b: str) -> bool:
    """So khớp root (bỏ phần ``#tên hiển thị`` của root đám mây)."""
    if cloud.is_cloud(a) or cloud.is_cloud(b):
        return cloud.strip_label(a) == cloud.strip_label(b)
    return a == b


def nested_cloud_root(new: str, existing: List[str]) -> Optional[Tuple[str, bool]]:
    """Root đám mây đã thêm (cùng tài khoản) lồng với ``new`` theo nhãn đường dẫn
    (``A › B`` nằm trong ``A``): ``(root đó, new_nằm_trong_nó)``; không có -> None."""
    acct = cloud_account_of(new)
    segs = cloud.root_label(new).split(" › ")
    if acct is None or not segs[0]:
        return None
    for old in existing:
        if cloud_account_of(old) != acct or same_root(old, new):
            continue
        o = cloud.root_label(old).split(" › ")
        if not o[0] or len(o) == len(segs):
            continue
        n = min(len(o), len(segs))
        if o[:n] == segs[:n]:
            return old, len(o) < len(segs)
    return None


def main(argv: Optional[List[str]] = None) -> int:
    from .desktop import main as _desktop_main
    return _desktop_main(argv)
