"""Nạp model CLIP / YOLO, chọn thiết bị, tìm file trọng số.

Trọng số được tìm theo thứ tự:
  1. ``<app_dir>/models`` — đóng gói sẵn trong bản cài (không cần mạng).
  2. ``<data_dir>/models`` — đã tải ở lần chạy trước.
  3. Tải từ Internet về ``<data_dir>/models`` (thư mục của user, không cần Admin).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Callable, List, Optional, Sequence

import numpy as np

from . import paths

YOLO_WEIGHTS = "yolov8s.pt"

Log = Callable[[str], None]


def _torch():
    import torch
    return torch


def resolve_device(device: str = "auto", log: Optional[Log] = None) -> str:
    torch = _torch()
    device = (device or "auto").lower()
    has_cuda = False
    try:
        has_cuda = torch.cuda.is_available()
    except Exception:
        pass
    if device == "auto":
        return "cuda" if has_cuda else "cpu"
    if device.startswith("cuda") and not has_cuda:
        if log:
            log("Không tìm thấy GPU CUDA (hoặc torch bản CPU) -> dùng CPU.")
        return "cpu"
    return device


def configure_threads(workers: int = 0) -> None:
    """Giới hạn số luồng torch để máy vẫn dùng được khi đang index."""
    torch = _torch()
    n = os.cpu_count() or 4
    threads = workers if workers > 0 else max(1, n - 1)
    try:
        torch.set_num_threads(threads)
    except Exception:
        pass


def _find_file(name: str) -> Optional[Path]:
    for d in (paths.bundled_models_dir(), paths.models_dir(), paths.app_dir()):
        p = d / name
        if p.is_file():
            return p
    return None


def yolo_weights_path() -> str:
    """Đường dẫn tuyệt đối tới yolov8s.pt. Nếu chưa có, ultralytics sẽ tải về
    đúng đường dẫn này (trong data_dir của user) thay vì thư mục hiện hành."""
    p = _find_file(YOLO_WEIGHTS)
    return str(p) if p else str(paths.models_dir() / YOLO_WEIGHTS)


def clip_weights_file(model: str, pretrained: str) -> Optional[Path]:
    safe = f"{model}__{pretrained}".replace("/", "_")
    for ext in (".safetensors", ".bin", ".pt"):
        p = _find_file(f"clip_{safe}{ext}")
        if p:
            return p
    return None


class ModelLoadError(RuntimeError):
    pass


class ClipEmbedder:
    """Bọc open_clip: embed ảnh (batch) và văn bản -> vector float32 chuẩn hoá."""

    def __init__(self, model: str, pretrained: str, device: str = "auto", log: Optional[Log] = None):
        import open_clip

        torch = _torch()
        self.torch = torch
        self.model_name = model
        self.pretrained = pretrained
        self.device = resolve_device(device, log)
        local = clip_weights_file(model, pretrained)
        src = str(local) if local else pretrained
        if log:
            log(f"Nạp CLIP {model}/{pretrained} trên {self.device}"
                + (f" (file: {local.name})" if local else ""))
        try:
            m, _, prep = open_clip.create_model_and_transforms(model, pretrained=src, device=self.device)
        except Exception as e:
            if local is None:
                raise ModelLoadError(
                    f"Không tải được model CLIP {model}/{pretrained}. Lần chạy đầu cần Internet "
                    f"(truy cập huggingface.co) hoặc dùng bản cài đã đóng gói sẵn model, hoặc chép file "
                    f"clip_{model}__{pretrained}.bin vào {paths.models_dir()}. Chi tiết: {e}") from e
            raise ModelLoadError(f"File model {local} bị hỏng hoặc không đúng loại: {e}") from e
        m.eval()
        self.model = m
        self.preprocess = prep
        self.tokenizer = open_clip.get_tokenizer(model)
        self.use_amp = self.device.startswith("cuda")

    def _encode(self, fn, x) -> np.ndarray:
        torch = self.torch
        with torch.inference_mode():
            if self.use_amp:
                with torch.autocast("cuda", dtype=torch.float16):
                    f = fn(x.to(self.device, non_blocking=True))
            else:
                f = fn(x.to(self.device))
            f = torch.nn.functional.normalize(f.float(), dim=-1)
        return f.cpu().numpy().astype("float32")

    def embed_tensors(self, tensors: Sequence) -> np.ndarray:
        return self._encode(self.model.encode_image, self.torch.stack(list(tensors), 0))

    def embed_images(self, images: Sequence) -> np.ndarray:
        return self.embed_tensors([self.preprocess(im) for im in images])

    def embed_text(self, texts: List[str]) -> np.ndarray:
        return self._encode(self.model.encode_text, self.tokenizer(texts))

    def empty_cache(self) -> None:
        if self.device.startswith("cuda"):
            try:
                self.torch.cuda.empty_cache()
            except Exception:
                pass


class Detector:
    """Bọc YOLO (ultralytics). Nhận ảnh PIL RGB, trả box theo toạ độ ảnh đó."""

    def __init__(self, device: str = "auto", conf: float = 0.25, iou: float = 0.45,
                 imgsz: int = 640, log: Optional[Log] = None):
        try:
            from ultralytics import YOLO
        except Exception as e:
            raise RuntimeError(f"Thiếu thư viện ultralytics: {e}") from e
        self.device = resolve_device(device, log)
        self.conf, self.iou, self.imgsz = conf, iou, imgsz
        w = yolo_weights_path()
        if log:
            log(f"Nạp YOLO {Path(w).name} trên {self.device}")
        try:
            self.model = YOLO(w)
        except Exception as e:
            raise ModelLoadError(
                f"Không nạp/tải được {YOLO_WEIGHTS} (lần đầu cần Internet tới github.com, hoặc chép "
                f"file vào {paths.models_dir()}). Chi tiết: {e}") from e
        self.names = self.model.names

    def detect(self, images: Sequence) -> List[List[tuple]]:
        """Mỗi ảnh -> danh sách (x1, y1, x2, y2, label, conf)."""
        if not images:
            return []
        # ultralytics coi mảng numpy là BGR -> đảo kênh từ RGB.
        arrays = [np.ascontiguousarray(np.asarray(im)[:, :, ::-1]) for im in images]
        results = self.model.predict(source=arrays, device=self.device, conf=self.conf,
                                     iou=self.iou, imgsz=self.imgsz, verbose=False)
        out = []
        for r in results:
            boxes = []
            if r.boxes is not None and len(r.boxes):
                xyxy = r.boxes.xyxy.cpu().numpy()
                cls = r.boxes.cls.cpu().numpy().astype(int)
                confs = r.boxes.conf.cpu().numpy()
                for (x1, y1, x2, y2), c, cf in zip(xyxy, cls, confs):
                    boxes.append((float(x1), float(y1), float(x2), float(y2),
                                  str(self.names.get(int(c), c)), float(cf)))
            out.append(boxes)
        return out
