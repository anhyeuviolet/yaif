"""Index hai lượt, và tự phân tích ảnh mới."""

import subprocess
import sys
import threading
import time

import pytest

from conftest import FakeDetector, make_image
from imagefinder import autoindex, indexer, server
from imagefinder.catalog import catalog_db_path
from imagefinder.catalog.filetypes import DEFAULT_GROUPS, Classifier
from imagefinder.catalog.scan import Scanner
from imagefinder.catalog.store import Store
from imagefinder.config import Config
from imagefinder.indexer import Options, run_indexing
from imagefinder.shard_store import load_shard_mode, shard_dirs


# ---------------------------------------------------------------- hai lượt
def index(lib, out, emb, det, log=lambda m: None, stop=None, **kw):
    return run_indexing([str(lib)], out, Options(batch_size=4, **kw), emb, lambda: det, stop=stop, log=log)


def content(out):
    sd = shard_dirs(out)[0]
    g, o = load_shard_mode(sd, "global"), load_shard_mode(sd, "objects")
    return (sorted((r["rel_path"], r["phash"]) for r in g.records), sorted((r["rel_path"], r["label"], tuple(r["box"])) for r in o.records))


def events(capsys):
    return [x[2:].split() for x in capsys.readouterr().out.splitlines() if x.startswith("@@")]


def test_two_pass_same_result_and_early_commit(tmp_path, library, fake_embedder, monkeypatch, capsys):
    lib, files = library
    (lib / "hong.jpg").write_bytes(b"khong phai anh")
    index(lib, tmp_path / "mot", fake_embedder, FakeDetector())
    assert [e[1] for e in events(capsys) if e[0] == "PHASE"] == ["scan", "index"]

    monkeypatch.setattr(indexer, "TWO_PASS_MIN", 3)
    det, logs = FakeDetector(), []
    st = index(lib, tmp_path / "hai", fake_embedder, det, logs.append)
    ev = events(capsys)
    assert [e[1] for e in ev if e[0] == "PHASE"] == ["scan", "index_global", "index_objects"]
    commits = [i for i, e in enumerate(ev) if e[0] == "COMMIT"]
    assert commits[0] < next(i for i, e in enumerate(ev) if e[:2] == ["PHASE", "index_objects"])
    assert ev[commits[0]][1:] == ["6", "0"]  # tìm bằng hình dùng được trước khi chạy YOLO
    assert content(tmp_path / "mot") == content(tmp_path / "hai")
    assert (st["global_added"], st["objects_added"], st["errors"], st["images_done"], det.calls) == (6, 6, 1, 7, 6)
    assert sum("hong.jpg" in x for x in logs) == 1  # ảnh hỏng chỉ báo một lần
    det = FakeDetector()
    assert index(lib, tmp_path / "hai", fake_embedder, det)["global_added"] == 0 and det.calls == 0


def test_two_pass_stop_then_resume(tmp_path, library, fake_embedder, monkeypatch):
    lib, _ = library
    monkeypatch.setattr(indexer, "TWO_PASS_MIN", 3)
    stop, out = threading.Event(), tmp_path / "i"

    class Stopper(FakeDetector):
        def detect(self, images):
            stop.set()
            return super().detect(images)

    st = index(lib, out, fake_embedder, Stopper(), stop=stop)
    assert st["stopped"] and st["global_added"] == 6 and st["objects_added"] < 6
    det = FakeDetector()
    st = index(lib, out, fake_embedder, det)
    assert st["global_added"] == 0 and len(content(out)[1]) == 6


def test_two_pass_without_yolo(tmp_path, library, fake_embedder, monkeypatch):
    lib, _ = library
    monkeypatch.setattr(indexer, "TWO_PASS_MIN", 3)
    st = index(lib, tmp_path / "i", fake_embedder, None)
    assert st["global_added"] == 6 and st["objects_added"] == 0


# ---------------------------------------------------------------- tự phân tích ảnh mới
@pytest.fixture
def app(tmp_path, monkeypatch):
    lib = tmp_path / "anh"
    make_image(lib / "cu.jpg", (1, 2, 3))
    cfg = Config()
    cfg.image_roots = [str(lib)]
    st = server.create_app(cfg=cfg).state.app_state
    st.lib = lib
    monkeypatch.setattr(autoindex, "QUIET_SECONDS", 0.0)
    monkeypatch.setattr(autoindex, "MIN_GAP_SECONDS", 0.0)
    monkeypatch.setattr(st.catalog, "busy", lambda: False)
    st.runs, st.script, st.done = [], "print('@@DONE 1 0')", None

    def spawn(cmd, args, stdin=False):
        st.runs.append(args)
        roots = [args[i + 1] for i, x in enumerate(args) if x == "--root"] if st.done is None else st.done
        code = f"import json; print('@@ROOTS_OK ' + json.dumps({roots!r}))\n{st.script}"
        return subprocess.Popen([sys.executable, "-X", "utf8", "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    monkeypatch.setattr(server, "spawn", spawn)
    catalog(st)
    yield st
    st.shutdown()


def catalog(st, roots=None):
    s = Store(catalog_db_path())
    for r in roots or [st.lib]:
        rid, did = s.ensure_root(str(r))
        assert Scanner(s, Classifier(DEFAULT_GROUPS), 2).scan_tree(str(r), did).complete
    s.close()


def ticks(st, n=3):
    return any([st.auto_index.check() for _ in range(n)])


def wait_idle(st):
    end = time.time() + 15
    while time.time() < end and (st.jobs.snapshot()["index"]["running"] or st.auto_index._started_marks):
        time.sleep(0.05)
    assert not st.jobs.snapshot()["index"]["running"]


def manual(st):
    st.jobs.start_index(st.cfg)
    wait_idle(st)


def test_never_starts_before_first_manual_index(app):
    make_image(app.lib / "moi.jpg", (9, 9, 9))
    catalog(app)
    assert not ticks(app) and not app.runs


def test_new_and_modified_images_trigger_once(app):
    manual(app)
    assert not ticks(app) and len(app.runs) == 1
    (app.lib / "tai lieu.pdf").write_bytes(b"x")
    catalog(app)
    assert not ticks(app)  # không phải ảnh
    make_image(app.lib / "sau" / "moi.png", (9, 9, 9))
    catalog(app)
    assert ticks(app)
    wait_idle(app)
    assert "--background" in app.runs[-1] and app.runs[-1][:2] == ["--root", str(app.lib)]
    assert not ticks(app)  # đã xong thì không lặp lại
    make_image(app.lib / "cu.jpg", (200, 0, 0), size=(90, 70))
    catalog(app)
    assert ticks(app)
    wait_idle(app)
    (app.lib / "cu.jpg").unlink()
    catalog(app)
    assert not ticks(app) and len(app.runs) == 3


def test_waits_until_copying_is_done(app, monkeypatch):
    manual(app)
    monkeypatch.setattr(autoindex, "QUIET_SECONDS", 0.4)
    make_image(app.lib / "1.jpg", (9, 9, 9))
    catalog(app)
    assert not ticks(app)
    time.sleep(0.3)
    make_image(app.lib / "2.jpg", (9, 0, 9))
    catalog(app)
    assert not ticks(app)
    time.sleep(0.5)
    assert ticks(app)


def test_new_source_waits_for_the_user(app, tmp_path):
    manual(app)
    big = tmp_path / "ca kho"
    make_image(big / "a.jpg", (5, 5, 5))
    app.cfg.image_roots = [str(app.lib), str(big)]
    catalog(app, [app.lib, big])
    assert not ticks(app)
    make_image(app.lib / "moi.jpg", (9, 9, 9))
    catalog(app, [app.lib, big])
    assert ticks(app)
    assert str(big) not in app.runs[-1]


@pytest.mark.parametrize("script", ["print('@@STOPPED 0 0')", "import sys; sys.exit(3)"])
def test_stop_or_failure_backs_off(app, script):
    manual(app)
    app.script = script
    make_image(app.lib / "moi.jpg", (9, 9, 9))
    catalog(app)
    assert ticks(app)
    wait_idle(app)
    assert not ticks(app)
    app.script = "print('@@DONE 1 0')"
    app.auto_index._not_before = 0
    assert ticks(app)  # ảnh vẫn còn nợ, lần sau làm tiếp
    wait_idle(app)
    assert not ticks(app)


def test_can_be_turned_off(app):
    manual(app)
    make_image(app.lib / "moi.jpg", (9, 9, 9))
    catalog(app)
    app.cfg.set_startup("auto_index_new", False)
    assert not ticks(app)


def test_rebuilt_catalog_does_not_lose_new_images(app):
    manual(app)
    app.catalog.index().close()
    app.catalog._index = None
    for f in catalog_db_path().parent.glob("files.db*"):
        f.unlink()
    make_image(app.lib / "moi.jpg", (9, 9, 9))
    catalog(app)
    assert ticks(app)


def test_unfinished_source_keeps_owing(app):
    """Ổ mạng rớt giữa chừng: indexer vẫn thoát êm nhưng không báo nguồn đã trọn."""
    app.done = []
    manual(app)
    app.auto_index._not_before = 0
    make_image(app.lib / "moi.jpg", (9, 9, 9))
    catalog(app)
    assert not ticks(app)  # chưa từng index trọn vẹn: chờ người dùng
    app.done = None
    manual(app)
    make_image(app.lib / "moi2.jpg", (9, 0, 9))
    catalog(app)
    app.done = []
    assert ticks(app)
    wait_idle(app)
    app.auto_index._not_before = 0
    app.done = None
    assert ticks(app)  # còn nợ thì làm lại


@pytest.mark.parametrize("change", [("index_directory", "D:\\khac"), ("clip_model", "ViT-L-14"), ("scan_mode", "global")])
def test_other_index_or_model_waits_for_the_user(app, change):
    manual(app)
    make_image(app.lib / "moi.jpg", (9, 9, 9))
    catalog(app)
    setattr(app.cfg, *change)
    assert not ticks(app)


def test_other_files_changing_do_not_delay(app, monkeypatch):
    manual(app)
    monkeypatch.setattr(autoindex, "QUIET_SECONDS", 0.5)
    make_image(app.lib / "moi.jpg", (9, 9, 9))
    end, started = time.time() + 6, False
    i = 0
    while time.time() < end and not started:
        i += 1
        (app.lib / f"{i}.pdf").write_bytes(b"x")
        catalog(app)
        started = app.auto_index.check()
        time.sleep(0.1)
    assert started


def test_constant_new_images_have_a_deadline(app, monkeypatch):
    manual(app)
    monkeypatch.setattr(autoindex, "QUIET_SECONDS", 60)
    monkeypatch.setattr(autoindex, "MAX_WAIT_SECONDS", 1.0)
    end, started, i = time.time() + 6, False, 0
    while time.time() < end and not started:
        i += 1
        make_image(app.lib / f"{i}.jpg", (i, 9, 9))
        catalog(app)
        started = app.auto_index.check()
        time.sleep(0.1)
    assert started


def test_renamed_folder_counts_and_other_source_does_not(app, tmp_path):
    make_image(app.lib / "a" / "x.jpg", (3, 3, 3))
    other = tmp_path / "khac"
    app.cfg.set_root_use(str(other), False, True)
    catalog(app)
    manual(app)
    for i in range(30):
        make_image(other / f"{i}.jpg", (i, 1, 1))
    catalog(app, [app.lib, other])
    assert not ticks(app)
    (app.lib / "a").rename(app.lib / "b")
    catalog(app)
    assert app.auto_index.pending() == {str(app.lib): 1}


def test_nested_source_goes_along(app):
    child = app.lib / "con"
    make_image(child / "c.jpg", (7, 7, 7))
    app.cfg.image_roots = [str(app.lib), str(child)]
    catalog(app)
    manual(app)
    make_image(app.lib / "moi.jpg", (9, 9, 9))
    catalog(app)
    assert ticks(app)
    assert str(child) in app.runs[-1]
    wait_idle(app)
    make_image(child / "moi.jpg", (9, 9, 0))
    catalog(app)
    assert ticks(app)


def test_shutdown_never_leaves_an_indexer(app):
    manual(app)
    make_image(app.lib / "moi.jpg", (9, 9, 9))
    catalog(app)
    app.shutdown()
    assert not ticks(app)
    with pytest.raises(Exception):
        app.jobs.start_index(app.cfg)


def test_forget_after_deleting_part_of_the_index(app):
    manual(app)
    app.auto_index.forget()
    make_image(app.lib / "moi.jpg", (9, 9, 9))
    catalog(app)
    assert not ticks(app)


def test_indexer_reports_finished_roots(tmp_path, library, fake_embedder, monkeypatch):
    lib, _ = library
    out = tmp_path / "i"
    st = run_indexing([str(lib), str(tmp_path / "khong co")], out, Options(batch_size=4), fake_embedder, lambda: FakeDetector(), log=lambda m: None)
    assert st["roots_ok"] == [str(lib)]
    make_image(lib / "z.jpg", (1, 9, 9))
    st = run_indexing([str(lib)], out, Options(batch_size=4), fake_embedder, lambda: None, log=lambda m: None)
    assert st["roots_ok"] == []  # YOLO không nạp được: còn nợ phần vật thể
    st = run_indexing([str(lib)], out, Options(batch_size=4), fake_embedder, lambda: FakeDetector(), log=lambda m: None)
    assert st["roots_ok"] == [str(lib)]
    st = run_indexing([str(lib)], out, Options(batch_size=4), fake_embedder, lambda: FakeDetector(), log=lambda m: None)
    assert st["roots_ok"] == [str(lib)]  # không có gì mới cũng là trọn vẹn
