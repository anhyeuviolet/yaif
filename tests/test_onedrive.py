"""OneDriveProvider với Graph giả (không gọi mạng)."""

import threading
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit

import pytest

from imagefinder.cloud import (
    CloudAuthError,
    CloudError,
    CloudNotFound,
    CloudOffline,
    onedrive,
)
from imagefinder.cloud.onedrive import GRAPH, OneDriveProvider, parse_time, split_ref

P_DRIVE = "abc123def"            # drive cá nhân
P_ROOT = "ABC123DEF!101"
B_DRIVE = "b!Xyz-_Q1"            # drive công ty (thư viện người chia sẻ)
B_SHARED = "01SHAREDFOLDER"


def _err(cls, status, msg="err"):
    e = cls(msg)
    e.status = status
    e.reason = ""
    return e


def folder(id_, name, child_count=1):
    return {"id": id_, "name": name, "folder": {"childCount": child_count},
            "webUrl": f"https://onedrive.live.com/{id_}"}


def image(id_, name, drive=P_DRIVE, size=100, mime="image/jpeg", w=40, h=30):
    return {"id": id_, "name": name, "size": size, "lastModifiedDateTime": "2024-05-01T10:20:30.1234567Z",
            "file": {"mimeType": mime, "hashes": {"quickXorHash": "qx" + id_}},
            "image": {"width": w, "height": h}, "webUrl": f"https://onedrive.live.com/f/{id_}",
            "parentReference": {"driveId": drive}}


def shortcut(id_, name, remote_drive, remote_id):
    return {"id": id_, "name": name, "webUrl": f"https://onedrive.live.com/s/{id_}",
            "remoteItem": {"id": remote_id, "folder": {"childCount": 1},
                           "webUrl": f"https://contoso.sharepoint.com/{remote_id}",
                           "parentReference": {"driveId": remote_drive}}}


class FakeGraph:
    """children theo (drive, item); trang 2 phần tử/1 trang để thử @odata.nextLink."""

    PAGE = 2

    def __init__(self):
        self.children = {}
        self.errors = {}      # (drive, item) -> exception khi đọc children
        self.items = {}       # (drive, item) -> metadata
        self.calls = []
        self.downloads = []
        self.no_thumb = set()
        self.lock = threading.Lock()

    def request(self, method, url, *, token=None, params=None, stop=None, **kw):
        assert method == "GET"
        with self.lock:
            self.calls.append((url, dict(params or {})))
        if token is not None:
            assert token() == "AT"
        parts = urlsplit(url)
        path = unquote(parts.path)[len("/v1.0"):]
        if path == "/me/drive":
            return self.me_drive
        if path == "/me/drive/root":
            return {"id": P_ROOT, "name": "root"}
        if path == "/page":
            drive, item, page = parts.query.split("|")
            return self._page(drive, item, int(page))
        segs = path.split("/")  # ['', 'drives', d, 'items', i, ...]
        assert segs[1] == "drives" and segs[3] == "items"
        d, i = segs[2], segs[4]
        if len(segs) == 6 and segs[5] == "children":
            assert params["$top"] == "200"
            if (d, i) in self.errors:
                raise self.errors[(d, i)]
            return self._page(d, i, 0)
        if len(segs) == 5:
            if (d, i) in self.errors:
                raise self.errors[(d, i)]
            meta = self.items.get((d, i))
            if meta is None:
                meta = {"id": i, "name": i, "webUrl": f"https://web/{i}"}
            return meta
        raise AssertionError(url)

    def _page(self, d, i, page):
        kids = self.children.get((d, i), [])
        chunk = kids[page * self.PAGE:(page + 1) * self.PAGE]
        r = {"value": chunk}
        if (page + 1) * self.PAGE < len(kids):
            r["@odata.nextLink"] = f"{GRAPH}/page?{d}|{i}|{page + 1}"
        return r

    def download(self, url, token=None, **kw):
        assert token is not None
        self.downloads.append(url)
        if "/thumbnails/" in url:
            if any(x in unquote(url) for x in self.no_thumb):
                raise _err(CloudNotFound, 404)
            return b"THUMB"
        return b"ORIG"


@pytest.fixture
def graph(monkeypatch):
    g = FakeGraph()
    g.me_drive = {"id": P_DRIVE, "driveType": "personal", "name": "OneDrive"}
    monkeypatch.setattr(onedrive, "_http", SimpleNamespace(request=g.request, download=g.download))
    return g


@pytest.fixture
def prov(graph):
    return OneDriveProvider("me@outlook.com", lambda force_refresh=False: "AT")


def build_tree(g):
    """root
      ├ a.jpg, b.HEIC, c.png, notes.txt, d.webp  (5 -> 3 trang)
      ├ Ảnh/ -> 2024/ -> e.jpeg
      ├ Shared (lối tắt -> B_DRIVE/B_SHARED) -> s1.jpg, Sub/ -> s2.png
      ├ Gone (lối tắt không còn quyền -> 403)
      └ Cycle (lối tắt trỏ lại root)
    """
    g.children[(P_DRIVE, P_ROOT)] = [
        image("P!1", "a.jpg"), image("P!2", "b.HEIC", mime="image/heic"),
        image("P!3", "c.png", mime="image/png"), {"id": "P!4", "name": "notes.txt", "file": {}},
        image("P!5", "d.webp"),
        folder("P!10", "Ảnh"),
        shortcut("P!20", "Shared", B_DRIVE, B_SHARED),
        shortcut("P!21", "Gone", B_DRIVE, "01GONE"),
        shortcut("P!22", "Cycle", P_DRIVE, P_ROOT),
        {"id": "P!6", "name": "x.jpg", "deleted": {"state": "deleted"}},
    ]
    g.children[(P_DRIVE, "P!10")] = [folder("P!11", "2024")]
    g.children[(P_DRIVE, "P!11")] = [image("P!12", "e.jpeg")]
    g.children[(B_DRIVE, B_SHARED)] = [image("01S1", "s1.jpg", drive=B_DRIVE),
                                       folder("01SUB", "Sub")]
    g.children[(B_DRIVE, "01SUB")] = [image("01S2", "s2.png", drive=B_DRIVE)]
    g.errors[(B_DRIVE, "01GONE")] = _err(CloudError, 403, "accessDenied")


# ---------------------------------------------------------------------------
def test_split_ref():
    assert split_ref("b!abc-_x~01ABC") == ("b!abc-_x", "01ABC")
    assert split_ref("abc123~ABC123!101") == ("abc123", "ABC123!101")
    for bad in ("", "abc", "~x", "x~", "a~b~c", None):
        with pytest.raises(ValueError):
            split_ref(bad)


def test_parse_time():
    assert parse_time("2024-05-01T10:20:30Z") == 1714558830
    assert parse_time("2024-05-01T10:20:30.1234567Z") == 1714558830
    assert parse_time("2024-05-01T12:20:30.5+02:00") == 1714558830
    assert parse_time("2024-05-01T10:20:30") == 1714558830
    assert parse_time("") == 0
    assert parse_time("rác") == 0


def test_root_folders_personal_and_business(graph, prov):
    [f] = prov.root_folders()
    assert f.ref == f"{P_DRIVE}~{P_ROOT}" and f.name == "OneDrive" and f.path == "OneDrive"
    graph.me_drive = {"id": "b!BIZ", "driveType": "business"}
    [f] = prov.root_folders()
    assert f.ref == f"b!BIZ~{P_ROOT}"
    assert f.name == "OneDrive (công ty/trường học)"


def test_list_subfolders(graph, prov):
    build_tree(graph)
    subs = prov.list_subfolders(f"{P_DRIVE}~{P_ROOT}")
    assert [s.name for s in subs] == ["Ảnh", "Cycle", "Gone", "Shared"]
    by = {s.name: s.ref for s in subs}
    assert by["Ảnh"] == f"{P_DRIVE}~P!10"
    assert by["Shared"] == f"{B_DRIVE}~{B_SHARED}"
    # đã theo nextLink (10 item, 2/trang)
    assert sum(1 for u, _ in graph.calls if "/page?" in u) == 4


def test_folder_info(graph, prov):
    graph.items[(P_DRIVE, "P!11")] = {
        "id": "P!11", "name": "2024", "webUrl": "https://w/2024",
        "parentReference": {"driveId": P_DRIVE, "id": "P!10", "path": "/drive/root:/Ảnh"}}
    graph.items[(P_DRIVE, P_ROOT)] = {"id": P_ROOT, "name": "root",
                                      "parentReference": {"driveId": P_DRIVE}}
    f = prov.folder_info(f"{P_DRIVE}~P!11")
    assert (f.ref, f.name, f.path) == (f"{P_DRIVE}~P!11", "2024", "OneDrive/Ảnh/2024")
    assert prov.folder_info(f"{P_DRIVE}~{P_ROOT}").name == "OneDrive"
    with pytest.raises(ValueError):
        prov.folder_info("khong-hop-le")


def test_list_images_full_tree(graph, prov):
    build_tree(graph)
    graph.items[(P_DRIVE, P_ROOT)] = {"id": P_ROOT, "name": "root", "webUrl": "https://w/root"}
    r = prov.list_images(f"{P_DRIVE}~{P_ROOT}")
    names = sorted(f.name for f in r.files)
    assert names == ["a.jpg", "c.png", "d.webp", "e.jpeg", "s1.jpg", "s2.png"]  # HEIC/txt/deleted bỏ
    assert r.complete is True
    assert len(r.errors) == 1 and "Gone" in r.errors[0]
    by = {f.name: f for f in r.files}
    a = by["a.jpg"]
    assert a.item_ref == f"{P_DRIVE}~P!1"
    assert a.mtime == 1714558830 and a.size == 100 and a.mime == "image/jpeg"
    assert a.hash == "qxP!1" and (a.width, a.height) == (40, 30)
    assert a.web_url == "https://onedrive.live.com/f/P!1"
    assert a.parent_url == "https://w/root"
    assert by["e.jpeg"].parent_url == "https://onedrive.live.com/P!11"
    # file trong thư mục chia sẻ dùng drive của chủ sở hữu
    assert by["s1.jpg"].item_ref == f"{B_DRIVE}~01S1"
    assert by["s1.jpg"].parent_url == "https://onedrive.live.com/s/P!20"
    assert by["s2.png"].item_ref == f"{B_DRIVE}~01S2"
    # web_url lấy từ cache, không gọi API
    n = len(graph.calls)
    assert prov.web_url(a.item_ref) == a.web_url
    assert len(graph.calls) == n


def test_sha1_preferred(graph, prov):
    it = image("P!1", "a.jpg")
    it["file"]["hashes"]["sha1Hash"] = "SHA"
    graph.children[(P_DRIVE, P_ROOT)] = [it]
    [f] = prov.list_images(f"{P_DRIVE}~{P_ROOT}").files
    assert f.hash == "SHA"


def test_list_images_folder_error_incomplete(graph, prov):
    build_tree(graph)
    graph.errors[(P_DRIVE, "P!10")] = _err(CloudError, 400, "boom")
    r = prov.list_images(f"{P_DRIVE}~{P_ROOT}")
    assert r.complete is False
    assert "e.jpeg" not in {f.name for f in r.files}
    assert "a.jpg" in {f.name for f in r.files}


def test_list_images_remote_404_still_complete(graph, prov):
    build_tree(graph)
    graph.errors[(B_DRIVE, "01GONE")] = _err(CloudNotFound, 404, "itemNotFound")
    r = prov.list_images(f"{P_DRIVE}~{P_ROOT}")
    assert r.complete is True


@pytest.mark.parametrize("exc", [CloudOffline("net"), CloudAuthError("auth")])
def test_list_images_offline_auth_propagate(graph, prov, exc):
    build_tree(graph)
    graph.errors[(P_DRIVE, "P!11")] = exc
    with pytest.raises(type(exc)):
        prov.list_images(f"{P_DRIVE}~{P_ROOT}")


def test_list_images_root_missing_incomplete(graph, prov):
    graph.errors[(P_DRIVE, "P!404")] = _err(CloudNotFound, 404)
    r = prov.list_images(f"{P_DRIVE}~P!404")
    assert r.complete is False and r.files == []


def test_list_images_stop(graph, prov):
    build_tree(graph)
    stop = threading.Event()
    stop.set()
    r = prov.list_images(f"{P_DRIVE}~{P_ROOT}", stop=stop)
    assert r.complete is False


def test_fetch_image_thumbnail_and_fallback(graph, prov):
    assert prov.fetch_image(f"{B_DRIVE}~01S1", 512) == b"THUMB"
    u = graph.downloads[-1]
    assert u.startswith(GRAPH + "/drives/b%21Xyz-_Q1/items/01S1/thumbnails/0/c512x512/content")
    graph.no_thumb.add("P!1")
    assert prov.fetch_image(f"{P_DRIVE}~P!1", 512) == b"ORIG"
    assert graph.downloads[-1] == GRAPH + f"/drives/{P_DRIVE}/items/P%211/content"


def test_fetch_original(graph, prov):
    assert prov.fetch_original(f"{P_DRIVE}~P!1") == b"ORIG"


def test_web_url_fetch(graph, prov):
    graph.items[(P_DRIVE, "P!9")] = {"webUrl": "https://w/9"}
    assert prov.web_url(f"{P_DRIVE}~P!9") == "https://w/9"


# --------------------------------------------------------------- tài khoản
def test_login_logout(graph, monkeypatch):
    saved = {}
    deleted = []
    client = object()
    cleared = []

    def authorize(c, open_browser=None, cancel=None, **kw):
        assert c is client
        return {"refresh_token": "RT", "access_token": "AT", "expires_at": 123}

    def request(method, url, *, token=None, params=None, **kw):
        assert url == GRAPH + "/me" and token() == "AT"
        assert params["$select"] == "displayName,mail,userPrincipalName"
        return {"displayName": "X", "mail": None, "userPrincipalName": "Me@Contoso.com"}

    monkeypatch.setattr(onedrive, "_http", SimpleNamespace(request=request))
    monkeypatch.setattr(onedrive, "_clients", SimpleNamespace(microsoft_client=lambda: client))
    monkeypatch.setattr(onedrive, "_oauth", SimpleNamespace(
        authorize_interactive=authorize,
        TokenSession=lambda c, s, a, d: ("session", c, s, a, d)))
    monkeypatch.setattr(onedrive, "_tokens", SimpleNamespace(
        save=lambda s, a, d: saved.__setitem__((s, a), d),
        load=lambda s, a: saved.get((s, a)),
        delete=lambda s, a: deleted.append((s, a)),
        list_accounts=lambda s: [a for (sc, a) in saved if sc == s]))
    monkeypatch.setattr(onedrive, "_registry", SimpleNamespace(clear=lambda: cleared.append(1)))

    assert OneDriveProvider.configured() is True
    acct = OneDriveProvider.login()
    assert acct == "me@contoso.com"
    assert saved[("onedrive", acct)] == {"refresh_token": "RT", "access_token": "AT",
                                         "expires_at": 123}
    assert OneDriveProvider.accounts() == [acct]
    p = OneDriveProvider.for_account("ME@contoso.com")
    assert isinstance(p, OneDriveProvider) and p.account == acct
    assert p._token[0] == "session" and p._token[2] == "onedrive"
    assert OneDriveProvider.for_account("other@x.com") is None
    OneDriveProvider.logout(acct)
    assert deleted == [("onedrive", acct)] and cleared


@pytest.mark.parametrize("me,want", [
    ({"mail": "Guest@Gmail.com", "userPrincipalName": "guest_gmail.com#EXT#@t.onmicrosoft.com"},
     "guest@gmail.com"),
    ({"mail": None, "userPrincipalName": "Guest_Gmail.com#EXT#@t.onmicrosoft.com"},
     "guest_gmail.com%23ext%23@t.onmicrosoft.com"),
    ({"mail": "a/b|c@x.com"}, "a%2fb%7cc@x.com"),
])
def test_login_account_normalized(monkeypatch, me, want):
    saved = {}
    monkeypatch.setattr(onedrive, "_http", SimpleNamespace(request=lambda *a, **k: me))
    monkeypatch.setattr(onedrive, "_clients", SimpleNamespace(microsoft_client=lambda: object()))
    monkeypatch.setattr(onedrive, "_oauth", SimpleNamespace(
        authorize_interactive=lambda c, **kw: {"refresh_token": "RT", "access_token": "AT"}))
    monkeypatch.setattr(onedrive, "_tokens", SimpleNamespace(
        save=lambda s, a, d: saved.__setitem__(a, d)))
    monkeypatch.setattr(onedrive, "_registry", SimpleNamespace(clear=lambda: None))
    acct = OneDriveProvider.login()
    assert acct == want and list(saved) == [want]
    assert not any(c in acct for c in "#/|")
    from imagefinder.cloud import CloudURI, root_uri
    assert CloudURI.parse(root_uri("onedrive", acct, "d~i", label="OneDrive")).account == acct


def test_mtime_prefers_file_system_info(graph, prov):
    it = image("P!1", "a.jpg")
    it["fileSystemInfo"] = {"lastModifiedDateTime": "1970-01-01T00:01:00Z"}
    graph.children[(P_DRIVE, P_ROOT)] = [it, image("P!2", "b.jpg")]
    by = {f.name: f for f in prov.list_images(f"{P_DRIVE}~{P_ROOT}").files}
    assert by["a.jpg"].mtime == 60 and by["b.jpg"].mtime == 1714558830
    sel = next(c[1]["$select"] for c in graph.calls if "$select" in c[1]
               and "children" in c[0])
    assert "fileSystemInfo" in sel.split(",")


def test_login_requires_refresh_token(monkeypatch):
    monkeypatch.setattr(onedrive, "_clients", SimpleNamespace(microsoft_client=lambda: object()))
    monkeypatch.setattr(onedrive, "_oauth", SimpleNamespace(
        authorize_interactive=lambda c, **kw: {"access_token": "AT"}))
    with pytest.raises(CloudAuthError):
        OneDriveProvider.login()


def test_not_configured(monkeypatch):
    monkeypatch.setattr(onedrive, "_clients", SimpleNamespace(microsoft_client=lambda: None))
    assert OneDriveProvider.configured() is False
    with pytest.raises(CloudAuthError):
        OneDriveProvider.login()
