"""Bộ đệm thumbnail trên đĩa cho ảnh trên mây (xem trước trong trang tìm kiếm).

``<data_dir>/cache/thumbs/<sha1(uri|cạnh|mtime)>.jpg`` — ảnh đổi (mtime khác) ->
khoá khác, bản cũ tự bị đẩy ra khi bộ đệm đầy (xoá file ít dùng nhất trước).
"""

from __future__ import annotations

import hashlib
import io
import os
import threading
from pathlib import Path
from typing import Dict, Optional

from PIL import Image

DEFAULT_LIMIT_MB = 512

_lock = threading.Lock()
_key_locks: Dict[str, threading.Lock] = {}
_total: Optional[int] = None       # tổng dung lượng ước tính (byte), None = chưa quét
_limit: Optional[int] = None


def cache_dir() -> Path:
    from .. import paths
    return paths.data_dir() / "cache" / "thumbs"


def limit_bytes() -> int:
    global _limit
    if _limit is None:
        mb = DEFAULT_LIMIT_MB
        try:  # config.py có thể chưa có get_cloud -> dùng mặc định
            from ..config import Config
            v = Config().get_cloud("thumb_cache_mb")
            if v not in (None, ""):
                mb = int(float(v))
        except Exception:
            mb = DEFAULT_LIMIT_MB
        _limit = max(1, mb) * 1024 * 1024
    return _limit


def set_limit_mb(mb: Optional[float]) -> None:
    """Đổi giới hạn (None -> đọc lại từ cấu hình ở lần dùng sau)."""
    global _limit
    _limit = None if mb is None else max(1, int(mb * 1024 * 1024))


def _name(uri: str, max_side: int, mtime) -> str:
    raw = f"{uri}|{int(max_side)}|{int(mtime) if mtime not in (None, '') else ''}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest() + ".jpg"


def cache_path(uri: str, max_side: int, mtime=None) -> Path:
    return cache_dir() / _name(uri, max_side, mtime)


def _key_lock(name: str) -> threading.Lock:
    with _lock:
        lk = _key_locks.get(name)
        if lk is None:
            if len(_key_locks) > 4096:
                _key_locks.clear()
            lk = _key_locks[name] = threading.Lock()
        return lk


def _read(p: Path) -> Optional[Image.Image]:
    try:
        with Image.open(p) as im:
            im.load()
            img = im.convert("RGB")
    except Exception:
        return None
    try:
        os.utime(p, None)  # đánh dấu vừa dùng (LRU theo mtime file)
    except OSError:
        pass
    return img


def _scan_total(d: Path) -> int:
    total = 0
    try:
        with os.scandir(d) as it:
            for e in it:
                if e.name.endswith(".jpg"):
                    try:
                        total += e.stat().st_size
                    except OSError:
                        pass
    except OSError:
        pass
    return total


def _evict(d: Path, limit: int) -> int:
    """Xoá file dùng lâu nhất cho tới khi còn <= 80% giới hạn. Trả về tổng còn lại."""
    files = []
    try:
        with os.scandir(d) as it:
            for e in it:
                if e.name.endswith(".jpg"):
                    try:
                        st = e.stat()
                        files.append((st.st_mtime, st.st_size, e.path))
                    except OSError:
                        pass
    except OSError:
        return 0
    total = sum(f[1] for f in files)
    target = int(limit * 0.8)
    for _, size, path in sorted(files):
        if total <= target:
            break
        try:
            os.remove(path)
            total -= size
        except OSError:
            pass
    return total


def _account(size: int) -> None:
    global _total
    d = cache_dir()
    with _lock:
        if _total is None:
            _total = _scan_total(d)
        else:
            _total += size
        if _total > limit_bytes():
            _total = _evict(d, limit_bytes())


def _fetch(uri: str, max_side: int) -> Image.Image:
    from ..imaging import load_image
    from . import CloudURI, registry

    data = registry.provider_for(uri).fetch_image(CloudURI.parse(uri).item_ref, int(max_side))
    img, _ = load_image(io.BytesIO(data), int(max_side))
    return img


def get_preview(uri: str, max_side: int, mtime=None) -> Image.Image:
    """Ảnh RGB (cạnh dài <= max_side) của file trên mây, ưu tiên bản trong bộ đệm.

    Lỗi mạng / đăng nhập (CloudOffline, CloudAuthError...) được ném ra cho nơi gọi."""
    d = cache_dir()
    name = _name(uri, max_side, mtime)
    p = d / name
    with _key_lock(name):
        if p.is_file():
            img = _read(p)
            if img is not None:
                return img
        img = _fetch(uri, max_side)
        try:
            d.mkdir(parents=True, exist_ok=True)
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=85)
            tmp = p.with_name(f"{name}.{threading.get_ident()}.tmp")
            tmp.write_bytes(buf.getvalue())
            os.replace(tmp, p)
            _account(buf.tell())
        except OSError:
            pass  # không ghi được bộ đệm -> vẫn trả ảnh
        return img


def clear() -> None:
    """Xoá toàn bộ bộ đệm thumbnail."""
    global _total
    d = cache_dir()
    with _lock:
        try:
            for f in d.iterdir():
                try:
                    f.unlink()
                except OSError:
                    pass
        except OSError:
            pass
        _total = 0


def reset_state() -> None:
    """(test) Quên dung lượng / giới hạn đã nhớ."""
    global _total, _limit
    with _lock:
        _total = None
        _limit = None
