"""Cache thumbnail WebP trên đĩa — tránh giải mã lại ảnh từ NAS/đĩa/Google Drive."""

from __future__ import annotations

import hashlib
import io
import os
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from PIL import Image

from . import paths
from .imaging import PREVIEW_MAX_SIDE, load_image, long_path, path_key, prepare_query


class ThumbCache:
    """Cache ảnh thu nhỏ dạng WebP trong ``<data_dir>/cache/thumbs``."""

    def __init__(self, cache_dir: Optional[Path] = None, max_bytes: int = 300 * 1024 * 1024):
        self.dir = Path(cache_dir) if cache_dir else paths.thumbs_dir()
        self.max_bytes = max(10 * 1024 * 1024, int(max_bytes))
        self._lock = threading.Lock()
        self._writes = 0

    def _key(self, kind: str, ident: str, mtime: int, size: int, max_side: int) -> str:
        raw = f"{kind}|{ident}|{int(mtime)}|{int(size)}|{int(max_side)}"
        return hashlib.sha1(raw.encode("utf-8", errors="replace")).hexdigest()

    def _path_for(self, key: str) -> Path:
        return self.dir / key[:2] / f"{key}.webp"

    def _read(self, p: Path) -> Optional[bytes]:
        try:
            data = p.read_bytes()
            now = time.time()
            try:
                os.utime(p, (now, now))
            except OSError:
                pass
            return data
        except OSError:
            return None

    def _write(self, p: Path, data: bytes) -> None:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f"{p.name}.{threading.get_ident()}.tmp")
        try:
            tmp.write_bytes(data)
            os.replace(tmp, p)
        except OSError:
            try:
                tmp.unlink()
            except OSError:
                pass
            return
        with self._lock:
            self._writes += 1
            should_evict = self._writes % 50 == 0
        if should_evict:
            self.evict_if_needed()

    @staticmethod
    def _encode_webp(img: Image.Image) -> bytes:
        buf = io.BytesIO()
        img.save(buf, format="WEBP", quality=82, method=4)
        return buf.getvalue()

    def get_or_create_local(self, path: str, mtime: int = 0, size: int = 0,
                            max_side: int = PREVIEW_MAX_SIDE) -> bytes:
        if not mtime and not size:
            try:
                st = os.stat(long_path(path))
                mtime, size = int(st.st_mtime), int(st.st_size)
            except OSError:
                pass
        key = self._key("local", path_key(path), mtime, size, max_side)
        p = self._path_for(key)
        cached = self._read(p)
        if cached is not None:
            return cached
        img, _ = load_image(path, max_side)
        data = self._encode_webp(img)
        self._write(p, data)
        return data

    def get_or_create_gdrive(self, uri: str, mtime: int, fetcher: Callable[[], bytes],
                             max_side: int = PREVIEW_MAX_SIDE) -> bytes:
        key = self._key("gdrive", uri.lower(), mtime, 0, max_side)
        p = self._path_for(key)
        cached = self._read(p)
        if cached is not None:
            return cached
        raw = fetcher()
        with Image.open(io.BytesIO(raw)) as im:
            img = prepare_query(im, max_side=max_side)
        data = self._encode_webp(img)
        self._write(p, data)
        return data

    def evict_if_needed(self) -> int:
        if not self.dir.exists():
            return 0
        entries = []
        total = 0
        for p in self.dir.rglob("*.webp"):
            try:
                st = p.stat()
                total += st.st_size
                entries.append((st.st_mtime, st.st_size, p))
            except OSError:
                continue
        if total <= self.max_bytes:
            return 0
        entries.sort(key=lambda x: x[0])
        target = int(self.max_bytes * 0.8)
        removed = 0
        for _, sz, p in entries:
            if total <= target:
                break
            try:
                p.unlink()
                total -= sz
                removed += 1
            except OSError:
                pass
        return removed

    def stats(self) -> dict:
        if not self.dir.exists():
            return {"count": 0, "size_bytes": 0, "max_bytes": self.max_bytes, "dir": str(self.dir)}
        count = 0
        total = 0
        for p in self.dir.rglob("*.webp"):
            try:
                total += p.stat().st_size
                count += 1
            except OSError:
                pass
        return {"count": count, "size_bytes": total, "max_bytes": self.max_bytes, "dir": str(self.dir)}

    def clear(self) -> int:
        if not self.dir.exists():
            return 0
        removed = 0
        for p in self.dir.rglob("*"):
            if p.is_file():
                try:
                    p.unlink()
                    removed += 1
                except OSError:
                    pass
        return removed
