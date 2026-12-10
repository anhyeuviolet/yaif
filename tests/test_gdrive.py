"""Google Drive provider với API giả (không gọi mạng)."""

import re
import threading
import types

import pytest

from imagefinder.cloud import CloudAuthError, CloudError, CloudNotFound, CloudOffline
from imagefinder.cloud import gdrive
from imagefinder.cloud.gdrive import GoogleDriveProvider

FOLDER = gdrive.FOLDER_MIME
SHORTCUT = gdrive.SHORTCUT_MIME
API = gdrive.API


def F(id, name, parent, mime="image/jpeg", **kw):
    d = {"id": id, "name": name, "mimeType": mime, "parents": [parent],
         "modifiedTime": "2024-01-02T03:04:05.000Z", "size": "123",
         "md5Checksum": "md5-" + id, "thumbnailLink": f"https://lh3.googleusercontent.com/t/{id}=s220",
         "hasThumbnail": True}
    d.update(kw)
    return d


def tree():
    return [
        F("ROOTID", "My Drive", "", mime=FOLDER),
        F("A", "Ảnh", "ROOTID", mime=FOLDER),
        F("B", "2024", "A", mime=FOLDER),
        F("C", "Đích lối tắt", "OTHER", mime=FOLDER),
        F("img1", "a.jpg", "ROOTID", imageMediaMetadata={"width": 640, "height": 480}),
        F("img2", "b.PNG", "A", mime="image/png", webViewLink="https://x/view/img2"),
        F("img3", "c.heic", "B", mime="image/heic"),
        F("img4", "d.webp", "B", mime="image/webp", size=None),
        F("img5", "e.jpg", "C"),
        F("tgt", "target.jpg", "OTHER"),
        F("sc1", "lối tắt thư mục", "A", mime=SHORTCUT,
          shortcutDetails={"targetId": "C", "targetMimeType": FOLDER}),
        F("sc2", "vòng lặp", "C", mime=SHORTCUT,
          shortcutDetails={"targetId": "A", "targetMimeType": FOLDER}),
        F("sc3", "target.jpg", "B", mime=SHORTCUT,
          shortcutDetails={"targetId": "tgt", "targetMimeType": "image/jpeg"}),
    ] + [F(f"p{i}", f"p{i}.jpg", "C") for i in range(5)]


class FakeDrive:
    def __init__(self, files, page_size=3, fail_parent=None):
        self.files = {f["id"]: f for f in files}
        self.page_size = page_size
        self.fail_parent = fail_parent
        self.calls = []
        self.downloads = []
        self.download_fail = set()
        self.thumb_version = {}
        self.incomplete = False

    def request(self, method, url, *, token=None, params=None, data=None, json_body=None,
                headers=None, timeout=30.0, retries=5, stop=None, raw=False):
        params = dict(params or {})
        self.calls.append((method, url, params))
        assert callable(token)
        if url == API + "/files":
            q = params["q"]
            parents = re.findall(r"'([^']+)' in parents", q)
            if self.fail_parent and self.fail_parent in parents:
                raise CloudError("400 lỗi giả")
            folders_only = "mimeType='%s' and" % FOLDER in q
            hits = [f for f in self.files.values()
                    if set(f["parents"]) & set(parents)
                    and (not folders_only or f["mimeType"] == FOLDER)]
            hits.sort(key=lambda f: f["id"])
            start = int(params.get("pageToken") or 0)
            page = hits[start:start + self.page_size]
            r = {"files": page}
            if self.incomplete:
                r["incompleteSearch"] = True
            if start + self.page_size < len(hits):
                r["nextPageToken"] = str(start + self.page_size)
            return r
        if url == API + "/drives":
            if not params.get("pageToken"):
                return {"drives": [{"id": "SD1", "name": "Nhóm"}], "nextPageToken": "x"}
            return {"drives": [{"id": "SD2", "name": "Kế toán"}]}
        m = re.match(re.escape(API) + r"/files/([^/?]+)$", url)
        if m:
            fid = m.group(1)
            if params.get("alt") == "media":
                assert raw
                return b"ORIGINAL:" + fid.encode()
            if fid == "root":
                return {"id": "ROOTID", "name": "Drive của tôi"}
            if fid not in self.files:
                raise CloudNotFound(fid)
            f = dict(self.files[fid])
            if "trashed" not in params.get("fields", "trashed").split(","):
                f.pop("trashed", None)  # như API thật: chỉ trả trường được yêu cầu
            v = self.thumb_version.get(fid, 0) + 1
            self.thumb_version[fid] = v
            if f.get("thumbnailLink"):
                f["thumbnailLink"] = f"https://lh3.googleusercontent.com/t/{fid}-v{v}=s220-c"
            return f
        raise AssertionError(f"URL lạ {url}")

    def download(self, url, token=None, max_bytes=None, stop=None):
        self.downloads.append(url)
        if url in self.download_fail:
            raise CloudNotFound("hết hạn")
        return b"THUMB:" + url.encode()


@pytest.fixture
def fake(monkeypatch):
    fd = FakeDrive(tree())
    monkeypatch.setattr(gdrive, "_http", types.SimpleNamespace(request=fd.request,
                                                               download=fd.download))
    return fd


def prov():
    return GoogleDriveProvider("me@x.com", lambda force_refresh=False: "tok")


def test_helpers():
    assert gdrive.thumb_url("https://h/a=s220", 1024) == "https://h/a=s1024"
    assert gdrive.thumb_url("https://h/a=s220-c-k-no", 512) == "https://h/a=s512"
    assert gdrive.thumb_url("https://h/a", 300) == "https://h/a=s300"
    assert gdrive.parse_time("1970-01-01T00:01:00.000Z") == 60
    assert gdrive.parse_time("1970-01-01T00:00:10Z") == 10
    assert gdrive.parse_time("") == 0
    assert gdrive.is_supported_image("x.JPG", "")
    assert not gdrive.is_supported_image("x.heic", "image/heic")
    assert gdrive.is_supported_image("noext", "image/png")


def test_list_images_tree(fake):
    p = prov()
    r = p.list_images("root")
    assert r.complete and not r.errors
    ids = sorted(f.item_ref for f in r.files)
    # HEIC bị bỏ; lối tắt thư mục C được đi theo; vòng lặp C->A không lặp lại;
    # lối tắt ảnh dùng id đích; phân trang (page_size=3) lấy đủ.
    assert ids == sorted(["img1", "img2", "img4", "img5", "tgt"] + [f"p{i}" for i in range(5)])
    by = {f.item_ref: f for f in r.files}
    assert by["img1"].width == 640 and by["img1"].height == 480
    assert by["img1"].mtime == gdrive.parse_time("2024-01-02T03:04:05Z")
    assert by["img1"].size == 123 and by["img1"].hash == "md5-img1"
    assert by["img1"].web_url == "https://drive.google.com/file/d/img1/view"
    assert by["img1"].parent_url == "https://drive.google.com/drive/folders/ROOTID"
    assert by["img2"].web_url == "https://x/view/img2"
    assert by["img4"].size == 0
    assert by["tgt"].parent_url.endswith("/B")  # thư mục chứa lối tắt
    assert any("pageToken" in c[2] for c in fake.calls)
    # Một truy vấn gộp nhiều thư mục cha.
    assert any(len(re.findall(r"in parents", c[2].get("q", ""))) > 1 for c in fake.calls)
    q = next(c[2] for c in fake.calls if c[1] == API + "/files")
    assert q["supportsAllDrives"] == "true" and q["corpora"] == "allDrives"
    assert "trashed=false" in q["q"]


def test_list_images_batch_error(fake):
    fake.fail_parent = "C"
    r = prov().list_images("ROOTID")
    assert not r.complete and r.errors
    assert "img1" in {f.item_ref for f in r.files}


def test_list_images_incomplete_search(fake):
    fake.incomplete = True
    r = prov().list_images("ROOTID")
    assert not r.complete and any("incompleteSearch" in e for e in r.errors)
    q = next(c[2] for c in fake.calls if c[1] == API + "/files")
    assert "incompleteSearch" in q["fields"]


def test_shortcut_to_trashed_target_skipped(fake):
    fake.files["tgt"]["trashed"] = True
    r = prov().list_images("ROOTID")
    assert r.complete and "tgt" not in {f.item_ref for f in r.files}
    c = next(c for c in fake.calls if c[1].endswith("/files/tgt"))
    assert "trashed" in c[2]["fields"].split(",")


@pytest.mark.parametrize("exc", [CloudAuthError, CloudOffline])
def test_list_images_auth_offline_propagate(fake, monkeypatch, exc):
    def boom(*a, **k):
        raise exc("x")
    monkeypatch.setattr(gdrive._http, "request", boom)
    with pytest.raises(exc):
        prov().list_images("ROOTID")


def test_list_images_stop(fake):
    ev = threading.Event()
    ev.set()
    r = prov().list_images("ROOTID", stop=ev)
    assert not r.complete


def test_root_folders_and_subfolders(fake):
    p = prov()
    roots = p.root_folders()
    assert [(f.ref, f.name, f.path) for f in roots] == [
        ("ROOTID", "My Drive", "My Drive"),
        ("SD1", "Nhóm", "Shared drives/Nhóm"),
        ("SD2", "Kế toán", "Shared drives/Kế toán")]
    subs = p.list_subfolders("A")
    assert [s.ref for s in subs] == ["B"]
    call = fake.calls[-1][2]
    assert call["orderBy"] == "name" and FOLDER in call["q"]
    assert p.folder_info("B").name == "2024"
    assert p.folder_info("root").ref == "ROOTID"
    assert p.web_url("zz") == "https://drive.google.com/file/d/zz/view"


def test_fetch_image_uses_cached_thumb(fake):
    p = prov()
    p.list_images("ROOTID")
    n = len(fake.calls)
    data = p.fetch_image("img1", 1024)
    assert data == b"THUMB:https://lh3.googleusercontent.com/t/img1=s1024"
    assert len(fake.calls) == n  # không gọi metadata


def test_fetch_image_expired_thumb_refetch(fake):
    p = prov()
    p.list_images("ROOTID")
    fake.download_fail.add("https://lh3.googleusercontent.com/t/img1=s512")
    data = p.fetch_image("img1", 512)
    assert data == b"THUMB:https://lh3.googleusercontent.com/t/img1-v1=s512"
    assert fake.calls[-1][1] == API + "/files/img1"


def test_fetch_image_without_cache_and_no_thumb(fake):
    p = prov()
    assert p.fetch_image("img2", 256) == b"THUMB:https://lh3.googleusercontent.com/t/img2-v1=s256"
    fake.files["img4"]["thumbnailLink"] = None
    assert p.fetch_image("img4", 256) == b"ORIGINAL:img4"
    assert p.fetch_original("img1") == b"ORIGINAL:img1"


# ---------------------------------------------------------------- tài khoản
@pytest.fixture
def acct(monkeypatch):
    store = {}
    revoked = []
    cleared = []
    client = object()
    st = types.SimpleNamespace(store=store, revoked=revoked, cleared=cleared,
                               tok={"refresh_token": "RT", "access_token": "AT",
                                    "expires_at": 99, "id_token": "x"})
    tokens = types.SimpleNamespace(
        save=lambda s, a, d: store.__setitem__((s, a), d),
        load=lambda s, a: store.get((s, a)),
        delete=lambda s, a: store.pop((s, a), None),
        list_accounts=lambda s: sorted(a for (sc, a) in store if sc == s))

    class TokenSession:
        def __init__(self, c, scheme, account, data):
            self.args = (c, scheme, account, data)

        def __call__(self, force_refresh=False):
            return self.args[3]["access_token"]

    oauth = types.SimpleNamespace(
        authorize_interactive=lambda c, open_browser=None, cancel=None, **k: dict(st.tok),
        revoke=lambda c, t: revoked.append(t),
        TokenSession=TokenSession)

    def request(method, url, *, token=None, params=None, **k):
        assert url == gdrive.ABOUT_URL and token() == "AT"
        return {"user": {"emailAddress": "Me@Gmail.com", "displayName": "Tôi"}}

    monkeypatch.setattr(gdrive, "_tokens", tokens)
    monkeypatch.setattr(gdrive, "_oauth", oauth)
    monkeypatch.setattr(gdrive, "_clients", types.SimpleNamespace(google_client=lambda: client))
    monkeypatch.setattr(gdrive, "_http", types.SimpleNamespace(request=request))
    monkeypatch.setattr(gdrive, "_registry", types.SimpleNamespace(clear=lambda: cleared.append(1)))
    return st


def test_login_logout(acct):
    assert GoogleDriveProvider.configured()
    assert GoogleDriveProvider.for_account("me@gmail.com") is None
    a = GoogleDriveProvider.login()
    assert a == "me@gmail.com"
    assert acct.store[("gdrive", a)] == {"refresh_token": "RT", "access_token": "AT",
                                         "expires_at": 99}
    assert GoogleDriveProvider.accounts() == [a]
    p = GoogleDriveProvider.for_account("ME@gmail.com")
    assert isinstance(p, GoogleDriveProvider) and p.account == a and p._token() == "AT"
    GoogleDriveProvider.logout(a)
    assert acct.revoked == ["RT"] and acct.cleared
    assert GoogleDriveProvider.accounts() == []


def test_login_without_refresh_token(acct):
    acct.tok = {"access_token": "AT"}
    with pytest.raises(CloudAuthError):
        GoogleDriveProvider.login()
    assert not acct.store


def test_not_configured(monkeypatch):
    monkeypatch.setattr(gdrive, "_clients", types.SimpleNamespace(google_client=lambda: None))
    assert not GoogleDriveProvider.configured()
