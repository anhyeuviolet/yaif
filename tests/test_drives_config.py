from imagefinder.config import Config
from imagefinder.drives import canonical_drive, condense_drives, drive_matches


def test_canonical_drive_forms():
    assert canonical_drive(r"C:\photos\a.jpg") == "C:"
    assert canonical_drive("d:/x/y.png") == "D:"
    assert canonical_drive(r"\\srv\share\dir\f.jpg") == r"\\srv\share"
    assert canonical_drive("//srv/share/dir/f.jpg") == r"\\srv\share"
    assert canonical_drive(r"\\srv") == r"\\srv"
    assert canonical_drive("smb://srv/share/x") == r"\\srv\share"
    assert canonical_drive("/mnt/nas/x/y") == "/mnt/nas"
    assert canonical_drive("") == ""


def test_condense_and_match():
    ds = condense_drives([r"\\srv", r"\\srv\share", "C:", "C:", ""])
    assert ds == ["C:", r"\\srv\share"]
    assert drive_matches(r"\\srv", {r"\\srv\share"})
    assert drive_matches(r"\\SRV\share", {r"\\srv"})
    assert not drive_matches("D:", {"C:"})


def test_config_roundtrip_and_legacy(tmp_path):
    p = tmp_path / "c.ini"
    p.write_text("[UI]\nport_range_start = 7999\nport_range_end = 9000\n[MIGRATION]\nx = 1\n"
                 "[SCAN]\nbatch_size = abc\ndevice = weird\n", encoding="utf-8")
    c = Config(p)
    assert c.port == 7999
    assert c.batch_size == 64  # giá trị hỏng -> mặc định
    assert c.device == "auto"
    assert not c.cp.has_section("MIGRATION")
    c.image_roots = ["D:\\a", "D:\\a", "E:\\b"]
    c.set_startup("start_minimized", False)
    c.add_recent_scan_path("X")
    c.add_recent_scan_path("Y")
    c.add_recent_scan_path("X")
    assert c.save()
    c2 = Config(p)
    assert c2.image_roots == ["D:\\a", "E:\\b"]
    assert c2.get_startup("start_minimized") is False
    assert c2.recent_scan_paths == ["X", "Y"]
    assert c2.index_directory.endswith("index")
