"""Kế thừa dữ liệu bản portable cũ (TODO mục 1)."""

import json
import shutil

import faiss
import numpy as np
import pytest
from PIL import Image

from imagefinder import doctor, legacy, paths
from imagefinder.config import Config
from imagefinder.drives import canonical_drive
from imagefinder.imaging import load_image, path_key
from imagefinder.index_store import VectorStore, read_jsonl
from imagefinder.indexer import Options, run_indexing
from imagefinder.search_app import GLOBAL_MODE, SearchEngine


def _vec(emb, p):
    img, _ = load_image(p, 448)
    return emb.embed_images([img])


def make_portable(tmp_path, library, emb, model_meta=None):
    """Bản portable cũ: INI kiểu cũ + index có chunk mồ côi + hashes.jsonl riêng.
    5/6 ảnh đã được index (3 trong index.faiss, 2 trong index_chunk_0.faiss)."""
    lib, files = library
    old = tmp_path / "ImageFinder_old"
    old.mkdir()
    (old / "run_portable.bat").write_text("@echo off\n")
    (old / paths.CONFIG_FILENAME).write_text(
        "[SCAN]\n"
        f"image_roots = {lib}\n"
        "index_directory = index\n"
        "batch_size = 32\ndevice = cpu\nlast_scan_mode = global\n"
        "[DETECTION]\nconfidence = 0.4\nimage_size = 800\n"
        "[UI]\nport_range_start = 7999\nport_range_end = 8100\nremember_window_size = true\n"
        "[MIGRATION]\ndone = 1\n"
        "[RECENT]\nrecent_scan_paths = D:\\cu\n", encoding="utf-8")
    g = old / "index" / "global"
    g.mkdir(parents=True)
    vecs = np.concatenate([_vec(emb, f) for f in files[:5]])
    base = faiss.IndexFlatIP(vecs.shape[1])
    base.add(vecs[:3])
    faiss.write_index(base, str(g / "index.faiss"))
    chunk = faiss.IndexFlatIP(vecs.shape[1])
    chunk.add(vecs[3:5])
    faiss.write_index(chunk, str(g / "index_chunk_0.faiss"))
    # Bản cũ: không có mtime/size, phash nằm ở hashes.jsonl
    (g / "paths.jsonl").write_text(
        "".join(json.dumps({"path": str(f), "drive": canonical_drive(f)}) + "\n" for f in files[:5]), encoding="utf-8")
    (g / "hashes.jsonl").write_text(
        "".join(json.dumps({"phash": f"{i:016x}"}) + "\n" for i in range(5)), encoding="utf-8")
    if model_meta:
        (g / "meta.json").write_text(json.dumps(model_meta))
    return old


def test_detect_legacy(tmp_path, library, fake_embedder):
    lib, _ = library
    old = make_portable(tmp_path, library, fake_embedder)
    info = legacy.detect(old)
    assert info.config_path == old / paths.CONFIG_FILENAME
    assert info.index_dir == old / "index"
    assert info.image_roots == [str(lib)]
    st = info.stores["global"]
    assert st.count == 5 and st.chunks == 1 and st.legacy_hashes and st.vectors_file
    assert info.has_index and info.size_bytes > 0
    assert canonical_drive(lib) in info.drives
    assert "5 mục" in info.summary()
    # Chọn nhầm vào thư mục index\ của bản cũ -> vẫn nhận ra thư mục gốc.
    assert legacy.detect(old / "index").folder == old
    assert legacy.model_warnings(info, "ViT-B-32", "laion2b_s34b_b79k") == []
    assert legacy.model_warnings(info, "ViT-L-14", "openai")


def test_detect_rejects_unrelated_folder(tmp_path):
    (tmp_path / "x").mkdir()
    with pytest.raises(legacy.LegacyError):
        legacy.detect(tmp_path / "x")
    with pytest.raises(legacy.LegacyError):
        legacy.detect(tmp_path / "missing")


def test_import_in_place_then_search_and_incremental(tmp_path, library, fake_embedder):
    lib, files = library
    old = make_portable(tmp_path, library, fake_embedder)
    cfg = Config()
    cfg.image_roots = ["E:\\khac"]
    info, target = legacy.import_legacy(old, cfg, copy=False, log=lambda m: None)
    assert target == old / "index"

    c2 = Config()  # đọc lại từ đĩa
    assert c2.path == paths.config_path()
    assert c2.index_directory == str(old / "index")
    assert c2.image_roots == ["E:\\khac", str(lib)]
    assert (c2.batch_size, c2.device, c2.det_conf, c2.det_imgsz, c2.port) == (32, "cpu", 0.4, 800, 7999)
    assert c2.scan_mode == "global"
    assert "D:\\cu" in c2.recent_scan_paths
    assert not c2.cp.has_section("MIGRATION")
    assert not c2.cp.has_option("UI", "port_range_start")

    # Mở tìm kiếm ngay (chỉ đọc, chưa chuyển đổi index cũ) -> có kết quả.
    eng = SearchEngine(target, "cpu", log=lambda m: None)
    eng.embedder = fake_embedder
    hits, _ = eng.search(Image.open(files[0]), "", GLOBAL_MODE, eng.drives, 5, False, 4)
    assert hits and hits[0].path == str(files[0])

    # Cập nhật index: gộp chunk + hashes, chỉ xử lý 1 ảnh mới.
    st = run_indexing([str(lib)], target, Options(mode="global", batch_size=4), fake_embedder,
                      log=lambda m: None)
    assert st["global_added"] == 1
    g = VectorStore(target / "global", "paths.jsonl", "global").open(False)
    assert g.count == g.index.ntotal == 6
    assert not list((target / "global").glob("index_chunk_*"))
    assert not (target / "global" / "hashes.jsonl").exists()
    assert g.records[0]["phash"] == f"{0:016x}"
    assert doctor.check(target) is True


def test_import_copy(tmp_path, library, fake_embedder):
    lib, _ = library
    old = make_portable(tmp_path, library, fake_embedder)
    before = sorted(p.name for p in (old / "index" / "global").iterdir())
    cfg = Config()
    seen = []
    info, target = legacy.import_legacy(old, cfg, copy=True, progress=lambda d, t: seen.append((d, t)),
                                        log=lambda m: None)
    assert target == paths.default_index_dir()
    assert Config().index_directory == str(target)
    assert seen and seen[-1][0] == seen[-1][1] == info.size_bytes
    assert sorted(p.name for p in (target / "global").iterdir()) == before
    assert not target.with_name(target.name + ".importing").exists()
    # Bản gốc không bị đụng tới khi cập nhật bản chép.
    st = run_indexing([str(lib)], target, Options(mode="global"), fake_embedder, log=lambda m: None)
    assert st["global_added"] == 1
    assert sorted(p.name for p in (old / "index" / "global").iterdir()) == before

    # Đích đã có index -> từ chối, không ghi đè.
    with pytest.raises(legacy.LegacyError):
        legacy.copy_index(old / "index", target)


def test_copy_checks_free_space_and_cancel(tmp_path, library, fake_embedder, monkeypatch):
    old = make_portable(tmp_path, library, fake_embedder)
    dst = tmp_path / "dst"
    monkeypatch.setattr(legacy, "free_space", lambda d: 10)
    with pytest.raises(legacy.LegacyError, match="dung lượng"):
        legacy.copy_index(old / "index", dst)
    monkeypatch.setattr(legacy, "free_space", lambda d: None)
    with pytest.raises(legacy.LegacyError, match="huỷ"):
        legacy.copy_index(old / "index", dst, cancelled=lambda: True)
    assert not dst.exists() and not (tmp_path / "dst.importing").exists()


def test_in_place_requires_writable(tmp_path, library, fake_embedder, monkeypatch):
    old = make_portable(tmp_path, library, fake_embedder)
    monkeypatch.setattr(legacy, "dir_writable", lambda d: False)
    with pytest.raises(legacy.LegacyError, match="Sao chép"):
        legacy.import_legacy(old, Config(), copy=False, log=lambda m: None)


def test_doctor_import_cli_then_repair(tmp_path, library, fake_embedder, capsys):
    old = make_portable(tmp_path, library, fake_embedder)
    dst = tmp_path / "idx_copy"
    rc = doctor.main(["import", "--from", str(old), "--copy", "--index", str(dst)])
    out = capsys.readouterr().out
    assert rc == 1  # còn chunk cũ -> check báo cần sửa
    assert "@@PROGRESS" in out and "doctor repair" in out
    assert Config().index_directory == str(dst)
    doctor.repair(dst)
    assert doctor.check(dst) is True
    assert VectorStore(dst / "global", "paths.jsonl", "global").open(False).count == 5


def test_model_mismatch_warning_on_import(tmp_path, library, fake_embedder):
    old = make_portable(tmp_path, library, fake_embedder, {"model": "ViT-L-14", "pretrained": "openai"})
    msgs = []
    legacy.import_legacy(old, Config(), copy=False, settings=False, log=msgs.append)
    assert any("ViT-L-14" in m for m in msgs)


def test_remap_prefix(tmp_path, library, fake_embedder):
    lib, files = library
    out = tmp_path / "index"
    from conftest import FakeDetector
    run_indexing([str(lib)], out, Options(batch_size=4), fake_embedder, lambda: FakeDetector(),
                 log=lambda m: None)
    new_lib = tmp_path / "moved"
    shutil.copytree(lib, new_lib)
    # 1 ảnh đã được index ở cả 2 nơi -> sau khi đổi sẽ trùng, phải gỡ bớt.
    run_indexing([str(new_lib / "a")], out, Options(mode="global", prune=False), fake_embedder,
                 log=lambda m: None)
    n = doctor.remap(out, str(lib), str(new_lib))
    assert n > 0
    g = VectorStore(out / "global", "paths.jsonl", "global").open(False)
    keys = [path_key(r["path"]) for r in g.records]
    assert len(keys) == len(set(keys)) == 6 == g.index.ntotal
    assert all(k.startswith(path_key(new_lib)) for k in keys)
    proc = read_jsonl(out / "objects" / "processed.jsonl")
    assert all(path_key(r["path"]).startswith(path_key(new_lib)) for r in proc)
    # Index lại ở vị trí mới: không có gì cần làm.
    st = run_indexing([str(new_lib)], out, Options(batch_size=4), fake_embedder, lambda: FakeDetector(),
                      log=lambda m: None)
    assert st["global_added"] == 0 and st["objects_added"] == 0
    assert list((out / "backups").iterdir())


def test_pending_marker_from_installer():
    assert legacy.take_pending_marker() is None
    # Inno SaveStringsToUTF8File: UTF-8 có BOM, CRLF; đường dẫn có dấu.
    paths.legacy_marker_path().write_bytes("\ufeffD:\\Ảnh cũ\\ImageFinder\r\n".encode("utf-8"))
    assert legacy.take_pending_marker() == "D:\\Ảnh cũ\\ImageFinder"
    assert not paths.legacy_marker_path().exists()


def test_network_shares_config():
    c = Config()
    c.add_network_share("\\\\nas\\photos")
    c.add_network_share("\\\\NAS\\photos")
    c.add_network_share("\\\\nas\\video")
    c.save()
    c2 = Config()
    assert c2.network_shares == ["\\\\NAS\\photos", "\\\\nas\\video"]
    c2.remove_network_share("\\\\nas\\PHOTOS")
    assert c2.network_shares == ["\\\\nas\\video"]
