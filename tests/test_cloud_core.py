"""http / oauth / tokens / clients của nguồn ảnh trên mây (không cần mạng)."""

import io
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

from imagefinder.cloud import CloudAuthError, CloudError, CloudNotFound, CloudOffline
from imagefinder.cloud import clients, http, oauth, tokens
from imagefinder.config import Config


# ---------------------------------------------------------------------------
# http
# ---------------------------------------------------------------------------
class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def _http_error(code, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else b""
    return urllib.error.HTTPError("https://x/api", code, "err", headers or {}, io.BytesIO(data))


class FakeNet:
    def __init__(self, monkeypatch, outcomes):
        self.outcomes = list(outcomes)
        self.requests = []
        self.sleeps = []
        monkeypatch.setattr(http, "_urlopen", self.urlopen)
        monkeypatch.setattr(http, "_sleep", self.sleeps.append)

    def urlopen(self, req, timeout=None):
        self.requests.append(req)
        o = self.outcomes.pop(0)
        if isinstance(o, BaseException):
            raise o
        return _Resp(o if isinstance(o, bytes) else json.dumps(o).encode())


def test_request_success_params_and_headers(monkeypatch):
    net = FakeNet(monkeypatch, [{"ok": 1}])
    out = http.request("GET", "https://x/api", params={"q": "a b", "n": None},
                       token=lambda force_refresh=False: "TOK")
    assert out == {"ok": 1}
    req = net.requests[0]
    assert req.full_url == "https://x/api?q=a+b"
    assert req.get_header("Authorization") == "Bearer TOK"
    assert req.get_header("User-agent").startswith("ImageFinder/")


def test_request_form_json_and_empty(monkeypatch):
    net = FakeNet(monkeypatch, [b"", b"raw"])
    assert http.request("POST", "https://x", data={"a": "1"}) == {}
    assert net.requests[0].data == b"a=1"
    assert http.request("POST", "https://x", json_body={"b": 2}, raw=True) == b"raw"
    assert json.loads(net.requests[1].data) == {"b": 2}


def test_retry_backoff_and_retry_after(monkeypatch):
    net = FakeNet(monkeypatch, [
        _http_error(503),
        _http_error(429, headers={"Retry-After": "7"}),
        _http_error(403, {"error": {"errors": [{"reason": "userRateLimitExceeded"}],
                                    "message": "slow down"}}),
        urllib.error.URLError("down"),
        TimeoutError("t"),
        {"done": True},
    ])
    assert http.request("GET", "https://x") == {"done": True}
    assert len(net.sleeps) == 5
    assert 1 <= net.sleeps[0] <= 2
    assert net.sleeps[1] == 7
    assert all(s <= http.MAX_BACKOFF + 1 for s in net.sleeps)


def test_retries_exhausted_offline(monkeypatch):
    FakeNet(monkeypatch, [_http_error(500)] * 3)
    with pytest.raises(CloudOffline):
        http.request("GET", "https://x", retries=2)
    FakeNet(monkeypatch, [ConnectionResetError()] * 2)
    with pytest.raises(CloudOffline):
        http.request("GET", "https://x", retries=1)


def test_error_mapping(monkeypatch):
    net = FakeNet(monkeypatch, [
        _http_error(404, {"error": {"code": "itemNotFound", "message": "Item not found"}}),
        _http_error(403, {"error": {"errors": [{"reason": "insufficientPermissions"}],
                                    "message": "no perm"}}),
        _http_error(400, {"error": {"code": "invalidRequest", "message": "bad thing"}}),
        _http_error(401, {"error": {"code": "InvalidAuthenticationToken", "message": "x"}}),
    ])
    with pytest.raises(CloudNotFound, match="Item not found"):
        http.request("GET", "https://x")
    with pytest.raises(CloudError, match="no perm") as ei:
        http.request("GET", "https://x")
    assert type(ei.value) is CloudError and ei.value.status == 403
    with pytest.raises(CloudError, match="bad thing") as ei:
        http.request("GET", "https://x")
    assert ei.value.reason == "invalidRequest"
    with pytest.raises(CloudAuthError):
        http.request("GET", "https://x")
    assert net.sleeps == []


def test_401_forces_refresh_once(monkeypatch):
    calls = []

    def token(force_refresh=False):
        calls.append(force_refresh)
        return "new" if force_refresh else "old"

    net = FakeNet(monkeypatch, [_http_error(401), {"ok": 1}])
    assert http.request("GET", "https://x", token=token) == {"ok": 1}
    assert calls == [False, True]
    assert net.requests[1].get_header("Authorization") == "Bearer new"

    FakeNet(monkeypatch, [_http_error(401), _http_error(401)])
    with pytest.raises(CloudAuthError):
        http.request("GET", "https://x", token=token)


def test_stop_event(monkeypatch):
    FakeNet(monkeypatch, [{"ok": 1}])
    ev = threading.Event()
    ev.set()
    with pytest.raises(CloudOffline, match="Đã dừng"):
        http.request("GET", "https://x", stop=ev)


def test_download_max_bytes(monkeypatch):
    FakeNet(monkeypatch, [b"x" * 10, b"x" * 5])
    with pytest.raises(CloudError):
        http.download("https://x", max_bytes=8)
    assert http.download("https://x", max_bytes=8) == b"xxxxx"


def test_redirect_drops_auth_on_other_host():
    h = http._RedirectHandler()
    req = urllib.request.Request("https://graph.microsoft.com/v1.0/x/content")
    req.add_unredirected_header("Authorization", "Bearer T")
    other = h.redirect_request(req, None, 302, "Found", {}, "https://cdn.example.com/f?sig=1")
    assert other.get_header("Authorization") is None
    same = h.redirect_request(req, None, 302, "Found", {}, "https://graph.microsoft.com/v1.0/y")
    assert same.get_header("Authorization") == "Bearer T"


# ---------------------------------------------------------------------------
# oauth
# ---------------------------------------------------------------------------
def _client(**kw):
    d = dict(name="google", auth_url="https://auth.example/authorize",
             token_url="https://auth.example/token", client_id="cid", client_secret="sec",
             scopes=["openid", "email"], extra_auth_params={"access_type": "offline"})
    d.update(kw)
    return oauth.OAuthClient(**d)


def _browser(params_fn, seen):
    """Trình duyệt giả: đọc URL đăng nhập rồi GET về redirect_uri (trong luồng riêng)."""

    def open_browser(url):
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        seen["auth"] = q

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # loopback, không proxy

        def go():
            try:  # favicon bị bỏ qua (404), không kết thúc đăng nhập
                opener.open(q["redirect_uri"] + "favicon.ico", timeout=5)
            except urllib.error.HTTPError as e:
                seen["favicon"] = e.code
            target = q["redirect_uri"] + "?" + urllib.parse.urlencode(params_fn(q))
            try:
                seen["page"] = opener.open(target, timeout=5).read().decode()
            except Exception as e:  # noqa: BLE001
                seen["err"] = e

        threading.Thread(target=go, daemon=True).start()
        return True

    return open_browser


def test_authorize_interactive_end_to_end(monkeypatch):
    posts = []

    def fake_request(method, url, **kw):
        posts.append((method, url, kw["data"]))
        return {"access_token": "AT", "refresh_token": "RT", "expires_in": 3600}

    monkeypatch.setattr(http, "request", fake_request)
    seen = {}
    tok = oauth.authorize_interactive(
        _client(), open_browser=_browser(lambda q: {"code": "C0DE", "state": q["state"]}, seen),
        timeout=10, login_hint="a@b.com")
    assert tok["access_token"] == "AT" and tok["expires_at"] > time.time() + 3000
    a = seen["auth"]
    assert a["response_type"] == "code" and a["code_challenge_method"] == "S256"
    assert a["access_type"] == "offline" and a["login_hint"] == "a@b.com"
    assert a["scope"] == "openid email"
    assert a["redirect_uri"].startswith("http://127.0.0.1:")
    for _ in range(50):
        if "page" in seen:
            break
        time.sleep(0.05)
    assert seen["favicon"] == 404 and "Đăng nhập thành công" in seen["page"]
    method, url, data = posts[0]
    assert url == "https://auth.example/token" and data["code"] == "C0DE"
    assert data["grant_type"] == "authorization_code" and data["client_secret"] == "sec"
    assert data["redirect_uri"] == a["redirect_uri"]
    import base64
    import hashlib
    chal = base64.urlsafe_b64encode(hashlib.sha256(data["code_verifier"].encode()).digest())
    assert chal.rstrip(b"=").decode() == a["code_challenge"]


def test_authorize_state_mismatch(monkeypatch):
    monkeypatch.setattr(http, "request", lambda *a, **k: pytest.fail("không được đổi token"))
    with pytest.raises(CloudAuthError, match="state"):
        oauth.authorize_interactive(
            _client(), open_browser=_browser(lambda q: {"code": "C", "state": "bad"}, {}),
            timeout=10)


def test_authorize_error_param_friendly(monkeypatch):
    params = {"error": "access_denied",
              "error_description": "AADSTS65004: User declined to consent"}
    with pytest.raises(CloudAuthError, match="từ chối"):
        oauth.authorize_interactive(
            _client(redirect_host="localhost"),
            open_browser=_browser(lambda q: dict(params, state=q["state"]), {}), timeout=10)


def test_authorize_cancel_and_timeout():
    ev = threading.Event()
    threading.Timer(0.3, ev.set).start()
    t0 = time.monotonic()
    with pytest.raises(CloudAuthError, match="huỷ"):
        oauth.authorize_interactive(_client(), open_browser=lambda u: True, cancel=ev, timeout=30)
    assert time.monotonic() - t0 < 5
    with pytest.raises(CloudAuthError, match="thời gian"):
        oauth.authorize_interactive(_client(), open_browser=lambda u: True, timeout=0.3)


def test_refresh_invalid_grant(monkeypatch):
    def fake(method, url, **kw):
        e = CloudError("Token has been expired or revoked.")
        e.status, e.reason = 400, "invalid_grant"
        raise e

    monkeypatch.setattr(http, "request", fake)
    with pytest.raises(CloudAuthError, match="hết hạn"):
        oauth.refresh(_client(), "RT")


def test_refresh_offline_passthrough(monkeypatch):
    def fake(method, url, **kw):
        raise CloudOffline("mạng")

    monkeypatch.setattr(http, "request", fake)
    with pytest.raises(CloudOffline):
        oauth.refresh(_client(), "RT")


def test_friendly_error():
    assert "quản trị viên" in oauth.friendly_error("AADSTS90094: admin consent required")
    assert "Allow public client" in oauth.friendly_error("AADSTS7000218: ...")
    assert "MFA" in oauth.friendly_error("AADSTS50076: ...")
    assert oauth.friendly_error("", "invalid_grant") == oauth.EXPIRED_MSG
    assert oauth.friendly_error("something odd") == "something odd"


def test_token_session_refresh_and_rotation(monkeypatch):
    posts = []

    def fake(method, url, **kw):
        posts.append(kw["data"])
        return {"access_token": f"AT{len(posts)}", "refresh_token": f"RT{len(posts)}",
                "expires_in": 3600}

    monkeypatch.setattr(http, "request", fake)
    client = _client(name="microsoft", client_secret="", scopes=["offline_access", "Files.Read"])
    data = {"access_token": "old", "refresh_token": "RT0", "expires_at": 0}
    tokens.save("onedrive", "a@b.com", data)
    s = oauth.TokenSession(client, "onedrive", "a@b.com", data)
    assert s() == "AT1"
    assert posts[0]["refresh_token"] == "RT0" and posts[0]["scope"] == "offline_access Files.Read"
    assert "client_secret" not in posts[0]
    assert tokens.load("onedrive", "a@b.com")["refresh_token"] == "RT1"
    assert s() == "AT1" and len(posts) == 1          # còn hạn: không làm mới
    s._refreshed_at = 0
    assert s(force_refresh=True) == "AT2"
    assert tokens.load("onedrive", "a@b.com")["refresh_token"] == "RT2"


def test_token_session_keeps_refresh_token(monkeypatch):
    monkeypatch.setattr(http, "request",
                        lambda *a, **k: {"access_token": "N", "expires_in": 3600})
    tokens.save("gdrive", "x@y.com", {"refresh_token": "KEEP"})
    s = oauth.TokenSession(_client(), "gdrive", "x@y.com", {"refresh_token": "KEEP"})
    assert s() == "N"
    assert tokens.load("gdrive", "x@y.com")["refresh_token"] == "KEEP"
    with pytest.raises(CloudAuthError):
        oauth.TokenSession(_client(), "gdrive", "z@y.com", {})()


def _rotating(monkeypatch, fail=()):
    """Máy chủ token giả: refresh token xoay vòng; token trong ``fail`` bị từ chối."""
    posts = []

    def fake(method, url, **kw):
        rt = kw["data"]["refresh_token"]
        posts.append(rt)
        if rt in fail:
            e = CloudError("revoked")
            e.status, e.reason = 400, "invalid_grant"
            raise e
        return {"access_token": "AT-" + rt, "refresh_token": rt + "+", "expires_in": 3600}

    monkeypatch.setattr(http, "request", fake)
    return posts


def test_token_session_logout_in_other_process(monkeypatch):
    posts = _rotating(monkeypatch)
    data = {"access_token": "old", "refresh_token": "RT0", "expires_at": 0}
    tokens.save("onedrive", "a@b.com", data)
    s = oauth.TokenSession(_client(name="microsoft"), "onedrive", "a@b.com", data)
    tokens.delete("onedrive", "a@b.com")            # launcher đăng xuất
    with pytest.raises(CloudAuthError, match="đăng xuất"):
        s()
    assert posts == [] and tokens.load("onedrive", "a@b.com") is None

    # Đăng xuất đúng lúc đang làm mới -> không ghi lại file token.
    tokens.save("onedrive", "a@b.com", data)
    monkeypatch.setattr(oauth, "refresh", lambda c, rt: (
        tokens.delete("onedrive", "a@b.com"),
        {"access_token": "N", "refresh_token": "RTN", "expires_at": time.time() + 999})[1])
    with pytest.raises(CloudAuthError, match="đăng xuất"):
        s()
    assert tokens.load("onedrive", "a@b.com") is None


def test_token_session_adopts_token_refreshed_elsewhere(monkeypatch):
    posts = _rotating(monkeypatch)
    old = {"access_token": "old", "refresh_token": "RT0", "expires_at": 0}
    tokens.save("onedrive", "a@b.com", old)
    s = oauth.TokenSession(_client(name="microsoft"), "onedrive", "a@b.com", old)
    # Tiến trình khác đã làm mới (refresh token xoay vòng) và token còn hạn.
    tokens.save("onedrive", "a@b.com", {"access_token": "OTHER", "refresh_token": "RT1",
                                        "expires_at": time.time() + 999})
    assert s() == "OTHER" and posts == []
    # Token trên đĩa hết hạn -> làm mới bằng refresh token mới nhất.
    tokens.save("onedrive", "a@b.com", {"access_token": "X", "refresh_token": "RT2",
                                        "expires_at": 0})
    s.data["expires_at"] = 0
    assert s() == "AT-RT2" and posts == ["RT2"]
    assert tokens.load("onedrive", "a@b.com")["refresh_token"] == "RT2+"


def test_token_session_retries_with_stored_token_after_auth_error(monkeypatch):
    posts = _rotating(monkeypatch, fail={"RT0"})
    old = {"access_token": "old", "refresh_token": "RT0", "expires_at": 0}
    tokens.save("onedrive", "a@b.com", old)
    s = oauth.TokenSession(_client(name="microsoft"), "onedrive", "a@b.com", old)
    real_refresh = oauth.refresh

    def racing(c, rt):  # tiến trình khác làm mới ngay trước khi ta gửi RT0
        if rt == "RT0":
            tokens.save("onedrive", "a@b.com", {"refresh_token": "RT1", "expires_at": 0})
        return real_refresh(c, rt)

    monkeypatch.setattr(oauth, "refresh", racing)
    assert s() == "AT-RT1" and posts == ["RT0", "RT1"]
    assert tokens.load("onedrive", "a@b.com")["refresh_token"] == "RT1+"
    # Không có bản mới hơn trên đĩa -> lỗi được ném ra, không thử lại.
    posts.clear()
    monkeypatch.setattr(oauth, "refresh", real_refresh)
    tokens.save("onedrive", "a@b.com", {"refresh_token": "RT0", "expires_at": 0})
    s.data = dict(old)
    with pytest.raises(CloudAuthError):
        s()
    assert posts == ["RT0"]


def test_registry_drops_provider_after_logout(monkeypatch):
    from imagefinder.cloud import registry
    made = []
    monkeypatch.setattr(registry, "_default_factory",
                        lambda scheme: lambda acct: made.append(acct) or object())
    registry.clear()
    tokens.save("gdrive", "a@b.com", {"refresh_token": "r"})
    p = registry.get_provider("gdrive", "A@b.com")
    assert registry.get_provider("gdrive", "a@b.com") is p and len(made) == 1
    tokens.delete("gdrive", "a@b.com")  # đăng xuất ở tiến trình khác
    p2 = registry.get_provider("gdrive", "a@b.com")
    assert p2 is not p and len(made) == 2
    registry.clear()


def test_authorize_localhost_also_listens_ipv6(monkeypatch):
    import socket
    if not socket.has_ipv6:
        pytest.skip("không có IPv6")
    try:
        with socket.socket(socket.AF_INET6) as t:
            t.bind(("::1", 0))
    except OSError:
        pytest.skip("không có ::1")
    monkeypatch.setattr(http, "request", lambda *a, **k: {"access_token": "AT", "expires_in": 9})
    seen = {}

    def params(q):
        return {"code": "C", "state": q["state"]}

    def open_browser(url):
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        port = urllib.parse.urlsplit(q["redirect_uri"]).port
        assert q["redirect_uri"].startswith("http://localhost:")
        target = f"http://[::1]:{port}/?" + urllib.parse.urlencode(params(q))
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def go():
            seen["page"] = opener.open(target, timeout=5).read().decode()

        threading.Thread(target=go, daemon=True).start()

    tok = oauth.authorize_interactive(_client(redirect_host="localhost"),
                                      open_browser=open_browser, timeout=10)
    assert tok["access_token"] == "AT"


def test_authorize_answers_on_second_listener(monkeypatch):
    """Vòng chờ phục vụ cả listener phụ ([::1] — giả bằng một cổng 127.0.0.1 khác)."""
    monkeypatch.setattr(http, "request", lambda *a, **k: {"access_token": "AT", "expires_in": 9})
    extra = {}

    def fake_listen(port, state):
        srv = oauth._Server(("127.0.0.1", 0), oauth._Handler)
        srv.expected_state, srv.timeout = state, 0.25
        extra["port"] = srv.server_address[1]
        return srv

    monkeypatch.setattr(oauth, "_listen_ipv6", fake_listen)

    def open_browser(url):
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        target = f"http://127.0.0.1:{extra['port']}/?" + urllib.parse.urlencode(
            {"code": "C", "state": q["state"]})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        threading.Thread(target=lambda: opener.open(target, timeout=5).read(), daemon=True).start()

    tok = oauth.authorize_interactive(_client(redirect_host="localhost"),
                                      open_browser=open_browser, timeout=10)
    assert tok["access_token"] == "AT"


# ---------------------------------------------------------------------------
# tokens
# ---------------------------------------------------------------------------
def test_tokens_concurrent_saves_unique_tmp():
    errs = []

    def worker(n):
        try:
            for i in range(20):
                tokens.save("gdrive", "c@d.com", {"refresh_token": f"{n}-{i}"})
        except Exception as e:  # noqa: BLE001
            errs.append(e)

    ts = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not errs and tokens.load("gdrive", "c@d.com")["refresh_token"].endswith("-19")
    assert not list(tokens._dir("gdrive").glob("*.tmp"))


def test_tokens_save_retries_replace(monkeypatch):
    calls = []
    real = tokens.os.replace

    def flaky(a, b):
        calls.append(a)
        if len(calls) < 3:
            raise PermissionError("đang bị khoá")
        return real(a, b)

    monkeypatch.setattr(tokens.os, "replace", flaky)
    monkeypatch.setattr(tokens.time, "sleep", lambda s: None)
    tokens.save("gdrive", "c@d.com", {"refresh_token": "s"})
    assert len(calls) == 3 and tokens.load("gdrive", "c@d.com") == {"refresh_token": "s"}

    calls.clear()

    def locked(a, b):
        calls.append(a)
        raise PermissionError("x")

    monkeypatch.setattr(tokens.os, "replace", locked)
    with pytest.raises(PermissionError):
        tokens.save("gdrive", "c@d.com", {"refresh_token": "t"})
    assert len(calls) == tokens._REPLACE_TRIES
    assert not list(tokens._dir("gdrive").glob("*.tmp"))
    assert tokens.load("gdrive", "c@d.com") == {"refresh_token": "s"}


def test_tokens_roundtrip():
    assert tokens.load("gdrive", "a@b.com") is None
    assert tokens.list_accounts("gdrive") == []
    tokens.save("gdrive", "A@B.com", {"refresh_token": "r", "x": "ư"})
    tokens.save("gdrive", "c@d.com", {"refresh_token": "s"})
    tokens.save("onedrive", "e@f.com", {"refresh_token": "t"})
    assert tokens.load("gdrive", "a@b.com") == {"refresh_token": "r", "x": "ư"}
    assert tokens.list_accounts("gdrive") == ["a@b.com", "c@d.com"]
    tokens.delete("gdrive", "a@b.com")
    tokens.delete("gdrive", "a@b.com")
    assert tokens.load("gdrive", "a@b.com") is None
    assert tokens.list_accounts("gdrive") == ["c@d.com"]


def test_tokens_corrupt_file():
    tokens.save("gdrive", "c@d.com", {"refresh_token": "s"})
    p = tokens._file("gdrive", "c@d.com")
    p.write_bytes(b"\x00garbage")
    assert tokens.load("gdrive", "c@d.com") is None
    assert tokens.list_accounts("gdrive") == []
    p.write_bytes(tokens.MAGIC + b"undecryptable")
    assert tokens.load("gdrive", "c@d.com") is None


@pytest.mark.skipif(tokens.IS_WINDOWS, reason="quyền file POSIX")
def test_tokens_file_mode():
    tokens.save("gdrive", "c@d.com", {"refresh_token": "s"})
    assert tokens._file("gdrive", "c@d.com").stat().st_mode & 0o777 == 0o600


# ---------------------------------------------------------------------------
# clients
# ---------------------------------------------------------------------------
@pytest.fixture
def no_env(monkeypatch, tmp_path):
    for k in ("IMAGEFINDER_GOOGLE_CLIENT_ID", "IMAGEFINDER_GOOGLE_CLIENT_SECRET",
              "IMAGEFINDER_MS_CLIENT_ID", "IMAGEFINDER_MS_TENANT"):
        monkeypatch.delenv(k, raising=False)
    app = tmp_path / "app"
    app.mkdir()
    monkeypatch.setattr(clients.paths, "app_dir", lambda: app)
    monkeypatch.setattr(clients.paths, "bundle_dir", lambda: tmp_path / "bundle")
    return app


def test_clients_precedence(no_env, monkeypatch):
    assert clients.google_client() is None and clients.microsoft_client() is None
    (no_env / "cloud_clients.json").write_text(json.dumps({
        "google": {"client_id": "bundled.apps.googleusercontent.com", "client_secret": "bs"},
        "microsoft": {"client_id": "ms-bundled"}}))
    g = clients.google_client()
    assert (g.client_id, g.client_secret) == ("bundled.apps.googleusercontent.com", "bs")
    assert g.extra_auth_params == {"access_type": "offline", "prompt": "consent"}
    assert "https://www.googleapis.com/auth/drive.readonly" in g.scopes
    m = clients.microsoft_client()
    assert m.client_id == "ms-bundled" and m.redirect_host == "localhost"
    assert m.token_url == "https://login.microsoftonline.com/common/oauth2/v2.0/token"
    assert m.scopes == ["offline_access", "openid", "profile", "User.Read", "Files.Read"]
    assert m.client_secret == "" and m.send_scope_on_refresh

    assert clients.save_google_client("cfg.apps.googleusercontent.com", "cs")
    assert clients.save_microsoft_client("ms-cfg", "contoso.onmicrosoft.com")
    cfg = Config()
    cfg.set_cloud("microsoft_scopes", "offline_access Files.Read.All")
    cfg.save()
    assert clients.google_client().client_secret == "cs"
    m = clients.microsoft_client()
    assert m.client_id == "ms-cfg" and "/contoso.onmicrosoft.com/" in m.auth_url
    assert m.scopes == ["offline_access", "Files.Read.All"]

    monkeypatch.setenv("IMAGEFINDER_GOOGLE_CLIENT_ID", "env.apps.googleusercontent.com")
    monkeypatch.setenv("IMAGEFINDER_MS_CLIENT_ID", "ms-env")
    g = clients.google_client()
    assert g.client_id == "env.apps.googleusercontent.com" and g.client_secret == ""
    m = clients.microsoft_client()
    assert m.client_id == "ms-env" and "/common/" in m.auth_url


def test_parse_google_client_json(tmp_path):
    p = tmp_path / "client_secret_1.json"
    p.write_text(json.dumps({"installed": {"client_id": "1-a.apps.googleusercontent.com",
                                           "client_secret": "S"}}))
    assert clients.parse_google_client_json(p) == ("1-a.apps.googleusercontent.com", "S")
    p.write_text(json.dumps({"web": {"client_id": "2.apps.googleusercontent.com"}}))
    assert clients.parse_google_client_json(p) == ("2.apps.googleusercontent.com", "")
    for bad in ("not json", json.dumps({"installed": {}}), json.dumps({"client_id": "x"}), "[]"):
        p.write_text(bad)
        with pytest.raises(ValueError):
            clients.parse_google_client_json(p)
    with pytest.raises(ValueError):
        clients.parse_google_client_json(tmp_path / "missing.json")


def test_config_cloud_defaults():
    c = Config()
    assert c.cloud_index_size == 1024 and c.thumb_cache_mb == 512
    assert c.get_cloud("microsoft_tenant") == "common"
    c.set_cloud("index_image_size", "99999")
    c.set_cloud("thumb_cache_mb", "1")
    assert c.cloud_index_size == 2048 and c.thumb_cache_mb == 16
