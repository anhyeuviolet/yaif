import json

import faiss
import numpy as np

from imagefinder import doctor
from imagefinder.index_store import read_jsonl


def _legacy_index(root, n_vec, recs):
    g = root / "global"
    g.mkdir(parents=True)
    idx = faiss.IndexFlatIP(4)
    idx.add(np.eye(4, dtype="float32")[:n_vec])
    faiss.write_index(idx, str(g / "index.faiss"))
    (g / "paths.jsonl").write_text("".join(json.dumps(r) + "\n" for r in recs), encoding="utf-8")
    return g


def test_check_and_repair(tmp_path):
    root = tmp_path / "index"
    recs = [{"path": "C:/a.jpg", "drive": "c:"}, {"path": "C:/a.jpg"}, {"path": "D:\\b.jpg"},
            {"path": "D:\\c.jpg"}, {"path": "D:\\extra.jpg"}]
    g = _legacy_index(root, 4, recs)
    assert doctor.check(root) is False
    doctor.repair(root)
    out = read_jsonl(g / "paths.jsonl")
    assert [r["path"] for r in out] == ["C:/a.jpg", "D:\\b.jpg", "D:\\c.jpg"]
    assert out[0]["drive"] == "C:"
    assert faiss.read_index(str(g / "index.faiss")).ntotal == 3
    assert list((root / "backups").iterdir())
    assert doctor.check(root) is True


def test_check_empty_objects_dir_is_ok(tmp_path):
    root = tmp_path / "index"
    _legacy_index(root, 1, [{"path": "C:/a.jpg"}])
    (root / "objects").mkdir()
    (root / "objects" / "processed.jsonl").write_text('{"path": "C:/a.jpg"}\n')
    assert doctor.check(root) is True
