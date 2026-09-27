"""Kiểm tra logic khởi động cùng Windows bằng winreg giả lập (chạy được trên mọi OS)."""

import types

import pytest

from imagefinder import autostart


class FakeWinreg(types.SimpleNamespace):
    HKEY_CURRENT_USER = "HKCU"
    KEY_SET_VALUE = 2
    REG_SZ = 1
    REG_BINARY = 3

    def __init__(self):
        super().__init__()
        self.store = {}

    class _Key:
        def __init__(self, reg, path, create=False):
            if not create and path not in reg.store:
                raise FileNotFoundError(path)
            self.values = reg.store.setdefault(path, {})

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def OpenKey(self, root, path, reserved=0, access=0):
        return self._Key(self, path)

    def CreateKeyEx(self, root, path, reserved=0, access=0):
        return self._Key(self, path, create=True)

    def QueryValueEx(self, key, name):
        if name not in key.values:
            raise FileNotFoundError(name)
        return key.values[name], 1

    def SetValueEx(self, key, name, reserved, typ, value):
        key.values[name] = value

    def DeleteValue(self, key, name):
        if name not in key.values:
            raise FileNotFoundError(name)
        del key.values[name]


@pytest.fixture
def reg(monkeypatch, tmp_path):
    fake = FakeWinreg()
    monkeypatch.setattr(autostart, "_winreg", lambda: fake)
    monkeypatch.setattr(autostart, "_is_windows", lambda: True)
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setattr(autostart, "launch_command", lambda: [r"C:\Apps\ImageFinder\ImageFinder.exe", "--autostart"])
    monkeypatch.setattr(autostart.paths, "app_dir", lambda: r"C:\Apps\ImageFinder")
    return fake


def test_enable_disable_roundtrip(reg):
    assert not autostart.status().enabled
    st = autostart.enable()
    assert st.enabled and st.effective and st.method == "registry"
    assert reg.store[autostart.RUN_KEY]["ImageFinder"].endswith("--autostart")
    st = autostart.disable()
    assert not st.enabled
    assert "ImageFinder" not in reg.store[autostart.RUN_KEY]


def test_disabled_in_task_manager_is_detected_and_cleared(reg):
    autostart.enable()
    reg.store.setdefault(autostart.APPROVED_KEY, {})["ImageFinder"] = bytes([3] + [0] * 11)
    st = autostart.status()
    assert st.enabled and st.disabled_by_user and not st.effective
    st = autostart.enable()
    assert st.effective
    assert "ImageFinder" not in reg.store[autostart.APPROVED_KEY]


def test_is_autostart_launch():
    assert autostart.is_autostart_launch(["--autostart"])
    assert not autostart.is_autostart_launch(["index"])
