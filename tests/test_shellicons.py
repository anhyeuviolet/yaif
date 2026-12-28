"""Icon Windows theo đuôi tệp: máy build nào cũng có icon thư mục và .txt, còn đuôi lạ thì phải ra None."""

import base64
import ctypes
import io
import os
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from imagefinder import server, shellicons
from imagefinder.config import Config

win_only = pytest.mark.skipif(os.name != "nt", reason="Windows")
WEB = Path(shellicons.__file__).parent / "web"


@win_only
def test_known_and_unknown():
    got = shellicons.icons([shellicons.FOLDER, "exe", "duoikhongaico"])
    assert got["duoikhongaico"] is None
    for k in (shellicons.FOLDER, "exe"):
        im = Image.open(io.BytesIO(got[k]))
        assert im.mode == "RGBA" and im.width >= 32
        assert im.getextrema()[3] == (0, 255)  # nền trong suốt, có phần đặc
    assert got[shellicons.FOLDER] != got["exe"]


def test_nearly_blank_page_counts_as_blank():
    blank = Image.new("RGBA", (48, 48), (250, 250, 250, 255))
    almost = blank.copy()
    almost.putpixel((3, 3), (240, 240, 240, 250))
    real = blank.copy()
    real.paste((30, 90, 200, 255), (10, 20, 38, 40))
    assert shellicons._is_blank(almost, blank) and shellicons._is_blank(Image.new("RGBA", (48, 48)), blank)
    assert not shellicons._is_blank(real, blank)


@win_only
def test_no_gdi_leak():
    count = lambda: ctypes.windll.user32.GetGuiResources(ctypes.c_void_p(-1), 0)
    shellicons.icons(["exe", "txt"])
    before = count()
    assert before > 0  # bộ đếm có hoạt động
    for _ in range(30):
        shellicons.icons(["exe", "txt", shellicons.FOLDER])
    assert count() - before < 10


def test_bad_keys_are_not_asked(monkeypatch):
    monkeypatch.setattr(shellicons, "_read", lambda keys: pytest.fail(f"đã hỏi {keys}"))
    bad = ["..\\a", "a/b", "", "x" * 17, "\\\\nas\\c.exe"]
    assert shellicons.icons(bad) == dict.fromkeys(bad)


def test_failure_gives_none(monkeypatch):
    def boom(keys):
        raise OSError("hỏng")

    monkeypatch.setattr(shellicons, "_read", boom)
    assert shellicons.icons(["exe"]) == {"exe": None}


def test_api(monkeypatch):
    monkeypatch.setattr(server, "shell_icons", lambda keys: {k: b"png" if k == "txt" else None for k in keys})
    app = server.create_app(cfg=Config())
    with TestClient(app) as c:
        r = c.post("/api/files/icons", json={"keys": ["txt", "la"]}).json()["icons"]
        assert r == {"txt": "data:image/png;base64," + base64.b64encode(b"png").decode(), "la": None}
        assert c.post("/api/files/icons", json={}).status_code == 400
    app.state.app_state.shutdown()


def test_page_loads_icons_before_files():
    order = re.findall(r'/static/(\w+)\.js', (WEB / "index.html").read_text(encoding="utf-8"))
    assert order == ["app", "icons", "files"]
