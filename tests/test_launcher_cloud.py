import pytest

pytest.importorskip("tkinter")

from imagefinder import cloud  # noqa: E402
from imagefinder.launcher import (cloud_account_of, nested_cloud_root, root_display,  # noqa: E402
                                  same_root)


def test_local_paths_unchanged():
    assert root_display(r"C:\Users\me\Pictures") == r"C:\Users\me\Pictures"
    assert root_display(r"\\nas\photos\2024") == r"\\nas\photos\2024"
    assert root_display("") == ""


def test_cloud_root_display():
    uri = cloud.root_uri("gdrive", "a@b.com", "FOLDER123", label="My Drive › Ảnh › 2024")
    assert uri.startswith("gdrive://a@b.com/FOLDER123#")
    assert root_display(uri) == "☁ Google Drive · a@b.com › My Drive › Ảnh › 2024"
    od = cloud.root_uri("onedrive", "x@outlook.com", "drv~item", label="OneDrive › Ảnh")
    assert root_display(od) == "☁ OneDrive · x@outlook.com › OneDrive › Ảnh"


def test_cloud_root_without_label_and_malformed():
    assert root_display("gdrive://a@b.com/ID9") == "☁ Google Drive · a@b.com › ID9"
    assert root_display("gdrive://") == "gdrive://"  # không parse được -> giữ nguyên


def test_account_and_same_root():
    uri = "onedrive://X@Outlook.com/d~i#OneDrive › Ảnh"
    assert cloud_account_of(uri) == ("onedrive", "x@outlook.com")
    assert cloud_account_of(r"C:\Ảnh") is None
    assert same_root("gdrive://a@b.com/ID#A", "gdrive://a@b.com/ID#B")
    assert not same_root("gdrive://a@b.com/ID", "gdrive://a@b.com/ID2")
    assert same_root(r"C:\x", r"C:\x")


def test_nested_cloud_root_warning():
    a = cloud.root_uri("gdrive", "a@b.com", "P", label="My Drive › Ảnh")
    child = cloud.root_uri("gdrive", "a@b.com", "C", label="My Drive › Ảnh › 2024")
    other = cloud.root_uri("gdrive", "x@y.com", "P", label="My Drive › Ảnh")
    sibling = cloud.root_uri("gdrive", "a@b.com", "S", label="My Drive › Ảnh 2")
    assert nested_cloud_root(child, [r"C:\x", other, a]) == (a, True)
    assert nested_cloud_root(a, [child]) == (child, False)
    assert nested_cloud_root(sibling, [a, child]) is None
    assert nested_cloud_root(child, [other]) is None
    assert nested_cloud_root(a, [a]) is None
    assert nested_cloud_root(r"C:\x", [a]) is None
