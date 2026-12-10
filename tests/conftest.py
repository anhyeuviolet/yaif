import sys
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _isolated_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("IMAGEFINDER_DATA_DIR", str(tmp_path / "data"))
    from imagefinder import paths
    paths.data_dir.cache_clear()
    paths.is_portable.cache_clear()
    yield
    paths.data_dir.cache_clear()
    paths.is_portable.cache_clear()


DIM = 16


class FakeEmbedder:
    """Embedding xác định từ màu trung bình của ảnh (không cần torch)."""

    def preprocess(self, img):
        a = np.asarray(img.resize((4, 4)), dtype="float32").reshape(-1)[:DIM] + 1.0
        return a / np.linalg.norm(a)

    def embed_tensors(self, tensors):
        v = np.stack(tensors).astype("float32")
        return v / np.linalg.norm(v, axis=1, keepdims=True)

    def embed_images(self, images):
        return self.embed_tensors([self.preprocess(i) for i in images])

    def embed_text(self, texts):
        vecs = []
        for t in texts:
            b = np.zeros(DIM, dtype="float32")
            for i, ch in enumerate((t or "").encode("utf-8")):
                b[i % DIM] += (ch + 1)
            if np.linalg.norm(b) == 0:
                b[0] = 1.0
            vecs.append(b / np.linalg.norm(b))
        return np.stack(vecs).astype("float32")


class FakeDetector:
    """Mỗi ảnh: 1 box ở nửa trái."""

    def __init__(self):
        self.calls = 0

    def detect(self, images):
        self.calls += len(images)
        out = []
        for im in images:
            w, h = im.size
            out.append([(0, 0, w // 2, h, "thing", 0.9)])
        return out


def make_image(path: Path, color, size=(64, 48), exif_orientation=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", size, color)
    # thêm hoạ tiết để phash khác nhau
    for x in range(0, size[0], 7):
        for y in range(0, size[1], 5):
            im.putpixel((x, y), tuple((c + x * 3 + y) % 256 for c in color))
    kw = {}
    if exif_orientation:
        ex = Image.Exif()
        ex[0x0112] = exif_orientation
        kw["exif"] = ex
    im.save(path, **kw)
    return path


@pytest.fixture
def fake_embedder():
    return FakeEmbedder()


@pytest.fixture
def library(tmp_path):
    lib = tmp_path / "photos"
    colors = [(200, 10, 10), (10, 200, 10), (10, 10, 200), (200, 200, 10), (10, 200, 200), (90, 90, 90)]
    files = []
    for i, c in enumerate(colors):
        sub = lib / ("a" if i % 2 else "b")
        files.append(make_image(sub / f"img{i}.jpg", c))
    (lib / "notes.txt").write_text("x")
    return lib, files
