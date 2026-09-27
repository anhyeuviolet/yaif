"""Ổ mạng SMB và thư mục đám mây (TODO mục 2)."""

import json
import os
import types

import pytest

from imagefinder import clouddrives, indexer, netdrive
from imagefinder.imaging import path_key
from imagefinder.index_store import VectorStore
from imagefinder.indexer import Options, run_indexing


def _open(out):
    return VectorStore(out / "global", "paths.jsonl", "global").open(False)


# ---------------------------------------------------------------------------
# netdrive (phần không cần Windows)
# ---------------------------------------------------------------------------
def test_share_helpers():
    assert netdrive.normalize_share("nas/photos/") == r"\\nas\photos"
    assert netdrive.normalize_share("smb://nas/photos") == r"\\nas\photos"
    assert netdrive.normalize_share(r'"\\nas\photos\2020\"') == r"\\nas\photos\2020"
    assert netdrive.valid_share(r"\\nas\photos") and not netdrive.valid_share(r"\\nas")
    assert netdrive.share_root(r"\\nas\photos\2020\a.jpg") == r"\\nas\photos"
    assert netdrive.share_root(r"C:\x") is None
    assert netdrive.server_of("//192.168.1.5/anh") == "192.168.1.5"


@pytest.mark.skipif(os.name == "nt", reason="kiểm tra hành vi ngoài Windows")
def test_netdrive_off_windows():
    with pytest.raises(OSError):
        netdrive.connect(r"\\nas\photos")
    assert netdrive.to_unc("Z:\\a") is None
    assert netdrive.mapped_drives() == []
    assert netdrive.reconnect([r"\\nas\photos"])[0][1]


def test_net_error_message():
    assert "mật khẩu" in str(netdrive.NetError(1326))
    e = OSError()
    e.winerror = 53
    assert netdrive.is_network_error(e)
    assert not netdrive.is_network_error(OSError("x"))


# ---------------------------------------------------------------------------
# Dò thư mục đồng bộ
# ---------------------------------------------------------------------------
def test_detect_cloud_folders(tmp_path):
    od = tmp_path / "OneDrive"
    odb = tmp_path / "OneDrive - Contoso"
    gd = tmp_path / "G" / "My Drive"
    db = tmp_path / "Dropbox"
    for d in (od, odb, gd, db):
        d.mkdir(parents=True)
    appdata = tmp_path / "appdata"
    (appdata / "Dropbox").mkdir(parents=True)
    (appdata / "Dropbox" / "info.json").write_text(json.dumps({"personal": {"path": str(db)}}))
    env = {"OneDrive": str(od), "APPDATA": str(appdata), "USERPROFILE": str(tmp_path / "home")}
    reg = {
        r"Software\Microsoft\OneDrive\Accounts": {"": {}, "Personal": {"UserFolder": str(od)},
                                                   "Business1": {"UserFolder": str(odb)}},
        r"Software\Google\DriveFS": {"": {"PerAccountPreferences": json.dumps(
            {"per_account_preferences": [{"key": "1", "value": {"mount_point_path": str(tmp_path / "G")}}]})}},
    }
    found = clouddrives.detect_cloud_folders(env=env, reg=lambda k: reg.get(k, {}), letters=lambda: [])
    assert ("OneDrive", str(od)) in found
    assert ("OneDrive (OneDrive - Contoso)", str(odb)) in found
    assert ("Google Drive", str(gd)) in found
    assert ("Dropbox", str(db)) in found
    assert len(found) == 4  # không trùng


def test_detect_cloud_folders_nothing(tmp_path):
    assert clouddrives.detect_cloud_folders(env={}, reg=lambda k: {}, letters=lambda: []) == []


def test_is_placeholder():
    st = types.SimpleNamespace(st_file_attributes=clouddrives.FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS | 0x20)
    assert clouddrives.is_placeholder(st)
    assert not clouddrives.is_placeholder(types.SimpleNamespace(st_file_attributes=0x20))
    assert not clouddrives.is_placeholder(object())


# ---------------------------------------------------------------------------
# Index với file chỉ-trên-mây
# ---------------------------------------------------------------------------
def test_cloud_only_files_skipped_not_pruned(tmp_path, library, fake_embedder, monkeypatch):
    lib, files = library
    out = tmp_path / "index"
    run_indexing([str(lib)], out, Options(mode="global"), fake_embedder, log=lambda m: None)

    # 2 ảnh đã index bị "Free up space" + 1 ảnh mới chỉ có trên mây.
    from conftest import make_image
    new = make_image(lib / "c" / "cloud.jpg", (5, 5, 250))
    # Đánh dấu bằng mtime riêng (DirEntry.stat() trên Windows không có st_ino).
    cloud = set()
    orig = {f: os.stat(f).st_mtime for f in files[:2]}
    for i, f in enumerate((files[0], files[1], new)):
        os.utime(f, (1_000_000 + i, 1_000_000 + i))
        cloud.add(1_000_000 + i)
    monkeypatch.setattr(indexer, "is_placeholder", lambda st: int(st.st_mtime) in cloud)
    loaded = []
    real = indexer.load_image
    monkeypatch.setattr(indexer, "load_image", lambda p, *a, **k: (loaded.append(p), real(p, *a, **k))[1])

    msgs = []
    st = run_indexing([str(lib)], out, Options(mode="global"), fake_embedder, log=msgs.append)
    assert st["global_added"] == 0 and not loaded  # không mở (=tải về) file nào
    keys = {path_key(r["path"]) for r in _open(out).records}
    assert path_key(files[0]) in keys and path_key(files[1]) in keys  # không bị prune
    assert any("chỉ có trên mây" in m for m in msgs)

    for f, mt in orig.items():  # file thật không đổi mtime khi bị "Free up space"
        os.utime(f, (mt, mt))
    st = run_indexing([str(lib)], out, Options(mode="global", download_cloud=True), fake_embedder,
                      log=lambda m: None)
    assert st["global_added"] == 1 and loaded == [str(new)]
    assert _open(out).count == 7


# ---------------------------------------------------------------------------
# Ổ mạng mất kết nối giữa chừng
# ---------------------------------------------------------------------------
def test_net_guard_retry_and_offline(monkeypatch):
    g = indexer._NetGuard(Options(net_retries=3, net_retry_delay=0), log=lambda m: None)
    calls = []

    def boom():
        calls.append(1)
        raise OSError("mạng rớt")

    monkeypatch.setattr(indexer._NetGuard, "reachable", staticmethod(lambda s: False))
    with pytest.raises(indexer._ShareOffline):
        g.read("x", r"\\nas\p", boom)
    assert len(calls) == 3 and g.is_offline(r"\\nas\p")
    with pytest.raises(indexer._ShareOffline):
        g.read("y", r"\\nas\p", boom)
    assert len(calls) == 3  # share đã offline -> không thử nữa

    # Share vẫn online, lỗi do file -> không thử lại
    monkeypatch.setattr(indexer._NetGuard, "reachable", staticmethod(lambda s: True))
    calls.clear()
    with pytest.raises(OSError):
        g.read("z", r"\\nas\q", boom)
    assert len(calls) == 1

    # Lần 2 thành công sau 1 lần chập chờn
    seq = iter([OSError("rớt"), None])

    def flaky():
        e = next(seq)
        if e:
            e.winerror = 64
            raise e
        return "ok"

    assert g.read("w", r"\\nas\r", flaky) == "ok"
    assert g.read("local", None, lambda: 42) == 42


def test_share_drops_mid_index(tmp_path, library, fake_embedder, monkeypatch):
    lib, files = library
    share = r"\\nas\photos"
    under_a = lambda p: os.sep + "a" + os.sep in str(p)  # noqa: E731
    monkeypatch.setattr(indexer._NetGuard, "share_of", lambda self, p: share if under_a(p) else None)
    monkeypatch.setattr(indexer._NetGuard, "reachable", staticmethod(lambda s: False))
    real = indexer.load_image

    def load(p, *a, **k):
        if under_a(p):
            raise OSError("The specified network name is no longer available")
        return real(p, *a, **k)

    monkeypatch.setattr(indexer, "load_image", load)
    out = tmp_path / "index"
    msgs = []
    st = run_indexing([str(lib)], out, Options(mode="global", batch_size=2, net_retry_delay=0),
                      fake_embedder, log=msgs.append)
    assert st["offline"] == 3 and st["errors"] == 0 and st["global_added"] == 3
    assert any("Mất kết nối" in m for m in msgs)
    g = _open(out)
    assert g.count == g.index.ntotal == 3

    # Mạng có lại -> lần sau chỉ index phần còn thiếu.
    monkeypatch.setattr(indexer, "load_image", real)
    st = run_indexing([str(lib)], out, Options(mode="global"), fake_embedder, log=lambda m: None)
    assert st["global_added"] == 3 and _open(out).count == 6
