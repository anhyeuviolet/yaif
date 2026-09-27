"""Đọc ảnh an toàn, nhanh và nhất quán giữa lúc index và lúc tìm kiếm."""

from __future__ import annotations

import os
from typing import Tuple

from PIL import Image, ImageFile, ImageOps

Image.MAX_IMAGE_PIXELS = None
ImageFile.LOAD_TRUNCATED_IMAGES = True

ALLOWED_EXTS = {".jpg", ".jpeg", ".jpe", ".jfif", ".png", ".bmp", ".webp", ".tif", ".tiff", ".gif"}

# Cạnh dài tối đa khi đưa ảnh vào CLIP / YOLO. CLIP chỉ dùng 224px nên không
# cần giải mã ảnh gốc 6000px: giảm mạnh thời gian đọc và RAM.
MAX_SIDE_FOR_EMB = 1024
PREVIEW_MAX_SIDE = 512

_SWAP_ORIENTATIONS = {5, 6, 7, 8}


def norm_path(p) -> str:
    """Chuẩn hoá đường dẫn để lưu (dấu phân cách thống nhất)."""
    return os.path.normpath(str(p))


def path_key(p) -> str:
    """Khoá so sánh đường dẫn (không phân biệt hoa thường trên Windows)."""
    return os.path.normcase(os.path.normpath(str(p)))


def long_path(p) -> str:
    """Windows: thêm tiền tố \\\\?\\ cho đường dẫn dài >= 260 ký tự (bật LongPathsEnabled
    cần quyền Admin, còn tiền tố này thì không)."""
    s = str(p)
    if os.name != "nt" or len(s) < 240 or s.startswith("\\\\?\\"):
        return s
    s = os.path.abspath(s)
    if s.startswith("\\\\"):
        return "\\\\?\\UNC\\" + s[2:]
    return "\\\\?\\" + s


def short_path(p) -> str:
    """Bỏ tiền tố \\\\?\\ (để lưu vào index / hiển thị)."""
    s = str(p)
    if s.startswith("\\\\?\\UNC\\"):
        return "\\\\" + s[8:]
    if s.startswith("\\\\?\\"):
        return s[4:]
    return s


def load_image(path, max_side: int = MAX_SIDE_FOR_EMB, exif: bool = True) -> Tuple[Image.Image, Tuple[int, int]]:
    """Mở ảnh RGB đã xoay đúng theo EXIF, thu nhỏ để cạnh dài <= max_side.

    Trả về (ảnh, (rộng_gốc, cao_gốc)) — kích thước gốc sau khi xoay EXIF,
    dùng để quy đổi toạ độ box về hệ toạ độ ảnh gốc.
    """
    with Image.open(long_path(path)) as im:
        raw_w, raw_h = w, h = im.size
        try:
            orientation = im.getexif().get(0x0112, 1)
        except Exception:
            orientation = 1
        if not exif:
            orientation = 1
        if orientation in _SWAP_ORIENTATIONS:
            w, h = h, w
        if max_side and im.format == "JPEG" and max(raw_w, raw_h) > max_side:
            # Giải mã JPEG ở độ phân giải thấp hơn (nhanh gấp nhiều lần).
            # draft() trả về ảnh >= kích thước yêu cầu nên chất lượng không giảm.
            scale = max_side / max(raw_w, raw_h)
            try:
                im.draft("RGB", (max(1, int(raw_w * scale)), max(1, int(raw_h * scale))))
            except Exception:
                pass
        if getattr(im, "n_frames", 1) > 1:
            im.seek(0)
        im.load()
        img = _to_rgb(ImageOps.exif_transpose(im) if orientation != 1 else im)
    if max_side and max(img.size) > max_side:
        img.thumbnail((max_side, max_side), Image.Resampling.BICUBIC)
    return img, (w, h)


def _to_rgb(img: Image.Image) -> Image.Image:
    if img.mode == "RGB":
        return img.copy()
    if img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[-1])
        return bg
    if img.mode in ("I;16", "I;16B", "I;16L", "I"):
        return img.point(lambda v: v / 256).convert("L").convert("RGB")
    return img.convert("RGB")


def prepare_query(img: Image.Image, max_side: int = MAX_SIDE_FOR_EMB) -> Image.Image:
    """Chuẩn hoá ảnh query giống hệt lúc index (xoay EXIF, RGB, thu nhỏ)."""
    try:
        img = ImageOps.exif_transpose(img)
    except Exception:
        pass
    img = _to_rgb(img)
    if max(img.size) > max_side:
        img.thumbnail((max_side, max_side), Image.Resampling.BICUBIC)
    return img


def load_preview(path, box=None, max_side: int = PREVIEW_MAX_SIDE) -> Image.Image:
    """Ảnh xem trước; nếu có box (toạ độ ảnh gốc) thì vẽ khung đỏ."""
    img, (w, h) = load_image(path, max_side)
    if box:
        from PIL import ImageDraw

        sx = img.size[0] / max(w, 1)
        sy = img.size[1] / max(h, 1)
        x1, y1, x2, y2 = box
        d = ImageDraw.Draw(img)
        d.rectangle([int(x1 * sx), int(y1 * sy), int(x2 * sx), int(y2 * sy)],
                    outline=(255, 64, 64), width=3)
    return img
