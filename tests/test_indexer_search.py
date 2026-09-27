import os
import threading
import time

import numpy as np
from PIL import Image

from conftest import FakeDetector, make_image
from imagefinder.imaging import load_image, path_key
from imagefinder.index_store import VectorStore
from imagefinder.indexer import Options, run_indexing
from imagefinder.search_app import GLOBAL_MODE, OBJECT_MODE, LoadedIndex, SearchEngine


def _run(lib, out, emb, det=None, **kw):
    opts = Options(batch_size=4, commit_every=3, **kw)
    return run_indexing([str(lib)], out, opts, emb, (lambda: det) if det else None, log=lambda m: None)


def _open(out, sub="global", name="paths.jsonl"):
    return VectorStore(out / sub, name, sub).open(False)


def test_incremental_index_prune_and_stale(tmp_path, library, fake_embedder):
    lib, files = library
    out = tmp_path / "index"
    det = FakeDetector()
    st = _run(lib, out, fake_embedder, det)
    assert st["global_added"] == 6 and st["objects_added"] == 6
    assert det.calls == 6

    # Lần 2: không có gì mới, YOLO không chạy lại.
    det2 = FakeDetector()
    st = _run(lib, out, fake_embedder, det2)
    assert st["global_added"] == 0 and det2.calls == 0

    # Xoá 1 ảnh, sửa 1 ảnh, thêm 1 ảnh.
    os.remove(files[0])
    make_image(files[1], (0, 0, 0))
    os.utime(files[1], (time.time() + 10, time.time() + 10))
    make_image(lib / "new" / "n.png", (1, 2, 3))
    st = _run(lib, out, fake_embedder, FakeDetector())
    g = _open(out)
    keys = [path_key(r["path"]) for r in g.records]
    assert len(keys) == len(set(keys)) == 6
    assert path_key(files[0]) not in keys
    assert g.index.ntotal == 6
    o = _open(out, "objects", "objects.jsonl")
    assert o.count == o.index.ntotal == 6
    # vector của ảnh đã sửa khớp nội dung mới
    i = keys.index(path_key(files[1]))
    img, _ = load_image(files[1], 448)
    assert np.dot(g.index.reconstruct(i), fake_embedder.embed_images([img])[0]) > 0.999


def test_unreachable_root_does_not_prune(tmp_path, library, fake_embedder):
    lib, files = library
    out = tmp_path / "index"
    _run(lib, out, fake_embedder, mode="global")
    opts = Options(mode="global")
    run_indexing([str(tmp_path / "offline_drive")], out, opts, fake_embedder, log=lambda m: None)
    assert _open(out).count == 6


def test_stop_keeps_consistent(tmp_path, library, fake_embedder):
    lib, _ = library
    out = tmp_path / "index"
    stop = threading.Event()

    class StopAfterFirst(type(fake_embedder)):
        def embed_tensors(self, t):
            stop.set()
            return super().embed_tensors(t)

    opts = Options(mode="global", batch_size=2)
    st = run_indexing([str(lib)], out, opts, StopAfterFirst(), stop=stop, log=lambda m: None)
    assert st["stopped"]
    g = _open(out)
    assert g.count == g.index.ntotal == 2
    st = _run(lib, out, fake_embedder, mode="global")
    assert st["global_added"] == 4


def test_exif_rotated_boxes_in_original_coords(tmp_path, fake_embedder):
    lib = tmp_path / "lib"
    make_image(lib / "rot.jpg", (120, 30, 30), size=(80, 40), exif_orientation=6)  # hiển thị 40x80
    out = tmp_path / "index"
    _run(lib, out, fake_embedder, FakeDetector(), mode="object")
    o = _open(out, "objects", "objects.jsonl")
    assert o.records[0]["box"] == [0, 0, 20, 80]


def test_search_engine_filters_and_dedupe(tmp_path, library, fake_embedder, monkeypatch):
    lib, files = library
    # 2 ảnh giống hệt -> near-duplicate
    dup = lib / "b" / "copy.jpg"
    dup.write_bytes(files[0].read_bytes())
    out = tmp_path / "index"
    _run(lib, out, fake_embedder, FakeDetector())

    eng = SearchEngine(out, "cpu", log=lambda m: None)
    eng.embedder = fake_embedder
    eng.detector = FakeDetector()
    q = Image.open(files[0])
    hits, _ = eng.search(q, "", GLOBAL_MODE, eng.drives, 10, True, 4)
    paths_ = [h.path for h in hits]
    assert paths_[0] in (str(files[0]), str(dup))
    assert not (str(files[0]) in paths_ and str(dup) in paths_)
    hits2, _ = eng.search(q, "", GLOBAL_MODE, eng.drives, 10, False, 4)
    assert len(hits2) == 7

    # file bị xoá sau khi index -> không hiện trong kết quả
    os.remove(files[2])
    hits3, _ = eng.search(q, "", GLOBAL_MODE, eng.drives, 10, False, 4)
    assert str(files[2]) not in [h.path for h in hits3]

    hits4, _ = eng.search(q, "", OBJECT_MODE, eng.drives, 10, False, 4)
    assert len({h.path for h in hits4}) == len(hits4)


def test_drive_selector(tmp_path):
    import faiss

    class S:  # store giả
        pass

    s = S()
    v = np.eye(4, dtype="float32")
    s.index = faiss.IndexFlatIP(4)
    s.index.add(v)
    s.records = [{"path": r"C:\a.jpg"}, {"path": r"D:\b.jpg"}, {"path": r"\\srv\sh\c.jpg"}, None]
    li = LoadedIndex.build(s)
    allowed = li.allowed_ids({"D:"})
    D, I = li.search(v[0:1], 3, allowed)
    assert I.tolist() == [1]
    assert li.allowed_ids({"C:", "D:", r"\\srv\sh"}) is None
    assert li.allowed_ids({r"\\srv"}).tolist() == [2]
