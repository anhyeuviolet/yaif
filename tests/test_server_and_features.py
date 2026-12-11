"""Kiểm thử FastAPI backend, ThumbCache, IndexLock, prompt tiếng Việt, lọc & crop."""

import io
import json
import os
import sys

import faiss
import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from conftest import FakeDetector, make_image
from imagefinder import doctor
from imagefinder.config import Config
from imagefinder.imaging import long_path
from imagefinder.index_store import IndexLock, IndexLockedError, VectorStore, read_jsonl
from imagefinder.indexer import Options, run_indexing
from imagefinder.models import format_text_prompts, is_multilingual_model
from imagefinder.search_app import GLOBAL_MODE, OBJECT_MODE, SearchEngine
from imagefinder.server import create_app
from imagefinder.thumbs import ThumbCache


def test_format_text_prompts_vi_and_en():
    assert is_multilingual_model("ViT-B-32-SigLIP2-256") is True
    assert is_multilingual_model("xlm-roberta-base-ViT-B-32") is True
    assert is_multilingual_model("ViT-B-32") is False

    # CLIP tiếng Anh: bọc prompt ensemble
    assert format_text_prompts("red car", "ViT-B-32") == [
        "a photo of red car", "an image of red car", "red car"
    ]
    # CLIP tiếng Anh với từ tiếng Việt: giữ nguyên
    assert format_text_prompts("con mèo trắng", "ViT-B-32") == ["con mèo trắng"]
    # SigLIP2 tiếng Việt: giữ nguyên
    assert format_text_prompts("hoàng hôn trên biển", "ViT-B-32-SigLIP2-256") == [
        "hoàng hôn trên biển"
    ]


def test_index_lock_blocks_concurrent_writer(tmp_path):
    lock1 = IndexLock(tmp_path)
    lock2 = IndexLock(tmp_path)
    lock1.acquire()
    try:
        with pytest.raises(IndexLockedError):
            lock2.acquire()
    finally:
        lock1.release()
    # Sau khi release, khoá lại được bình thường
    with IndexLock(tmp_path):
        assert (tmp_path / ".imagefinder.lock").exists()


def test_doctor_repair_respects_long_path_and_gdrive(tmp_path):
    # Tạo file đường dẫn dài > 260 ký tự trên Windows
    deep = tmp_path / ("sub_" + "a" * 80) / ("sub_" + "b" * 80) / ("sub_" + "c" * 80)
    os.makedirs(long_path(deep), exist_ok=True)
    deep_img = deep / "deep_photo.jpg"
    make_image(deep_img, (10, 20, 30))

    missing_img = tmp_path / "gone.jpg"
    gd_uri = "gdrive://user@gmail.com/file_99"

    root = tmp_path / "index"
    g = root / "global"
    g.mkdir(parents=True)
    idx = faiss.IndexFlatIP(4)
    idx.add(np.eye(4, dtype="float32")[:3])
    faiss.write_index(idx, str(g / "index.faiss"))
    recs = [
        {"path": str(deep_img)},
        {"path": str(missing_img)},
        {"path": gd_uri, "drive": "gdrive://user@gmail.com"},
    ]
    (g / "paths.jsonl").write_text("".join(json.dumps(r) + "\n" for r in recs), encoding="utf-8")

    doctor.repair(root, prune_missing=True)
    out = [r["path"] for r in read_jsonl(g / "paths.jsonl")]
    assert str(deep_img) in out
    assert gd_uri in out
    assert str(missing_img) not in out


def test_thumb_cache_local_and_clear(tmp_path):
    img_path = make_image(tmp_path / "pic.jpg", (200, 120, 60), size=(300, 200))
    cache = ThumbCache(tmp_path / "thumbs")
    b1 = cache.get_or_create_local(str(img_path), mtime=100, size=50, max_side=240)
    assert len(b1) > 20
    # Xoá ảnh gốc -> vẫn đọc được từ cache
    img_path.unlink()
    b2 = cache.get_or_create_local(str(img_path), mtime=100, size=50, max_side=240)
    assert b1 == b2
    st = cache.stats()
    assert st["count"] == 1 and st["size_bytes"] == len(b1)
    assert cache.clear() == 1
    assert cache.stats()["count"] == 0


def test_search_engine_crop_negative_and_filters(tmp_path, library, fake_embedder):
    lib, files = library
    out = tmp_path / "index"
    run_indexing([str(lib)], out, Options(mode="both", batch_size=4),
                 fake_embedder, lambda: FakeDetector(), log=lambda m: None)

    eng = SearchEngine(out, "cpu", log=lambda m: None)
    eng.embedder = fake_embedder
    eng.detector = FakeDetector()

    # detect_query trả về boxes hợp lệ
    q_img = Image.open(files[0])
    det = eng.detect_query(q_img)
    assert det["width"] > 0 and len(det["boxes"]) == 1

    # crop_box + negative_text
    hits_crop, _ = eng.search(
        q_img, "red", GLOBAL_MODE, eng.drives, 10, False, 4,
        negative_text="blue", text_weight=0.4, crop_box=[0.0, 0.0, 0.5, 0.5],
    )
    assert len(hits_crop) > 0

    # folder_prefix filter chỉ giữ thư mục /a/
    hits_a, _ = eng.search(
        q_img, "", GLOBAL_MODE, eng.drives, 10, False, 4,
        folder_prefix=os.sep + "a" + os.sep,
    )
    assert len(hits_a) == 3 and all((os.sep + "a" + os.sep) in h.path for h in hits_a)

    # label_filter trong object mode
    hits_obj, _ = eng.search(q_img, "", OBJECT_MODE, eng.drives, 10, False, 4, label_filter="thing")
    assert len(hits_obj) == 6
    hits_none, _ = eng.search(q_img, "", OBJECT_MODE, eng.drives, 10, False, 4, label_filter="nonexistent")
    assert hits_none == []

    # min_score cao loại bỏ các ảnh không khớp
    hits_high, _ = eng.search(q_img, "", GLOBAL_MODE, eng.drives, 10, False, 4, min_score=0.99)
    assert len(hits_high) >= 1 and all(h.score >= 0.99 for h in hits_high)


def test_fastapi_server_endpoints(tmp_path, library, fake_embedder, monkeypatch):
    lib, files = library
    out = tmp_path / "index"
    run_indexing([str(lib)], out, Options(mode="both", batch_size=4),
                 fake_embedder, lambda: FakeDetector(), log=lambda m: None)

    cfg = Config(tmp_path / "cfg.ini")
    cfg.index_directory = str(out)
    cfg.save()

    eng = SearchEngine(out, "cpu", log=lambda m: None)
    eng.embedder = fake_embedder
    eng.detector = FakeDetector()

    monkeypatch.setattr("imagefinder.paths.thumbs_dir", lambda: tmp_path / "thumbs")
    app = create_app(cfg=cfg, index_dir=out, engine=eng, standalone=False)
    client = TestClient(app)

    r = client.get("/")
    assert r.status_code == 200 and "Yet Another Image Finder" in r.text

    st = client.get("/api/state").json()
    assert st["engine"]["global_count"] == 6
    assert len(st["model_presets"]) >= 4

    # Search bằng upload ảnh + crop_box
    buf = io.BytesIO()
    Image.open(files[0]).save(buf, format="PNG")
    res = client.post(
        "/api/search",
        files={"image": ("q.png", buf.getvalue(), "image/png")},
        data={"mode": OBJECT_MODE, "topk": "5", "crop_box": "[0.0,0.0,0.8,0.8]"},
    )
    assert res.status_code == 200
    payload = res.json()
    assert len(payload["hits"]) == 5
    assert payload["hits"][0]["box_norm"] is not None

    # Thumbnail WebP
    t_res = client.get("/api/thumb", params={"path": str(files[0])})
    assert t_res.status_code == 200 and t_res.headers["content-type"] == "image/webp"

    # detect_query
    d_res = client.post("/api/detect_query", files={"image": ("q.png", buf.getvalue(), "image/png")})
    assert d_res.status_code == 200 and len(d_res.json()["boxes"]) == 1

    # Roots add/remove & settings update
    r_add = client.post("/api/roots/add", json={"path": str(lib)})
    assert r_add.status_code == 200 and str(lib) in r_add.json()["image_roots"]
    r_rem = client.post("/api/roots/remove", json={"path": str(lib)})
    assert r_rem.status_code == 200 and str(lib) not in r_rem.json()["image_roots"]

    s_res = client.post("/api/settings", json={"clip_model": "ViT-B-32-SigLIP2-256", "clip_pretrained": "webli", "theme": "light"})
    assert s_res.status_code == 200
    assert cfg.clip_model == "ViT-B-32-SigLIP2-256" and cfg.theme == "light"

    # Cloud status + Google/Microsoft client config
    cs_res = client.get("/api/cloud/status")
    assert cs_res.status_code == 200
    assert "gdrive" in cs_res.json() and "onedrive" in cs_res.json()

    qs_res = client.get("/api/sources/quick")
    assert qs_res.status_code == 200
    qs_items = qs_res.json()["items"]
    assert isinstance(qs_items, list)
    for it in qs_items:
        assert {"label", "path", "kind", "already_added"} <= set(it.keys())

    gd_res = client.post(
        "/api/cloud/google/client",
        data={"raw_json": json.dumps({"installed": {"client_id": "abc.apps.googleusercontent.com", "client_secret": "xyz"}})},
    )
    assert gd_res.status_code == 200 and gd_res.json()["configured"] is True

    od_res = client.post(
        "/api/cloud/microsoft/client",
        json={"client_id": "11111111-2222-3333-4444-555555555555", "tenant": "common"},
    )
    assert od_res.status_code == 200 and od_res.json()["configured"] is True

    # Clear cache
    c_res = client.post("/api/cache/clear")
    assert c_res.status_code == 200 and c_res.json()["removed"] == 1


def test_fix_console_encoding_handles_none_streams(tmp_path, monkeypatch):
    from imagefinder import paths

    monkeypatch.setenv("IMAGEFINDER_DATA_DIR", str(tmp_path))
    paths.is_portable.cache_clear()
    paths.data_dir.cache_clear()
    old_stream = paths._LOG_STREAM
    try:
        monkeypatch.setattr(sys, "stdout", None)
        monkeypatch.setattr(sys, "stderr", None)
        paths.fix_console_encoding()
        assert sys.stdout is not None
        assert sys.stderr is not None
        assert sys.stdout.isatty() is False
        sys.stderr.write("Xin chào\n")
        sys.stderr.flush()
        log_file = tmp_path / "logs" / "desktop.log"
        assert log_file.exists()
        assert "Xin chào" in log_file.read_text(encoding="utf-8")
    finally:
        if paths._LOG_STREAM is not None and paths._LOG_STREAM is not old_stream:
            try:
                paths._LOG_STREAM.close()
            except OSError:
                pass
            paths._LOG_STREAM = old_stream
        paths.is_portable.cache_clear()
        paths.data_dir.cache_clear()


def test_uvicorn_starts_with_none_stdio(tmp_path, monkeypatch):
    pytest.importorskip("uvicorn")
    import types
    import httpx
    from imagefinder import paths
    from imagefinder.server import start_uvicorn_background
    from imagefinder.winutil import find_free_port

    monkeypatch.setenv("IMAGEFINDER_DATA_DIR", str(tmp_path))
    paths.is_portable.cache_clear()
    paths.data_dir.cache_clear()
    try:
        cfg = Config(tmp_path / "cfg.ini")
        cfg.index_directory = str(tmp_path / "idx")
        app = create_app(cfg=cfg, index_dir=tmp_path / "idx")
        port = find_free_port(18800, span=200)
        assert port is not None

        # Giả lập môi trường PyInstaller GUI: stdio=None và websockets không có __version__
        monkeypatch.setitem(sys.modules, "websockets", types.ModuleType("websockets"))
        monkeypatch.setattr(sys, "stdout", None)
        monkeypatch.setattr(sys, "stderr", None)
        server, thread = start_uvicorn_background(app, port)
        try:
            assert server.started is True
            res = httpx.get(f"http://127.0.0.1:{port}/api/state", timeout=5.0)
            assert res.status_code == 200
        finally:
            server.should_exit = True
            thread.join(timeout=5)
    finally:
        paths.is_portable.cache_clear()
        paths.data_dir.cache_clear()


def test_watch_stdin_pipe_stop_nonblocking():
    import subprocess
    import threading

    from imagefinder import winutil

    code = (
        "import threading, sys; "
        "from imagefinder.indexer import _watch_stdin; "
        "ev = threading.Event(); "
        "_watch_stdin(ev); "
        "import numpy; "
        "print('READY', flush=True); "
        "ok = ev.wait(5.0); "
        "print('STOPPED' if ok else 'TIMEOUT', flush=True); "
        "sys.exit(0 if ok else 2)"
    )
    proc = subprocess.Popen(
        [sys.executable, "-X", "utf8", "-u", "-c", code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=winutil.child_env(),
        **winutil.hidden_popen_kwargs(),
    )
    lines = []

    def reader():
        for raw in iter(proc.stdout.readline, b""):
            lines.append(raw.decode("utf-8", "replace").strip())

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    try:
        import time

        deadline = time.time() + 10.0
        while "READY" not in lines and t.is_alive() and time.time() < deadline:
            time.sleep(0.05)
        assert "READY" in lines, f"Child stalled before READY: {lines}"
        proc.stdin.write(b"STOP\n")
        proc.stdin.flush()
        rc = proc.wait(timeout=5)
        t.join(timeout=2)
        assert rc == 0
        assert "STOPPED" in lines
    finally:
        if proc.stdin:
            try:
                proc.stdin.close()
            except OSError:
                pass
        if proc.poll() is None:
            winutil.terminate_tree(proc)


def test_spawn_index_with_open_stdin_completes(tmp_path):
    import threading

    from imagefinder import winutil

    empty_dir = tmp_path / "empty_pics"
    empty_dir.mkdir()
    out_dir = tmp_path / "idx"

    proc = winutil.spawn(
        "index",
        ["--root", str(empty_dir), "--out", str(out_dir), "--mode", "global"],
        stdin=True,
    )
    lines = []

    def reader():
        for raw in iter(proc.stdout.readline, b""):
            lines.append(raw.decode("utf-8", "replace").strip())

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    try:
        t.join(timeout=15)
        assert not t.is_alive(), f"Indexer hung with open stdin pipe; partial lines={lines}"
        rc = proc.wait(timeout=5)
        assert rc == 0, f"rc={rc}, lines={lines}"
        assert "@@DONE 0 0" in lines
    finally:
        if proc.stdin:
            try:
                proc.stdin.close()
            except OSError:
                pass
        if proc.poll() is None:
            winutil.terminate_tree(proc)


def test_open_in_explorer_smb_unc_paths(monkeypatch):
    from imagefinder import search_app

    unc_spaces = r"\\192.168.1.10\CATALOG\California Side Table\G848.jpg"
    unc_long = r"\\?\UNC\192.168.1.10\CATALOG\California Side Table\G848.jpg"
    unc_comma = r"\\192.168.1.10\CATALOG\Chair, Wood\item,1.jpg"

    monkeypatch.setattr(search_app.os, "name", "nt")
    monkeypatch.setattr(search_app.os.path, "exists", lambda _p: True)

    # 1. Ưu tiên Win32 SHOpenFolderAndSelectItems với đường dẫn UNC chuẩn hoá
    shell_calls = []
    popen_calls = []
    monkeypatch.setattr(search_app, "_shell_open_and_select_win", lambda p: (shell_calls.append(p) or True))
    monkeypatch.setattr(search_app.subprocess, "Popen", lambda cmd, **kw: popen_calls.append(cmd))

    msg = search_app.open_in_explorer(unc_long)
    assert "G848.jpg" in msg
    assert shell_calls == [unc_spaces]
    assert popen_calls == []

    # 2. Dự phòng khi SHOpenFolderAndSelectItems trả False: truyền chuỗi thô /select,"<UNC>"
    monkeypatch.setattr(search_app, "_shell_open_and_select_win", lambda _p: False)
    msg2 = search_app.open_in_explorer(unc_spaces)
    assert "G848.jpg" in msg2
    assert popen_calls == [f'explorer.exe /select,"{unc_spaces}"']

    # 3. Dự phòng khi đường dẫn UNC chứa dấu phẩy: mở thẳng thư mục cha bằng os.startfile
    startfile_calls = []
    monkeypatch.setattr(search_app.os, "startfile", lambda p: startfile_calls.append(p), raising=False)
    msg3 = search_app.open_in_explorer(unc_comma)
    assert "item,1.jpg" in msg3
    assert startfile_calls == [r"\\192.168.1.10\CATALOG\Chair, Wood"]


def test_static_no_cache_and_results_scroll(tmp_path):
    cfg = Config(tmp_path / "cfg.ini")
    cfg.index_directory = str(tmp_path / "idx")
    app = create_app(cfg=cfg, index_dir=tmp_path / "idx")
    client = TestClient(app)

    r_html = client.get("/")
    assert r_html.status_code == 200
    assert 'class="results-scroll"' in r_html.text

    r_css = client.get("/static/app.css")
    assert r_css.status_code == 200
    assert "no-cache" in r_css.headers.get("cache-control", "")
    assert ".results-scroll" in r_css.text
    assert "grid-auto-rows: max-content" in r_css.text
