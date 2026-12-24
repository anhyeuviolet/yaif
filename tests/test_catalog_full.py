"""Tìm tệp trên cả ổ đĩa: thư mục bỏ qua, nhật ký NTFS, bộ tìm cỡ lớn, thư mục trong kết quả, thao tác tệp."""

import os
import random
import shutil
import struct
import threading
import time

import numpy as np
import pytest
from fastapi.testclient import TestClient

from imagefinder import fileops, server
from imagefinder.catalog import engine, service, usn
from imagefinder.catalog.engine import Blob, CatalogIndex, Rank
from imagefinder.catalog.exclude import DEFAULT_EXCLUDES, Excluder, clean_rules
from imagefinder.catalog.filetypes import DEFAULT_GROUPS, GROUP_IDS, Classifier
from imagefinder.catalog.query import QueryError, parse
from imagefinder.catalog.scan import Scanner
from imagefinder.catalog.service import Service, Settings
from imagefinder.catalog.store import Store
from imagefinder.config import Config

win_only = pytest.mark.skipif(os.name != "nt", reason="Windows")


def touch(p, data=b"x", mtime=None):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    if mtime:
        os.utime(p, (mtime, mtime))
    return p


def wait_for(fn, seconds=15.0):
    end = time.time() + seconds
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.05)
    return fn()


def stored(s):
    return {(d, n, z) for d, n, z in s.con.execute("SELECT d.rel,f.name,f.size FROM files f JOIN dirs d ON d.id=f.dir")}


def real(root, ex=()):
    x, out = Excluder(ex), set()
    for d, subs, fs in os.walk(root):
        subs[:] = [n for n in subs if not x.hit(d, n)]
        rel = os.path.relpath(d, root)
        out |= {("" if rel == "." else rel, f, os.path.getsize(os.path.join(d, f))) for f in fs}
    return out


@pytest.fixture
def tree(tmp_path):
    r = tmp_path / "nguon"
    for rel in ("Khách A/Sofa/sofa.dwg", "Khách A/Sofa/sofa.jpg", "Khách A/ghi.txt", "web/src/main.js", "web/node_modules/a/b/x.js",
                "web/node_modules/y.js", "web/.git/config", "Khách B/Tủ bếp/tu.skp", "Khách B/AppData/Local/Temp/rac.pdf"):
        touch(r / rel, rel.encode())
    return r


# ---------------------------------------------------------------- thư mục bỏ qua
def test_rules_are_cleaned():
    assert clean_rules([" node_modules ", "NODE_MODULES", "", "# ghi chú", "*", "*\\*", "C:", "C:\\", '"D:\\a b\\"', "x/y", "?"]) \
        == ["node_modules", "D:\\a b", "x\\y"]


@pytest.mark.parametrize("folder,name,want", [
    ("D:\\web", "Node_Modules", True), ("D:\\web", "node_modules2", False), ("D:", "$Windows.~BT", True),
    ("C:\\Users\\An\\AppData", "Local", True), ("C:\\Users\\An\\AppData", "LocalLow", False), ("C:\\Users\\An", "Local", False),
    ("D:\\sao lưu", "Cũ", True), ("D:\\khac", "Cũ", False), ("D:\\", "tam 12", True), ("D:\\", "tam 123", False)])
def test_rules_match(folder, name, want):
    assert Excluder([*DEFAULT_EXCLUDES, "D:\\Sao lưu\\Cũ", "tam ??"]).hit(folder, name) is want


def test_rules_expand_variables_and_cover(monkeypatch):
    monkeypatch.setenv("NOI_TAM", "D:\\Tạm\\rác")
    x = Excluder(["%NOI_TAM%", "node_modules"])
    assert x.covers("D:\\", "Tạm\\rác") and x.covers("D:\\", "Tạm\\RÁC\\a\\b.txt") and not x.covers("D:\\", "Tạm\\khác")
    assert x.covers("D:\\web", "p\\node_modules\\q") and not x.covers("D:\\web\\node_modules", "q\\r")  # gốc do người dùng chọn
    assert not Excluder([]).covers("D:\\", "node_modules") and not Excluder([])


class Live:
    def __init__(self, db, roots, excludes=(), groups=GROUP_IDS):
        self.store = Store(db)
        self.svc = Service(self.store, Settings.from_json(
            {"roots": [str(r) for r in roots], "groups": list(groups), "workers": 4, "excludes": list(excludes)}), out=lambda e, d: None)
        self.t = threading.Thread(target=self.svc.run, daemon=True)
        self.t.start()
        assert wait_for(lambda: self.svc.roots and all(
            r.last_full and not (r.need_full or r.need_catch_up or r.in_scan or r.scanning) and r.watch_state == "watching"
            for r in self.svc.roots.values()))

    def root(self):
        return next(iter(self.svc.roots.values()))

    def stop(self):
        self.svc.request_stop()
        self.t.join(10)
        assert not self.t.is_alive()
        self.store.close()


@win_only
def test_excludes_change_equals_fresh_scan(tmp_path, tree):
    v = Live(tmp_path / "a.db", [tree], ["node_modules", ".git"])
    try:
        cfg = {"cmd": "config", "roots": [str(tree)], "groups": list(GROUP_IDS), "workers": 4}
        assert stored(v.store) == real(tree, ["node_modules", ".git"])
        scans = v.svc.full_scans
        touch(tree / "web/node_modules/moi.js")
        touch(tree / "web/moi/node_modules/k.js")
        touch(tree / "web/moi/thay.js")
        assert wait_for(lambda: stored(v.store) == real(tree, ["node_modules", ".git"]))
        v.svc.command({**cfg, "excludes": ["node_modules", ".git", "*\\AppData\\Local", "moi"]})
        want = real(tree, ["node_modules", ".git", "*\\AppData\\Local", "moi"])
        assert wait_for(lambda: stored(v.store) == want) and v.svc.full_scans == scans  # chỉ gỡ khỏi kho, không đọc lại đĩa
        info = v.store.root_info(1)
        assert info["files"] == len(want) and wait_for(lambda: v.root().files == len(want))
        assert info["dirs"] == v.store.con.execute("SELECT count(*) FROM dirs").fetchone()[0]
        v.svc.command({**cfg, "excludes": []})
        assert wait_for(lambda: stored(v.store) == real(tree))
        # Dời thư mục vào / ra khỏi chỗ bị bỏ qua
        v.svc.command({**cfg, "excludes": ["node_modules"]})
        assert wait_for(lambda: stored(v.store) == real(tree, ["node_modules"]))
        (tree / "Khách A" / "Sofa").rename(tree / "web/node_modules/Sofa")
        (tree / "web/node_modules/a").rename(tree / "ra ngoai")
        (tree / "Khách B" / "Tủ bếp").rename(tree / "Khách B" / "node_modules")
        assert wait_for(lambda: stored(v.store) == real(tree, ["node_modules"]))
    finally:
        v.stop()


# ---------------------------------------------------------------- nhật ký NTFS
@pytest.fixture
def fast_mark(monkeypatch, tmp_path):
    j = usn.open_journal(str(tmp_path)) if os.name == "nt" else None
    if j is None:
        pytest.skip("ổ này không có nhật ký đọc được")
    j.close()
    monkeypatch.setattr(service, "MARK_SECONDS", 0.2)
    monkeypatch.setattr(service, "MARK_LAG", 0.5)


def saved_after(v):
    """Chờ tới khi mốc nhật ký được ghi SAU lúc này."""
    now = v.root().journal.now()[1]
    return wait_for(lambda: v.root().mark is not None and v.root().mark[1] >= now)


@win_only
def test_changes_while_closed(tmp_path, tree, fast_mark):
    db = tmp_path / "a.db"
    v = Live(db, [tree], ["node_modules"])
    assert saved_after(v)
    v.stop()
    touch(tree / "Khách A/Sofa/sofa.dwg", b"dai hon truoc")
    touch(tree / "Khách A/moi/sau/sau nua/a.pdf")
    os.remove(tree / "Khách A/ghi.txt")
    shutil.rmtree(tree / "Khách B/AppData")
    (tree / "web/src").rename(tree / "web/nguon")
    touch(tree / "web/node_modules/z.js")
    for a, b in (("x1", "a.pdf"), ("x2", "b.pdf")):  # tráo tên hai thư mục, nội dung khác nhau
        touch(tree / a / b)
    v = Live(db, [tree], ["node_modules"])
    assert wait_for(lambda: stored(v.store) == real(tree, ["node_modules"])) and saved_after(v)
    assert v.svc.full_scans == 0 and v.svc.catch_ups == 1
    v.stop()
    (tree / "x1").rename(tree / "tam")
    (tree / "x2").rename(tree / "x1")
    (tree / "tam").rename(tree / "x2")
    outside = tmp_path / "ngoai"
    touch(outside / "con/k.dwg")
    outside.rename(tree / "tu ngoai vao")
    (tree / "Khách B").rename(tmp_path / "ra ngoai")
    v = Live(db, [tree], ["node_modules"])
    assert wait_for(lambda: stored(v.store) == real(tree, ["node_modules"]))
    assert v.svc.full_scans == 0 and v.svc.catch_ups == 1
    v.stop()


@win_only
@pytest.mark.parametrize("case", ["journal", "old", "excludes", "groups", "none"])
def test_unusable_mark_scans_again(tmp_path, tree, fast_mark, case):
    db = tmp_path / "a.db"
    v = Live(db, [tree], ["node_modules"])
    assert saved_after(v)
    v.stop()
    s = Store(db)
    jid, pos = s.root_info(1)["mark"]
    if case in ("journal", "old", "none"):
        s.set_mark(1, {"journal": ("abc", pos), "old": (jid, 1), "none": None}[case])
    s.close()
    touch(tree / "moi.pdf")
    ex = [] if case == "excludes" else ["node_modules"]
    v = Live(db, [tree], ex, [g for g in GROUP_IDS if g != "code"] if case == "groups" else GROUP_IDS)
    assert v.svc.full_scans >= 1
    if case != "groups":
        assert wait_for(lambda: stored(v.store) == real(tree, ex))
    v.stop()


@win_only
def test_lost_events_are_recovered_from_journal(tmp_path, tree, fast_mark, monkeypatch):
    v = Live(tmp_path / "a.db", [tree])
    try:
        assert saved_after(v)
        # Khi tràn thật thì Windows báo ngay, sớm hơn nhiều so với MARK_LAG: mốc chưa kịp đi qua phần bị mất.
        monkeypatch.setattr(service, "MARK_LAG", 60.0)
        scans, deaf = v.svc.full_scans, [True]
        hear = v.svc._on_events
        monkeypatch.setattr(v.root().watcher, "on_events", lambda ev: None if deaf[0] else hear(v.root(), ev))
        (tree / "web").rename(tree / "trang")
        for i in range(5):  # một thay đổi đến từ trước khi "điếc" có thể kéo theo cả thư mục mới: thử lại
            touch(tree / f"sot{i}/a/b.pdf")
            time.sleep(1.5)
            if stored(v.store) != real(tree):
                break
        else:
            pytest.fail("không dựng được tình huống sót sự kiện")
        deaf[0] = False
        v.svc._on_lost(v.root())
        assert wait_for(lambda: stored(v.store) == real(tree))
        assert v.svc.full_scans == scans and v.svc.catch_ups == 1
    finally:
        v.stop()


@win_only
def test_mark_waits_while_not_listening(tmp_path, tree, fast_mark, monkeypatch):
    """Việc nghe bị gián đoạn một lúc (ổ bị ngắt): mốc không được đi qua khoảng đó."""
    v = Live(tmp_path / "a.db", [tree])
    try:
        assert saved_after(v)
        r, hear = v.root(), v.svc._on_events
        monkeypatch.setattr(r.watcher, "on_events", lambda ev: hear(r, ev) if r.watch_state == "watching" else None)
        v.svc._on_watch_state(r, "offline")
        mark = r.mark
        touch(tree / "luc mat ket noi/a/b.pdf")
        time.sleep(2.0)
        assert r.mark == mark
        v.svc._on_watch_state(r, "watching")
        v.svc._on_lost(r)
        assert wait_for(lambda: stored(v.store) == real(tree)) and v.svc.full_scans == 1
    finally:
        v.stop()


@win_only
def test_mark_never_passes_unprocessed_changes(tmp_path, tree, fast_mark, monkeypatch):
    """Mốc ghi ra khi còn thay đổi chưa xử lý thì lần mở sau sẽ sót đúng thay đổi đó."""
    v = Live(tmp_path / "a.db", [tree])
    try:
        assert saved_after(v)
        monkeypatch.setattr(service, "QUIET_SECONDS", 30.0)
        monkeypatch.setattr(service, "MAX_WAIT_SECONDS", 30.0)
        time.sleep(0.3)
        before = v.root().journal.now()[1]
        touch(tree / "chua xu ly.pdf")
        assert wait_for(lambda: v.root().dirty)
        time.sleep(2.5)
        assert v.root().mark[1] <= before and ("", "chua xu ly.pdf", 1) not in stored(v.store)
    finally:
        v.stop()


@win_only
def test_slow_busy_folder_is_not_read_all_the_time(tmp_path, tree, monkeypatch):
    from imagefinder.catalog import scan as scanmod
    monkeypatch.setattr(service, "SLOW_LIST", 0.1)
    monkeypatch.setattr(service, "SLOW_FACTOR", 20.0)
    v = Live(tmp_path / "a.db", [tree])
    try:
        n, r0 = [0], scanmod.list_dir

        def slow(p, *a):
            if p.endswith("\\web\\src"):
                n[0] += 1
                time.sleep(0.15)
            return r0(p, *a)

        monkeypatch.setattr(scanmod, "list_dir", slow)
        end, i = time.time() + 4, 0
        while time.time() < end:
            i += 1
            touch(tree / "web/src" / f"{i}.js")
            time.sleep(0.05)
        assert n[0] <= 3
        assert wait_for(lambda: stored(v.store) == real(tree))
    finally:
        v.stop()


def test_journal_refuses_other_places(tmp_path):
    assert usn.open_journal(r"\\may\share") is None and usn.open_journal("khong co") is None
    assert usn.open_journal(str(tmp_path / "khong co")) is None


# ---------------------------------------------------------------- bộ tìm
def test_order_matches_python():
    rnd = random.Random(3)
    rows = ["".join(rnd.choice("ab\x7fử1") for _ in range(rnd.choice([0, 1, 7, 8, 9, 15, 16, 17, 40]))) for _ in range(3000)]
    rows += ["index.js"] * 50 + ["dung chung rat dai " + str(i % 7) for i in range(200)] + ["aaaaaaaa" * k for k in range(6)]
    rnd.shuffle(rows)
    b = Blob.build(rows)
    want = sorted(range(len(rows)), key=lambda i: (rows[i].encode(), i))
    assert b.order().tolist() == want
    keep = np.array([rnd.random() < .5 for _ in rows])
    k = b.kept(keep)
    assert [k.get(i).decode() for i in range(len(k))] == [r for r, x in zip(rows, keep) if x]
    r, more = Rank(b), list(rows)
    for _ in range(4):
        add = [rnd.choice(rows) + rnd.choice(["", "z", "0"]) for _ in range(rnd.randrange(1, 40))]
        more += add
        b = b.extended(Blob.build(add))
        r = r.extended(b)
        o = np.argsort(r.values, kind="stable")
        assert [more[i].encode() for i in o] == sorted(x.encode() for x in more)
    assert Blob.build([]).order().tolist() == []


@pytest.fixture
def big(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "SNAP_MIN", 1)
    s = Store(tmp_path / "files.db")
    rid, did = s.ensure_root("X:\\kho")
    rnd = random.Random(8)
    level = [did]
    for depth in range(3):
        nxt = []
        for d in level:
            subs = {f"{rnd.choice(['Sofa', 'sofa', 'bàn', 'tủ', 'ghế'])} {i}": rnd.randrange(1000) for i in range(4)}
            fs = {f"{rnd.choice(['sofa', 'bàn', 'x'])} {rnd.randrange(30)}.{e}": (e, "pdf" if e == "pdf" else "cad", rnd.randrange(50), rnd.randrange(1000))
                  for e in ("pdf", "dwg") for _ in range(5)}
            nxt += [c[0] for c in s.apply_listing(d, subs, fs)[0]]
        level = nxt
    s.commit()
    yield s, rnd
    s.close()


def answers(ix, mixed=True):
    return {(q, k, desc): [(i["path"], i["mtime"]) for i in ix.search(q, GROUP_IDS, sort=k, desc=desc, limit=1000, mixed=mixed)["items"]]
            for q in ("sofa", "", "ban 1", "*.pdf", "path:tu sofa", "dm:<1971 ghe") for k in ("name", "mtime", "size", "path") for desc in (False, True)}


@pytest.mark.parametrize("later", [False, True])
def test_saved_copy_gives_the_same_answers(big, monkeypatch, later):
    s, rnd = big
    a = CatalogIndex(s.db)
    a.refresh()
    want = answers(a)
    snap = s.db.with_suffix(".snap")
    assert a.full_loads == 1 and snap.is_file()
    a.close()
    b = CatalogIndex(s.db)
    b.refresh()
    assert b.full_loads == 0 and answers(b) == want
    # Kho đổi tiếp khi app tắt: nạp bản chụp rồi chỉ đọc phần đổi.
    d = s.con.execute("SELECT id,rel FROM dirs WHERE parent IS NOT NULL ORDER BY id LIMIT 1").fetchone()
    s.rename_dir(1, d[1], "Sofa hoàn toàn mới")
    s.apply_listing(1, {"thêm": 5}, {"sofa thêm.pdf": ("pdf", "pdf", 9, 999)})
    s.commit()
    if later:  # đổi nhiều: chép lại bản chụp trong lúc chạy
        monkeypatch.setattr(engine, "SAVE_EVERY", 1)
        old = snap.read_bytes()
        b.refresh()
        assert snap.read_bytes() != old
    b.close()
    c = CatalogIndex(s.db)
    c.refresh()
    fresh = CatalogIndex(s.db)
    monkeypatch.setattr(fresh, "_load_saved", lambda: None)
    fresh.refresh()
    assert c.full_loads == 0 and fresh.full_loads == 1 and answers(c) == answers(fresh)
    c.close()
    fresh.close()


@pytest.mark.parametrize("harm", ["cut", "empty", "junk", "other db"])
def test_damaged_copy_is_ignored(big, tmp_path, harm):
    s, _ = big
    a = CatalogIndex(s.db)
    a.refresh()
    want = answers(a)
    a.close()
    f = s.db.with_suffix(".snap")
    data = f.read_bytes()
    if harm == "other db":  # kho bị xoá và tạo lại, số thứ tự trùng nhau
        s.con.execute("UPDATE meta SET value='khac'")
    else:
        f.write_bytes({"cut": data[:len(data) // 2], "empty": b"", "junk": os.urandom(5000)}[harm])
    b = CatalogIndex(s.db)
    b.refresh()
    assert b.full_loads == 1 and answers(b) == want
    b.close()


def test_many_changes_are_compacted(big, monkeypatch):
    """Đổi tới mức phải dồn lại trong RAM: kết quả vẫn y như nạp mới."""
    s, rnd = big
    ix = CatalogIndex(s.db)
    ix.refresh()
    real_compact, n = CatalogIndex._compact, [0]
    monkeypatch.setattr(CatalogIndex, "_compact", staticmethod(lambda d, f: (n.__setitem__(0, n[0] + 1), real_compact(d, f))[1]))
    for step in range(6):
        ids = [r[0] for r in s.con.execute("SELECT id FROM dirs ORDER BY id")]
        for d in rnd.sample(ids, 12):
            subs = dict(s.con.execute("SELECT name,mtime FROM dirs WHERE parent=?", (d,)))
            if subs and rnd.random() < .4:
                subs.pop(rnd.choice(list(subs)))
            subs[f"sofa mới {rnd.randrange(99)}"] = rnd.randrange(1000)
            s.apply_listing(d, subs, {f"sofa {rnd.randrange(99)}.pdf": ("pdf", "pdf", 5, rnd.randrange(1000))})
        s.commit()
        if step % 2:
            snap = ix._snap
            snap.dirs, snap.files = real_compact(snap.dirs, snap.files)
        ix.refresh()
        fresh = CatalogIndex(s.db)
        fresh._load_saved = lambda: None
        fresh.refresh()
        assert answers(ix) == answers(fresh), step
        fresh.close()
    assert ix.full_loads == 1
    ix.close()


@pytest.mark.parametrize("sort", ["name", "mtime", "size", "path"])
@pytest.mark.parametrize("desc", [False, True])
def test_mixed_pages_join_without_gaps(big, sort, desc):
    s, _ = big
    ix = CatalogIndex(s.db)
    ix.refresh()
    kw = {"sort": sort, "desc": desc, "mixed": True}
    whole = ix.search("sofa", GROUP_IDS, limit=1000, **kw)
    files = ix.search("sofa", GROUP_IDS, limit=1000)["total"]
    dirs = ix.search("folder:sofa", GROUP_IDS, limit=1000)["total"]
    assert whole["total"] == files + dirs == len(whole["items"]) and whole["folder_total"] == dirs > 0
    key = [(i["path"], i["group"] == "folder") for i in whole["items"]]
    assert len(set(key)) == len(key)
    got = []
    for off in range(0, whole["total"] + 7, 7):
        got += [(i["path"], i["group"] == "folder") for i in ix.search("sofa", GROUP_IDS, limit=7, offset=off, **kw)["items"]]
    assert got == key
    kinds = [k[1] for k in key]
    if sort == "mtime":
        t = [i["mtime"] for i in whole["items"]]
        assert t == sorted(t, reverse=desc)
    elif sort == "size":
        assert kinds == sorted(kinds)
    else:
        assert kinds == sorted(kinds, reverse=True)
    ix.close()


def test_what_brings_folders(big):
    s, _ = big
    ix = CatalogIndex(s.db)
    ix.refresh()
    n = lambda q, **k: ix.search(q, GROUP_IDS, mixed=True, **k)["folder_total"]  # noqa: E731
    assert n("sofa") > 0 and n("sofa*") > 0
    assert n("") == n("*.pdf") == n("dm:<1980") == n("size:<9") == n("file:sofa") == n("sofa ext:pdf") == n("sofa size:<9") == 0
    old = ix.search("folder:sofa dm:<1971", GROUP_IDS)
    assert old["total"] > 0 and all(i["mtime"] < 40_000_000 for i in old["items"])
    assert ix.search("folder:sofa dm:>1980", GROUP_IDS)["total"] == 0
    top = ix.search("folder:sofa", GROUP_IDS, sort="path", desc=False)["items"][0]["path"]
    inside = ix.search("sofa", GROUP_IDS, scope=top, limit=1000, mixed=True)["items"]
    assert inside and all(i["path"].startswith(top + "\\") for i in inside)
    with pytest.raises(QueryError):
        parse("file:a folder:b")
    with pytest.raises(QueryError):
        parse("folder:a ext:pdf")
    ix.close()


def test_folder_time_follows_disk(tmp_path, tree):
    s = Store(tmp_path / "a.db")
    rid, did = s.ensure_root(str(tree))
    sc = Scanner(s, Classifier(GROUP_IDS), 2)
    sc.scan_tree(str(tree), did)
    ix = CatalogIndex(s.db)
    ix.refresh()
    find = lambda: ix.search("folder:sofa", GROUP_IDS)["items"][0]["mtime"]  # noqa: E731
    d = tree / "Khách A" / "Sofa"
    assert abs(find() - d.stat().st_mtime) <= 2  # NTFS chép ngày sửa vào thư mục cha hơi trễ
    os.utime(d, (1_500_000_000, 1_500_000_000))
    sc.scan_tree(str(tree), did)
    ix.refresh()
    assert find() == 1_500_000_000 and ix.full_loads == 1
    m = ix.search("folder:sofa dm:2017", GROUP_IDS)
    assert m["total"] == 1
    ix.close()
    s.close()


# ---------------------------------------------------------------- thao tác tệp
def test_rename_never_overwrites(tmp_path):
    a, b = touch(tmp_path / "a.txt", b"1"), touch(tmp_path / "b.txt", b"2")
    with pytest.raises(fileops.OpError, match="trùng tên"):
        fileops.rename(str(a), "b.txt")
    assert a.read_bytes() == b"1" and b.read_bytes() == b"2"
    assert fileops.rename(str(a), "A.TXT").endswith("A.TXT") and "A.TXT" in os.listdir(tmp_path)
    with pytest.raises(fileops.OpError, match="không còn"):
        fileops.rename(str(tmp_path / "mat.txt"), "c.txt")


@pytest.mark.parametrize("name", ["", " ", "..", "a\\b", "a/b", "..\\b", "a:b", "a*", "a?", 'a"', "a<", "a|b", "con", "NUL.txt", "a.", "x\n", "y" * 256])
def test_bad_names(tmp_path, name):
    a = touch(tmp_path / "a.txt")
    if name == "x\n":
        name = "x\ny"
    with pytest.raises(fileops.OpError):
        fileops.rename(str(a), name)
    assert os.listdir(tmp_path) == ["a.txt"] or "data" in os.listdir(tmp_path)


def test_delete_rules(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(fileops, "_recycle", lambda ps: (sent.extend(ps), [os.remove(p) for p in ps]))
    monkeypatch.setattr(fileops, "_in_sta", lambda fn: fn())
    net = tmp_path / "net"
    monkeypatch.setattr(fileops, "has_recycle_bin", lambda p: "\\net\\" not in p and "/net/" not in p)
    a, n, d = touch(tmp_path / "a.txt"), touch(net / "n.txt"), touch(net / "con" / "k.txt").parent
    with pytest.raises(fileops.OpError, match="xác nhận xoá hẳn"):
        fileops.delete([str(a), str(n)])
    assert a.exists() and n.exists()  # chưa đụng gì
    with pytest.raises(fileops.OpError, match="Không xoá thư mục trên ổ mạng"):
        fileops.delete([str(a), str(d)], permanent=[str(d)])
    assert a.exists() and d.exists()
    assert fileops.without_bin([str(a), str(n)]) == [str(n)]
    with pytest.raises(fileops.OpError, match="xác nhận xoá hẳn"):
        fileops.delete([str(n)], permanent=[str(a)])  # đồng ý cho tệp khác thì không tính
    assert "Thùng rác" in fileops.delete([str(a), str(n)], permanent=[str(n)]) and sent == [str(a)]
    assert not a.exists() and not n.exists()
    with pytest.raises(fileops.OpError, match="không còn"):
        fileops.delete([str(a)])


def test_clipboard_block():
    b = fileops.drop_files(["D:\\a b\\ử.dwg", "\\\\nas\\x.pdf"])
    off, _x, _y, _nc, wide = struct.unpack_from("<IiiII", b)
    assert wide == 1 and b[off:].decode("utf-16-le") == "D:\\a b\\ử.dwg\0\\\\nas\\x.pdf\0\0"


def test_clean_paths():
    assert fileops.clean_paths(["D:\\a\\b.txt", "D:/a/b.txt", "D:\\a", "D:\\ab"]) == ["D:\\a", "D:\\ab"] or os.name != "nt"
    for bad in (None, [], {}, ["x"] * 3000):
        with pytest.raises(fileops.OpError):
            fileops.clean_paths(bad)


@pytest.fixture
def client(tree):
    cfg = Config()
    cfg.image_roots = [str(tree)]
    app = server.create_app(cfg=cfg)
    with TestClient(app) as c:
        c.cfg, c.st = cfg, app.state.app_state
        yield c
    c.st.shutdown()


def op(client, what, paths, **kw):
    return client.post("/api/action/files", json={"op": what, "paths": [str(p) for p in paths], **kw})


def test_api_operations_stay_inside_sources(client, tree, tmp_path, monkeypatch):
    told = []
    monkeypatch.setattr(client.st.catalog, "touched", told.append)
    out = touch(tmp_path / "ngoai.txt")
    for p in (out, tree, f"{tree}\\..\\ngoai.txt", f"{tree}x\\a.txt", f"{tree}\\a.txt:an", "tuong doi.txt", f"\\\\?\\{tree}\\web"):
        for name in ("rename", "delete", "cut", "copy"):
            assert op(client, name, [p], name="b.txt", permanent=True).status_code in (400, 403), p
    assert out.exists() and tree.is_dir() and not told
    r = op(client, "rename", [tree / "Khách A/ghi.txt"], name="ghi chú.txt")
    assert r.status_code == 200 and (tree / "Khách A/ghi chú.txt").exists() and len(told[0]) == 2
    assert op(client, "rename", [tree / "web", tree / "Khách A"], name="z").status_code == 400
    assert op(client, "lạ", [tree / "web"]).status_code == 400


@pytest.mark.parametrize("headers,ok", [
    ({}, True), ({"Origin": "http://testserver"}, True), ({"Origin": "https://trang-la.com"}, False), ({"Origin": "null"}, False),
    ({"Sec-Fetch-Site": "cross-site"}, False), ({"Sec-Fetch-Site": "same-site"}, False), ({"Sec-Fetch-Site": "same-origin"}, True),
    ({"Host": "trang-la.com"}, False), ({"Host": "127.0.0.1:7860"}, True), ({"Host": "[::1]:80"}, True)])
def test_other_sites_cannot_call(client, tree, headers, ok):
    r = client.post("/api/action/files", json={"op": "rename", "paths": [str(tree / "web")], "name": "doi"}, headers=headers)
    assert (r.status_code == 200) is ok and (tree / "doi").exists() is ok
    assert (client.get("/api/state", headers=headers).status_code == 200) is ok
    assert client.get("/api/thumb", params={"path": "x"}, headers=headers).status_code == 403 or ok


def test_api_excludes(client, tree):
    assert client.get("/api/state").json()["catalog"]["excludes"] == list(DEFAULT_EXCLUDES)
    r = client.post("/api/files/excludes", json={"add": ["D:\\Tạm"]}).json()
    assert r["excludes"] == [*DEFAULT_EXCLUDES, "D:\\Tạm"]
    assert Config().catalog_excludes == r["excludes"]  # đã ghi xuống INI
    assert client.post("/api/files/excludes", json={"rules": []}).json()["excludes"] == [] == Config().catalog_excludes
    assert client.post("/api/files/excludes", json={"rules": None}).json()["excludes"] == list(DEFAULT_EXCLUDES)


@win_only
def test_whole_drive_is_for_files_only(client):
    client.post("/api/roots/add", json={"path": "C:\\"})
    assert "C:\\" in client.cfg.file_only_roots and "C:\\" not in client.cfg.image_roots and "C:\\" in client.cfg.catalog_roots
    client.post("/api/roots/remove", json={"path": "C:\\"})
    assert DEFAULT_GROUPS and "code" not in DEFAULT_GROUPS


# ---------------------------------------------------------------- lượt rà độc lập 2026-12-24
def raw(p):
    return "\\\\?\\" + str(p)


@win_only
def test_names_windows_would_trim(tmp_path, monkeypatch):
    """"a.pdf " và "a.pdf" là hai tệp khác nhau, nhưng đa số hàm của Windows coi là một."""
    d = tmp_path / "ten"
    d.mkdir()
    for n in ("bao cao.pdf", "bao cao.pdf ", "k.dwg", "k.dwg."):
        with open(raw(d / "x")[:-1] + n, "w") as f:
            f.write(n)
    for n in ("ABC Ltd", "ABC Ltd."):
        os.mkdir(raw(d / "x")[:-1] + n)
    base = str(d) + "\\"
    monkeypatch.setattr(fileops, "_recycle", lambda ps: pytest.fail("không được gọi Thùng rác"))
    for bad in ("k.dwg.", "bao cao.pdf ", "ABC Ltd.", "ABC Ltd.\\con.txt"):
        for fn in (lambda p: fileops.copy_files([p]), fileops.properties, fileops.open_with):
            with pytest.raises(fileops.OpError, match="dấu chấm"):
                fn(base + bad)
    with pytest.raises(fileops.OpError, match="dấu chấm"):
        fileops.delete([base + "k.dwg."])
    fileops.rename(base + "ABC Ltd.", "ABC moi")
    fileops.rename(base + "k.dwg.", "k2.dwg")
    monkeypatch.setattr(fileops, "has_recycle_bin", lambda p: False)
    fileops.delete([base + "bao cao.pdf "], permanent=[base + "bao cao.pdf "])
    assert sorted(os.listdir(d)) == ["ABC Ltd", "ABC moi", "bao cao.pdf", "k.dwg", "k2.dwg"]
    assert (d / "bao cao.pdf").read_text() == "bao cao.pdf" and (d / "k2.dwg").read_text() == "k.dwg."
    fileops.delete([str(d / "k2.dwg")], permanent=[str(d / "k2.dwg")])


def test_open_refuses_trimmed_names(client, tree, monkeypatch):
    monkeypatch.setattr(server, "open_file", lambda *a: pytest.fail("mở nhầm tệp"))
    r = client.post("/api/action/open-file", json={"path": str(tree / "Khách A/Sofa/sofa.dwg") + " "})
    assert r.status_code == 403 and "đổi tên" in r.json()["detail"]


@win_only
@pytest.mark.parametrize("level", ["root", "parent"])
def test_source_swapped_while_closed(tmp_path, fast_mark, level):
    a, b = tmp_path / "Khách", tmp_path / "Khách mới"
    for d, n in ((a, "cũ.pdf"), (b, "mới.pdf")):
        touch(d / "kho" / "con" / n)
    root = a / "kho" if level == "parent" else a
    v = Live(tmp_path / "a.db", [root])
    assert saved_after(v)
    v.stop()
    a.rename(tmp_path / "Khách cũ")
    b.rename(a)
    v = Live(tmp_path / "a.db", [root])
    try:
        assert wait_for(lambda: {n for _d, n, _z in stored(v.store)} == {"mới.pdf"}, 5)  # chưa ai đọc đĩa để "chữa" hộ
    finally:
        v.stop()


@win_only
def test_source_leading_to_another_drive_has_no_journal(tmp_path, monkeypatch):
    real_id = usn.path_id
    monkeypatch.setattr(usn, "path_id", lambda p: real_id(p) if len(p) == 3 else (12345, 0, 1))
    assert usn.open_journal(str(tmp_path)) is None


@win_only
def test_overflow_during_full_scan_does_not_loop(tmp_path, tree, fast_mark, monkeypatch):
    real_scan = Scanner.scan_tree
    n = [0]

    def noisy(self, root, did, rel="", **k):
        if not rel:
            n[0] += 1
            svc = box[0]
            svc._on_lost(next(iter(svc.roots.values())))
        return real_scan(self, root, did, rel, **k)

    box = []
    real_run = Service.run
    monkeypatch.setattr(Service, "run", lambda self: (box.append(self), real_run(self)))
    monkeypatch.setattr(Scanner, "scan_tree", noisy)
    v = Live(tmp_path / "a.db", [tree])
    try:
        time.sleep(1.0)
        assert n[0] == 1 and v.svc.full_scans == 1 and v.svc.catch_ups == 1
        assert stored(v.store) == real(tree)
        v.root().journal.close()
        v.root().journal = None  # như ổ mạng: phải quét lại, nhưng có nghỉ giữa hai lượt
        v.svc.command({"cmd": "rescan"})
        time.sleep(1.5)
        assert v.svc.full_scans == 2 and v.root().need_full and v.root().next_try > time.monotonic() + 30
        for _ in range(5):  # tràn tiếp cũng không được kéo giờ hẹn về ngay bây giờ
            v.svc._on_lost(v.root())
            time.sleep(0.1)
        assert v.svc.full_scans == 2
    finally:
        v.stop()


@win_only
def test_unreadable_folder_is_remembered_across_restart(tmp_path, tree, fast_mark, monkeypatch):
    from imagefinder.catalog import scan as scanmod
    real_list = scanmod.list_dir

    def broken(p, *a):
        if p.endswith("\\Sofa"):
            raise OSError(22, "lỗi đọc", p, 1117)
        return real_list(p, *a)

    v = Live(tmp_path / "a.db", [tree])
    monkeypatch.setattr(scanmod, "list_dir", broken)
    touch(tree / "Khách A/Sofa/moi.pdf")
    assert wait_for(lambda: v.root().retry)
    assert saved_after(v) and v.store.root_info(1)["retry"]
    v.stop()
    monkeypatch.setattr(scanmod, "list_dir", real_list)
    v = Live(tmp_path / "a.db", [tree])
    try:
        assert wait_for(lambda: any(n == "moi.pdf" for _d, n, _z in stored(v.store)), 5) and v.svc.full_scans == 0
    finally:
        v.stop()


@win_only
def test_source_left_with_only_excluded_folders(tmp_path):
    r = tmp_path / "du an"
    touch(r / "a.pdf")
    touch(r / ".git/config")
    v = Live(tmp_path / "a.db", [r], [".git"])
    try:
        os.remove(r / "a.pdf")
        assert wait_for(lambda: stored(v.store) == set(), 6)
        v.svc.command({"cmd": "rescan"})
        time.sleep(0.5)
        assert v.root().state() == "watching"
    finally:
        v.stop()


@win_only
def test_overflow_at_the_moment_of_saving(tmp_path, tree, fast_mark):
    v = Live(tmp_path / "a.db", [tree])
    try:
        assert saved_after(v)
        j, r = v.root().journal, v.root()
        real_now, hit = j.now, [0]

        def now():
            m = real_now()
            if not hit[0] and threading.current_thread() is v.t:
                hit[0] = 1
                v.svc._on_lost(r)
            return m

        j.now = now
        assert wait_for(lambda: hit[0])
        touch(tree / "sau.pdf")
        assert wait_for(lambda: stored(v.store) == real(tree)) and v.t.is_alive()
    finally:
        v.stop()


def test_source_added_inside_an_excluded_place():
    from imagefinder.catalog.manager import top_roots
    x = Excluder(DEFAULT_EXCLUDES)
    child, plain = "C:\\Users\\An\\AppData\\Local\\KhachHang", "C:\\Dự án"
    assert top_roots(["C:\\", child, plain], x) == ["C:\\", child] and top_roots(["C:\\", child, plain]) == ["C:\\"]


@win_only
def test_worker_takes_long_and_odd_rules(tmp_path, tree):
    """Danh sách bỏ qua dài hơn giới hạn dòng lệnh, và có dòng bắt đầu bằng dấu gạch."""
    from imagefinder.catalog.manager import CatalogManager

    class Bus:
        def log(self, m):
            pass

        def publish(self, *a):
            pass

    cfg = Config()
    cfg.image_roots = [str(tree)]
    cfg.catalog_excludes = ["-la", "web", *(f"thư mục dài {i:03} " + "x" * 80 for i in range(490))]
    assert len("|".join(cfg.catalog_excludes)) > 33_000
    m = CatalogManager(cfg, Bus())
    m.start()
    try:
        assert wait_for(lambda: m.search("sofa", "name", False, 10, 0, "")["total"] == 2, 30), m.error
        assert m.search("folder:web", "name", False, 10, 0, "")["total"] == 0 and not m.error
    finally:
        m.stop()


def test_log_does_not_grow_forever(tmp_path, monkeypatch):
    from imagefinder.catalog import store as storemod
    monkeypatch.setattr(storemod, "LOG_KEEP", 90)
    s = Store(tmp_path / "a.db")
    _rid, did = s.ensure_root("X:\\k")
    for i in range(400):
        s.apply_listing(did, {"a": i}, {"x.pdf": ("pdf", "pdf", i, i)})
        s.trim_log_if_due()
    assert 90 <= s.con.execute("SELECT count(*) FROM log").fetchone()[0] <= 125
    s.close()


def test_huge_folder_changes_do_not_insert_one_by_one(big, monkeypatch):
    s, _ = big
    ix = CatalogIndex(s.db)
    ix.refresh()
    monkeypatch.setattr(CatalogIndex, "_few", staticmethod(lambda r, b: False))
    monkeypatch.setattr(Rank, "extended", lambda *a: pytest.fail("chèn từng mục"))
    s.apply_listing(1, {f"sofa {i}": i for i in range(50)}, {f"sofa {i}.pdf": ("pdf", "pdf", 1, i) for i in range(50)})
    s.commit()
    old = ix._snap
    before = old.files.name_rank.copy()
    ix.refresh()
    assert np.array_equal(before, old.files.name_rank)
    fresh = CatalogIndex(s.db)
    fresh._load_saved = lambda: None
    fresh.refresh()
    assert answers(ix) == answers(fresh)
    ix.close()
    fresh.close()


@win_only
def test_second_source_is_scanned_once(tmp_path, tree, monkeypatch):
    """Nguồn thứ hai có thay đổi trong lúc nguồn đầu đang quét lần đầu: không được quét cả nguồn hai lượt."""
    from imagefinder.catalog import scan as scanmod
    two = tmp_path / "hai"
    for i in range(6):
        touch(two / f"d{i}/a.pdf")
    monkeypatch.setattr(service, "QUIET_SECONDS", 0.0)
    seen, real_list, poke = [], scanmod.list_dir, [0]

    def slow(p, *a):
        if "\\hai" in p:
            seen.append(p.rstrip("\\"))
        else:
            poke[0] += 1
            touch(two / "d0" / f"{poke[0]}.pdf")
            time.sleep(0.15)
        return real_list(p, *a)

    monkeypatch.setattr(scanmod, "list_dir", slow)
    v = Live(tmp_path / "a.db", [tree, two])
    try:
        assert wait_for(lambda: stored(v.store) == real(tree) | real(two))
        assert seen.count(str(two / "d5")) == 1
    finally:
        v.stop()


@win_only
def test_source_swapped_while_running_then_closed(tmp_path, fast_mark):
    a, b = tmp_path / "Khách", tmp_path / "Khách mới"
    touch(a / "con/cũ.pdf")
    touch(b / "x/mới.pdf")
    v = Live(tmp_path / "a.db", [a])
    assert saved_after(v)
    a.rename(tmp_path / "Khách cũ")
    b.rename(a)
    time.sleep(1.5)  # đủ để ghi vài mốc, chưa tới lượt kiểm tra định kỳ
    v.stop()
    v = Live(tmp_path / "a.db", [a])
    try:
        assert wait_for(lambda: {n for _d, n, _z in stored(v.store)} == {"mới.pdf"}, 5)
    finally:
        v.stop()


@win_only
def test_changes_in_skipped_places_do_not_force_a_scan(tmp_path, tree, fast_mark, monkeypatch):
    real_since = usn.Journal.since
    monkeypatch.setattr(usn.Journal, "since", lambda self, m, **k: real_since(self, m, limit=20, **k))
    v = Live(tmp_path / "a.db", [tree], ["node_modules"])
    assert saved_after(v)
    v.stop()
    for i in range(60):
        touch(tree / f"web/node_modules/p{i}/a.js")
    touch(tree / "moi.pdf")
    v = Live(tmp_path / "a.db", [tree], ["node_modules"])
    try:
        assert wait_for(lambda: stored(v.store) == real(tree, ["node_modules"])) and v.svc.full_scans == 0
    finally:
        v.stop()


def test_find_dir_does_not_read_all_children(tmp_path):
    """Hàng nghìn thư mục vừa bị xoá trong một thư mục cha rất đông: mỗi lần tra trượt phải rẻ."""
    s = Store(tmp_path / "a.db")
    rid, did = s.ensure_root("X:\\k")
    s.apply_listing(did, {f"Thư mục {i}": 1 for i in range(20_000)}, {}, fresh=True)
    t = time.perf_counter()
    for i in range(3000):
        assert s.find_dir(rid, f"đã xoá {i}\\a\\b") is None
    assert time.perf_counter() - t < 3  # cách cũ: khoảng 30 giây
    assert s.find_dir(rid, "THƯ MỤC 7") == s.find_dir(rid, "Thư mục 7", exact=True) is not None
    assert s.find_dir(rid, "thu muc 7") is None and s.find_dir(rid, "THƯ MỤC 7", exact=True) is None
    s.close()


@win_only
def test_open_folder_refuses_trimmed_names(client, tree, monkeypatch):
    monkeypatch.setattr(server, "open_in_explorer", lambda *a: pytest.fail("mở nhầm thư mục"))
    monkeypatch.setattr(os, "startfile", lambda *a: pytest.fail("mở nhầm thư mục"))
    for enter in (True, False):
        assert client.post("/api/action/open-folder", json={"path": str(tree / "Khách A") + ".", "enter": enter}).status_code == 400


def test_saved_copy_is_searchable_before_the_changes_are_loaded(big, monkeypatch):
    s, _ = big
    a = CatalogIndex(s.db)
    a.refresh()
    n = a.search("sofa", GROUP_IDS)["total"]
    a.close()
    s.apply_listing(1, {}, {"sofa mới tinh.pdf": ("pdf", "pdf", 1, 1)})
    s.commit()
    b, gate, real_delta = CatalogIndex(s.db), threading.Event(), CatalogIndex._delta
    monkeypatch.setattr(b, "_delta", lambda con, old: (gate.wait(10), real_delta(b, con, old))[1])
    t = threading.Thread(target=b.refresh)
    t.start()
    t0 = time.perf_counter()
    assert b.search("sofa", GROUP_IDS)["total"] == n and time.perf_counter() - t0 < 3
    gate.set()
    t.join(10)
    assert b.search("moi tinh", GROUP_IDS)["total"] == 1 and b.full_loads == 0
    b.close()


@win_only
def test_marks_move_on_while_another_source_is_scanned(tmp_path, tree, fast_mark, monkeypatch):
    """Ổ thứ hai quét lâu: nhật ký của ổ thứ nhất có thể bị ghi đè trước khi tới lượt nó."""
    from imagefinder.catalog import scan as scanmod
    two = tmp_path / "hai"
    for i in range(30):
        touch(two / f"d{i}/a.pdf")
    real_list, seen = scanmod.list_dir, []

    def slow(p, *a):
        if "\\hai" in p:
            touch(tmp_path / f"on ao/{len(seen)}.txt")  # ổ đĩa yên tĩnh thì nhật ký đứng yên, mốc không có gì để tiến
            time.sleep(0.4)
            r = box[0].roots.get(service.root_key(str(tree)))
            seen.append(r.mark[1] if r and r.mark else 0)
        return real_list(p, *a)

    box, real_run = [], Service.run
    monkeypatch.setattr(Service, "run", lambda self: (box.append(self), real_run(self)))
    monkeypatch.setattr(service, "SLOW_LIST", 60.0)
    monkeypatch.setattr(scanmod, "list_dir", slow)
    v = Live(tmp_path / "a.db", [tree, two])
    try:
        assert v.svc.full_scans == 2 and len({m for m in seen if m}) >= 2  # mốc của nguồn đầu đi tiếp trong lúc đó
    finally:
        v.stop()


def test_drag_goes_through_the_app_window(client, tree, tmp_path):
    p = tree / "Khách A/Sofa/sofa.dwg"
    r = op(client, "drag", [p])
    assert r.status_code == 400 and "cửa sổ của app" in r.json()["detail"]  # mở bằng trình duyệt: không có cửa sổ gốc
    sent = []

    class Win:
        def drag_files(self, paths):
            sent.append(paths)
            return True

    client.st.window_controller = Win()
    assert op(client, "drag", [p, tree / "web"]).status_code == 200 and sent == [[str(p), str(tree / "web")]]
    assert op(client, "drag", [touch(tmp_path / "ngoai.txt")]).status_code == 403
    assert op(client, "drag", [str(p) + "."]).status_code == 400 and len(sent) == 1
