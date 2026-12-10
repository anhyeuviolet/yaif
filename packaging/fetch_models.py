"""Tải sẵn trọng số model để đóng gói vào bản cài (máy đích không cần Internet).

    python packaging/fetch_models.py --out dist/ImageFinder/models

Tạo:
    clip_ViT-B-32__laion2b_s34b_b79k.<safetensors|bin>
    yolov8s-oiv7.pt
"""

from __future__ import annotations

import argparse
import shutil
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from imagefinder.config import DEFAULT_CLIP_MODEL, DEFAULT_CLIP_PRETRAINED, DEFAULT_YOLO_MODEL  # noqa: E402

YOLO_RELEASE_BASE = "https://github.com/ultralytics/assets/releases/download/v8.3.0"


def fetch_clip(out: Path, model: str, pretrained: str, cache: Path) -> Path:
    import open_clip

    safe = f"{model}__{pretrained}".replace("/", "_")
    existing = list(out.glob(f"clip_{safe}.*"))
    if existing:
        print(f"CLIP: đã có {existing[0].name}")
        return existing[0]
    cfg = open_clip.get_pretrained_cfg(model, pretrained)
    src = Path(open_clip.download_pretrained(cfg, cache_dir=str(cache)))
    dst = out / f"clip_{safe}{src.suffix or '.bin'}"
    shutil.copy2(src, dst)
    # Kiểm tra nạp được từ file.
    open_clip.create_model_and_transforms(model, pretrained=str(dst), device="cpu")
    print(f"CLIP: {dst} ({dst.stat().st_size / 1e6:.0f} MB)")
    return dst


def fetch_yolo(out: Path, yolo_name: str = DEFAULT_YOLO_MODEL) -> Path:
    dst = out / yolo_name
    if dst.exists() and dst.stat().st_size > 1e6:
        print(f"YOLO: đã có {yolo_name}")
        return dst
    tmp = dst.with_suffix(".part")
    url = f"{YOLO_RELEASE_BASE}/{yolo_name}"
    with urllib.request.urlopen(url, timeout=120) as r, open(tmp, "wb") as f:
        shutil.copyfileobj(r, f)
    tmp.replace(dst)
    print(f"YOLO: {dst} ({dst.stat().st_size / 1e6:.0f} MB)")
    return dst


def main() -> int:
    for stream in (sys.stdout, sys.stderr):  # console Windows mặc định cp1252
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--cache", default=None)
    ap.add_argument("--model", default=DEFAULT_CLIP_MODEL)
    ap.add_argument("--pretrained", default=DEFAULT_CLIP_PRETRAINED)
    ap.add_argument("--yolo", default=DEFAULT_YOLO_MODEL)
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    fetch_yolo(out, a.yolo)
    fetch_clip(out, a.model, a.pretrained, Path(a.cache) if a.cache else out / ".cache")
    shutil.rmtree(out / ".cache", ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
