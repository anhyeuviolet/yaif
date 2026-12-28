"""Kiểm thử module Auto-Updater (Mức B) và cấu hình đa model YOLO."""

import hashlib
import threading

import httpx
import pytest
from fastapi.testclient import TestClient

from imagefinder import paths, updater
from imagefinder.config import DEFAULT_YOLO_MODEL, Config, sanitize_yolo_weights
from imagefinder.models import YOLO_PRESETS, yolo_weights_path
from imagefinder.server import create_app


def test_parse_version_and_is_newer():
    assert updater.is_newer("v3.0.1", "3.0.0") is True
    assert updater.is_newer("3.0.0", "3.0.0") is False
    assert updater.is_newer("v3.0.0", "3.0.0") is False
    assert updater.is_newer("v3.1.0", "v3.1.0-rc1") is True
    assert updater.is_newer("v3.1.0-rc1", "3.1.0") is False
    assert updater.is_newer("v3.10.0", "3.2.0") is True
    assert updater.is_newer("v3.1", "3.1.0") is False
    assert updater.is_newer("", "3.0.0") is False


def test_parse_sha256sums_and_validate_url():
    digest = "a" * 64
    sums = f"# comment\n{digest} *ImageFinder-Setup-3.1.0.exe\n"
    assert updater.parse_sha256sums(sums, "imagefinder-setup-3.1.0.exe") == digest
    assert updater.parse_sha256sums(sums, "other.exe") == ""

    assert updater.validate_download_url(
        "https://github.com/anhyeuviolet/yaif/releases/download/v3.1.0/ImageFinder-Setup-3.1.0.exe",
        repo="anhyeuviolet/yaif",
    )
    assert updater.validate_download_url("https://objects.githubusercontent.com/github-production-release-asset/123")
    assert not updater.validate_download_url("http://github.com/anhyeuviolet/yaif/releases/download/v3.1.0/a.exe", repo="anhyeuviolet/yaif")
    assert not updater.validate_download_url("https://github.com/other/repo/releases/download/v3.1.0/a.exe", repo="anhyeuviolet/yaif")
    assert not updater.validate_download_url("https://evil.example.com/ImageFinder-Setup-3.1.0.exe")


def test_check_latest_with_mock_transport(monkeypatch):
    payload = b"installer-bytes"
    digest = hashlib.sha256(payload).hexdigest()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/anhyeuviolet/yaif/releases/latest":
            return httpx.Response(200, json={
                "tag_name": "v3.1.0",
                "html_url": "https://github.com/anhyeuviolet/yaif/releases/tag/v3.1.0",
                "body": "Fix bugs & add OIV7",
                "published_at": "2026-12-10T10:00:00Z",
                "assets": [
                    {
                        "name": "ImageFinder-Setup-3.1.0.exe",
                        "size": len(payload),
                        "browser_download_url": "https://github.com/anhyeuviolet/yaif/releases/download/v3.1.0/ImageFinder-Setup-3.1.0.exe",
                    },
                    {
                        "name": "SHA256SUMS.txt",
                        "size": 100,
                        "browser_download_url": "https://github.com/anhyeuviolet/yaif/releases/download/v3.1.0/SHA256SUMS.txt",
                    },
                ],
            })
        if request.url.path.endswith("/SHA256SUMS.txt"):
            return httpx.Response(200, text=f"{digest}  ImageFinder-Setup-3.1.0.exe\n")
        return httpx.Response(404)

    monkeypatch.setenv("IMAGEFINDER_UPDATE_REPO", "anhyeuviolet/yaif")
    monkeypatch.setattr(paths, "is_frozen", lambda: False)
    with httpx.Client(transport=httpx.MockTransport(handler)) as cli:
        info = updater.check_latest("3.0.0", client=cli)
    assert info["available"] is True
    assert info["latest_version"] == "3.1.0"
    assert info["sha256"] == digest
    assert info["can_auto_install"] is False  # source mode

    monkeypatch.setattr(paths, "is_frozen", lambda: True)
    monkeypatch.setattr(updater.os, "name", "nt")
    with httpx.Client(transport=httpx.MockTransport(handler)) as cli:
        info2 = updater.check_latest("3.0.0", client=cli)
    assert info2["can_auto_install"] is True

    # 404 when no release published yet
    def handler_404(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler_404)) as cli:
        empty = updater.check_latest("3.0.0", client=cli)
    assert empty["available"] is False
    assert empty["status"] == "no_release"


def test_download_installer_sha256_verify_and_mismatch(tmp_path):
    payload = b"fake-inno-installer-binary" * 20
    good_sha = hashlib.sha256(payload).hexdigest()
    bad_sha = "0" * 64

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=payload, headers={"Content-Length": str(len(payload))})

    base_info = {
        "repo": "anhyeuviolet/yaif",
        "installer_name": "ImageFinder-Setup-3.1.0.exe",
        "installer_url": "https://github.com/anhyeuviolet/yaif/releases/download/v3.1.0/ImageFinder-Setup-3.1.0.exe",
        "installer_size": len(payload),
        "sha256": good_sha,
    }
    progress_calls = []
    with httpx.Client(transport=httpx.MockTransport(handler)) as cli:
        out = updater.download_installer(base_info, dest_dir=tmp_path, on_progress=lambda d, t: progress_calls.append((d, t)), client=cli)
    assert out.exists() and out.read_bytes() == payload
    assert not (tmp_path / "ImageFinder-Setup-3.1.0.exe.part").exists()
    assert progress_calls and progress_calls[-1][0] == len(payload)

    bad_info = {**base_info, "sha256": bad_sha}
    dl_bad = tmp_path / "bad"
    with httpx.Client(transport=httpx.MockTransport(handler)) as cli:
        with pytest.raises(updater.UpdateError, match="SHA-256"):
            updater.download_installer(bad_info, dest_dir=dl_bad, client=cli)
    assert not (dl_bad / "ImageFinder-Setup-3.1.0.exe").exists()
    assert not (dl_bad / "ImageFinder-Setup-3.1.0.exe.part").exists()

    cancel = threading.Event()
    cancel.set()
    dl_cancel = tmp_path / "cancel"
    with httpx.Client(transport=httpx.MockTransport(handler)) as cli:
        with pytest.raises(updater.UpdateError, match="huỷ"):
            updater.download_installer(base_info, dest_dir=dl_cancel, cancel=cancel, client=cli)
    assert not (dl_cancel / "ImageFinder-Setup-3.1.0.exe.part").exists()


def test_yolo_config_presets_and_sanitization(tmp_path):
    assert DEFAULT_YOLO_MODEL == "yolov8s-oiv7.pt"
    assert YOLO_PRESETS[0]["weights"] == "yolov8s-oiv7.pt"
    assert sanitize_yolo_weights("../../evil/yolo11s.pt") == "yolo11s.pt"
    assert sanitize_yolo_weights("sub\\dir\\yolov8s.pt") == "yolov8s.pt"
    assert sanitize_yolo_weights("../bad.exe") == DEFAULT_YOLO_MODEL
    assert sanitize_yolo_weights("") == DEFAULT_YOLO_MODEL

    cfg = Config(tmp_path / "cfg.ini")
    assert cfg.yolo_model == "yolov8s-oiv7.pt"
    cfg.yolo_model = "yolo11s.pt"
    cfg.save()
    cfg2 = Config(tmp_path / "cfg.ini")
    assert cfg2.yolo_model == "yolo11s.pt"
    assert yolo_weights_path("yolo11s.pt").endswith("yolo11s.pt")


def test_update_and_yolo_server_endpoints(tmp_path, monkeypatch):
    monkeypatch.setenv("IMAGEFINDER_DATA_DIR", str(tmp_path))
    paths.is_portable.cache_clear()
    paths.data_dir.cache_clear()
    try:
        cfg = Config(tmp_path / "cfg.ini")
        cfg.index_directory = str(tmp_path / "idx")
        app = create_app(cfg=cfg, index_dir=tmp_path / "idx")
        client = TestClient(app)

        st = client.get("/api/state")
        assert st.status_code == 200
        data = st.json()
        assert data["yolo_presets"] and data["yolo_presets"][0]["weights"] == "yolov8s-oiv7.pt"
        assert data["config"]["yolo_model"] == "yolov8s-oiv7.pt"
        assert data["config"]["startup"]["auto_check_updates"] is True
        assert "update" in data and data["update"]["current_version"]

        s_res = client.post("/api/settings", json={
            "yolo_model": "yolo11s.pt",
            "startup": {"auto_check_updates": False},
        })
        assert s_res.status_code == 200
        assert cfg.yolo_model == "yolo11s.pt"
        assert cfg.get_startup("auto_check_updates") is False

        us_res = client.get("/api/update/status")
        assert us_res.status_code == 200

        inst_res = client.post("/api/update/install")
        assert inst_res.status_code == 400

        monkeypatch.setattr(updater, "check_latest", lambda *_a, **_kw: {
            "current_version": "3.0.0",
            "repo": "anhyeuviolet/yaif",
            "frozen": False,
            "available": True,
            "latest_version": "3.1.0",
            "release_url": "https://github.com/anhyeuviolet/yaif/releases/tag/v3.1.0",
            "release_notes": "New release",
            "published_at": "2026-12-10T10:00:00Z",
            "installer_name": "ImageFinder-Setup-3.1.0.exe",
            "installer_url": "https://github.com/anhyeuviolet/yaif/releases/download/v3.1.0/ImageFinder-Setup-3.1.0.exe",
            "installer_size": 1234,
            "sha256": "b" * 64,
            "can_auto_install": False,
            "status": "available",
            "error": "",
        })
        chk_res = client.post("/api/update/check")
        assert chk_res.status_code == 200
        assert chk_res.json()["available"] is True
        assert chk_res.json()["latest_version"] == "3.1.0"
    finally:
        paths.is_portable.cache_clear()
        paths.data_dir.cache_clear()


def test_single_instance_graceful_quit_ipc_and_event(tmp_path, monkeypatch):
    import os
    from imagefinder.winutil import SingleInstance

    monkeypatch.setenv("IMAGEFINDER_DATA_DIR", str(tmp_path))
    paths.is_portable.cache_clear()
    paths.data_dir.cache_clear()
    try:
        busy = [True]
        quit_called = threading.Event()

        def on_quit() -> bool:
            if busy[0]:
                return False
            quit_called.set()
            return True

        inst = SingleInstance(name=f"ImageFinderTest_{os.getpid()}")
        inst.listen(lambda: None, on_quit=on_quit)
        try:
            # Khi đang bận (index/doctor) -> từ chối thoát
            assert inst.request_quit() == "busy"
            assert not quit_called.is_set()

            if os.name == "nt":
                assert inst.signal_quit_event() is True
                assert not quit_called.wait(timeout=0.3)

            # Khi rảnh -> chấp nhận thoát êm
            busy[0] = False
            assert inst.request_quit() == "ok"
            assert quit_called.wait(timeout=1.0)

            # Thử lại qua Win32 Named Event với instance mới
            if os.name == "nt":
                quit_called2 = threading.Event()
                inst2 = SingleInstance(name=f"ImageFinderTestEv_{os.getpid()}")
                inst2.listen(lambda: None, on_quit=lambda: (quit_called2.set() or True))
                try:
                    assert inst2.signal_quit_event() is True
                    assert quit_called2.wait(timeout=1.5)
                finally:
                    inst2.release()
        finally:
            inst.release()
        assert inst.request_quit() == "unreachable"
    finally:
        paths.is_portable.cache_clear()
        paths.data_dir.cache_clear()


def test_desktop_controller_request_graceful_quit(tmp_path):
    from types import SimpleNamespace
    from imagefinder.desktop import DesktopController

    cfg = Config(tmp_path / "cfg.ini")
    ctrl = DesktopController(cfg)
    quit_done = threading.Event()
    ctrl.quit_app = lambda: quit_done.set()

    class FakeJobs:
        def __init__(self, idx_running=False, doc_running=False):
            self.idx_running = idx_running
            self.doc_running = doc_running

        def snapshot(self):
            return {
                "index": {"running": self.idx_running},
                "doctor": {"running": self.doc_running},
            }

    logs = []
    fake_bus = SimpleNamespace(log=lambda m: logs.append(m))
    ctrl.app_state = SimpleNamespace(jobs=FakeJobs(idx_running=True), bus=fake_bus)
    assert ctrl.is_busy() is True
    assert ctrl.request_graceful_quit() is False
    assert not quit_done.wait(timeout=0.2)

    ctrl.app_state = SimpleNamespace(jobs=FakeJobs(doc_running=True), bus=fake_bus)
    assert ctrl.is_busy() is True
    assert ctrl.request_graceful_quit() is False
    assert not quit_done.wait(timeout=0.2)

    ctrl.app_state = SimpleNamespace(jobs=FakeJobs(False, False), bus=fake_bus)
    assert ctrl.is_busy() is False
    assert ctrl.request_graceful_quit() is True
    assert quit_done.wait(timeout=1.0)


def test_installer_script_has_safe_preinstall_close():
    from pathlib import Path

    iss = (Path(__file__).resolve().parent.parent / "installer" / "ImageFinder.iss").read_text(encoding="utf-8")
    assert "function PrepareToInstall(" in iss
    assert "ImageFinderWorker.exe" in iss
    assert "Local\\{#AppRunName}-Quit-" in iss
    assert "WorkerRunningPrompt" in iss
    assert "WorkerRunningAbort" in iss


def test_installer_never_kills_its_own_process_tree():
    """Tự cập nhật: bộ cài là tiến trình con của app, "taskkill /T" trên app sẽ tắt luôn bộ cài."""
    from pathlib import Path

    iss = (Path(__file__).resolve().parent.parent / "installer" / "ImageFinder.iss").read_text(encoding="utf-8")
    prepare = iss[iss.index("function PrepareToInstall("):iss.index("procedure CurStepChanged(")]
    kills = [ln for ln in prepare.splitlines() if "taskkill.exe" in ln and "{#AppExe}" in ln]
    assert len(kills) == 2 and not any("/T" in ln for ln in kills)


class _Clock:
    """Thay cho stop event: ghi lại các khoảng chờ, dừng sau ``n`` lần."""

    def __init__(self, n):
        self.waits, self.n = [], n

    def wait(self, seconds):
        self.waits.append(seconds)
        return len(self.waits) > self.n


def test_watch_checks_every_start_and_keeps_checking(monkeypatch):
    m = updater.UpdateManager()
    m._state["checked_at"] = updater.time.time()  # vừa kiểm tra ở lần mở trước: vẫn phải kiểm tra lại
    results = iter(["error", "available", "up_to_date"])
    calls = []

    def check():
        calls.append(1)
        return {"state": next(results)}

    monkeypatch.setattr(m, "check_now", check)
    clock = _Clock(3)
    m.watch(clock, lambda: True)
    assert len(calls) == 3
    assert clock.waits == [updater.FIRST_CHECK_SECONDS, updater.RETRY_SECONDS,
                           updater.CHECK_INTERVAL_SECONDS, updater.CHECK_INTERVAL_SECONDS]


def test_watch_respects_setting_and_running_download(monkeypatch):
    m = updater.UpdateManager()
    monkeypatch.setattr(m, "check_now", lambda: pytest.fail("không được kiểm tra"))
    m.watch(_Clock(2), lambda: False)
    m._state["state"] = "ready"
    m.watch(_Clock(2), lambda: True)


def test_install_forces_exit_when_app_hangs(tmp_path, monkeypatch):
    exe = tmp_path / "ImageFinder-Setup-9.9.9.exe"
    exe.write_bytes(b"x")
    gone = threading.Event()
    monkeypatch.setattr(updater, "launch_installer", lambda _p: None)
    monkeypatch.setattr(updater, "FORCE_EXIT_SECONDS", 0.05)
    monkeypatch.setattr(updater.os, "_exit", lambda _code: gone.set())
    m = updater.UpdateManager(on_quit=lambda: None)  # app "kẹt": lệnh thoát không có tác dụng
    m._downloaded_path, m._state["state"] = exe, "ready"
    m.install_and_quit()
    assert gone.wait(2)


def test_fallback_browser_window_is_not_a_web_page(tmp_path, monkeypatch):
    from pathlib import Path

    from imagefinder import desktop

    monkeypatch.setenv("IMAGEFINDER_DATA_DIR", str(tmp_path))
    paths.data_dir.cache_clear()
    seen = []
    monkeypatch.setattr(desktop.subprocess, "Popen", lambda args, **_kw: seen.append(args))
    c = desktop.DesktopController(Config(tmp_path / "cfg.ini"))
    c._edge_exe, c.url = "msedge.exe", "http://127.0.0.1:1"
    state = tmp_path / "app_profile" / "Local State"
    state.parent.mkdir()
    state.write_text('{"giu": 1}', encoding="utf-8")  # hồ sơ có từ trước: thêm mốc, không mất mục khác
    c._launch_edge_window()
    paths.data_dir.cache_clear()
    assert '"giu": 1' in state.read_text(encoding="utf-8")
    assert any(a.startswith("--disable-features=") and "Translate" in a for a in seen[0])
    assert "os_password_last_changed" in (tmp_path / "app_profile" / "Local State").read_text(encoding="utf-8")
    html = (Path(desktop.__file__).parent / "web" / "index.html").read_text(encoding="utf-8")
    assert 'translate="no"' in html and '<meta name="google" content="notranslate" />' in html


def test_new_instance_ignores_quit_signal_left_for_the_old_one(tmp_path, monkeypatch):
    """Bên gửi lệnh thoát còn giữ sự kiện: bản mở sau không được nhận nhầm lệnh của bản trước."""
    import ctypes
    import os
    from ctypes import wintypes

    from imagefinder.winutil import SingleInstance

    if os.name != "nt":
        pytest.skip("Windows")
    monkeypatch.setenv("IMAGEFINDER_DATA_DIR", str(tmp_path))
    paths.data_dir.cache_clear()
    k32 = ctypes.WinDLL("kernel32")
    k32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CreateEventW.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    inst = SingleInstance(name=f"ImageFinderTestLeft_{os.getpid()}")
    left = k32.CreateEventW(None, False, True, inst.quit_event_name())  # đang bật sẵn
    quits = threading.Event()
    try:
        inst.listen(lambda: None, on_quit=lambda: (quits.set() or True))
        assert not quits.wait(0.8)
        assert inst.signal_quit_event() and quits.wait(1.5)  # lệnh mới vẫn nhận
    finally:
        inst.release()
        k32.CloseHandle(left)
        paths.data_dir.cache_clear()


def test_quit_before_the_window_exists_does_not_open_a_dead_window(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace

    from imagefinder import desktop

    ctrls = []

    class Ctrl(desktop.DesktopController):
        def __init__(self, cfg):
            super().__init__(cfg)
            ctrls.append(self)

    def create_window(*_a, **_kw):
        ctrls[0].quit_app()  # lệnh thoát tới đúng lúc cửa sổ chưa được gán
        return SimpleNamespace()

    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace(
        create_window=create_window, start=lambda *_a, **_kw: pytest.fail("đã mở cửa sổ sau khi thoát")))
    monkeypatch.setattr(desktop, "DesktopController", Ctrl)
    monkeypatch.setattr(desktop, "Config", lambda: Config(tmp_path / "cfg.ini"))
    monkeypatch.setattr(desktop, "SingleInstance", lambda: SimpleNamespace(
        acquire=lambda: True, listen=lambda *_a, **_kw: None, release=lambda: None))
    monkeypatch.setattr(desktop, "TrayController", lambda **_kw: SimpleNamespace(available=False, stop=lambda: None))
    monkeypatch.setattr(desktop, "create_app", lambda **_kw: SimpleNamespace(
        state=SimpleNamespace(app_state=SimpleNamespace(shutdown=lambda: None))))
    server = SimpleNamespace(should_exit=False)
    monkeypatch.setattr(desktop, "start_uvicorn_background", lambda *_a: (server, None))
    monkeypatch.setattr(desktop, "_startup_background", lambda *_a: None)
    for name in ("_set_windows_app_id", "_enable_dpi_awareness"):
        monkeypatch.setattr(desktop, name, lambda: None)
    monkeypatch.setattr(desktop, "_find_edge_or_chrome", lambda: pytest.fail("đã chuyển sang trình duyệt"))
    assert desktop.main([]) == 0
    assert server.should_exit
