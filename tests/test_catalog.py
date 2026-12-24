"""Danh mục tệp (Tìm tệp): loại tệp, câu tìm, kho, quét, nghe thay đổi."""

import os
import shutil
import threading
import time
from datetime import date

import pytest

from imagefinder.catalog import scan as scanmod
from imagefinder.catalog.engine import CatalogIndex, crumbs
from imagefinder.catalog.filetypes import (DEFAULT_GROUPS, GROUP_IDS, Classifier, clean_exts, ext_of, fold,
                                           is_blocked_open)
from imagefinder.catalog.query import QueryError, _date_span, _day, parse
from imagefinder.catalog.scan import Scanner, list_dir
from imagefinder.catalog.service import Service, Settings
from imagefinder.catalog.store import Store
from imagefinder.catalog import watch as watchmod
from imagefinder.catalog.watch import Watcher, parse_notify

win_only = pytest.mark.skipif(os.name != "nt", reason="ReadDirectoryChangesW chỉ có trên Windows")


def touch(p, data=b"x", mtime=None):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    if mtime:
        os.utime(p, (mtime, mtime))
    return p


TREE = {
    "Khách A/Khuôn 07/Bản vẽ/ĐẾ TRỤC_1234.dwg": 100,
    "Khách A/Khuôn 07/Bản vẽ/mat bang 100%.rvt": 200,
    "Khách A/Khuôn 07/Ảnh/phoi canh.jpg": 300,
    "Khách A/Khuôn 07/Hồ sơ/Báo giá 2025.xlsx": 400,
    "Khách A/Khuôn 07/Hồ sơ/Báo giá 2026.xlsx": 500,
    "Khách B/Sofa/sofa_goc.max": 600,
    "Khách B/Sofa/sofa goc.skp": 700,
    "Khách B/Sofa/render.exr": 800,
    "Khách B/Sofa/chuong trinh.nc": 900,
    "Khách B/Sofa/setup.exe": 1000,
    "Khách B/de_truc.prt.12": 1100,
    "Khách B/tam-lot.pdf": 3 * 1024 * 1024,
}


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "nguon"
    for rel, size in TREE.items():
        touch(root / rel, b"\0" * size)
    return root


def scan(store, root, groups=DEFAULT_GROUPS, custom=()):
    rid, did = store.ensure_root(str(root))
    return Scanner(store, Classifier(groups, custom), 4).scan_tree(str(root), did)


@pytest.fixture
def cat(tmp_path, tree):
    s = Store(tmp_path / "db" / "files.db")
    st = scan(s, tree)
    assert st.complete and st.failed == 0
    ix = CatalogIndex(s.db)
    yield s, ix, tree
    ix.close()
    s.close()


def search(ix, q, groups=DEFAULT_GROUPS, **kw):
    ix.refresh()
    return ix.search(q, groups, **kw)


def siblings(ix, folder, groups=DEFAULT_GROUPS, **kw):
    ix.refresh()
    return ix.siblings(folder, groups, **kw)


def names(ix, q, groups=DEFAULT_GROUPS, **kw):
    return sorted(i["name"] for i in search(ix, q, groups, **kw)["items"])


# ---------------------------------------------------------------- loại tệp
def test_ext_and_default_groups():
    assert ext_of("A.DWG") == "dwg"
    assert ext_of("de_truc.prt.12") == "prt"
    assert ext_of("x.mcx-9") == "mcx"
    assert ext_of("Makefile") == ""
    c = Classifier(DEFAULT_GROUPS)
    # Định dạng quen thuộc của thiết kế nội thất phải bật sẵn.
    for e in "pdf docx xlsx pptx dwg dxf rvt rfa ifc nwd max 3ds fbx skp 3dm step stp stl ipt psd jpg exr".split():
        assert c.keep(e), e
    for e in "nc zip mp4 exe txt".split():
        assert not c.keep(e), e
    assert Classifier([], ["txt"]).keep("txt")
    assert clean_exts(["*.TXT; .log,md"]) == ["txt", "log", "md"]


def test_fold_vietnamese():
    assert fold("ĐẾ TRỤC_1234.dwg") == "de truc_1234.dwg"
    import unicodedata
    assert fold(unicodedata.normalize("NFD", "Báo giá")) == "bao gia"


@pytest.mark.parametrize("name", ["a.exe", "a.EXE", "a.lnk", "b.bat ", "b.cmd.", "c.exe::$DATA", r"x\y.pdf.js", "k.ps1"])
def test_blocked_open(name):
    assert is_blocked_open(name)


def test_not_blocked_open():
    assert not is_blocked_open(r"\\nas\share\ban ve.dwg")
    assert not is_blocked_open("setup.exe.pdf")


# ---------------------------------------------------------------- câu tìm
@pytest.mark.parametrize("q,want", [
    ("de truc 1234", ["ĐẾ TRỤC_1234.dwg"]),
    ("TRỤC đế", ["de_truc.prt.12", "ĐẾ TRỤC_1234.dwg"]),
    ("khuon bao gia", ["Báo giá 2025.xlsx", "Báo giá 2026.xlsx"]),  # "khuon" nằm ở tên thư mục
    ("bao gia !2025", ["Báo giá 2026.xlsx"]),
    ('"gia 2026"', ["Báo giá 2026.xlsx"]),
    ("*.dwg", ["ĐẾ TRỤC_1234.dwg"]),
    ("sofa?goc.*", ["sofa goc.skp", "sofa_goc.max"]),
    ("sofa_goc", ["sofa_goc.max"]),  # _ không phải ký tự đại diện
    ("100%", ["mat bang 100%.rvt"]),
    ("ext:max;skp", ["sofa goc.skp", "sofa_goc.max"]),
    ("dwg|rvt", ["mat bang 100%.rvt", "ĐẾ TRỤC_1234.dwg"]),
    ("sofa skp | exr", ["render.exr", "sofa goc.skp"]),
    ("size:>1mb", ["tam-lot.pdf"]),
    ("size:0.5kb..0.6kb", ["sofa_goc.max"]),
    ('path:"ho so"', ["Báo giá 2025.xlsx", "Báo giá 2026.xlsx"]),
    ("dm:today *.pdf", ["tam-lot.pdf"]),
    ("dm:<2001", []),
    ("07\\anh", ["phoi canh.jpg"]),
    ("ho", None),
])
def test_query(cat, q, want):
    _s, con, _t = cat
    got = names(con, q)
    if want is None:
        assert "Báo giá 2025.xlsx" in got and "tam-lot.pdf" not in names(con, "xq")
    else:
        assert got == want


@pytest.mark.parametrize("q,want", [
    ("ho so\\2025", []),  # hai từ: "ho" và "so\\2025"
    ("khuôn", 5),
    ('"khách b\\sofa\\"', 3),
    ('path:"khach b\\"', 5),  # kể cả tệp nằm trực tiếp trong thư mục đó
    ('"khach b\\tam-"', ["tam-lot.pdf"]),
    ("b\\*.pdf", ["tam-lot.pdf"]),
    ("sofa\\sofa*.max", ["sofa_goc.max"]),
    ("*.prt.12", ["de_truc.prt.12"]),
    ("*.12", ["de_truc.prt.12"]),
    ("ext:prt", ["de_truc.prt.12"]),
    ("**.dwg", ["ĐẾ TRỤC_1234.dwg"]),
    ("sofa*", ["sofa goc.skp", "sofa_goc.max"]),
    ("*goc*", ["sofa goc.skp", "sofa_goc.max"]),
    ("sofa_goc.max*sofa_goc.max", []),
])
def test_query_paths_and_wildcards(cat, q, want):
    got = names(cat[1], q)
    assert (len(got) if isinstance(want, int) else got) == want


def test_pasted_full_path(cat):
    _s, ix, tree = cat
    p = tree / "Khách A" / "Khuôn 07" / "Hồ sơ" / "Báo giá 2025.xlsx"
    assert names(ix, f'"{p}"') == [p.name]
    assert names(ix, f'"{p.parent}"') == ["Báo giá 2025.xlsx", "Báo giá 2026.xlsx"]
    assert names(ix, f'"{tree}\\"') == sorted(x.rsplit("/", 1)[1] for x in TREE if x[-3:] not in ("exe", ".nc"))
    assert names(ix, str(tree / "Khách B" / "tam-lot.pdf").replace("Khách B", "Khách_B")) == []


def test_versioned_ext_query(tmp_path):
    root = tmp_path / "r"
    touch(root / "a.mcx-9")
    s = Store(tmp_path / "x.db")
    scan(s, root, GROUP_IDS)
    ix = CatalogIndex(s.db)
    assert names(ix, "*.mcx-9", GROUP_IDS) == names(ix, "ext:mcx-9", GROUP_IDS) == names(ix, "ext:mcx", GROUP_IDS) == ["a.mcx-9"]
    ix.close()
    s.close()


@pytest.mark.parametrize("q", ["m" + "*" * 40 + "g", "*a" * 20 + "*b", "?" * 30 + "*" + "?a" * 20, "*a?" * 25 + "x"])
def test_wildcards_cannot_hang(tmp_path, q):
    from imagefinder.catalog.engine import Blob
    b = Blob.build(["a" * 200 + "bx", "mg" * 25 + "x", "ma" * 60 + "xb!", "a" * 90 + "y"])
    t = time.time()
    b.glob(q)
    assert time.time() - t < 1


@pytest.mark.parametrize("q", ["size:abc", "dm:32/13/2026", "ext:", "foo:bar", "a |", "| a", "!", '""', "size:..",
                               "folder:a size:>1", " ".join(["a"] * 60)])
def test_query_errors(q):
    with pytest.raises(QueryError):
        parse(q)


@pytest.mark.parametrize("q", ["'; DROP TABLE files;--", '" OR 1=1 --', "a' OR 'a'='a", "[abc]*", "%", "_", "\\", "🙂"])
def test_odd_queries_are_harmless(cat, q):
    s, con, _t = cat
    before = snapshot(s)
    try:
        search(con, q, GROUP_IDS)
    except QueryError:
        pass
    assert snapshot(s) == before


def test_folder_query(cat):
    _s, con, _t = cat
    r = search(con, "folder:khuon", DEFAULT_GROUPS)
    assert r["folders"] and [i["name"] for i in r["items"]] == ["Khuôn 07"]
    assert [i["name"] for i in search(con, "folder:s*a", DEFAULT_GROUPS)["items"]] == ["Sofa"]


def test_date_spans():
    t = date(2026, 1, 7)  # thứ Tư
    assert _date_span("thisweek", t) == (_day(date(2026, 1, 5)), _day(date(2026, 1, 12)))
    assert _date_span("lastmonth", t) == (_day(date(2025, 12, 1)), _day(date(2026, 1, 1)))
    assert _date_span("12/2026") == _date_span("2026-12") == (_day(date(2026, 12, 1)), _day(date(2027, 1, 1)))
    assert _date_span("05/03/2026") == _date_span("2026-03-05")


def test_sort_and_paging(cat):
    _s, con, _t = cat
    for sort, key in (("size", lambda i: i["size"]), ("name", lambda i: fold(i["name"])),
                      ("path", lambda i: (fold(i["rel"]), fold(i["name"])))):
        for q in ("", "sofa"):
            full = search(con, q, DEFAULT_GROUPS, sort=sort, desc=False)
            assert [key(i) for i in full["items"]] == sorted(key(i) for i in full["items"]), (sort, q)
            pages = [search(con, q, DEFAULT_GROUPS, sort=sort, desc=False, limit=2, offset=o)["items"]
                     for o in range(0, full["total"], 2)]
            assert [i["path"] for p in pages for i in p] == [i["path"] for i in full["items"]], (sort, q)


def test_paths_are_real_and_scope(cat):
    _s, con, tree = cat
    for i in search(con, "", DEFAULT_GROUPS)["items"]:
        assert os.path.exists(i["path"]) and os.path.isdir(i["folder"])
    sc = str(tree / "Khách A")
    assert names(con, "", scope=sc) == sorted(p.rsplit("/", 1)[1] for p in TREE if p.startswith("Khách A"))
    assert names(con, "", scope=str(tree / "Khách")) == []


def test_siblings(cat):
    _s, con, tree = cat
    img = tree / "Khách A" / "Khuôn 07" / "Ảnh" / "phoi canh.jpg"
    r = siblings(con, str(img.parent), DEFAULT_GROUPS, exclude=str(img))
    assert r["count"] == 0 and [c["name"] for c in r["crumbs"]] == ["nguon", "Khách A", "Khuôn 07", "Ảnh"]
    r = siblings(con, r["crumbs"][-2]["path"], DEFAULT_GROUPS, recursive=True, exclude=str(img))
    assert {g["id"]: g["count"] for g in r["groups"]} == {"office": 2, "cad": 2}
    assert siblings(con, str(tree / "khong co"), DEFAULT_GROUPS) is None


def test_crumbs_drive_root():
    assert crumbs("D:\\", "a\\b") == [{"name": "D:", "path": "D:\\"}, {"name": "a", "path": "D:\\a"},
                                      {"name": "b", "path": "D:\\a\\b"}]


# ---------------------------------------------------------------- kho và quét
def snapshot(store):
    r = {(d, n, s) for d, n, s in store.con.execute(
        "SELECT d.rel,f.name,f.size FROM files f JOIN dirs d ON d.id=f.dir")}
    return r


def disk(root, groups=DEFAULT_GROUPS):
    c, out = Classifier(groups), set()
    for d, _s, fs in os.walk(root):
        rel = os.path.relpath(d, root)
        out |= {("" if rel == "." else rel, f, os.path.getsize(os.path.join(d, f))) for f in fs if c.keep(ext_of(f))}
    return out


def test_only_enabled_groups_stored_then_enable(cat):
    s, con, tree = cat
    assert not s.con.execute("SELECT 1 FROM files WHERE ext IN ('nc','exe')").fetchone()
    st = scan(s, tree)
    assert st.changed == 0 and dict(st.skipped) == {"cnc": 1, "other": 1}
    scan(s, tree, (*DEFAULT_GROUPS, "cnc"))
    assert names(con, "ext:nc", (*DEFAULT_GROUPS, "cnc")) == ["chuong trinh.nc"]
    assert snapshot(s) == disk(tree, (*DEFAULT_GROUPS, "cnc"))
    assert names(con, "ext:nc") == []  # tắt nhóm: ẩn ngay
    scan(s, tree)  # và được dọn ở lần quét sau
    assert snapshot(s) == disk(tree)


def test_rescan_follows_disk(cat):
    s, _con, tree = cat
    shutil.rmtree(tree / "Khách A" / "Khuôn 07" / "Hồ sơ")
    (tree / "Khách B" / "Sofa").rename(tree / "Khách B" / "Ghế")
    touch(tree / "moi" / "sau" / "a.dxf", b"12345")
    touch(tree / "Khách B" / "tam-lot.pdf", b"ngan")
    assert scan(s, tree).complete
    assert snapshot(s) == disk(tree)


def test_unreadable_folder_keeps_old_entries(cat, monkeypatch):
    s, _con, tree = cat
    before = snapshot(s)
    real = list_dir

    def fail(path, *cls):
        if path.endswith("Khuôn 07") or path.endswith("Sofa"):
            raise PermissionError(13, "từ chối")
        return real(path, *cls)

    monkeypatch.setattr(scanmod, "list_dir", fail)
    st = scan(s, tree)
    assert st.failed == 2 and st.complete
    assert snapshot(s) == before


def test_partial_listing_is_not_trusted(cat, monkeypatch):
    """Mạng rớt giữa chừng khi đang liệt kê một thư mục: không được coi phần còn lại là đã xoá."""
    s, _con, tree = cat
    before = snapshot(s)
    real = os.scandir

    class Half:
        def __init__(self, p):
            self.it = real(p)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.it.close()

        def __iter__(self):
            for n, e in enumerate(self.it):
                if n >= 1:
                    raise OSError(22, "mất mạng", None, 64)
                yield e

    monkeypatch.setattr(scanmod.os, "scandir", Half)
    st = scan(s, tree)
    assert st.offline and not st.complete
    assert snapshot(s) == before


def test_root_gone_or_suddenly_empty_deletes_nothing(cat):
    s, _con, tree = cat
    before = snapshot(s)
    away = tree.with_name("dem di")
    tree.rename(away)
    st = scan(s, tree)
    assert st.offline and not st.complete and snapshot(s) == before
    tree.mkdir()  # share gắn lại nhưng chưa thấy gì bên trong
    st = scan(s, tree)
    assert st.offline and snapshot(s) == before


def test_junction_not_followed(cat):
    s, _con, tree = cat
    if os.name != "nt":
        pytest.skip("junction")
    import _winapi
    link = tree / "vong"
    _winapi.CreateJunction(str(tree), str(link))
    try:
        assert scan(s, tree).complete
        assert not s.con.execute("SELECT 1 FROM dirs WHERE name='vong'").fetchone()
    finally:
        os.rmdir(link)


def test_remove_root(cat, tmp_path):
    s, _con, tree = cat
    other = tmp_path / "khac"
    touch(other / "z.pdf")
    scan(s, other)
    s.remove_root(s.ensure_root(str(tree))[0])
    assert snapshot(s) == {("", "z.pdf", 1)} and [p for _i, p in s.roots()] == [str(other)]


def test_bad_names_do_not_kill_the_scan(tmp_path):
    """NTFS cho phép nửa ký tự UTF-16 và (qua \\\\?\\) dấu chấm ở cuối tên."""
    if os.name != "nt":
        pytest.skip("NTFS")
    root = tmp_path / "r"
    touch(root / "ABC Ltd" / "khac.pdf")
    raw = "\\\\?\\" + str(root)
    open(raw + "\\loi\ud800.pdf", "wb").close()
    os.mkdir(raw + "\\ABC Ltd.")
    open(raw + "\\ABC Ltd.\\dung.pdf", "wb").close()
    s = Store(tmp_path / "x.db")
    assert scan(s, root).complete
    assert snapshot(s) == {("ABC Ltd", "khac.pdf", 1), ("ABC Ltd.", "dung.pdf", 0)}
    assert s.find_dir(1, "loi\ud800") is None
    s.close()
    shutil.rmtree(raw)


def test_snapshot_stays_consistent_during_refresh(cat, monkeypatch):
    """Danh mục được nạp lại đúng lúc đang trả lời: không được trộn vị trí của hai bản."""
    s, ix, tree = cat
    ix.refresh()
    real = ix.locate_dir

    def slow(path, snap=None):
        r = real(path, snap)
        touch(tree / f"0 mới {time.time_ns()}" / "x.pdf")
        scan(s, tree)
        ix.refresh()
        return r

    monkeypatch.setattr(ix, "locate_dir", slow)
    for _ in range(3):
        r = ix.siblings(str(tree / "Khách B" / "Sofa"), DEFAULT_GROUPS)
        assert {i["name"] for g in r["groups"] for i in g["items"]} == {"sofa_goc.max", "sofa goc.skp", "render.exr"}
        assert ix.search("", DEFAULT_GROUPS, scope=str(tree / "Khách B" / "Sofa"))["total"] == 3


def test_schema_change_resets(tmp_path):
    s = Store(tmp_path / "a.db")
    s.ensure_root("X:\\a")
    s.con.execute("PRAGMA user_version=999")
    s.close()
    s = Store(tmp_path / "a.db")
    assert s.roots() == []
    s.close()


def brute(ix):
    """Mọi thứ engine thấy, lấy qua nhiều câu tìm khác nhau."""
    out = {}
    for q in ("", "a", "de", "sofa", "*.dwg", "!a", "path:khach", "size:>300", "folder:a", "folder:*"):
        for sort in ("name", "size", "mtime", "path"):
            r = ix.search(q, GROUP_IDS, sort=sort, desc=False, limit=1000)
            out[q, sort] = (r["total"], [(i["path"], i["size"], i["mtime"]) for i in r["items"]])
    return out


def test_incremental_refresh_equals_full_reload(cat, tmp_path):
    """Nạp phần thay đổi phải cho kết quả y hệt nạp lại từ đầu, sau nhiều vòng sửa ngẫu nhiên."""
    import random
    s, ix, tree = cat
    rnd = random.Random(5)
    word = ["sofa", "Đế", "a", "Trục", "z", "bàn", "Khách"]
    for step in range(25):
        dirs = [d for d, _x, _f in os.walk(tree)]
        files = [os.path.join(d, f) for d, _x, fs in os.walk(tree) for f in fs]
        for _ in range(rnd.randint(1, 6)):
            op, d = rnd.randrange(5), rnd.choice(dirs)
            if op <= 1 and os.path.isdir(d):
                touch(tree / os.path.relpath(d, tree) / f"{rnd.choice(word)} {rnd.randrange(60)}.{rnd.choice(['dwg', 'pdf', 'jpg'])}",
                      b"x" * rnd.randrange(900), 1_600_000_000 + rnd.randrange(10 ** 8))
            elif op == 2 and files:
                f = rnd.choice(files)
                if os.path.exists(f):
                    os.remove(f)
            elif op == 3 and os.path.isdir(d):
                touch(tree / os.path.relpath(d, tree) / f"{rnd.choice(word)}{rnd.randrange(9)}" / "moi.pdf")
            elif op == 4 and d != str(tree) and os.path.isdir(d):
                new = os.path.join(os.path.dirname(d), f"{rnd.choice(word)} đổi {step}")
                if not os.path.exists(new):
                    os.rename(d, new)
        scan(s, tree)
        ix.refresh()
        full = CatalogIndex(s.db)
        full.refresh()
        assert brute(ix) == brute(full), step
        full.close()
        assert snapshot(s) == disk(tree)
    assert ix.full_loads == 1  # các vòng sau chỉ nạp phần thay đổi


@pytest.mark.parametrize("chunk", [40, 300, 10 ** 9])
def test_blob_find_matches_python(monkeypatch, chunk):
    """Dò theo cặp byte, chia đoạn song song: phải y hệt phép ``in`` của Python."""
    import random

    from imagefinder.catalog import engine
    monkeypatch.setattr(engine, "_CHUNK", chunk)
    rnd = random.Random(1)
    rows = ["".join(rnd.choice("aab c_1ử") for _ in range(rnd.randrange(1, 14))) for _ in range(700)] + ["", "a", "ab"]
    rnd.shuffle(rows)
    b = engine.Blob.build(rows)
    some = engine.np.asarray([rnd.random() < 0.4 for _ in rows])
    for w in ("a", "aa", "ab", "aab", "ử", "aử1", " ", "c_1", "b c", "zz", "aabaab", "1" * 30):
        want = [w in r for r in rows]
        assert b.find(w).tolist() == want, w
        assert b.find(w, some).tolist() == [x and bool(c) for x, c in zip(want, some)], w
    for g, rx in (("a*b", "a.*b"), ("?b*", ".b.*"), ("*ử?", ".*ử."), ("*", ".*")):
        import re
        assert b.glob(g).tolist() == [bool(re.fullmatch(rx, r)) for r in rows], g


# ---------------------------------------------------------------- nghe thay đổi
def test_parse_notify():
    import struct
    a, b = "x\\ả.pdf".encode("utf-16-le"), "b.dwg".encode("utf-16-le")
    size = (12 + len(a) + 3) & ~3
    buf = struct.pack("<III", size, 1, len(a)) + a
    buf = buf.ljust(size, b"\0") + struct.pack("<III", 0, 3, len(b)) + b
    assert parse_notify(buf) == [(1, "x\\ả.pdf"), (3, "b.dwg")]
    assert parse_notify(buf[:-2]) == [(1, "x\\ả.pdf")]
    assert parse_notify(b"") == []


def wait_for(fn, seconds=12.0):
    end = time.time() + seconds
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.1)
    return fn()


@pytest.fixture
def live(tmp_path, tree):
    out = []
    s = Store(tmp_path / "live.db")
    svc = Service(s, Settings.from_json({"roots": [str(tree)], "workers": 4}), out=lambda e, d: out.append((e, d)))
    t = threading.Thread(target=svc.run, daemon=True)
    t.start()

    def state():
        st = [d for e, d in out if e == "CATALOG"]
        return st[-1]["roots"][0]["state"] if st and st[-1]["roots"] else ""

    assert wait_for(lambda: state() == "watching" and svc.roots and not next(iter(svc.roots.values())).need_full)
    yield svc, s, tree, state
    svc.request_stop()
    t.join(10)
    assert not t.is_alive()
    s.close()


@win_only
def test_live_updates(live):
    _svc, s, tree, _state = live
    assert snapshot(s) == disk(tree)
    for i in range(100):
        touch(tree / "moi" / f"t{i}.pdf")
    for i in range(3):
        touch(tree / f"cum{i}" / "con" / "b.dwg")
    assert wait_for(lambda: snapshot(s) == disk(tree))
    for i in range(0, 100, 2):
        (tree / "moi" / f"t{i}.pdf").unlink()
    for i in range(1, 100, 2):
        (tree / "moi" / f"t{i}.pdf").rename(tree / "moi" / f"đổi {i}.pdf")
    (tree / "cum0").rename(tree / "cụm không")
    shutil.rmtree(tree / "cum1")
    touch(tree / "cum2" / "con" / "b.dwg", b"dai hon truoc")
    assert wait_for(lambda: snapshot(s) == disk(tree))


@win_only
def test_live_overflow_triggers_full_scan(live):
    svc, s, tree, _state = live
    r = next(iter(svc.roots.values()))
    r.mark = None  # không có mốc nhật ký dùng được
    s.con.execute("DELETE FROM dirs WHERE name='Sofa'")  # giả như đã sót sự kiện
    svc._on_lost(r)
    assert wait_for(lambda: snapshot(s) == disk(tree) or not r.need_full)
    assert wait_for(lambda: bool(s.con.execute("SELECT 1 FROM dirs WHERE name='Sofa'").fetchone()))


@win_only
def test_live_config_change(live, tmp_path):
    svc, s, tree, _state = live
    other = tmp_path / "nguon2"
    touch(other / "k.pdf")
    svc.command({"cmd": "config", "roots": [str(tree), str(other)], "groups": [*DEFAULT_GROUPS, "cnc"], "workers": 4})
    want = disk(tree, (*DEFAULT_GROUPS, "cnc")) | {("", "k.pdf", 1)}
    assert wait_for(lambda: snapshot(s) == want)
    svc.command({"cmd": "config", "roots": [str(other)], "groups": list(DEFAULT_GROUPS), "workers": 4})
    assert wait_for(lambda: snapshot(s) == {("", "k.pdf", 1)})


def settled(svc, s, tree, groups=DEFAULT_GROUPS, seconds=12.0):
    ok = wait_for(lambda: snapshot(s) == disk(tree, groups), seconds)
    if not ok:
        a, b = snapshot(s), disk(tree, groups)
        print("thừa", sorted(a - b)[:5], "thiếu", sorted(b - a)[:5])
    return ok


def held_scan(svc, monkeypatch):
    """Bắt đầu một lượt quét đầy đủ rồi giữ nó lại sau khi đọc xong thư mục gốc."""
    gate, inside = threading.Event(), threading.Event()
    real = scanmod.list_dir

    def slow(path, *cls):
        if "\\Khách" in path:
            inside.set()
            gate.wait(10)
        return real(path, *cls)

    monkeypatch.setattr(scanmod, "list_dir", slow)
    svc.command({"cmd": "rescan"})
    assert inside.wait(10)
    return gate


@win_only
def test_live_move_after_disabling_group(live, tmp_path):
    """N1: tắt một nhóm rồi dời một thư mục vào nguồn."""
    svc, s, tree, _state = live
    svc.command({"cmd": "config", "roots": [str(tree)], "groups": [g for g in DEFAULT_GROUPS if g != "office"], "workers": 4})
    time.sleep(0.5)
    touch(tmp_path / "ngoai" / "du an" / "sau" / "a.pdf")
    os.rename(tmp_path / "ngoai" / "du an", tree / "du an")
    assert wait_for(lambda: ("du an\\sau", "a.pdf", 1) in snapshot(s))


@win_only
def test_live_write_then_rename_parent(live):
    """N2a: thêm tệp vào A\\B rồi đổi tên A trong cùng một đợt gộp."""
    svc, s, tree, _state = live
    touch(tree / "Khách A" / "Khuôn 07" / "Ảnh" / "moi.pdf")
    (tree / "Khách A").rename(tree / "Công ty")
    assert settled(svc, s, tree)


@win_only
def test_live_rename_and_swap_during_scan(live, monkeypatch):
    """N2b, N2c: đổi tên và đổi chéo thư mục khi lượt quét đang chạy."""
    svc, s, tree, _state = live
    gate = held_scan(svc, monkeypatch)
    (tree / "Khách A").rename(tree / "tam")
    (tree / "Khách B").rename(tree / "Khách A")
    (tree / "tam").rename(tree / "Khách B")
    gate.set()
    assert settled(svc, s, tree)
    (tree / "Khách A").rename(tree / "Hoàn toàn mới")
    assert settled(svc, s, tree)


@win_only
def test_live_replace_folder_same_name(live, tmp_path):
    """N3: thư mục bị thay bằng một thư mục khác trùng tên."""
    svc, s, tree, _state = live
    touch(tree / "Khách B_moi" / "Sofa" / "khac.dwg")
    assert settled(svc, s, tree)
    (tree / "Khách B").rename(tmp_path / "thung rac")
    (tree / "Khách B_moi").rename(tree / "Khách B")
    assert settled(svc, s, tree)
    touch(tmp_path / "x" / "Khách B" / "Sofa" / "lan 3.dwg")
    shutil.rmtree(tree / "Khách B")
    os.rename(tmp_path / "x" / "Khách B", tree / "Khách B")
    assert settled(svc, s, tree)


@win_only
@pytest.mark.parametrize("full", [True, False])
def test_live_transient_error_is_retried(live, monkeypatch, full):
    """N4: một lần đọc lỗi nhất thời, khi quét đầy đủ và khi cập nhật lẻ."""
    from imagefinder.catalog import service
    svc, s, tree, _state = live
    monkeypatch.setattr(service, "RETRY_FIRST", 1.0)
    real, left = scanmod.list_dir, [2]

    def flaky(path, *cls):
        if path.endswith("Sofa") and left[0]:
            left[0] -= 1
            raise OSError(22, "hết giờ", None, 121)
        return real(path, *cls)

    monkeypatch.setattr(scanmod, "list_dir", flaky)
    touch(tree / "Khách B" / "Sofa" / "them.pdf")
    if full:
        svc.command({"cmd": "rescan"})
    assert settled(svc, s, tree) and left[0] == 0


@win_only
def test_live_root_replaced(live, tmp_path):
    """V1: gốc bị đổi tên rồi tạo lại: sau lượt quét, watcher phải nghe thư mục mới."""
    svc, s, tree, _state = live
    tree.rename(tmp_path / "goc cu")
    touch(tree / "a.pdf")
    svc.command({"cmd": "rescan"})
    r = next(iter(svc.roots.values()))
    assert settled(svc, s, tree) and wait_for(lambda: not (r.need_full or r.scanning or r.dirty))
    time.sleep(1.5)
    touch(tree / "sau do" / "b.pdf")
    assert settled(svc, s, tree, seconds=6)


@win_only
def test_identity_never_queried_on_watch_handle(tmp_path, monkeypatch):
    """Qua SMB, hỏi định danh trên handle đang nghe làm việc nghe hỏng ngay (ERROR_MORE_DATA)."""
    from imagefinder.catalog import _win32 as w
    watched, asked = [], []
    real_init, real_query = w.DirectoryChanges.__init__, w._k.GetFileInformationByHandle
    monkeypatch.setattr(w.DirectoryChanges, "__init__", lambda self, h, *a: (watched.append(h), real_init(self, h, *a))[1])

    class Kernel:
        def __getattr__(self, n):
            return real_k(n)

        def GetFileInformationByHandle(self, h, p):
            asked.append((h, h in opened))
            return real_query(h, p)

    k = w._k
    opened, real_open = set(), w.open_dir

    def real_k(n):
        return getattr(k, n)

    def open_dir(path, overlapped=True):
        h = real_open(path, overlapped)
        (opened.add if overlapped else opened.discard)(h)
        return h

    monkeypatch.setattr(w, "open_dir", open_dir)
    monkeypatch.setattr(w, "_k", Kernel())
    t = Watcher(str(tmp_path), lambda e: None, lambda: None, lambda s: None)
    t.start()
    t.ensure_current()
    t.stop()
    t.join(5)
    assert watched and asked and not any(on_watch for _h, on_watch in asked)


@win_only
def test_live_emptied_root_after_explicit_rescan(live):
    """H4: gốc trống thì giữ danh sách cũ, cho tới khi người dùng bấm Quét lại."""
    svc, s, tree, _state = live
    before = snapshot(s)
    for d in tree.iterdir():
        shutil.rmtree(d)
    time.sleep(2.5)
    assert snapshot(s) == before
    svc.command({"cmd": "rescan"})
    assert settled(svc, s, tree) and not snapshot(s)


@win_only
def test_live_other_root_served_during_big_scan(live, tmp_path, monkeypatch):
    """H5: nguồn khác vẫn được cập nhật khi một nguồn đang quét."""
    svc, s, tree, state = live
    big = tmp_path / "lon"
    for i in range(400):
        (big / f"d{i}").mkdir(parents=True)
    real = scanmod.list_dir
    monkeypatch.setattr(scanmod, "list_dir", lambda p, *a: (time.sleep(0.15 if "\\lon" in p else 0), real(p, *a))[1])
    svc.command({"cmd": "config", "roots": [str(tree), str(big)], "groups": list(DEFAULT_GROUPS), "workers": 4})
    assert wait_for(lambda: any(r.scanning for r in svc.roots.values()))
    touch(tree / "trong luc quet.pdf")
    assert wait_for(lambda: ("", "trong luc quet.pdf", 1) in snapshot(s), 9)
    assert any(r.scanning for r in svc.roots.values())


@win_only
def test_watcher_late_open_and_backoff(tmp_path, monkeypatch):
    """V4: lần mở đầu lỗi thì khi mở được phải báo sót. V5: máy chủ không hỗ trợ thì thôi, không lặp."""
    from imagefinder.catalog import _win32 as w
    real, fails = w.open_dir, [1]

    def flaky(path, overlapped=True):
        if fails[0] and overlapped:
            fails[0] -= 1
            raise OSError(22, "x", None, 53)
        return real(path, overlapped)

    monkeypatch.setattr(w, "open_dir", flaky)
    lost, states = [], []
    t = Watcher(str(tmp_path), lambda e: None, lambda: lost.append(1), states.append, retry_seconds=0.2)
    t.start()
    assert wait_for(lambda: states == ["offline", "watching"]) and lost == [1]
    t.stop()
    t.join(5)
    assert not t.is_alive()

    for code, want in ((50, ["unsupported"]), (59, None)):
        lost.clear()
        states.clear()
        monkeypatch.setattr(w.DirectoryChanges, "_issue", lambda self, c=code: (_ for _ in ()).throw(OSError(22, "x", None, c)))
        t = Watcher(str(tmp_path), lambda e: None, lambda: lost.append(1), states.append, retry_seconds=0.2)
        t.start()
        time.sleep(1.6)
        assert not lost
        if want:
            assert states == want and not t.is_alive()
        else:
            assert 2 <= len(states) <= 4  # giãn dần 0,4 + 0,8 + 1,6 giây
        t.stop()
        t.join(5)
    assert watchmod.RETRY_MAX == 1800


@win_only
def test_live_rescan_while_offline_does_not_arm_deletion(live, tmp_path):
    """M1: bấm Quét lại lúc NAS tắt; khi có lại mà gốc trống tạm thời thì không được xoá kho."""
    svc, s, tree, state = live
    before = snapshot(s)
    r = next(iter(svc.roots.values()))
    tree.rename(tmp_path / "tat may")
    svc.command({"cmd": "rescan"})
    assert wait_for(lambda: state() == "offline")
    tree.mkdir()
    with svc.wake:
        r.next_try = 0.0
        svc.wake.notify_all()
    time.sleep(2)
    assert snapshot(s) == before


@win_only
def test_live_rename_keeps_results_and_serves_others(live, tmp_path, monkeypatch):
    """M2: đổi tên một cây lớn: tệp vẫn tìm thấy ngay, giao diện báo đang quét, nguồn khác không phải chờ."""
    svc, s, tree, state = live
    for i in range(60):
        touch(tree / "lon" / f"d{i}" / "a.pdf")
    other = tmp_path / "nho"
    other.mkdir()
    svc.command({"cmd": "config", "roots": [str(tree), str(other)], "groups": list(DEFAULT_GROUPS), "workers": 2})
    assert wait_for(lambda: len(svc.roots) == 2 and not any(r.need_full or r.scanning or r.dirty for r in svc.roots.values()))
    assert settled(svc, s, tree)
    real = scanmod.list_dir
    monkeypatch.setattr(scanmod, "list_dir", lambda p, *a: (time.sleep(0.25 if "lớn mới" in p else 0), real(p, *a))[1])
    (tree / "lon").rename(tree / "lớn mới")

    def moved():
        return sum(1 for d, _n, _s in snapshot(s) if d.startswith("lớn mới"))

    assert wait_for(lambda: state() == "scanning", 6)
    assert moved() == 60  # đủ ngay từ lúc mới bắt đầu đọc lại
    touch(other / "x.pdf")
    assert wait_for(lambda: ("", "x.pdf", 1) in snapshot(s), 4) and state() == "scanning"
    assert wait_for(lambda: state() == "watching")
    assert snapshot(s) == disk(tree) | {("", "x.pdf", 1)}


@win_only
def test_live_new_tree_listed_once(live, monkeypatch):
    """M3: chép cả cây vào nguồn: mỗi thư mục chỉ được liệt kê vài lần, không nhân theo độ sâu."""
    svc, s, tree, _state = live
    real, n = scanmod.list_dir, [0]
    monkeypatch.setattr(scanmod, "list_dir", lambda p, *a: (n.__setitem__(0, n[0] + 1), real(p, *a))[1])
    total = 0
    for a in range(4):
        for b in range(4):
            for c in range(4):
                touch(tree / "moi" / f"a{a}" / f"b{b}" / f"c{c}" / "x.pdf")
                total += 1
    assert settled(svc, s, tree)
    time.sleep(1.5)
    assert n[0] <= 3 * (total + 21), n


@win_only
def test_live_root_replaced_is_noticed_without_rescan(live, tmp_path, monkeypatch):
    from imagefinder.catalog import service
    svc, s, tree, _state = live
    r = next(iter(svc.roots.values()))
    time.sleep(2.5)  # hết sự kiện tồn đọng từ lúc tạo cây
    assert wait_for(lambda: not (r.dirty or r.scanning or r.need_full))
    monkeypatch.setattr(service, "MOVED_CHECK", 1.0)
    r.next_moved_check = 0.0
    with svc.wake:
        svc.wake.notify_all()
    tree.rename(tmp_path / "goc cu")
    touch(tree / "a" / "moi.pdf")
    assert settled(svc, s, tree)
