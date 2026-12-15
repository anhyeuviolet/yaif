"""Kiểm thử toàn diện v3.1 (V1 -> V12 trong PLAN_V3_1.md)."""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import time
from pathlib import Path

import faiss
import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from conftest import DIM, FakeDetector, FakeEmbedder, make_image
from imagefinder import doctor, netdrive, root_identity, shard_store
from imagefinder.config import Config
from imagefinder.indexer import Options, run_indexing
from imagefinder.search_app import GLOBAL_MODE, OBJECT_MODE, SearchEngine, build_query_views
from imagefinder.server import create_app


class CountingEmbedder(FakeEmbedder):
    """FakeEmbedder đếm số ảnh/tensor thực sự đi qua model."""

    def __init__(self):
        self.embed_calls = 0

    def embed_tensors(self, tensors):
        self.embed_calls += len(tensors)
        return super().embed_tensors(tensors)


class CenterCropEmbedder(FakeEmbedder):
    """Giả lập CLIP CenterCrop(square) + grid 4x4 màu để test Max-Sim trên ảnh 3:1."""

    def preprocess(self, img):
        w, h = img.size
        s = min(w, h)
        left = (w - s) // 2
        top = (h - s) // 2
        sq = img.crop((left, top, left + s, top + s)).resize((4, 4))
        a = np.asarray(sq, dtype="float32").reshape(-1)[:DIM] + 1.0
        return a / np.linalg.norm(a)


def _explorer_overwrite_copy(src: Path, dst: Path) -> None:
    """Mô phỏng thao tác copy đè Windows Explorer: ghi đè file trùng tên, giữ nguyên file khác tên."""
    for p in src.rglob("*"):
        if p.is_dir():
            continue
        rel = p.relative_to(src)
        if rel.parts and rel.parts[0] == "backups":
            continue
        out = dst / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, out)


# ---------------------------------------------------------------------------
# V1 & V2: Giao diện khung dán ảnh, Modal khoanh vùng & không ép crop YOLO
# ---------------------------------------------------------------------------
def test_v1_v2_ui_contracts_and_no_implicit_yolo_crop(tmp_path, fake_embedder):
    web_dir = Path(__file__).resolve().parent.parent / "imagefinder" / "web"
    css = (web_dir / "app.css").read_text(encoding="utf-8")
    html = (web_dir / "index.html").read_text(encoding="utf-8")
    js = (web_dir / "app.js").read_text(encoding="utf-8")

    # V1: .dropzone không co mất ảnh, #query-canvas không dùng object-fit: contain + width: 100%
    assert "flex-shrink: 0" in css
    assert ".dropzone.has-image" in css and "overflow: visible" in css
    m_canvas = re.search(r"#query-canvas\s*\{([^}]*)\}", css)
    assert m_canvas is not None
    canvas_rule = m_canvas.group(1)
    assert "object-fit" not in canvas_rule
    assert "width: auto" in canvas_rule and "height: auto" in canvas_rule
    assert 'class="query-canvas-stage"' in html
    assert 'id="modal-crop"' in html and 'id="crop-modal-canvas"' in html and 'id="btn-expand-crop"' in html

    # V2: Drag threshold đo bằng CSS px (clientX/clientY), vẽ/hit-test theo b.norm, gửi box_index=-1 khi bỏ chọn
    assert "Math.abs(e.clientX - curOp.downClientX)" in js
    assert "dCssX >= 8 && dCssY >= 8" in js
    assert "normBoxOf(b)" in js and "b.norm" in js
    assert 'state.selectedBoxIndex !== null ? String(state.selectedBoxIndex) : "-1"' in js

    # Backend không tự cắt YOLO khi box_index=-1 ở chế độ Theo vật thể
    lib = tmp_path / "lib"
    p_non_sq = lib / "wide.png"
    im = Image.new("RGB", (1600, 900), (20, 40, 200))
    # Nửa trái màu đỏ (FakeDetector cắt đúng nửa trái -> nếu bị ép cắt sẽ lệch hoàn toàn màu tổng thể!)
    ImageDraw.Draw(im).rectangle([0, 0, 799, 899], fill=(230, 20, 20))
    lib.mkdir(parents=True, exist_ok=True)
    im.save(p_non_sq)

    out = tmp_path / "idx"
    # Index 1 object giả chiếm cả ảnh để kiểm chứng query không bị FakeDetector cắt nửa trái
    class FullBoxDetector:
        def detect(self, images):
            return [[(0, 0, im.size[0], im.size[1], "sofa", 0.95)] for im in images]

    run_indexing([str(lib)], out, Options(mode="both", batch_size=2), fake_embedder, lambda: FullBoxDetector(), log=lambda m: None)

    cfg = Config(tmp_path / "cfg.ini")
    cfg.index_directory = str(out)
    eng = SearchEngine(out, "cpu", log=lambda m: None)
    eng.embedder = fake_embedder
    eng.detector = FakeDetector()  # FakeDetector chỉ cắt nửa trái (đỏ) nếu bị gọi!

    app = create_app(cfg=cfg, index_dir=out, engine=eng)
    client = TestClient(app)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    res = client.post(
        "/api/search",
        files={"image": ("wide.png", buf.getvalue(), "image/png")},
        data={"mode": OBJECT_MODE, "topk": "5", "box_index": "-1"},
    )
    assert res.status_code == 200
    hits = res.json()["hits"]
    assert hits and hits[0]["score"] >= 0.99


# ---------------------------------------------------------------------------
# V3: Kéo thả ảnh gốc không vuông đạt >= 0.99 ở cả Toàn ảnh và Theo vật thể
# ---------------------------------------------------------------------------
def test_v3_nonsquare_exact_match_high_score(tmp_path, fake_embedder):
    lib = tmp_path / "lib"
    lib.mkdir()
    p_wide = lib / "w1600.jpg"
    p_tall = lib / "t900.jpg"
    make_image(p_wide, (180, 50, 30), size=(1600, 900))
    make_image(p_tall, (30, 170, 80), size=(900, 1600))

    class FullBoxDetector:
        def detect(self, images):
            return [[(0, 0, im.size[0], im.size[1], "chair", 0.9)] for im in images]

    out = tmp_path / "idx"
    run_indexing([str(lib)], out, Options(mode="both", batch_size=4), fake_embedder, lambda: FullBoxDetector(), log=lambda m: None)

    eng = SearchEngine(out, "cpu", log=lambda m: None)
    eng.embedder = fake_embedder
    eng.detector = FakeDetector()

    for p in (p_wide, p_tall):
        q = Image.open(p)
        for mode in (GLOBAL_MODE, OBJECT_MODE):
            hits, _ = eng.search(q, "", mode, eng.drives, 5, False, 4, box_index=-1)
            assert hits[0].path == str(p)
            assert hits[0].score >= 0.99


# ---------------------------------------------------------------------------
# V4: Multi-Window Max-Sim cứu điểm cho ảnh 3:1 & vùng khoanh chữ nhật dài
# ---------------------------------------------------------------------------
def test_v4_multi_window_max_sim_for_wide_and_crop():
    wide = Image.new("RGB", (1800, 600), (110, 110, 110))
    # Đặc trưng nổi bật nằm ở 1/3 bên trái (ngoài vùng CenterCrop 600x600 ở giữa [600..1200])
    ImageDraw.Draw(wide).rectangle([0, 0, 599, 599], fill=(240, 20, 20))

    views_full = build_query_views(wide)
    assert 3 <= len(views_full) <= 5
    views_crop = build_query_views(wide, crop_px=(0, 0, 1800, 600))
    assert 3 <= len(views_crop) <= 5

    emb = CenterCropEmbedder()
    # Ảnh đích trong index là chính phần bên trái (đỏ 600x600)
    target_left = wide.crop((0, 0, 600, 600))
    idx = faiss.IndexFlatIP(DIM)
    idx.add(emb.embed_images([target_left]))

    single_q = emb.embed_images([wide])[0]
    single_score = float(idx.search(single_q[None, :], 1)[0][0][0])

    multi_q = emb.embed_images(views_crop)
    multi_scores = idx.search(multi_q, 1)[0]
    best_multi = float(np.max(multi_scores))

    assert best_multi >= single_score
    assert best_multi >= 0.99
    assert best_multi > single_score + 0.05


# ---------------------------------------------------------------------------
# V5: Hybrid Search khi khoanh chi tiết nhỏ ở tab Toàn ảnh
# ---------------------------------------------------------------------------
def test_v5_hybrid_region_search_from_global_mode(tmp_path, fake_embedder):
    lib = tmp_path / "room_lib"
    lib.mkdir()
    room = Image.new("RGB", (800, 800), (120, 120, 125))
    # Vật thể nhỏ ở góc trên trái (~4% diện tích)
    ImageDraw.Draw(room).rectangle([20, 20, 180, 180], fill=(245, 30, 30))
    p_room = lib / "room.png"
    room.save(p_room)

    other = Image.new("RGB", (800, 800), (120, 120, 125))
    p_other = lib / "empty_room.png"
    other.save(p_other)

    class CornerDetector:
        def detect(self, images):
            out = []
            for _im in images:
                out.append([(20, 20, 180, 180, "lamp", 0.92)])
            return out

    out = tmp_path / "idx"
    run_indexing([str(lib)], out, Options(mode="both", min_box_ratio=0.01), fake_embedder, lambda: CornerDetector(), log=lambda m: None)

    eng = SearchEngine(out, "cpu", log=lambda m: None)
    eng.embedder = fake_embedder
    eng.detector = CornerDetector()

    # Đang đứng ở GLOBAL_MODE, khoanh đúng góc [0.025, 0.025, 0.225, 0.225]
    hits, _ = eng.search(
        room, "", GLOBAL_MODE, eng.drives, 5, False, 4,
        crop_box=[0.025, 0.025, 0.225, 0.225],
    )
    assert hits and hits[0].path == str(p_room)
    assert hits[0].box == [20, 20, 180, 180]
    assert hits[0].score >= 0.99


# ---------------------------------------------------------------------------
# V6: Kịch bản cốt lõi Máy A ([Path 1, Path 2]) <-> Máy B ([Path 1, Path 3])
# ---------------------------------------------------------------------------
def test_v6_two_machines_explorer_copy_round_trip(tmp_path, monkeypatch):
    path1 = tmp_path / "shared_path1"
    path2 = tmp_path / "onlyA_path2"
    path3 = tmp_path / "onlyB_path3"
    idx_a = tmp_path / "index_A"
    idx_b = tmp_path / "index_B"

    # Tạo 10 ảnh chung ở Path1, 5 ảnh ở Path2, 6 ảnh ở Path3
    p1_files = [make_image(path1 / f"s{i}.jpg", (i * 20, 50, 150)) for i in range(10)]
    p2_files = [make_image(path2 / f"a{i}.jpg", (200, i * 30, 40)) for i in range(5)]
    p3_files = [make_image(path3 / f"b{i}.jpg", (40, 200, i * 30)) for i in range(6)]

    # 1. Máy A index Path1 (10) + Path2 (5)
    monkeypatch.setenv("IMAGEFINDER_MACHINE_ID", "PC-A-1111")
    emb_a = CountingEmbedder()
    run_indexing([str(path1), str(path2)], idx_a, Options(mode="both", batch_size=4), emb_a, lambda: FakeDetector(), log=lambda m: None)
    assert emb_a.embed_calls == 30  # 15 global + 15 objects

    # 2. Máy B độc lập thêm 4 ảnh mới vào Path1 + index Path1 (14) + Path3 (6)
    for j in range(10, 14):
        p1_files.append(make_image(path1 / f"s{j}.jpg", (10, j * 15, 220)))
    monkeypatch.setenv("IMAGEFINDER_MACHINE_ID", "PC-B-2222")
    emb_b = CountingEmbedder()
    run_indexing([str(path1), str(path3)], idx_b, Options(mode="both", batch_size=4), emb_b, lambda: FakeDetector(), log=lambda m: None)
    assert emb_b.embed_calls == 40  # 20 global + 20 objects

    # 3. Copy đè kiểu Windows Explorer từ index_A sang index_B
    _explorer_overwrite_copy(idx_a, idx_b)

    # 4. Máy B chạy cập nhật index lại -> embed_calls == 0!
    emb_b2 = CountingEmbedder()
    st_b = run_indexing([str(path1), str(path3)], idx_b, Options(mode="both", batch_size=4), emb_b2, lambda: FakeDetector(), log=lambda m: None)
    assert emb_b2.embed_calls == 0
    assert st_b["global_added"] == 0 and st_b["objects_added"] == 0

    eng_b = SearchEngine(idx_b, "cpu", log=lambda m: None)
    eng_b.embedder = CountingEmbedder()
    hits_p1, _ = eng_b.search(Image.open(p1_files[0]), "", GLOBAL_MODE, eng_b.drives, 50, False, 4, folder_prefix=str(path1))
    assert len({h.path for h in hits_p1}) == 14
    hits_p3, _ = eng_b.search(Image.open(p3_files[0]), "", GLOBAL_MODE, eng_b.drives, 50, False, 4, folder_prefix=str(path3))
    assert len({h.path for h in hits_p3}) == 6

    # 5. Trên Máy B: thêm 2 ảnh, xoá 1 ảnh, sửa 1 ảnh trong Path1 -> chạy cập nhật (chỉ tính 3 ảnh) + doctor repair --prune-missing
    make_image(path1 / "s_new1.jpg", (5, 250, 5))
    make_image(path1 / "s_new2.jpg", (250, 5, 250))
    os.remove(p1_files[0])
    make_image(p1_files[1], (0, 0, 0))
    future_t = time.time() + 20
    os.utime(p1_files[1], (future_t, future_t))

    emb_b3 = CountingEmbedder()
    run_indexing([str(path1), str(path3)], idx_b, Options(mode="both", batch_size=4), emb_b3, lambda: FakeDetector(), log=lambda m: None)
    assert emb_b3.embed_calls == 6  # 3 ảnh x (global + 1 object)
    doctor.repair(idx_b, prune_missing=True)

    # 6. Copy đè ngược lại từ index_B về index_A
    _explorer_overwrite_copy(idx_b, idx_a)

    # 7. Kiểm tra trên Máy A: Path2 nguyên vẹn (5 ảnh), Path1 có đủ 15 ảnh hiện hành, Shard 3 vẫn còn trên đĩa A
    monkeypatch.setenv("IMAGEFINDER_MACHINE_ID", "PC-A-1111")
    eng_a = SearchEngine(idx_a, "cpu", log=lambda m: None)
    eng_a.embedder = CountingEmbedder()

    hits_a_p2, _ = eng_a.search(Image.open(p2_files[0]), "", GLOBAL_MODE, eng_a.drives, 50, False, 4, folder_prefix=str(path2))
    assert len(hits_a_p2) == 5

    hits_a_p1, _ = eng_a.search(Image.open(p1_files[1]), "", GLOBAL_MODE, eng_a.drives, 50, False, 4, folder_prefix=str(path1))
    p1_paths_a = {h.path for h in hits_a_p1}
    assert len(p1_paths_a) == 15
    assert str(p1_files[0]) not in p1_paths_a
    assert str(path1 / "s_new1.jpg") in p1_paths_a
    assert str(path1 / "s_new2.jpg") in p1_paths_a
    # Vector của ảnh đã sửa khớp màu đen mới
    top_edited, _ = eng_a.search(Image.open(p1_files[1]), "", GLOBAL_MODE, eng_a.drives, 1, False, 4, folder_prefix=str(path1))
    assert top_edited[0].path == str(p1_files[1]) and top_edited[0].score >= 0.99

    assert len(shard_store.shard_dirs(idx_a)) == 3  # Đủ shard 1, 2, 3 trên đĩa A


# ---------------------------------------------------------------------------
# V7: Nhận diện kép Chữ cái ổ (Z:\) <-> Đường dẫn UNC IP (\\192.168.1.50\...)
# ---------------------------------------------------------------------------
def test_v7_nas_drive_letter_and_unc_ip_unified(tmp_path, monkeypatch):
    real_share = tmp_path / "nas_share" / "Design"
    sub = real_share / "d10"
    img_p = make_image(sub / "chair.jpg", (210, 120, 40))

    unc_design = r"\\192.168.1.50\Share\Design"
    z_design = r"Z:\Design"
    y_design = r"Y:\Design"

    rid_a = root_identity.inspect_path(
        z_design,
        mapped=[("Z:", r"\\192.168.1.50\Share")],
        to_unc_fn=lambda p: unc_design if p.upper().startswith("Z:") else None,
    )
    rid_b = root_identity.inspect_path(
        unc_design,
        mapped=[("Y:", r"\\192.168.1.50\Share")],
        to_unc_fn=lambda _p: None,
    )
    assert rid_a.shard_id == rid_b.shard_id
    assert rid_a.canonical_uri == rid_b.canonical_uri == "smb://192.168.1.50/share/design"
    assert rid_a.drive_letter == "Z:" and rid_b.drive_letter == "Y:"
    assert "Z:" in rid_a.display_label and "192.168.1.50" in rid_a.display_label

    # Kiểm chứng folder_prefix quy đổi cả 2 chiều Z:\d10 <-> \\192.168.1.50\Share\d10
    variants = root_identity.expand_folder_query_variants(
        r"Z:\Design\d10",
        [("Z:", r"\\192.168.1.50\Share")],
    )
    assert r"z:\design\d10" in variants
    assert r"\\192.168.1.50\share\design\d10" in variants

    # Tạo shard giả lập từ PC-A (qua Z:\Design), copy sang PC-B (dùng \\192.168.1.50\Share\Design trỏ tới real_share)
    idx_a = tmp_path / "idx_a"
    monkeypatch.setenv("IMAGEFINDER_MACHINE_ID", "PC-A-NAS")
    sd_a = shard_store.match_or_create_shard(idx_a, rid_a, model="ViT-B-32", pretrained="laion2b_s34b_b79k", active=True)
    emb = CountingEmbedder()
    vec = emb.embed_images([Image.open(img_p)])
    shard_store.commit_segment(
        sd_a / "global", "global", "PC-A-NAS", vec,
        [{"rel_path": r"d10\chair.jpg", "path": r"Z:\Design\d10\chair.jpg", "drive": r"\\192.168.1.50\Share", "phash": "", "mtime": int(img_p.stat().st_mtime), "size": img_p.stat().st_size}],
    )

    # Trên PC-B: match_or_create_shard khớp đúng shard của A và không cần embed lại khi kiểm tra shard
    monkeypatch.setenv("IMAGEFINDER_MACHINE_ID", "PC-B-NAS")
    sd_b = shard_store.match_or_create_shard(idx_a, rid_b, model="ViT-B-32", pretrained="laion2b_s34b_b79k", active=True)
    assert sd_b == sd_a
    # Chỉnh binding của B về thư mục thật trên test runner để chứng minh load + filter Z:\Design\d10 hoạt động trên path UNC/local
    monkeypatch.setattr(netdrive, "mapped_drives", lambda: [("Z:", str(tmp_path / "nas_share"))])
    # Kiểm chứng resolve_shard_root trả về đúng path cho A (Z:\Design) và cho B (UNC)
    monkeypatch.setenv("IMAGEFINDER_MACHINE_ID", "PC-A-NAS")
    assert shard_store.resolve_shard_root(sd_a, machine_id="PC-A-NAS", mapped=[("Z:", r"\\192.168.1.50\Share")])["resolved_root"] == z_design
    monkeypatch.setenv("IMAGEFINDER_MACHINE_ID", "PC-B-NAS")
    assert shard_store.resolve_shard_root(sd_a, machine_id="PC-B-NAS", mapped=[("Y:", r"\\192.168.1.50\Share")])["resolved_root"] == unc_design


# ---------------------------------------------------------------------------
# V8: Ổ cứng rời đổi chữ cái E:\ -> F:\ & Cách ly 2 ổ D:\ khác vol_serial
# ---------------------------------------------------------------------------
def test_v8_removable_drive_reletter_and_local_d_drive_isolation(tmp_path, monkeypatch):
    # 1. Ổ rời đổi chữ cái: E:\Archive -> F:\Archive cùng vol_serial CAFE1234
    ext_dir = tmp_path / "ext_drive" / "Archive"
    img_ext = make_image(ext_dir / "photo.jpg", (50, 220, 90))

    rid_e = root_identity.inspect_path(
        r"E:\Archive",
        mapped=[],
        vol_info_fn=lambda _p: ("CAFE1234", "PORTABLE", 2),
        to_unc_fn=lambda _p: None,
    )
    rid_f = root_identity.inspect_path(
        r"F:\Archive",
        mapped=[],
        vol_info_fn=lambda _p: ("CAFE1234", "PORTABLE", 2),
        to_unc_fn=lambda _p: None,
    )
    assert rid_e.vol_serial == "CAFE1234" and rid_f.vol_serial == "CAFE1234"

    idx = tmp_path / "idx_ext"
    monkeypatch.setenv("IMAGEFINDER_MACHINE_ID", "PC-A")
    sd = shard_store.match_or_create_shard(idx, rid_e, model="ViT-B-32", pretrained="laion2b_s34b_b79k", active=True)
    emb = FakeEmbedder()
    shard_store.commit_segment(
        sd / "global", "global", "PC-A", emb.embed_images([Image.open(img_ext)]),
        [{"rel_path": "photo.jpg", "path": r"E:\Archive\photo.jpg", "drive": "E:", "phash": "", "mtime": int(img_ext.stat().st_mtime), "size": img_ext.stat().st_size}],
    )
    # Khi cắm sang máy B thành F:\Archive (cùng serial CAFE1234) -> tự khớp cùng shard & tự suy ra F:\Archive!
    monkeypatch.setenv("IMAGEFINDER_MACHINE_ID", "PC-B")
    sd_matched = shard_store.match_or_create_shard(idx, rid_f, model="ViT-B-32", pretrained="laion2b_s34b_b79k", active=True)
    assert sd_matched == sd
    res_f = shard_store.resolve_shard_root(sd, machine_id="PC-B", local_volumes={"CAFE1234": ("F:", "PORTABLE", 2)})
    assert res_f["resolved_root"] == r"F:\Archive"

    # 2. Hai ổ cứng nội bộ cùng mang chữ cái D:\ nhưng khác vol_serial (11111111 vs 22222222)
    idx_iso = tmp_path / "idx_iso"
    rid_da = root_identity.inspect_path(r"D:\\", mapped=[], vol_info_fn=lambda _p: ("11111111", "DISK_A", 3), to_unc_fn=lambda _p: None)
    rid_db = root_identity.inspect_path(r"D:\\", mapped=[], vol_info_fn=lambda _p: ("22222222", "DISK_B", 3), to_unc_fn=lambda _p: None)
    assert rid_da.shard_id != rid_db.shard_id

    monkeypatch.setenv("IMAGEFINDER_MACHINE_ID", "PC-A")
    sd_da = shard_store.match_or_create_shard(idx_iso, rid_da, model="ViT-B-32", pretrained="laion2b_s34b_b79k", active=True)
    shard_store.commit_segment(
        sd_da / "global", "global", "PC-A", emb.embed_images([Image.open(img_ext)]),
        [{"rel_path": "private_a.jpg", "path": r"D:\private_a.jpg", "drive": "D:", "phash": "", "mtime": 100, "size": 200}],
    )

    monkeypatch.setenv("IMAGEFINDER_MACHINE_ID", "PC-B")
    sd_db = shard_store.match_or_create_shard(idx_iso, rid_db, model="ViT-B-32", pretrained="laion2b_s34b_b79k", active=True)
    assert sd_db != sd_da

    # Chạy repair --prune-missing trên PC-B (kể cả khi D:\ của B tồn tại trên đĩa!) -> bảo toàn 100% shard D:\ của A!
    monkeypatch.setattr(shard_store, "list_local_volumes", lambda: {"22222222": ("D:", "DISK_B", 3)})
    monkeypatch.setattr(root_identity, "win_volume_info", lambda _p: ("22222222", "DISK_B", 3))
    doctor.repair(idx_iso, prune_missing=True)
    assert len(shard_store.load_shard_mode(sd_da, "global").records) == 1


# ---------------------------------------------------------------------------
# V9: Tái sử dụng vector giữa cấp Cha (share/ổ đĩa) và cấp Con (thư mục con)
# ---------------------------------------------------------------------------
def test_v9_parent_child_vector_reuse_and_no_duplicates(tmp_path, monkeypatch):
    parent = tmp_path / "share_root"
    sub = parent / "Sub"
    other = parent / "Other"
    sub_imgs = [make_image(sub / f"c{i}.jpg", (i * 25, 100, 200)) for i in range(8)]
    make_image(other / "o1.jpg", (220, 20, 20))
    make_image(other / "o2.jpg", (20, 220, 20))

    idx = tmp_path / "idx_v9"
    monkeypatch.setenv("IMAGEFINDER_MACHINE_ID", "PC-A")
    emb_a = CountingEmbedder()
    run_indexing([str(parent)], idx, Options(mode="both", batch_size=4), emb_a, lambda: FakeDetector(), log=lambda m: None)
    assert emb_a.embed_calls == 20

    # PC-B chỉ cấu hình thư mục con Sub vào cùng thư mục index -> tái sử dụng 100% vector, embed_calls == 0!
    monkeypatch.setenv("IMAGEFINDER_MACHINE_ID", "PC-B")
    emb_b = CountingEmbedder()
    st = run_indexing([str(sub)], idx, Options(mode="both", batch_size=4), emb_b, lambda: FakeDetector(), log=lambda m: None)
    assert emb_b.embed_calls == 0
    assert st["global_added"] == 8 and st["objects_added"] == 8

    # Tìm kiếm không xuất hiện kết quả trùng lặp giữa shard cha và shard con
    eng = SearchEngine(idx, "cpu", log=lambda m: None)
    eng.embedder = CountingEmbedder()
    hits, _ = eng.search(Image.open(sub_imgs[0]), "", GLOBAL_MODE, eng.drives, 50, False, 4)
    paths_ = [h.path for h in hits]
    assert len(paths_) == len(set(paths_)) == 10


# ---------------------------------------------------------------------------
# V10: Compaction & Chống hồi sinh Segment cũ (superseded CRDT)
# ---------------------------------------------------------------------------
def test_v10_compaction_superseded_prevents_resurrection(tmp_path, monkeypatch):
    lib = tmp_path / "lib"
    imgs = [make_image(lib / f"p{i}.jpg", (i * 22, 60, 180)) for i in range(10)]
    out = tmp_path / "idx"
    monkeypatch.setenv("IMAGEFINDER_MACHINE_ID", "PC-A")
    emb = CountingEmbedder()

    # Commit 10 lần tách lẻ từng segment để tạo > 8 segment
    rid = root_identity.inspect_path(str(lib))
    sd = shard_store.match_or_create_shard(out, rid, model="ViT-B-32", pretrained="laion2b_s34b_b79k", machine_id="PC-A", active=True)
    for i, p in enumerate(imgs):
        v = emb.embed_images([Image.open(p)])
        shard_store.commit_segment(
            sd / "global", "global", "PC-A", v,
            [{"rel_path": p.name, "path": str(p), "drive": rid.drive_letter or "C:", "phash": "", "mtime": int(p.stat().st_mtime), "size": p.stat().st_size}],
        )
    # Lưu lại bản sao của seg_PC-A_000001 trước khi compact
    stale_backup = tmp_path / "stale_seg1"
    stale_backup.mkdir()
    for ext in (".faiss", ".jsonl", ".meta.json"):
        shutil.copy2(sd / "global" / f"seg_PC-A_000001{ext}", stale_backup / f"seg_PC-A_000001{ext}")

    # Xoá ảnh p0 rồi compact
    os.remove(imgs[0])
    shard_store.update_tombstones(sd / "global", "PC-A", {"p0.jpg": int(time.time()) + 10})
    new_sid = shard_store.compact_machine_segments(sd, "global", "PC-A", force=True)
    assert new_sid is not None
    assert not (sd / "global" / "seg_PC-A_000001.meta.json").exists()

    # Copy nhầm seg_PC-A_000001 cũ quay lại thư mục shard
    for f in stale_backup.iterdir():
        shutil.copy2(f, sd / "global" / f.name)

    # SearchEngine & load_shard_mode bỏ qua hoàn toàn 000001, không nhân đôi, không hồi sinh p0
    loaded = shard_store.load_shard_mode(sd, "global", cleanup_superseded=False)
    assert len(loaded.records) == 9
    assert all(r["rel_path"] != "p0.jpg" for r in loaded.records)

    # Khi mở ở chế độ cleanup_superseded=True, file 000001 cũ bị dọn sạch
    loaded_clean = shard_store.load_shard_mode(sd, "global", cleanup_superseded=True)
    assert len(loaded_clean.records) == 9
    assert not (sd / "global" / "seg_PC-A_000001.meta.json").exists()


# ---------------------------------------------------------------------------
# V11: Auto-migration v2 -> v3 không mất vector, không chạy lại AI
# ---------------------------------------------------------------------------
def test_v11_auto_migrate_v2_to_v3_preserves_vectors(tmp_path):
    lib = tmp_path / "v2_lib"
    files = [make_image(lib / f"img{i}.jpg", (i * 40, 80, 160)) for i in range(4)]
    out = tmp_path / "idx_v2"
    g = out / "global"
    o = out / "objects"
    g.mkdir(parents=True)
    o.mkdir(parents=True)

    emb = CountingEmbedder()
    vecs = emb.embed_images([Image.open(f) for f in files])
    g_idx = faiss.IndexFlatIP(DIM)
    g_idx.add(vecs)
    faiss.write_index(g_idx, str(g / "index.faiss"))
    (g / "paths.jsonl").write_text(
        "".join(json.dumps({"path": str(f), "drive": root_identity.inspect_path(str(lib)).drive_letter or "C:", "mtime": int(f.stat().st_mtime), "size": f.stat().st_size, "phash": f"{i:016x}"}) + "\n" for i, f in enumerate(files)),
        encoding="utf-8",
    )
    (g / "meta.json").write_text(json.dumps({"model": "ViT-B-32", "pretrained": "laion2b_s34b_b79k", "version": 2, "dim": DIM}), encoding="utf-8")

    o_idx = faiss.IndexFlatIP(DIM)
    o_idx.add(vecs[:2])
    faiss.write_index(o_idx, str(o / "index.faiss"))
    (o / "objects.jsonl").write_text(
        "".join(json.dumps({"path": str(f), "box": [0, 0, 32, 48], "wh": [64, 48], "label": "thing", "conf": 0.9, "drive": "C:", "mtime": int(f.stat().st_mtime), "size": f.stat().st_size}) + "\n" for f in files[:2]),
        encoding="utf-8",
    )
    (o / "processed.jsonl").write_text(
        "".join(json.dumps({"path": str(f), "mtime": int(f.stat().st_mtime), "size": f.stat().st_size, "n": 1 if i < 2 else 0}) + "\n" for i, f in enumerate(files)),
        encoding="utf-8",
    )
    (o / "meta.json").write_text(json.dumps({"model": "ViT-B-32", "pretrained": "laion2b_s34b_b79k", "version": 2, "dim": DIM}), encoding="utf-8")

    emb_after = CountingEmbedder()
    st = run_indexing([str(lib)], out, Options(mode="both", batch_size=4), emb_after, lambda: FakeDetector(), log=lambda m: None)
    assert emb_after.embed_calls == 0
    assert st["global_added"] == 0 and st["objects_added"] == 0
    assert shard_store.is_v3_index(out)
    assert list((out / "backups").glob("v2_*"))
    assert not g.exists() and not o.exists()

    mg_idx, mg_recs, _, _ = shard_store.load_merged_v3_mode(out, "global")
    assert mg_idx.ntotal == 4 and len(mg_recs) == 4
    assert np.allclose(mg_idx.reconstruct_n(0, 4), vecs, atol=1e-6)


# ---------------------------------------------------------------------------
# V12: doctor merge --two-way, API /api/index/merge/*, /api/shards/bind & chặn lệch model
# ---------------------------------------------------------------------------
def test_v12_merge_two_way_endpoints_and_model_mismatch(tmp_path, monkeypatch):
    lib_a = tmp_path / "libA"
    lib_b = tmp_path / "libB"
    make_image(lib_a / "a1.jpg", (200, 10, 10))
    make_image(lib_b / "b1.jpg", (10, 200, 10))

    idx_a = tmp_path / "idxA"
    idx_b = tmp_path / "idxB"

    monkeypatch.setenv("IMAGEFINDER_MACHINE_ID", "PC-A")
    run_indexing([str(lib_a)], idx_a, Options(mode="global", model="ViT-B-32", pretrained="laion2b_s34b_b79k"), FakeEmbedder(), log=lambda m: None)

    monkeypatch.setenv("IMAGEFINDER_MACHINE_ID", "PC-B")
    run_indexing([str(lib_b)], idx_b, Options(mode="global", model="ViT-B-32", pretrained="laion2b_s34b_b79k"), FakeEmbedder(), log=lambda m: None)

    # Preview + 2-way merge qua FastAPI
    cfg = Config(tmp_path / "cfg.ini")
    cfg.index_directory = str(idx_a)
    cfg.save()
    app = create_app(cfg=cfg, index_dir=idx_a)
    client = TestClient(app)

    prev = client.post("/api/index/merge/preview", json={"other_dir": str(idx_b)})
    assert prev.status_code == 200
    assert prev.json()["compatible"] is True
    assert prev.json()["new_vectors_in"] == 1 and prev.json()["new_vectors_out"] == 1

    run_m = client.post("/api/index/merge/run", json={"other_dir": str(idx_b), "two_way": True})
    assert run_m.status_code == 200
    assert run_m.json()["segments_copied_in"] == 1 and run_m.json()["segments_copied_out"] == 1

    # Cả idxA và idxB đều có đủ 2 shard (a1 + b1)
    assert len(shard_store.load_merged_v3_mode(idx_a, "global")[1]) == 2
    assert len(shard_store.load_merged_v3_mode(idx_b, "global")[1]) == 2

    # Kiểm tra /api/shards/bind cho shard của B trên máy B
    b_shard = [s for s in client.get("/api/state").json()["engine"]["shards"] if "libb" in s["shard_id"].lower()][0]
    bind_res = client.post("/api/shards/bind", json={"shard_id": b_shard["shard_id"], "local_root": str(lib_b), "add_to_roots": True})
    assert bind_res.status_code == 200 and bind_res.json()["resolved_root"] == str(lib_b)

    # Chặn gộp model khác loại (ViT-B-32 vs ViT-B-32-SigLIP2-256)
    idx_siglip = tmp_path / "idxSig"
    lib_s = tmp_path / "libS"
    make_image(lib_s / "s1.jpg", (50, 50, 200))
    run_indexing([str(lib_s)], idx_siglip, Options(mode="global", model="ViT-B-32-SigLIP2-256", pretrained="webli"), FakeEmbedder(), log=lambda m: None)

    prev_bad = client.post("/api/index/merge/preview", json={"other_dir": str(idx_siglip)})
    assert prev_bad.status_code == 200 and prev_bad.json()["compatible"] is False
    run_bad = client.post("/api/index/merge/run", json={"other_dir": str(idx_siglip), "two_way": False})
    assert run_bad.status_code == 400
    assert len(shard_store.load_merged_v3_mode(idx_a, "global")[1]) == 2  # idx_a không bị làm bẩn
