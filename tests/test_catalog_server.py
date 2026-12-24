"""Danh mục tệp phía server: API, cấu hình nguồn, chặn mở tệp, tiến trình con thật, scan_images nhiều luồng."""

import os
import threading
import time

import pytest
from fastapi.testclient import TestClient

from imagefinder import indexer, search_app, server
from imagefinder.catalog import catalog_db_path
from imagefinder.catalog.filetypes import DEFAULT_GROUPS, Classifier
from imagefinder.catalog.manager import CatalogManager, inside, top_roots
from imagefinder.catalog.scan import Scanner
from imagefinder.catalog.service import EXIT_BUSY, lock_db
from imagefinder.catalog.service import main as service_main
from imagefinder.catalog.store import Store
from imagefinder.config import Config

win_only = pytest.mark.skipif(os.name != "nt", reason="Windows")


def touch(p, data=b"x"):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


@pytest.fixture
def src(tmp_path):
    r = tmp_path / "nguon"
    for rel in ("Nhà A/mặt bằng.dwg", "Nhà A/phối cảnh.jpg", "Nhà A/dự toán.xlsx", "Nhà A/cai.exe",
                "Nhà A/chi tiết/tủ bếp.skp", "Nhà B/phòng ngủ.max", "Nhà B/ghi chú.txt"):
        touch(r / rel)
    return r


def fill(root):
    s = Store(catalog_db_path())
    rid, did = s.ensure_root(str(root))
    assert Scanner(s, Classifier(DEFAULT_GROUPS), 4).scan_tree(str(root), did).complete
    s.close()


@pytest.fixture
def client(src):
    cfg = Config()
    cfg.image_roots = [str(src)]
    app = server.create_app(cfg=cfg)
    fill(src)
    with TestClient(app) as c:
        c.cfg, c.st = cfg, app.state.app_state
        yield c
    c.st.shutdown()


# ---------------------------------------------------------------- API
def test_search_and_errors(client):
    r = client.get("/api/files/search", params={"q": "nha a mat bang"}).json()
    assert [i["name"] for i in r["items"]] == ["mặt bằng.dwg"] and r["total"] == 1
    assert not r["items"][0]["blocked"]
    bad = client.get("/api/files/search", params={"q": "size:abc"})
    assert bad.status_code == 400 and "kích thước" in bad.json()["detail"]
    assert client.get("/api/files/search", params={"q": "ghi chu"}).json()["total"] == 0  # nhóm tắt


def test_siblings(client, src):
    p = src / "Nhà A" / "phối cảnh.jpg"
    r = client.get("/api/files/siblings", params={"path": str(p)}).json()
    assert r["source"] == "catalog"
    assert {g["id"]: [i["name"] for i in g["items"]] for g in r["groups"]} == {
        "office": ["dự toán.xlsx"], "cad": ["mặt bằng.dwg"]}
    r = client.get("/api/files/siblings", params={"path": str(p), "folder": str(p.parent), "recursive": True}).json()
    assert r["count"] == 3


def test_siblings_without_catalog_reads_folder(client, src, tmp_path):
    client.cfg.set_root_use(str(src), True, False)  # nguồn chỉ dùng cho ảnh
    client.st.catalog.index().close()
    for f in catalog_db_path().parent.iterdir():
        f.unlink()
    client.st.catalog._index = None
    r = client.get("/api/files/siblings", params={"path": str(src / "Nhà A" / "phối cảnh.jpg")}).json()
    assert r["source"] == "live" and r["count"] == 2 and [c["name"] for c in r["crumbs"]] == ["nguon", "Nhà A"]
    other = touch(tmp_path / "ngoai" / "a.pdf")
    assert client.get("/api/files/siblings", params={"path": str(other)}).status_code == 404


@pytest.mark.parametrize("name", ["cai.exe", "cai.EXE.", "cai.exe::$DATA", "phối cảnh.jpg:x.exe", "a.lnk", "..\\Nhà A\\cai.exe",
                                  ".exe", "..bat", ".lnk", "x.pyz", "x.msu", "x.vb", "x.crt", "x.appinstaller", "x.rb"])
def test_open_blocks_executables(client, src, monkeypatch, name):
    opened = []
    monkeypatch.setattr(server, "open_file", lambda p, links=None: opened.append(p) or "ok")
    r = client.post("/api/action/open-file", json={"path": str(src / "Nhà A") + "\\" + name})
    assert r.status_code == 403 and not opened


def test_open_only_inside_sources(client, src, tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr(server, "open_file", lambda p, links=None: opened.append(p) or "ok")
    ok = str(src / "Nhà A" / "mặt bằng.dwg")
    assert client.post("/api/action/open-file", json={"path": ok}).status_code == 200
    out = str(touch(tmp_path / "ngoai" / "mat.pdf"))
    assert client.post("/api/action/open-file", json={"path": out}).status_code == 403
    assert client.post("/api/action/open-file", json={"path": str(src) + "\\..\\ngoai\\mat.pdf"}).status_code == 403
    assert client.post("/api/action/open-file", json={"path": str(src) + "x\\mat.pdf"}).status_code == 403
    img = str(touch(tmp_path / "ngoai" / "anh.jpg"))  # ảnh từ index cũ của nguồn đã gỡ: vẫn mở như trước
    assert client.post("/api/action/open-file", json={"path": img}).status_code == 200
    assert opened == [ok, img]


def test_root_use_and_groups(client, src, tmp_path):
    big = tmp_path / "ca kho"
    big.mkdir()
    client.post("/api/roots/add", json={"path": str(big), "images": False, "files": True})
    assert client.cfg.image_roots == [str(src)] and client.cfg.catalog_roots == [str(src), str(big)]
    items = {i["raw"]: (i["images"], i["files"]) for i in client.get("/api/state").json()["config"]["root_items"]}
    assert items == {str(src): (True, True), str(big): (False, True)}
    assert client.post("/api/roots/use", json={"path": str(src), "images": True, "files": False}).status_code == 200
    assert Config().catalog_roots == [str(big)] and Config().image_roots == [str(src)]  # đã lưu xuống INI
    assert client.post("/api/roots/use", json={"path": str(src)}).status_code == 400
    assert client.post("/api/roots/use", json={"path": "Z:\\la", "files": True}).status_code == 404
    client.post("/api/roots/remove", json={"path": str(big)})
    client.post("/api/roots/remove", json={"path": str(src)})
    assert Config().all_roots == [] and Config().image_only_roots == []

    p = client.post("/api/files/groups", json={"groups": ["cnc", "pdf", "bậy"], "custom_exts": [".TXT"]}).json()
    assert [g["id"] for g in p["groups"] if g["on"]] == ["pdf", "cnc"] and p["custom_exts"] == ["txt"]
    client.post("/api/settings/reset")
    assert Config().catalog_groups == ["pdf", "cnc"] and Config().catalog_custom_exts == ["txt"]
    client.post("/api/files/groups", json={"groups": []})
    assert Config().catalog_groups == []


def test_add_existing_source_adds_use(client, src, tmp_path):
    """Nguồn đang chỉ dùng cho Tệp mà thêm lại từ nút Thêm thư mục thì phải dùng được cho Ảnh."""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(), b.mkdir()
    client.post("/api/roots/add", json={"path": str(a), "images": False})
    client.post("/api/roots/add", json={"path": str(b)})
    assert client.cfg.image_roots == [str(src), str(b)]
    client.post("/api/roots/add", json={"path": str(a)})
    assert str(a) in client.cfg.image_roots and str(a) in client.cfg.catalog_roots
    client.post("/api/roots/use", json={"path": str(b), "images": True, "files": False})
    client.post("/api/roots/add", json={"path": str(b), "images": True, "files": False})
    assert str(b) not in client.cfg.catalog_roots


@win_only
def test_short_name_does_not_hide_type(tmp_path):
    from imagefinder.catalog.filetypes import is_blocked_open
    p = touch(tmp_path / "ten rat dai.library-ms")
    import ctypes
    buf = ctypes.create_unicode_buffer(1024)
    ctypes.windll.kernel32.GetShortPathNameW(str(p), buf, 1024)
    if "~" not in os.path.basename(buf.value):
        pytest.skip("ổ này tắt tên 8.3")
    assert is_blocked_open(buf.value)


def test_old_config_defaults_to_both(tmp_path, src):
    ini = tmp_path / "cu.ini"
    ini.write_text(f"[SCAN]\nimage_roots = {src}|gdrive://a@b/x\n", encoding="utf-8")
    c = Config(ini)
    assert c.catalog_enabled and c.catalog_roots == [str(src)] and c.catalog_groups == list(DEFAULT_GROUPS)
    c.set_root_use(str(src), True, True)
    assert c.image_roots == [str(src), "gdrive://a@b/x"]


def test_top_roots_and_inside():
    assert top_roots(["\\\\n\\s\\a\\b", "\\\\N\\S\\a", "\\\\n\\s\\ab"]) == ["\\\\N\\S\\a", "\\\\n\\s\\ab"]
    assert inside("D:\\x", ["D:\\"]) and inside("d:/x/y", ["D:\\X"]) and not inside("D:\\xy", ["D:\\x"])
    assert not inside("D:\\x\\..\\y", ["D:\\x"])


# ---------------------------------------------------------------- tiến trình con thật
def wait_for(fn, seconds=20.0):
    end = time.time() + seconds
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.1)
    return bool(fn())


class Bus:
    def __init__(self):
        self.events, self.lines = [], []

    def publish(self, e, d):
        self.events.append((e, d))

    def log(self, m):
        self.lines.append(m)


@win_only
def test_worker_process_end_to_end(src):
    cfg, bus = Config(), Bus()
    cfg.image_roots = [str(src)]
    m = CatalogManager(cfg, bus)
    m.sync()
    assert m._proc is None  # chưa start() thì không sinh tiến trình
    m.start()
    try:
        def total(q):
            return m.search(q, "name", False, 50, 0, "")["total"]

        assert wait_for(lambda: total("") == 5), bus.lines
        assert wait_for(lambda: m.payload()["roots"] and m.payload()["roots"][0]["state"] == "watching")
        g = {x["id"]: x["count"] for x in m.payload()["groups"]}
        assert g["cad"] == 1 and g["3d"] == 2 and g["other"] == 1 and g["code"] == 1  # 2 tệp nhóm tắt: chỉ đếm, không lưu tên
        jpg = str(src / "Nhà A" / "phối cảnh.jpg")
        assert m.known_file(jpg) and not m.known_file(jpg + "x")
        touch(src / "Nhà C" / "sảnh.rvt")
        os.remove(jpg)
        assert wait_for(lambda: total("sanh") == 1 and total("phoi canh") == 0)
        assert not m.known_file(jpg)
        cfg.catalog_groups = [*DEFAULT_GROUPS, "code"]
        m.sync()
        assert wait_for(lambda: total("ghi chu") == 1)
        proc = m._proc
        proc.kill()  # tiến trình chết bất ngờ: tự chạy lại
        assert wait_for(lambda: m._proc is not None and m._proc is not proc and m.payload()["running"])
        assert total("sanh") == 1
        cfg.catalog_enabled = False
        m.sync()
        assert m._proc is None and total("") == 0
    finally:
        m.stop()
    assert m._proc is None


@win_only
def test_corrupt_while_running_is_rebuilt(src, tmp_path, monkeypatch):
    """N5: kho hỏng giữa chừng: tiến trình thoát đúng mã 5, server xoá kho và dựng lại."""
    monkeypatch.setattr("imagefinder.catalog.manager.RESTART_SECONDS", (1, 1, 1, 1))
    hook = tmp_path / "hook"
    hook.mkdir()
    flag = tmp_path / "da hong"
    (hook / "sitecustomize.py").write_text(f"""
import os, sqlite3, sys, threading
if "catalog" in sys.argv or True:
    def arm():
        import imagefinder.catalog.store as st
        real = st.Store.commit
        def bad(self):
            if not os.path.exists({str(flag)!r}) and self.con.execute("select count(*) from files").fetchone()[0]:
                open({str(flag)!r}, "w").close()
                raise sqlite3.DatabaseError("database disk image is malformed")
            return real(self)
        st.Store.commit = bad
    import importlib.abc
    class F(importlib.abc.MetaPathFinder):
        def find_spec(self, name, path, target=None):
            if name == "imagefinder.catalog.service":
                sys.meta_path.remove(self)
                arm()
            return None
    sys.meta_path.insert(0, F())
""", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(hook))
    cfg, bus = Config(), Bus()
    cfg.image_roots = [str(src)]
    m = CatalogManager(cfg, bus)
    m.start()
    try:
        assert wait_for(lambda: any("bị hỏng" in x for x in bus.lines)), bus.lines
        assert wait_for(lambda: m.search("", "name", False, 50, 0, "")["total"] == 5), bus.lines
        assert flag.exists()
    finally:
        m.stop()


def test_single_writer(tmp_path, capsys):
    db = tmp_path / "x.db"
    lk = lock_db(db)
    assert lk is not None
    assert service_main(["--db", str(db)]) == EXIT_BUSY
    lk.close()
    assert service_main(["--db", str(db), "--once"]) == 0


def test_corrupt_db_reported(tmp_path, capsys):
    db = tmp_path / "x.db"
    db.write_bytes(b"khong phai sqlite" * 500)
    assert service_main(["--db", str(db), "--once"]) == 5


# ---------------------------------------------------------------- B5
def scan_result(r):
    return (r.files, list(r.files), r.ok_roots, r.failed_dirs, sorted(r.cloud_only))


def test_parallel_scan_images_identical(tmp_path, monkeypatch):
    root = tmp_path / "anh"
    for a in range(6):
        for b in range(5):
            for c in range(4):
                touch(root / f"d{a}" / f"Thư mục {b}" / f"{c}.{'jpg' if c % 2 else 'PNG'}")
            touch(root / f"d{a}" / f"Thư mục {b}" / "sâu" / "z.webp")
        touch(root / f"d{a}" / ".an" / "x.jpg")
    real = os.scandir

    def flaky(p):
        if str(p).endswith("Thư mục 3"):
            raise PermissionError(13, "từ chối")
        time.sleep(0.001 * (hash(str(p)) % 5))
        return real(p)

    monkeypatch.setattr(indexer.os, "scandir", flaky)
    logs = [[], []]
    seq = indexer.scan_images([str(root), str(root / "d1")], threading.Event(), logs[0].append)
    monkeypatch.setattr(indexer, "_scan_workers", lambda r: 8)
    par = indexer.scan_images([str(root), str(root / "d1")], threading.Event(), logs[1].append)
    assert scan_result(seq) == scan_result(par) and logs[0] == logs[1]
    assert len(seq.files) == 6 * 4 * 5 and len(seq.failed_dirs) == 7


def test_file_exists_hint(tmp_path):
    eng = search_app.SearchEngine(tmp_path / "index", "cpu", log=lambda m: None)
    real = touch(tmp_path / "a.jpg")
    assert eng.file_exists(str(real)) and not eng.file_exists(str(tmp_path / "b.jpg"))
    eng.file_exists_hint = lambda p: False  # danh mục không biết thì hỏi đĩa
    assert eng.file_exists(str(real))
    eng.file_exists_hint = lambda p: True
    assert eng.file_exists(str(tmp_path / "b.jpg"))
