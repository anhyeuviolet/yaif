import json

import faiss
import numpy as np

from imagefinder.index_store import VectorStore, read_jsonl


def _vecs(n, d=8, seed=0):
    v = np.random.default_rng(seed).normal(size=(n, d)).astype("float32")
    return v / np.linalg.norm(v, axis=1, keepdims=True)


def _store(tmp_path, writable=True):
    return VectorStore(tmp_path / "global", "paths.jsonl", "global").open(writable)


def test_commit_and_reopen(tmp_path):
    s = _store(tmp_path)
    s.add(_vecs(3), [{"path": f"p{i}"} for i in range(3)])
    assert s.commit() == 3
    s2 = _store(tmp_path, writable=False)
    assert s2.count == 3 and s2.index.ntotal == 3
    assert json.loads((tmp_path / "global" / "meta.json").read_text())["count"] == 3


def test_crash_after_metadata_append_is_truncated(tmp_path):
    s = _store(tmp_path)
    s.add(_vecs(2), [{"path": "a"}, {"path": "b"}])
    s.commit()
    # Mô phỏng crash: metadata đã append nhưng index chưa được thay + dòng ghi dở.
    with open(tmp_path / "global" / "paths.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"path": "c"}) + "\n" + '{"path": "d')
    (tmp_path / "global" / "index.faiss.tmp").write_bytes(b"garbage")
    s2 = _store(tmp_path)
    assert s2.repaired and s2.count == 2 and s2.index.ntotal == 2
    assert [r["path"] for r in read_jsonl(tmp_path / "global" / "paths.jsonl")] == ["a", "b"]
    assert not (tmp_path / "global" / "index.faiss.tmp").exists()


def test_legacy_chunks_and_hashes_are_merged(tmp_path):
    g = tmp_path / "global"
    g.mkdir()
    v = _vecs(5)
    base = faiss.IndexFlatIP(8)
    base.add(v[:2])
    faiss.write_index(base, str(g / "index.faiss"))
    for cid, part in ((0, v[2:4]), (1, v[4:5])):
        c = faiss.IndexFlatIP(8)
        c.add(part)
        faiss.write_index(c, str(g / f"index_chunk_{cid}.faiss"))
    # định dạng rất cũ: dòng là chuỗi; hashes.jsonl riêng
    lines = ['"p0"'] + [json.dumps({"path": f"p{i}", "drive": "C:"}) for i in range(1, 6)]
    (g / "paths.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (g / "hashes.jsonl").write_text("\n".join(json.dumps({"phash": f"{i:016x}"}) for i in range(6)) + "\n")
    s = _store(tmp_path)
    assert s.index.ntotal == 5 and s.count == 5  # dòng thừa p5 bị cắt
    assert not list(g.glob("index_chunk_*"))
    assert s.records[0] == {"path": "p0", "phash": f"{0:016x}"}
    s.ensure_rewritten()
    assert not (g / "hashes.jsonl").exists()
    assert np.allclose(s.index.reconstruct(4), v[4], atol=1e-6)
    recs = read_jsonl(g / "paths.jsonl")
    assert recs[3]["phash"] == f"{3:016x}"


def test_remove_ids_keeps_alignment(tmp_path):
    s = _store(tmp_path)
    v = _vecs(6)
    s.add(v, [{"path": f"p{i}"} for i in range(6)])
    s.commit()
    s.remove_ids([1, 4])
    s2 = _store(tmp_path, writable=False)
    assert [r["path"] for r in s2.records] == ["p0", "p2", "p3", "p5"]
    for i, orig in enumerate([0, 2, 3, 5]):
        assert np.allclose(s2.index.reconstruct(i), v[orig], atol=1e-6)


def test_interrupted_rewrite_rolls_forward(tmp_path):
    s = _store(tmp_path)
    s.add(_vecs(4), [{"path": f"p{i}"} for i in range(4)])
    s.commit()
    g = tmp_path / "global"
    # Mô phỏng: file .new đã ghi đủ + journal, nhưng chưa kịp replace.
    idx = faiss.read_index(str(g / "index.faiss"))
    idx.remove_ids(faiss.IDSelectorBatch(np.array([0], dtype="int64")))
    faiss.write_index(idx, str(g / "index.faiss.new"))
    (g / "paths.jsonl.new").write_text("\n".join(json.dumps({"path": f"p{i}"}) for i in (1, 2, 3)) + "\n")
    (g / "rewrite.pending").write_text(json.dumps({"files": ["index.faiss", "paths.jsonl"]}))
    s2 = _store(tmp_path)
    assert [r["path"] for r in s2.records] == ["p1", "p2", "p3"] and s2.index.ntotal == 3
    assert not (g / "rewrite.pending").exists()


def test_model_mismatch_detected(tmp_path):
    s = _store(tmp_path)
    s.add(_vecs(1), [{"path": "a"}])
    s.commit()
    assert s.check_model("ViT-B-32", "laion2b_s34b_b79k") is None  # index cũ = model mặc định
    assert s.check_model("ViT-L-14", "openai") is not None
