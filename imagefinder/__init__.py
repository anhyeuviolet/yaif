"""Yet Another Image Finder — tìm ảnh theo nội dung (CLIP / SigLIP 2 + FAISS) và theo vật thể (YOLO)."""

__version__ = "3.1.0"
APP_NAME = "ImageFinder"
APP_DISPLAY_NAME = "Yet Another Image Finder"

# Giá trị lúc khởi động. Khi chạy YOLO trên CPU, ultralytics tự đặt CUDA_VISIBLE_DEVICES=-1 cho cả tiến
# trình; tiến trình con thừa hưởng thì mất CUDA, còn DirectML trên card NVIDIA thì sập (0xC0000005).
import os as _os  # noqa: E402

CUDA_VISIBLE_AT_START = _os.environ.get("CUDA_VISIBLE_DEVICES")
