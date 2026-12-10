"""Kiểm thử tích hợp Google Drive API (OAuth JSON, DPAPI token, scan tăng dần, indexer)."""

import io
import json
import threading
import time

import httpx
import pytest
from PIL import Image

from conftest import FakeDetector
from imagefinder import gdrive
from imagefinder.drives import canonical_drive, condense_drives, drive_matches, is_gdrive_path
from imagefinder.index_store import VectorStore
from imagefinder.indexer import Options, run_indexing
from imagefinder.search_app import GLOBAL_MODE, OBJECT_MODE, SearchEngine


def _png_bytes(color=(200, 40, 40), size=(64, 48)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def test_uri_and_drive_helpers():
    uri = gdrive.make_uri("User@Gmail.com", "abc123")
    assert uri == "gdrive://user@gmail.com/abc123"
    assert is_gdrive_path(uri)
    assert gdrive.parse_uri(uri) == ("user@gmail.com", "abc123")
    assert canonical_drive(uri) == "gdrive://user@gmail.com"
    assert condense_drives(["gdrive://u@gmail.com", r"\\nas\photos", "C:"]) == [
        "C:", r"\\nas\photos", "gdrive://u@gmail.com"
    ]
    assert drive_matches("gdrive://U@GMAIL.COM/xyz", {"gdrive://u@gmail.com"})


def test_parse_client_json():
    raw = json.dumps({"installed": {"client_id": "cid-1", "client_secret": "sec-1"}})
    assert gdrive.parse_client_json(raw) == ("cid-1", "sec-1")
    raw_web = json.dumps({"web": {"client_id": "cid-2"}})
    assert gdrive.parse_client_json(raw_web) == ("cid-2", "")
    with pytest.raises(gdrive.GDriveError):
        gdrive.parse_client_json("{bad json")
    with pytest.raises(gdrive.GDriveError):
        gdrive.parse_client_json(json.dumps({"installed": {}}))


def test_token_storage_roundtrip(tmp_path):
    tok = {
        "email": "tester@gmail.com",
        "name": "Tester",
        "access_token": "acc1",
        "refresh_token": "ref1",
        "expires_at": time.time() + 3600,
        "client_id": "cid",
    }
    gdrive.save_token("tester@gmail.com", tok, tokens_dir=tmp_path)
    loaded = gdrive.load_token("tester@gmail.com", tokens_dir=tmp_path)
    assert loaded == tok
    accts = gdrive.list_saved_accounts(tokens_dir=tmp_path)
    assert len(accts) == 1 and accts[0]["email"] == "tester@gmail.com" and accts[0]["has_refresh"]
    gdrive.delete_token("tester@gmail.com", tokens_dir=tmp_path)
    assert gdrive.load_token("tester@gmail.com", tokens_dir=tmp_path) is None


def _make_mock_transport():
    calls = {"token": 0, "files": 0, "changes": 0, "rate_limited": False, "phase": 1}
    img1 = _png_bytes((220, 30, 30))
    img2 = _png_bytes((30, 220, 30))
    img3 = _png_bytes((30, 30, 220))

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url.startswith(gdrive.GOOGLE_TOKEN_URL):
            calls["token"] += 1
            return httpx.Response(200, json={"access_token": "fresh-tok", "expires_in": 3600})

        if url.startswith(f"{gdrive.DRIVE_API}/drives"):
            return httpx.Response(200, json={"drives": [{"id": "drv1", "name": "Team Photos"}]})

        if url.startswith(f"{gdrive.DRIVE_API}/changes/startPageToken"):
            return httpx.Response(200, json={"startPageToken": "pt1"})

        if url.startswith(f"{gdrive.DRIVE_API}/changes"):
            calls["changes"] += 1
            return httpx.Response(200, json={
                "newStartPageToken": "pt2",
                "changes": [
                    {"fileId": "img2", "removed": True},
                    {
                        "fileId": "img3",
                        "removed": False,
                        "file": {
                            "id": "img3",
                            "name": "added.png",
                            "mimeType": "image/png",
                            "size": "321",
                            "modifiedTime": "2026-01-03T00:00:00Z",
                            "parents": ["sub1"],
                            "thumbnailLink": "https://thumb.local/img3=s220",
                            "webViewLink": "https://drive.google.com/file/d/img3/view",
                        },
                    },
                ],
            })

        if url.startswith(f"{gdrive.DRIVE_API}/files/folder1"):
            return httpx.Response(200, json={"id": "folder1", "name": "Albums"})

        if url.startswith(f"{gdrive.DRIVE_API}/files"):
            calls["files"] += 1
            if not calls["rate_limited"]:
                calls["rate_limited"] = True
                return httpx.Response(429, headers={"Retry-After": "0"}, text="rate limit")
            q = req.url.params.get("q", "")
            if "mimeType = 'application/vnd.google-apps.folder'" in q:
                return httpx.Response(200, json={"files": [{"id": "sub1", "name": "Trip"}]})
            if "'folder1' in parents" in q:
                return httpx.Response(200, json={
                    "files": [
                        {"id": "sub1", "name": "Trip", "mimeType": gdrive.FOLDER_MIME, "parents": ["folder1"]},
                        {
                            "id": "img1", "name": "pic1.png", "mimeType": "image/png",
                            "size": "100", "modifiedTime": "2026-01-01T00:00:00Z",
                            "parents": ["folder1"], "thumbnailLink": "https://thumb.local/img1=s220",
                            "webViewLink": "https://drive.google.com/file/d/img1/view",
                        },
                    ]
                })
            if "'sub1' in parents" in q:
                return httpx.Response(200, json={
                    "files": [
                        {
                            "id": "img2", "name": "pic2.png", "mimeType": "image/png",
                            "size": "200", "modifiedTime": "2026-01-02T00:00:00Z",
                            "parents": ["sub1"], "thumbnailLink": "https://thumb.local/img2=s220",
                            "webViewLink": "https://drive.google.com/file/d/img2/view",
                        },
                    ]
                })
            return httpx.Response(200, json={"files": []})

        if url.startswith("https://thumb.local/img1"):
            assert url.endswith("=s1024")
            return httpx.Response(200, content=img1)
        if url.startswith("https://thumb.local/img2"):
            return httpx.Response(200, content=img2)
        if url.startswith("https://thumb.local/img3"):
            return httpx.Response(200, content=img3)
        return httpx.Response(404)

    return httpx.MockTransport(handler), calls


def test_gdrive_client_refresh_retry_and_incremental_scan(tmp_path):
    gdrive.save_token("u@gmail.com", {
        "email": "u@gmail.com",
        "access_token": "expired",
        "refresh_token": "ref",
        "expires_at": 0,  # expired
        "client_id": "cid",
    }, tokens_dir=tmp_path)

    transport, calls = _make_mock_transport()
    http = httpx.Client(transport=transport)
    with gdrive.GDriveClient("u@gmail.com", tokens_dir=tmp_path, http_client=http) as cli:
        menu = cli.list_folders("__root_menu__")
        assert any(d["id"] == "drv1" for d in menu["shared_drives"])

        files, state = cli.scan_folder("folder1", threading.Event())
        assert calls["token"] == 1
        assert set(files) == {"img1", "img2"}
        assert files["img2"]["folder_path"] == "Albums/Trip"

        # Đồng bộ tăng dần: img2 bị xoá, img3 mới thêm
        files2, state2 = cli.scan_folder("folder1", threading.Event(), state=state)
        assert calls["changes"] == 1
        assert set(files2) == {"img1", "img3"}
        assert state2["page_token"] == "pt2"
        raw = cli.download_image_bytes("img1", files2["img1"]["thumbnail_link"], thumb_size=1024)
        assert len(raw) > 20
    http.close()


def test_indexing_and_search_with_gdrive_and_auth_error_preserves(tmp_path, fake_embedder):
    tok_dir = tmp_path / "tokens"
    gdrive.save_token("u@gmail.com", {
        "email": "u@gmail.com",
        "access_token": "ok",
        "refresh_token": "ref",
        "expires_at": time.time() + 3600,
        "client_id": "cid",
    }, tokens_dir=tok_dir)

    transport, _ = _make_mock_transport()

    def client_factory(acct):
        return gdrive.GDriveClient(acct, tokens_dir=tok_dir, http_client=httpx.Client(transport=transport))

    out = tmp_path / "index"
    st = run_indexing(
        ["gdrive://u@gmail.com/folder1"], out, Options(mode="both", batch_size=4),
        fake_embedder, lambda: FakeDetector(), log=lambda m: None,
        gdrive_client_factory=client_factory,
    )
    assert st["global_added"] == 2
    assert st["objects_added"] == 2
    assert (out / "gdrive_state.json").exists()

    g = VectorStore(out / "global", "paths.jsonl", "global").open(False)
    assert g.records[0]["drive"] == "gdrive://u@gmail.com"
    assert g.records[0]["name"] in ("pic1.png", "pic2.png")
    assert g.records[0]["web_url"].startswith("https://drive.google.com/")

    # SearchEngine tìm được ảnh gdrive:// mà không đụng đĩa
    eng = SearchEngine(out, "cpu", log=lambda m: None)
    eng.embedder = fake_embedder
    eng.detector = FakeDetector()
    q = Image.new("RGB", (64, 48), (220, 30, 30))
    hits, _ = eng.search(q, "", GLOBAL_MODE, eng.drives, 10, False, 4)
    assert len(hits) == 2 and all(h.is_gdrive for h in hits)
    hits_obj, _ = eng.search(q, "", OBJECT_MODE, eng.drives, 10, False, 4)
    assert len(hits_obj) == 2

    # Lần sau token lỗi -> không được prune ảnh đã index!
    def failing_factory(acct):
        raise gdrive.GDriveAuthError("expired")

    st2 = run_indexing(
        ["gdrive://u@gmail.com/folder1"], out, Options(mode="global"),
        fake_embedder, log=lambda m: None, gdrive_client_factory=failing_factory,
    )
    assert st2["global_added"] == 0
    assert VectorStore(out / "global", "paths.jsonl", "global").open(False).count == 2
