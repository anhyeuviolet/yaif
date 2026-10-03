"""Index / tìm kiếm ảnh trên Google Drive / OneDrive qua API (provider giả)."""

import io
import os
import threading

import pytest

from conftest import FakeDetector, FakeEmbedder, make_image
from imagefinder import doctor, indexer
from imagefinder.cloud import (CloudFile, CloudNotFound, CloudOffline, ListResult, Provider,
                               registry)
from imagefinder.cloud import cache as thumb_cache
from imagefinder.drives import canonical_drive, condense_drives, drive_matches
from imagefinder.imaging import load_image, load_preview, norm_path, path_key
from imagefinder.index_store import VectorStore, read_jsonl
from imagefinder.indexer import Options, ScanResult, run_indexing
from imagefinder.search_app import GLOBAL_MODE, OBJECT_MODE, SearchEngine, drive_choices

ACCT = "me@example.com"
DRIVE = f"gdrive://{ACCT}"
ROOT = f"gdrive://{ACCT}/RootF#Ảnh của tôi"
BASE = f"gdrive://{ACCT}/RootF"


def _img_bytes(tmp_path, name, color, size=(80, 40)):
    p = make_image(tmp_path / "src" / name, color, size=size)
    return p.read_bytes()


class FakeProvider(Provider):
    scheme = "gdrive"
    label = "Google Drive"

    def __init__(self, account):
        super().__init__(account)
        self.files = {}          # ref -> [name, mtime, bytes]
        self.complete = True
        self.list_error = None
        self.fetch_error = None
        self.fail_after = None   # số lần fetch thành công trước khi ném fetch_error
        self.fetches = []
        self.lock = threading.Lock()

    def list_images(self, folder_ref, stop=None):
        assert folder_ref == "RootF"
        if self.list_error:
            raise self.list_error
        files = [CloudFile(ref, name, mt, len(data), "image/jpeg",
                           web_url=f"https://drive.example/file/{ref}",
                           parent_url="https://drive.example/folder/RootF")
                 for ref, (name, mt, data) in self.files.items()]
        return ListResult(files, self.complete, [] if self.complete else ["thư mục con lỗi"])

    def fetch_image(self, item_ref, max_side):
        with self.lock:
            self.fetches.append((item_ref, max_side))
            if self.fetch_error and (self.fail_after is None or len(self.fetches) > self.fail_after):
                raise self.fetch_error
        if item_ref not in self.files:
            raise CloudNotFound(item_ref)
        return self.files[item_ref][2]

    def web_url(self, item_ref):
        return f"https://drive.example/file/{item_ref}"


@pytest.fixture
def prov(tmp_path):
    p = FakeProvider(ACCT)
    p.files = {
        "AbC1": ["sea.png", 1_700_000_000, _img_bytes(tmp_path, "sea.png", (20, 60, 220))],
        "abc1": ["Forest.png", 1_700_000_100, _img_bytes(tmp_path, "forest.png", (20, 200, 40))],
        "XyZ9": ["sun.png", 1_700_000_200, _img_bytes(tmp_path, "sun.png", (240, 220, 20), (40, 80))],
    }
    registry.register_factory("gdrive", lambda acct: p if acct == ACCT else None)
    thumb_cache.reset_state()
    yield p
    registry.reset_factories()
    thumb_cache.reset_state()


def _run(roots, out, det=None, log=None, **kw):
    kw.setdefault("batch_size", 4)
    opts = Options(commit_every=3, **kw)
    return run_indexing([str(r) for r in roots], out, opts, FakeEmbedder(),
                        (lambda: det) if det else None, log=log or (lambda m: None))


def _recs(out, sub="global", name="paths.jsonl"):
    return VectorStore(out / sub, name, sub).open(False).records


def _cloud(recs):
    return [r for r in recs if r and r["path"].startswith("gdrive://")]


# ---------------------------------------------------------------------------
def test_uri_helpers():
    u = f"{BASE}/AbC1/Sea.PNG"
    assert path_key(u) == u and norm_path(u) == u
    assert canonical_drive(u) == DRIVE
    assert canonical_drive(f"onedrive://{ACCT}/d!1/d!2/x.jpg") == f"onedrive://{ACCT}"
    assert drive_matches(u, {DRIVE}) and not drive_matches(u, {"C:"})
    ds = condense_drives([DRIVE, r"\\nas\p", "C:", f"onedrive://{ACCT}"])
    assert ds == ["C:", r"\\nas\p", DRIVE, f"onedrive://{ACCT}"]
    assert indexer._under(u, BASE) and not indexer._under(f"{BASE}X/a/b.jpg", BASE)
    assert drive_choices(["C:", DRIVE]) == ["C:", (f"Google Drive · {ACCT}", DRIVE)]


def test_load_image_from_bytes(tmp_path):
    data = _img_bytes(tmp_path, "a.png", (1, 2, 3), (100, 50))
    for src in (data, io.BytesIO(data)):
        img, orig = load_image(src, 40)
        assert orig == (100, 50) and max(img.size) == 40


def test_index_cloud_and_local(tmp_path, library, prov):
    lib, files = library
    out = tmp_path / "index"
    st = _run([lib, ROOT], out, FakeDetector(), cloud_size=64)
    assert st["global_added"] == 9 and st["errors"] == 0
    g = _cloud(_recs(out))
    paths_ = sorted(r["path"] for r in g)
    assert paths_ == sorted([f"{BASE}/AbC1/sea.png", f"{BASE}/abc1/Forest.png", f"{BASE}/XyZ9/sun.png"])
    r = next(r for r in g if "/XyZ9/" in r["path"])
    assert r["drive"] == DRIVE and r["url"] == "https://drive.example/file/XyZ9"
    assert r["purl"] == "https://drive.example/folder/RootF" and r["mtime"] == 1_700_000_200
    assert {ms for _, ms in prov.fetches} == {64}
    o = _cloud(_recs(out, "objects", "objects.jsonl"))
    assert len(o) == 3
    ro = next(r for r in o if "/XyZ9/" in r["path"])
    assert ro["ref"] == [32, 64] and ro["box"] == [0, 0, 16, 64] and ro["url"]
    # bản ghi local không đổi định dạng
    assert all("ref" not in r and "url" not in r for r in _recs(out, "objects", "objects.jsonl")
               if not r["path"].startswith("gdrive://"))

    # Lần 2: không có gì mới, không tải lại.
    n = len(prov.fetches)
    det2 = FakeDetector()
    st = _run([lib, ROOT], out, det2, cloud_size=64)
    assert st["global_added"] == 0 and det2.calls == 0 and len(prov.fetches) == n


def test_rename_delete_modify_complete_listing(tmp_path, library, prov):
    lib, _ = library
    out = tmp_path / "index"
    _run([lib, ROOT], out, FakeDetector())
    del prov.files["AbC1"]                          # xoá
    prov.files["abc1"][0] = "Rừng.png"              # đổi tên
    prov.files["XyZ9"][1] += 60                     # sửa
    prov.fetches.clear()
    st = _run([lib, ROOT], out, FakeDetector())
    assert st["global_added"] == 2
    g = _cloud(_recs(out))
    assert sorted(r["path"] for r in g) == sorted([f"{BASE}/abc1/Rừng.png", f"{BASE}/XyZ9/sun.png"])
    assert next(r for r in g if "XyZ9" in r["path"])["mtime"] == 1_700_000_260
    assert len(_cloud(_recs(out, "objects", "objects.jsonl"))) == 2
    proc = [r for r in read_jsonl(out / "objects" / "processed.jsonl") if r["path"].startswith("gdrive")]
    assert sorted(r["path"] for r in proc) == sorted(r["path"] for r in g)


@pytest.mark.parametrize("failure", ["incomplete", "offline", "auth", "notfound"])
def test_listing_failure_does_not_prune(tmp_path, library, prov, failure):
    lib, _ = library
    out = tmp_path / "index"
    _run([lib, ROOT], out, mode="global")
    prov.files.clear()
    if failure == "incomplete":
        prov.complete = False
    elif failure == "offline":
        prov.list_error = CloudOffline("mạng rớt")
    elif failure == "notfound":
        prov.list_error = CloudNotFound("RootF")
    else:
        registry.register_factory("gdrive", lambda acct: None)  # token mất
    msgs = []
    st = _run([lib, ROOT], out, mode="global", log=msgs.append)
    assert st["global_added"] == 0
    assert len(_cloud(_recs(out))) == 3 and len(_recs(out)) == 9
    text = "\n".join(msgs)
    assert "giữ nguyên ảnh đã index" in text
    if failure == "offline":
        assert "Không kết nối được Google Drive" in text
    if failure == "auth":
        assert "đăng nhập lại trong tab Thư viện ảnh" in text


def test_offline_during_fetch(tmp_path, library, prov):
    lib, _ = library
    out = tmp_path / "index"
    prov.fetch_error = CloudOffline("hết lượt gọi API")
    prov.fail_after = 1
    msgs = []
    st = _run([lib, ROOT], out, mode="global", batch_size=2, cloud_workers=1, workers=1, log=msgs.append)
    assert st["errors"] == 0 and st["offline"] == 2
    assert len(_recs(out)) == 7 and len(_cloud(_recs(out))) == 1
    assert sum("Mất kết nối tới Google Drive" in m for m in msgs) == 1
    assert len(prov.fetches) == 2  # tài khoản đã offline -> bỏ qua nhanh, không gọi tiếp

    prov.fetch_error = None
    st = _run([lib, ROOT], out, mode="global")
    assert st["global_added"] == 2 and len(_cloud(_recs(out))) == 3


def test_auth_error_during_fetch(tmp_path, prov):
    from imagefinder.cloud import CloudAuthError
    out = tmp_path / "index"
    prov.fetch_error = CloudAuthError("token bị thu hồi")
    msgs = []
    st = _run([ROOT], out, mode="global", log=msgs.append)
    assert st["offline"] == 3 and st["errors"] == 0 and st["global_added"] == 0
    assert any("đăng nhập lại" in m for m in msgs)


def test_not_found_during_fetch_is_error(tmp_path, prov):
    out = tmp_path / "index"
    prov.fetch_error = CloudNotFound("đã xoá")
    st = _run([ROOT], out, mode="global")
    assert st["errors"] == 3 and st["offline"] == 0


def test_skip_cloud_copy_of_synced_local_file(tmp_path, prov):
    lib = tmp_path / "GoogleDriveSync"
    data = prov.files["AbC1"][2]
    local = lib / "Sea.PNG"
    lib.mkdir()
    local.write_bytes(data)
    os.utime(local, (1_700_000_001, 1_700_000_001))  # lệch 1s
    make_image(lib / "other.jpg", (9, 9, 9))
    msgs = []
    out = tmp_path / "index"
    st = _run([lib, ROOT], out, mode="global", log=msgs.append)
    assert st["global_added"] == 4
    assert all("/AbC1/" not in r["path"] for r in _recs(out))
    assert any("Bỏ qua 1 ảnh trên mây đã có bản đồng bộ" in m for m in msgs)
    assert "AbC1" not in [ref for ref, _ in prov.fetches]


def test_scan_never_crashes_on_provider_bug(tmp_path, library, prov):
    lib, _ = library
    prov.list_error = RuntimeError("bug")
    res = indexer.scan_images([str(lib), ROOT], threading.Event(), log=lambda m: None)
    assert len(res.files) == 6 and len(res.ok_roots) == 1 and isinstance(res, ScanResult)


# ---------------------------------------------------------------------------
# Tìm kiếm / xem trước
# ---------------------------------------------------------------------------
def test_search_returns_cloud_hits(tmp_path, library, prov, monkeypatch):
    lib, files = library
    out = tmp_path / "index"
    _run([lib, ROOT], out, FakeDetector())
    eng = SearchEngine(out, "cpu", log=lambda m: None)
    eng.embedder = FakeEmbedder()
    eng.detector = FakeDetector()
    assert eng.drives[-1] == DRIVE
    q, _ = load_image(io.BytesIO(prov.files["XyZ9"][2]), 448)
    hits, msg = eng.search(q, "", GLOBAL_MODE, eng.drives, 20, False, 4)
    assert len(hits) == 9
    assert hits[0].path == f"{BASE}/XyZ9/sun.png" and hits[0].url and hits[0].mtime == 1_700_000_200
    assert eng.cloud_links[hits[0].path] == ("https://drive.example/file/XyZ9",
                                              "https://drive.example/folder/RootF")

    hits, _ = eng.search(q, "", GLOBAL_MODE, [DRIVE], 20, False, 4)
    assert len(hits) == 3 and all(h.drive == DRIVE for h in hits)
    hits, _ = eng.search(q, "", OBJECT_MODE, [DRIVE], 20, False, 4)
    assert len(hits) == 3 and all(h.ref for h in hits)

    # Mất đăng nhập -> tài khoản bị báo không truy cập được.
    registry.register_factory("gdrive", lambda acct: None)
    eng._drive_state.clear()
    hits, msg = eng.search(q, "", GLOBAL_MODE, eng.drives, 20, False, 4)
    assert len(hits) == 6 and "Google Drive" in msg


def test_preview_through_cache(tmp_path, prov):
    uri = f"{BASE}/XyZ9/sun.png"
    a = load_preview(uri, [0, 0, 16, 64], max_side=32, ref=[32, 64], mtime=1)
    b = load_preview(uri, None, max_side=32, mtime=1)
    assert len(prov.fetches) == 1 and a.size == b.size == (16, 32)
    assert a.getpixel((0, 0)) == (255, 64, 64) or a.getpixel((1, 1))[0] > 200  # có khung đỏ
    assert list(thumb_cache.cache_dir().glob("*.jpg"))
    load_preview(uri, None, max_side=32, mtime=2)  # ảnh đổi -> tải lại
    assert len(prov.fetches) == 2


def test_cache_eviction(tmp_path, prov):
    thumb_cache.set_limit_mb(0.000001)  # ~1 byte -> xoá file cũ ngay
    for ref in ("AbC1", "abc1", "XyZ9"):
        thumb_cache.get_preview(f"{BASE}/{ref}/x.png", 32)
    assert len(list(thumb_cache.cache_dir().glob("*.jpg"))) <= 1


def test_open_cloud_links(monkeypatch, prov):
    import webbrowser

    from imagefinder import search_app
    opened = []
    monkeypatch.setattr(webbrowser, "open", lambda u: opened.append(u) or True)
    uri = f"{BASE}/XyZ9/sun.png"
    search_app.open_file(uri, {uri: ("https://u", "https://p")})
    search_app.open_in_explorer(uri, {uri: ("https://u", "https://p")})
    search_app.open_in_explorer(uri, {})  # không có link -> hỏi provider
    assert opened == ["https://u", "https://p", "https://drive.example/file/XyZ9"]


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------
def test_doctor_keeps_cloud_records(tmp_path, library, prov, monkeypatch):
    from imagefinder import models
    lib, _ = library
    out = tmp_path / "index"
    _run([lib, ROOT], out, FakeDetector())

    class FakeClip(FakeEmbedder):
        def __init__(self, *a, **k):
            pass

    monkeypatch.setattr(models, "ClipEmbedder", FakeClip)
    doctor.verify(out, samples=50, fix=True)
    doctor.repair(out, prune_missing=True)
    assert doctor.remap(out, BASE, r"D:\x") == 0
    assert len(_cloud(_recs(out))) == 3 and len(_recs(out)) == 9
    assert len(_cloud(_recs(out, "objects", "objects.jsonl"))) == 3
    assert all(r["drive"] == DRIVE for r in _cloud(_recs(out)))
    assert doctor.check(out)


# ---------------------------------------------------------------------------
# Root lồng nhau
# ---------------------------------------------------------------------------
class NestedProvider(FakeProvider):
    """PARENT chứa CHILD; ảnh FID1 nằm trong CHILD, FID2 chỉ ở PARENT."""

    def list_images(self, folder_ref, stop=None):
        refs = {"PARENT": ["FID1", "FID2"], "CHILD": ["FID1"]}[folder_ref]
        return ListResult([CloudFile(r, self.files[r][0], self.files[r][1], len(self.files[r][2]))
                           for r in refs], True)


def test_nested_cloud_roots_index_once(tmp_path):
    p = NestedProvider(ACCT)
    p.files = {"FID1": ["a.png", 1, _img_bytes(tmp_path, "a.png", (1, 2, 3))],
               "FID2": ["b.png", 2, _img_bytes(tmp_path, "b.png", (200, 2, 3))]}
    registry.register_factory("gdrive", lambda acct: p)
    thumb_cache.reset_state()
    try:
        parent = f"gdrive://{ACCT}/PARENT#My Drive › Ảnh"
        child = f"gdrive://{ACCT}/CHILD#My Drive › Ảnh › 2024"
        want = sorted([f"gdrive://{ACCT}/PARENT/FID1/a.png", f"gdrive://{ACCT}/PARENT/FID2/b.png"])
        out = tmp_path / "index"
        st = _run([parent, child], out, mode="global")
        assert st["global_added"] == 2
        assert sorted(r["path"] for r in _cloud(_recs(out))) == want
        # Chạy lại: ổn định, không gỡ / thêm gì.
        st = _run([parent, child], out, mode="global")
        assert st["global_added"] == 0
        assert sorted(r["path"] for r in _cloud(_recs(out))) == want

        # Index cũ (trước bản sửa) có cả URI qua CHILD -> bị gỡ khi cả hai root liệt kê đủ.
        out2 = tmp_path / "index2"
        _run([child], out2, mode="global")
        assert [r["path"] for r in _cloud(_recs(out2))] == [f"gdrive://{ACCT}/CHILD/FID1/a.png"]
        st = _run([parent, child], out2, mode="global")
        assert sorted(r["path"] for r in _cloud(_recs(out2))) == want
    finally:
        registry.reset_factories()
        thumb_cache.reset_state()


def test_preview_auth_error_marks_drive_offline(tmp_path, library, prov):
    from imagefinder.cloud import CloudAuthError
    lib, _ = library
    out = tmp_path / "index"
    _run([lib, ROOT], out, mode="global")
    eng = SearchEngine(out, "cpu", log=lambda m: None)
    eng.embedder = FakeEmbedder()
    q, _ = load_image(io.BytesIO(prov.files["XyZ9"][2]), 448)
    hits, _ = eng.search(q, "", GLOBAL_MODE, eng.drives, 20, False, 4)
    assert any(h.cloud for h in hits)
    prov.fetch_error = CloudAuthError("token bị thu hồi")
    previews, note = eng.load_previews(hits, GLOBAL_MODE)
    assert all(im is not None for im in previews)  # ô xám, không mất kết quả
    assert "Cần đăng nhập lại Google Drive · me@example.com trong launcher" in note
    assert eng._drive_state[DRIVE][0] is False
    hits, msg = eng.search(q, "", GLOBAL_MODE, eng.drives, 20, False, 4)
    assert not any(h.cloud for h in hits) and "đăng nhập lại" in msg
