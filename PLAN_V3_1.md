# Kế hoạch & Đặc tả Kỹ thuật v3.1 (Plan, Contracts & Verification)

> **Phạm vi phiên làm việc tiếp theo:** Triển khai code đầy đủ theo đúng hợp đồng kỹ thuật (contracts) và vượt qua toàn bộ ma trận kiểm thử (verification matrix) trong tài liệu này.
>
> **Nguyên tắc nền tảng bất biến (Global Invariants):**
> 1. **Zero-Admin 100%**: Mọi API hệ thống (Win32 `mpr.dll`, `kernel32.dll`, Registry `HKCU` / `HKLM` chỉ đọc) phải chạy được dưới tài khoản Windows User thường; tuyệt đối không ghi vào thư mục cài đặt chương trình (trừ chế độ portable).
> 2. **Clean Source Folders**: Tuyệt đối không tạo file ẩn/metadata rác bên trong thư mục ảnh của người dùng hay trên share NAS (hỗ trợ cả share NAS chỉ có quyền Read-Only).
> 3. **Backward-Compatible 100%**: Tương thích hoàn toàn với index `v2` hiện có (`index/global/*`, `index/objects/*`) — nâng cấp bảo toàn 100% vector đã tính, **không bắt người dùng chạy AI index lại từ đầu**.

---

## 1. Bối cảnh sử dụng thực tế

1. **Nguồn lưu trữ & Đường dẫn**:
   - **NAS theo IP (`\\192.168.x.y\share\...`)** và **ổ mạng gắn chữ cái (`Z:\...`)** trỏ vào NAS.
   - **Ổ đĩa Local cấp chữ cái (`D:\`, `E:\`)** và **thư mục con Local (`D:\Project`, `E:\GardenOnCloud-archive`)**.
   - Giữa các máy (Máy A, Máy B...), cùng một nguồn ảnh có thể được truy cập bằng **chữ cái ổ đĩa** ở máy này (`Z:\Design` hoặc ổ rời `E:\Archive`) nhưng bằng **đường dẫn UNC IP / chữ cái khác** ở máy kia (`\\192.168.1.50\Share\Design` hoặc `F:\Archive`); đồng thời mỗi máy có những ổ đĩa/đường dẫn riêng (kể cả trường hợp cả 2 máy đều có ổ cứng nội bộ mang tên `D:\` nhưng chứa dữ liệu hoàn toàn khác nhau).
   - Người dùng có nhu cầu **copy thư mục `index\` qua lại giữa các máy** (bằng Windows Explorer `Ctrl+C`/`Ctrl+V`, Robocopy, USB, NAS hoặc công cụ gộp trong app) sao cho:
     - **Tự động gộp (merge) các đường dẫn chung** mà không phải chạy AI tính lại phần máy kia đã index.
     - **Giữ nguyên tuyệt đối index các đường dẫn riêng của từng máy**, không đè mất nhau và không bị tính năng `prune` / `repair` của máy kia xoá nhầm.
2. **Luồng tìm kiếm bằng ảnh đầu vào**:
   - Chủ yếu là **kéo thả thẳng file ảnh gốc vào khung tìm kiếm** (ảnh thiết kế/render 2K–8K, PNG/JPG) hoặc **chụp vùng màn hình (`Win+Shift+S` → `Ctrl+V`)**, sau đó tìm toàn ảnh hoặc **khoanh vùng (`crop_box`)** một chi tiết để tìm.

---

## 2. Đặc tả Phần A — Sửa Khung Dán Ảnh, Modal Khoanh Vùng Lớn & Tối ưu Vector Đầu Vào

### A1. Danh sách lỗi gốc cần triệt tiêu

| Mã | Vị trí hiện tại | Nguyên nhân gốc | Hậu quả thực tế |
|---|---|---|---|
| **BUG-UI-1** | `imagefinder/web/app.css` (`.query-pane`, `.dropzone`) | `.dropzone` trong flex column thiếu `flex-shrink: 0`, lại đặt `min-height: 152px; align-items: center; overflow: hidden`. | Khi cột trái tràn chiều cao cửa sổ, Flexbox ép `.dropzone` co về `152px`, cắt mất đầu/cuối ảnh vừa dán và che khuất thanh nút công cụ. |
| **BUG-UI-2** | `imagefinder/web/app.css` (`#query-canvas`), `app.js` (`canvasCoords`) | `#query-canvas` dùng `width: 100%; max-height: 220px; object-fit: contain` tạo dải đen letterbox *bên trong* hộp `<canvas>`, nhưng `canvasCoords()` chia cho `getBoundingClientRect().width` (gồm cả dải đen). | Mọi thao tác kéo khoanh vùng trên ảnh dọc/vuông bị lệch toạ độ ngang 20–50%, cắt sai vị trí người dùng nhìn thấy. |
| **BUG-UI-3** | `imagefinder/web/app.js` (`mouseup` trên `canvas`) | Ngưỡng tạo vùng khoanh `dx > 12 && dy > 12` đang đo theo **pixel gốc của ảnh** (`canvas.width`) thay vì pixel màn hình (CSS px). | Trên ảnh 3000–4000px hiển thị rộng ~245px (tỉ lệ ~15×), chỉ cần click chuột rung tay `1px` màn hình đã tạo ra `cropNorm` siêu nhỏ (~15px) làm hỏng truy vấn. |
| **BUG-UI-4** | `imagefinder/web/app.js` (`drawQueryCanvas`, `mouseup`) & `search_app.py` (`detect_query`) | `/api/detect_query` thu ảnh về `<= 1024px` rồi trả `b.box` theo hệ 1024px, nhưng JS vẽ và hit-test `b.box` trực tiếp lên `canvas.width = naturalWidth`. | Trên mọi ảnh `> 1024px`, các khung vật thể YOLO bị vẽ thu nhỏ và lệch về góc trái trên; click vào vật thể không trúng. |
| **BUG-UI-5** | `imagefinder/web/app.css` (`.query-pane: 292px`, `#query-canvas: max-height 220px`) | Vùng hiển thị ảnh mẫu chỉ rộng `~135–245px`, không có chế độ phóng to để khoanh và không chỉnh sửa lại được biên khung đã vẽ. | Không thể khoanh chính xác các chi tiết nhỏ trên bản vẽ/ảnh render lớn. |
| **BUG-BE-1** | `imagefinder/web/app.js` (`setQueryImage`) & `search_app.py` (`query_vector`) | Chế độ *Theo vật thể* tự gán `selectedBoxIndex = 0`; kể cả khi bấm *"Bỏ vùng chọn"* (`box_index = None`), backend vẫn ép cắt theo `boxes[0]`. Ngoài ra index `v2` cũ thiếu `meta["yolo_model"]` bị nạp nhầm `yolov8s-oiv7.pt` thay vì `yolov8s.pt`. | Ảnh dán vào giống 100% nhưng vẫn bị YOLO cắt cưỡng bức (hoặc cắt lệch model) làm độ khớp tụt xuống 70–80%. |
| **BUG-BE-2** | `imagefinder/models.py` (`open_clip` `preprocess`) & `search_app.py` | OpenCLIP `Resize(224) + CenterCrop(224)` cắt bỏ toàn bộ 2 đầu của ảnh/vùng khoanh không vuông (ảnh 16:9 mất 44%, vùng khoanh 3:1 mất 67%). Khoanh vùng khi ở tab *Toàn ảnh* lại chỉ tìm trên `global` thay vì tìm cả trên `objects`. | Chụp màn hình `Win+Shift+S` hơi lệch khung/tỉ lệ hoặc khoanh vùng chữ nhật dài/dọc bị mất nội dung 2 đầu, giảm mạnh độ khớp. |

---

### A2. Hợp đồng Giao diện & Hệ toạ độ Canvas (Frontend UI Contract)

1. **Bố cục không bao giờ cắt ảnh (`.dropzone` & `#query-canvas`)**:
   - `.query-pane`: tăng bề rộng lên `340px` trên màn hình `> 1280px` (`292px` ở `1180–1280px`, `264px` ở `<= 1180px`).
   - `.dropzone`: bắt buộc có `flex-shrink: 0`. Khi có ảnh (`.dropzone.has-image`), đặt `display: block; overflow: visible; min-height: 0;` để toàn bộ khung ảnh, thanh nút và danh sách chip vật thể luôn hiển thị đủ 100%.
   - **Loại bỏ hoàn toàn `object-fit: contain` trên `<canvas>` tương tác**:
     - Đặt `<canvas id="query-canvas">` bên trong `.query-canvas-stage` (`display: flex; align-items: center; justify-content: center; background: #07090d; border-radius: 6px; overflow: hidden;`).
     - `#query-canvas` dùng `display: block; width: auto; height: auto; max-width: 100%; max-height: 320px;` (hoặc tính tường minh `width / height` theo `naturalWidth / naturalHeight`).
   - **Điều kiện bất biến toạ độ (Coordinate Invariant)**:
     - Với mọi ảnh có tỉ lệ bất kỳ (`w/h` từ `0.15` đến `6.5`), khung `r = canvas.getBoundingClientRect()` phải thoả mãn:
       $$|(r.\text{width} / r.\text{height}) - (\text{canvas.width} / \text{canvas.height})| < 0.01$$
     - Ánh xạ `normX = (clientX - r.left) / r.width`, `normY = (clientY - r.top) / r.height` (kẹp trong `[0, 1]`) trùng khít 100% với điểm ảnh hiển thị dưới trỏ chuột, không có khoảng đen dư bên trong `r`.

2. **Tương tác chuột chuẩn xác trên cả Canvas nhỏ và Modal lớn**:
   - **Ngưỡng kéo tạo khung (Drag Threshold)**: Tính theo **CSS pixels trên màn hình**:
     `Math.abs(e.clientX - downClientX) >= 8 && Math.abs(e.clientY - downClientY) >= 8`.
   - Click đơn (`< 8 CSS px`): chỉ dùng để chọn khung gợi ý YOLO (nếu click trúng vùng `b.norm` và không click lên tay nắm khung khoanh), **tuyệt đối không ghi đè/tạo mới `cropNorm`**.
   - **Hệ toạ độ khung YOLO thống nhất**: Mọi thao tác vẽ khung YOLO và kiểm tra click trúng khung YOLO trên canvas **bắt buộc dùng `b.norm = [nx1, ny1, nx2, ny2]`** nhân với `(canvas.width, canvas.height)` (chỉ fallback sang `b.box` chia cho `(det.width, det.height)` nếu thiếu `b.norm`).
   - **Chỉnh sửa trực tiếp vùng đã khoanh**: Khi đã có `state.cropNorm`:
     - Kéo bên trong khung → tịnh tiến khung chọn (giữ nguyên `w, h`, kẹp biên `[0, 1]`).
     - Kéo trên **8 tay nắm** (`nw, n, ne, e, se, s, sw, w`, vùng bắt chuột `>= 10 CSS px`) → thay đổi kích thước cạnh/góc tương ứng.
     - Kéo bên ngoài khung trên nền ảnh → vẽ khung khoanh mới.

3. **Modal Khoanh Vùng Lớn (`#modal-crop`, nút `"⤢ Phóng to khoanh vùng"`)**:
   - Mở khi bấm nút **`⤢ Khoanh vùng lớn`** trên `.canvas-tools` hoặc nhấp đúp (`dblclick`) vào `#query-canvas`.
   - Khung stage rộng tối đa `min(88vw, 1320px)`, cao tối đa `74vh`, hiển thị ảnh mẫu sắc nét ở độ phân giải gốc.
   - Có đầy đủ:
     - Các chip vật thể YOLO để chọn nhanh + nút **"✂ Chuyển khung vật thể thành vùng khoanh"** (sao chép `b.norm` của vật thể đang chọn sang `state.cropNorm` để người dùng kéo nới rộng/thu hẹp tuỳ ý).
     - Nhãn thông tin trực tiếp: `Kích thước gốc: W×H px` · `Vùng chọn: cw×ch px (p%)` (hoặc `Toàn bộ ảnh`).
     - Các nút: **`Bỏ vùng chọn`**, **`Đóng`** (`Esc`), **`Áp dụng`**, và **`⌕ Áp dụng & Tìm ngay`** (`Enter`).
   - Mọi thay đổi trong Modal đồng bộ tức thì với `#query-canvas` ở cột trái.

---

### A3. Hợp đồng API & Xử lý Vector Truy vấn ở Backend (Backend Search Contract)

1. **Hợp đồng tham số cắt ảnh tại `POST /api/search` & `SearchEngine.query_vector()`**:
   - Mở rộng chữ ký `query_vector(..., crop_box=None, box_index=None, auto_detect=False)` và form `/api/search`:
     - **Trường hợp 1 (`crop_box` hợp lệ `[x1, y1, x2, y2]` với kích thước sau quy đổi `>= 8×8 px`)**: Cắt ảnh theo `crop_box` (áp dụng cho cả chế độ *Toàn ảnh* lẫn *Theo vật thể*).
     - **Trường hợp 2 (Không có `crop_box`, `box_index` là số nguyên `>= 0`)**: Chạy detector (hoặc dùng danh sách box đã sắp giảm dần theo `area * conf` đồng nhất 100% với `detect_query`), cắt theo `boxes[box_index]`.
     - **Trường hợp 3 (Không có `crop_box`, `box_index == -1` hoặc `box_index is None` từ Web UI khi người dùng không chọn box / đã bấm *"Bỏ vùng chọn"*)**: **KHÔNG tự cắt bằng YOLO** — dùng nguyên bức ảnh mẫu để embed! (Giữ tham số `auto_detect=True` chỉ cho trường hợp gọi hàm Python thuần không qua UI muốn tự chọn `boxes[0]`, còn Web UI luôn gửi rõ `box_index` khi có chip đang active và gửi `box_index="-1"` khi người dùng để chế độ toàn ảnh mẫu).
   - **Tương thích model YOLO cho index `v2` cũ**:
     - Trong `SearchEngine.ensure_models()`: nếu `self.o` có dữ liệu nhưng `self.o.store_meta` không chứa khoá `"yolo_model"` (index `v2` tạo trước khi có `yolov8s-oiv7.pt`), kiểm tra xem `yolov8s.pt` có tồn tại cục bộ (`_find_file("yolov8s.pt")`) không; nếu có thì mặc định dùng `"yolov8s.pt"` cho khớp với dữ liệu đã index, nếu không mới dùng `cfg.yolo_model`.

2. **Multi-Window `Max-Sim` Embedding (Khắc phục `CenterCrop(224)` mà không cần tạo lại Index)**:
   - Định nghĩa hàm `build_query_views(full_img: Image.Image, crop_px: Optional[Tuple[int, int, int, int]] = None) -> List[Image.Image]`:
     - Gọi `target = full_img.crop(crop_px)` nếu có `crop_px`, ngược lại `target = full_img`.
     - **Cửa sổ 0 (`W_0`)**: luôn là chính `target` nguyên bản → qua `embedder.preprocess(W_0)` sẽ cho đúng vector `CenterCrop` chuẩn, **bảo toàn 100% điểm khớp tuyệt đối (`~1.00`) khi kéo thả file ảnh gốc trùng với ảnh trong index**.
     - **Các cửa sổ trượt bổ sung** (chỉ sinh khi `aspect = max(tw, th) / max(min(tw, th), 1) >= 1.25` và `min(tw, th) >= 16`):
       - Cắt các ô vuông cạnh `s = min(tw, th)` phủ sát 2 đầu cạnh dài:
         - Nếu `1.25 <= aspect <= 2.2`: thêm 2 ô vuông ở **mép đầu** (`offset = 0`) và **mép cuối** (`offset = long_side - s`).
         - Nếu `aspect > 2.2`: thêm 3 ô vuông ở `offset = 0`, `offset = (long_side - s) // 3` & `2 * (long_side - s) // 3` và `offset = long_side - s` (tổng cộng tối đa 4 ô trượt).
     - **Cửa sổ ngữ cảnh vuông (`W_ctx`) khi có `crop_px` không vuông (`aspect >= 1.25`)**:
       - Mở rộng khung chữ nhật `(cx1, cy1, cx2, cy2)` từ tâm ra hình vuông cạnh `L = max(cw, ch)`:
         - Nếu hình vuông nằm gọn (hoặc kẹp dịch vào trong) biên `full_img` mà vẫn chứa trọn `crop_px`: cắt ô vuông đó từ `full_img`.
         - Nếu `L` lớn hơn kích thước cạnh ngắn của `full_img`: đệm viền bằng màu trung bình của rìa `target` để thu được ô vuông `L × L` chứa trọn 100% vùng khoanh không bị mất đầu/đuôi.
     - Toàn bộ danh sách `views` (`1 <= M <= 5`) được đưa qua `embedder.embed_images(views)` trong **1 batch duy nhất**, cộng/trừ `txt_vec` và `negative_text` (nếu có) rồi chuẩn hoá L2 từng hàng → ma trận `Q` kiểu `float32` kích thước `(M, dim)`.
   - **Truy vấn đa cửa sổ trên FAISS (`LoadedIndex.search(Q, k, allowed)`)**:
     - Hỗ trợ `Q.shape == (M, dim)` với `M >= 1`.
     - Gọi `D, I = self.index.search(Q, k)` một lần duy nhất; gộp điểm theo `doc_idx`: `best_score[doc_idx] = max(best_score[doc_idx], score)` rồi lấy top-`k` theo thứ tự giảm dần.
     - **Tính chất toán học**: Với mọi ảnh `X` trong index, `score_multi(Q, X) >= score_single(Q[0], X)` — không bao giờ làm giảm điểm khớp 100% của ảnh gốc, đồng thời kéo điểm của ảnh chụp màn hình lệch tâm / vùng khoanh chữ nhật từ `70–80%` lên `90–98%`.

3. **Tìm kiếm kết hợp (`Hybrid Global + Objects`) khi có khoanh vùng (`crop_box`)**:
   - Khi người dùng chủ động truyền `crop_box` (khoanh một chi tiết trên ảnh):
     - Nếu cả `self.g` (Toàn ảnh) và `self.o` (Vật thể) đều sẵn có: truy vấn `Q` trên **cả `self.o` lẫn `self.g`**, sau đó gộp kết quả theo khoá đường dẫn ảnh chuẩn hoá (`resolved_path_key`), giữ `score = max(score_g, score_o)`. Nếu `score_o >= score_g`, gắn kèm `box`, `label`, `conf` của vật thể khớp nhất để giao diện vẽ khung đỏ chỉ đúng vị trí chi tiết đó trong ảnh kết quả!

---

## 3. Đặc tả Phần B — Kiến trúc Index `v3` (Sharded-by-Root + Machine-Segmented + Nhận diện Chữ cái ổ & Path NAS/Local)

### B1. Định dạng lưu trữ trên đĩa (`FORMAT_VERSION = 3`)

```text
<index_root>/
  .imagefinder.lock                         # Khoá tiến trình ghi toàn cục
  version.json                              # {"format_version": 3, "updated": 1797000000}
  shards/
    <shard_id>/                             # Mỗi nguồn gốc ảnh là 1 thư mục độc lập
      shard.json                            # Metadata nhận diện nguồn & model AI của shard
      bindings/
        <machine_id>.json                   # Đường dẫn/chữ cái ổ tương ứng trên từng máy
      global/
        seg_<machine_id>_<gen:06d>.faiss    # IndexFlatIP bất biến của lần commit <gen>
        seg_<machine_id>_<gen:06d>.jsonl    # Metadata khớp 1-1 theo dòng với file .faiss cùng tên
        seg_<machine_id>_<gen:06d>.meta.json# Trạng thái commit hoàn tất + danh sách superseded
        tomb_<machine_id>.json              # Danh sách ảnh đã xoá do máy này ghi nhận
      objects/
        seg_<machine_id>_<gen:06d>.faiss
        seg_<machine_id>_<gen:06d>.jsonl
        seg_<machine_id>_<gen:06d>.meta.json
        proc_<machine_id>_<gen:06d>.jsonl   # Ảnh đã quét YOLO (kể cả ảnh 0 vật thể)
        tomb_<machine_id>.json
```

#### Schema chi tiết các file JSON / JSONL trong Shard

1. **`shard.json`**:
   ```json
   {
     "format_version": 3,
     "shard_id": "smb_192-168-1-50_design_a1b2c3d4e5",
     "kind": "smb",
     "canonical_uri": "smb://192.168.1.50/design/projects",
     "unc_root": "\\\\192.168.1.50\\Design\\Projects",
     "vol_serial": "",
     "vol_label": "",
     "rel_root": "Projects",
     "sample_rel_paths": ["d10\\final-full-200.png"],
     "model": "ViT-B-32",
     "pretrained": "laion2b_s34b_b79k",
     "dim": 512,
     "yolo_model": "yolov8s-oiv7.pt",
     "det_conf": 0.25,
     "det_iou": 0.45,
     "det_imgsz": 640,
     "min_box_ratio": 0.02,
     "created_by": "PC-A-8f3a12c4",
     "created_at": 1797000000
   }
   ```
   *(Giá trị `kind` hợp lệ: `"smb"` | `"local"` | `"cloud"`).*

2. **`bindings/<machine_id>.json`** *(Mỗi máy chỉ ghi vào file mang `machine_id` của chính mình — không bao giờ đè lên binding của máy khác khi copy qua lại)*:
   ```json
   {
     "machine_id": "PC-A-8f3a12c4",
     "hostname": "PC-A",
     "configured_root": "Z:\\Projects",
     "resolved_root": "Z:\\Projects",
     "unc_root": "\\\\192.168.1.50\\Design\\Projects",
     "drive_letter": "Z:",
     "vol_serial": "",
     "vol_label": "",
     "active": true,
     "updated_at": 1797000123
   }
   ```

3. **Bản ghi trong `global/seg_<machine_id>_<gen>.jsonl`**:
   ```json
   {
     "rel_path": "design-20261202\\design\\d10\\final-full-200.png",
     "path": "Z:\\Projects\\design-20261202\\design\\d10\\final-full-200.png",
     "phash": "af4261dfaff82880",
     "mtime": 1792735500,
     "size": 4449285
   }
   ```
   - `rel_path` (chuẩn hoá dấu `\` cho Local/SMB, giữ nguyên phần sau `root_ref/` cho Cloud URI) là **khoá chuẩn duy nhất trong phạm vi Shard** để so khớp, khử trùng và ghép với `resolved_root` của từng máy. Trường `path` vẫn được lưu kèm để tương thích ngược và làm fallback hiển thị khi shard đang offline.
   - Với `objects/seg_*.jsonl`: có thêm `"box": [x1, y1, x2, y2]`, `"wh": [w, h]`, `"label": "..."`, `"conf": 0.87` (và `"ref"`, `"url"`, `"purl"` cho Cloud).

4. **`seg_<machine_id>_<gen:06d>.meta.json`** *(Dấu niêm phong nguyên tử — Commit Seal)*:
   ```json
   {
     "seg_id": "seg_PC-A-8f3a12c4_000003",
     "machine_id": "PC-A-8f3a12c4",
     "gen": 3,
     "mode": "global",
     "count": 1540,
     "dim": 512,
     "committed_at": 1797000500,
     "superseded": [
       "seg_PC-A-8f3a12c4_000001",
       "seg_PC-A-8f3a12c4_000002"
     ]
   }
   ```
   - **Quy tắc nguyên tử**: Khi ghi một segment mới, thứ tự bắt buộc trên đĩa là:
     1. Ghi `seg_...jsonl.tmp` (`fsync`) → `replace_retry` thành `seg_...jsonl`.
     2. Ghi `seg_...faiss.tmp` (`fsync`) → `replace_retry` thành `seg_...faiss`.
     3. Ghi `seg_...meta.json.tmp` (`fsync`) → `replace_retry` thành `seg_...meta.json`.
   - Bộ đọc **chỉ nạp** các segment đã có file `.meta.json` hợp lệ và có `faiss.ntotal == len(jsonl) == meta["count"]`. Mọi cặp file dở dang (do sập nguồn hoặc đang copy dở) tự động bị bỏ qua an toàn, không bao giờ gây lệch dòng vector – metadata!

5. **`tomb_<machine_id>.json`**:
   ```json
   {
     "machine_id": "PC-B-4c9e01ab",
     "updated_at": 1797000900,
     "deleted": {
       "design-20261202\\design\\d10\\old.png": 1792735500
     }
   }
   ```
   - Khoá là `rel_path_key` (`os.path.normcase(rel_path)` với Local/SMB), giá trị là `max_deleted_mtime`.
   - Mọi bản ghi của `rel_path_key` trong bất kỳ segment nào có `rec["mtime"] <= max_deleted_mtime` đều bị coi là đã xoá/cũ. Nếu sau đó file được tạo mới hoặc cập nhật mới hơn (`rec["mtime"] > max_deleted_mtime`), bản ghi mới tự động sống lại (LWW-Element-Set CRDT).

---

### B2. Hợp đồng Định danh Máy (`get_machine_id`)

- Thuật toán trên Windows (không cần Admin):
  1. Đọc `MachineGuid` từ `winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography", 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY)`.
  2. Nếu môi trường không phải Windows hoặc không đọc được registry: đọc/tạo UUID lưu tại `<user_local_appdata>/ImageFinder/machine_id.txt` (**tuyệt đối không lưu trong thư mục `index/`** và không lưu cạnh thư mục portable có thể bị copy sang máy khác; fallback cuối: `f"{platform.node()}-{uuid.getnode()}"`).
  3. Chuẩn hoá tên máy `host = re.sub(r"[^A-Za-z0-9]+", "-", platform.node()).strip("-")[:14] or "PC"`.
  4. Trả về: `f"{host}-{hashlib.sha256(guid.encode('utf-8')).hexdigest()[:8]}"`.
- Cho phép ghi đè qua biến môi trường `IMAGEFINDER_MACHINE_ID` phục vụ viết unit test giả lập Máy A / Máy B trên cùng một máy chạy pytest.

---

### B3. Hợp đồng Nhận diện Nguồn Kép: Chữ cái ổ đĩa ↔ Đường dẫn (NAS IP & Local)

Định nghĩa module mới `imagefinder/root_identity.py` xử lý trọn vẹn cả **Chữ cái ổ (`Z:`, `D:`, `E:`)** lẫn **Đường dẫn (`\\192.168.1.x\share\...`, `E:\Folder`)**:

1. **Chuẩn hoá & Phân tích một đường dẫn gốc (`inspect_path(raw_path)`)**:
   - **Bước 1 (Cloud)**: Nếu `is_cloud(raw_path)` → `kind = "cloud"`, `canonical_uri = strip_label(raw_path)`.
   - **Bước 2 (Ổ mạng đã map chữ cái → UNC IP/Host)**:
     - Nếu `raw_path` bắt đầu bằng `<Letter>:` (vd `Z:\` hoặc `Z:\Projects`), gọi `netdrive.to_unc(raw_path)` (dùng `WNetGetUniversalNameW` và fallback `_connection_of("Z:")` từ registry phiên user kể cả lúc NAS tạm offline):
       - Nếu trả về UNC `\\192.168.1.50\Design\Projects` → đánh dấu `kind = "smb"`, ghi nhận đồng thời **cả hai đại diện**:
         - `drive_letter = "Z:"`, `letter_path = "Z:\\Projects"`
         - `unc_root = "\\\\192.168.1.50\\Design\\Projects"`
         - `canonical_uri = "smb://192.168.1.50/design/projects"`
   - **Bước 3 (Đường dẫn UNC trực tiếp → Dò ngược chữ cái ổ đã map)**:
     - Nếu `raw_path` là UNC `\\192.168.1.50\Design\Projects`:
       - `kind = "smb"`, `unc_root = "\\\\192.168.1.50\\Design\\Projects"`, `canonical_uri = "smb://192.168.1.50/design/projects"`.
       - Quét `netdrive.mapped_drives()` trên máy hiện tại: nếu có ổ `Z:` đang map tới `\\192.168.1.50\Design` (tiền tố cha hoặc bằng `unc_root`), tự suy ra `drive_letter = "Z:"` và `letter_path = "Z:\\Projects"` để hiển thị song song và hỗ trợ lọc bằng chữ cái `Z:`!
   - **Bước 4 (Ổ đĩa / Thư mục Local)**:
     - Gọi `GetVolumeInformationW("D:\\")` & `GetDriveTypeW("D:\\")` lấy `vol_serial` (dạng hex 8 ký tự, vd `"A8F39C12"`), `vol_label` (vd `"DATA"`), và tách `drive_letter = "D:"`, `rel_root = "GardenOnCloud-archive"` (hoặc `""` nếu người dùng chọn cả ổ `D:\`).

2. **Thuật toán Khớp Nguồn vào Shard có sẵn (`match_or_create_shard`)**:
   Khi Máy B mở thư mục `index/` (vừa copy từ Máy A sang) hoặc thêm một nguồn trong `cfg.image_roots`, hệ thống tìm Shard tương ứng theo thứ tự ưu tiên chặt chẽ:
   - **Mức 1 — Đã có `bindings/<machine_B>.json` còn hợp lệ**: Dùng ngay binding đã lưu của Máy B.
   - **Mức 2 — Khớp `canonical_uri` cho SMB / Cloud**:
     - Ví dụ Máy A tạo shard từ `Z:\Projects` (`canonical_uri = "smb://192.168.1.50/design/projects"`), Máy B cấu hình `\\192.168.1.50\Design\Projects` hoặc `Y:\Projects` (cùng `canonical_uri`) → **Khớp 100% vào cùng Shard**, tự ghi `bindings/<machine_B>.json` với đường dẫn của Máy B!
   - **Mức 3 — Khớp `vol_serial` + `rel_root.casefold()` cho ổ Local / Ổ cứng di động**:
     - Ví dụ ổ cứng rời cắm ở Máy A là `E:\Archive` (`vol_serial = 4B2188F0, rel_root = "archive"`), cắm sang Máy B thành `F:\Archive` (`vol_serial = 4B2188F0, rel_root = "archive"`), hoặc cả ổ `E:\` thành `F:\` (`rel_root = ""`) → **Khớp tự động 100%**, tự cập nhật đường dẫn trên Máy B sang `F:\Archive` không cần remap!
   - **Mức 4 — Hai ổ cứng Local khác `vol_serial` nhưng cùng thư mục dữ liệu đồng bộ (`rel_root != ""`)**:
     - Ví dụ Máy A có `D:\Assets` (`vol:1111`), Máy B cũng có bản sao `D:\Assets` (`vol:2222`):
       - Chỉ xét khi `rel_root != ""` (**không bao giờ tự gộp 2 ổ đĩa trần `D:\` có `vol_serial` khác nhau!**) và đường dẫn chuẩn hoá trùng nhau.
       - Kiểm tra **Overlap Fingerprint**: lấy tối đa 20 `sample_rel_paths` của shard; nếu thư mục trên Máy B có ít nhất `>= 1` file trùng `rel_path` (hoặc shard chưa có ảnh nào), tự gắn chung vào shard đó; nếu cả shard lẫn thư mục trên Máy B đều có dữ liệu nhưng trùng `0` file → tách thành **Shard mới riêng cho Máy B** để tránh xoá nhầm 2 kho ảnh khác nhau vô tình trùng tên thư mục!
   - **Mức 5 — Gắn thủ công 1 chạm (`POST /api/shards/bind`)**:
     - Dành cho trường hợp NAS đổi địa chỉ IP (vd `192.168.1.50` → `192.168.1.99`, hoặc máy A gọi bằng hostname `\\NAS\Share` còn máy B gọi bằng IP `\\192.168.1.50\Share`), hoặc Máy A để ở `D:\Shared` còn Máy B để ở `E:\OtherName\Shared`: người dùng bấm **"🔗 Gắn vào thư mục trên máy này…"** trên dòng Shard trong tab *Thư viện & Nguồn* → ghi `bindings/<machine_B>.json`, giữ nguyên `bindings/<machine_A>.json`!

3. **Tái sử dụng Vector khi một máy Index cấp Ổ đĩa (`Z:\` / `E:\`) và máy kia Index cấp Thư mục con (`Z:\Sub` / `E:\Sub`)**:
   - Trước khi chạy model cho danh sách ảnh cần index, `run_indexing()` quét các shard hiện có cùng `model/pretrained` để dựng bảng tra cứu nhanh `existing_pool[(canonical_file_id, mtime, size)] -> (faiss_index, vec_row, record)` (với `canonical_file_id` là `smb://server/share/full/rel/path` cho NAS hoặc `vol:<serial>/full/rel/path` cho Local).
   - Nếu ảnh cần index trên shard mới đã tồn tại sẵn trong một shard cha/con với đúng `(mtime, size)`:
     - Với `global`: rút trực tiếp vector bằng `faiss_index.reconstruct(vec_row)` (`< 0.1 ms`, **không chạy CLIP**).
     - Với `objects`: nếu file đã có trong `processed` + `objects` của shard kia với cùng tham số YOLO, rút trực tiếp các vector box bằng `reconstruct` (**không chạy lại YOLO + CLIP**).
   - Khi nạp tìm kiếm (`SearchEngine`): nếu cả shard cha và shard con đều đang online trên một máy, khử trùng lặp bản ghi theo `resolved_path_key` (ưu tiên bản ghi có `mtime` mới nhất) để kết quả tìm kiếm không bao giờ bị lặp đôi.

4. **Bộ lọc & Hiển thị Kép (Chữ cái ổ + Đường dẫn) trên Giao diện Tìm kiếm**:
   - Mỗi chip nguồn trong *Bộ lọc & Nguồn* đại diện cho các nguồn đang online, hiển thị rõ cả chữ cái lẫn đường dẫn/tên nguồn:
     - NAS có ổ map: `🌐 Z: · \\192.168.1.50\Design\Projects`
     - NAS không map chữ cái: `🌐 \\192.168.1.50\Design\Projects`
     - Ổ đĩa Local cả ổ: `💾 D:\ (DATA)`
     - Thư mục Local: `📁 E:\GardenOnCloud-archive`
   - Ô **Lọc thư mục con (`folder_prefix`)**: tự quy đổi tương đương cả 2 chiều giữa chữ cái ổ map và UNC IP. Ví dụ gõ `Z:\d10`, `\\192.168.1.50\Design\Projects\d10`, `192.168.1.50\Design`, hay `d10` đều lọc trúng ảnh!

---

### B4. Hợp đồng Bảo toàn Dữ liệu Đa Máy, Auto-Migration & Công cụ Merge

1. **Bất biến Bảo toàn Dữ liệu Máy Khác (Cross-Machine Preservation Invariant)**:
   - Một Shard chỉ được coi là **`prunable_on_this_machine = True`** khi thoả mãn **đồng thời cả 3 điều kiện**:
     1. Có mặt trong danh sách `cfg.image_roots` đang cấu hình trên máy hiện tại (hoặc binding của máy hiện tại có `active == True` khớp với root được truyền vào `run_indexing`).
     2. Thư mục gốc `resolved_root` trên máy hiện tại tồn tại, truy cập đọc danh sách thành công (`root_key in scan.ok_roots`).
     3. Với `doctor repair --prune-missing`: chỉ kiểm tra và gỡ file thiếu bên trong các shard có binding active thuộc về `this_machine_id` (và với ổ local thì `vol_serial` của ổ đang gắn phải trùng `vol_serial` trong binding!).
   - Hệ quả: Khi Máy B (`[Path 1, Path 3]`) nhận thư mục `index/` có chứa `Shard 2` của Máy A (dù `Path 2` là `\\192.168.1.99\PrivateA` đang offline hay `D:\WorkA` trên ổ `D:` mà Máy B cũng có ổ `D:` riêng), **Máy B tuyệt đối không bao giờ xoá hay sửa bất kỳ file nào trong `Shard 2`**.

2. **Tự động nâng cấp `v2 → v3` không mất dữ liệu (`migrate_v2_to_v3`)**:
   - Phát hiện khi thư mục `<index_root>` có `global/index.faiss` hoặc `objects/index.faiss` mà chưa có `version.json` với `format_version >= 3`.
   - Khi chạy `index`, `doctor repair`, hoặc `doctor merge`:
     1. Tạo bản sao lưu đầy đủ vào `<index_root>/backups/v2_<YYYYmmdd_HHMMSS>/`.
     2. Phân loại từng bản ghi trong `global/paths.jsonl` và `objects/objects.jsonl` (+ `processed.jsonl`) vào các root trong `cfg.image_roots` (ưu tiên tiền tố dài nhất khớp trước); các bản ghi còn lại nằm ngoài `cfg.image_roots` được nhóm tự động theo `canonical_drive(path)` thành các shard độc lập để **tổng số vector sau khi tách bằng đúng 100% trước khi tách** (trừ các dòng hỏng/trùng nếu có).
     3. Dùng `reconstruct_batch` chép thẳng vector float32 sang `shards/<shard_id>/{global,objects}/seg_<machine_id>_000001.{faiss,jsonl,meta.json}` (**không cần nạp CLIP hay YOLO**).
     4. Ghi `version.json` (`format_version: 3`) và dọn thư mục `global/`, `objects/` cấp gốc sau khi kiểm tra tổng vector khớp.

3. **Công cụ Đồng bộ / Gộp Index (`doctor merge` & Giao diện Web)**:
   - **CLI**:
     ```bat
     python -m imagefinder doctor merge --index <index_máy_này> --from <index_máy_kia> [--two-way]
     ```
   - **REST API**:
     - `POST /api/index/merge/preview` (`{"other_dir": "..."}`) → trả thống kê trước khi gộp: danh sách shard chung, shard riêng bên A, shard riêng bên B, số segment mới mỗi chiều, cảnh báo nếu lệch `model/pretrained`.
     - `POST /api/index/merge/run` (`{"other_dir": "...", "two_way": false}`) → thực thi gộp dưới `IndexLock`:
       1. Nếu một trong hai bên còn ở `v2`, tự migrate bên đó lên `v3` trước (với `--two-way`; nếu 1 chiều từ nguồn chỉ-đọc `v2` thì đọc trực tiếp `v2` nguồn rồi nhập thành segment vào các shard `v3` ở đích!).
       2. Kiểm tra tương thích `model / pretrained / dim`: nếu khác nhau thì báo lỗi rõ ràng và dừng ngay, không ghi đè.
       3. Hợp nhất tập `superseded` từ mọi `.meta.json` của cả hai bên; chỉ chép các cặp `seg_*` chưa có và **không nằm trong `superseded`**, gộp `bindings/*.json` và hợp nhất `tomb_*.json` (lấy `max` của `deleted_mtime` cho mỗi `rel_path_key`).
       4. Nếu `--two-way`, thực hiện đối xứng cho cả hai thư mục, dọn các file đã bị `superseded`, rồi phát sự kiện `state_changed` để `SearchEngine` nạp lại ngay.

---

## 4. Trình tự triển khai ở phiên làm việc sau (Implementation Steps)

1. **Bước 1 — Module `root_identity.py` & `machine_id`**:
   - Viết `get_machine_id()`, `win_volume_info()`, `inspect_path()`, quy đổi song phương `Drive Letter ↔ UNC IP` (tích hợp `netdrive.py`), và bộ lọc đường dẫn tương đương.
2. **Bước 2 — Lõi lưu trữ Sharded Index `v3` (`index_store.py`, `indexer.py`, `doctor.py`)**:
   - Cài đặt `ShardStore`, giao thức ghi segment bất biến có `.meta.json` commit seal, `tomb_<machine>.json`, auto-compaction kèm `superseded`, tái sử dụng vector cha–con, auto-migration `v2 → v3`, và lệnh `doctor merge` (`1-way` & `2-way`).
   - Cập nhật `doctor check`, `doctor repair --prune-missing` (bảo toàn tuyệt đối shard máy khác), `doctor remap` / `bind`.
3. **Bước 3 — Lõi tìm kiếm `SearchEngine` (`search_app.py`, `models.py`)**:
   - Nạp và khử trùng đa shard trên RAM, tự động nhận diện ổ đổi chữ cái theo `vol_serial` và ổ map NAS.
   - Bỏ ép cắt YOLO ngầm khi `box_index == -1 / None`, fallback đúng `yolov8s.pt` cho index `v2` cũ.
   - Cài đặt `build_query_views()` + `Max-Sim` multi-window FAISS search + Hybrid search (`objects + global`) khi có `crop_box`.
4. **Bước 4 — Giao diện Tìm kiếm, Modal Khoanh Vùng Lớn & Quản lý Shard/Merge (`index.html`, `app.css`, `app.js`, `server.py`)**:
   - Sửa `.dropzone` & `#query-canvas` không cắt ảnh, ánh xạ toạ độ chuẩn 1:1, ngưỡng kéo theo CSS px, vẽ/click YOLO theo `b.norm`, kéo/chỉnh 8 tay nắm.
   - Xây dựng Modal **`⤢ Phóng to khoanh vùng`**.
   - Cập nhật chip lọc nguồn hiển thị kép (`Z: · \\192.168.1.50\...`), bảng hiển thị Shard (gồm shard máy khác + nút *Gắn thư mục* / *Xoá shard*), và hộp thoại **`⇄ Đồng bộ / Gộp Index`**.
5. **Bước 5 — Chạy toàn bộ Verification Matrix & Kiểm tra hồi quy**:
   - Viết đầy đủ bộ test mới và chạy toàn bộ `pytest` xanh 100% trước khi báo hoàn tất.

---

## 5. Ma trận Điều kiện Kiểm tra & Nghiệm thu (Verification Matrix)

Phiên code tiếp theo **chỉ được phép coi là hoàn thành** khi toàn bộ các điều kiện kiểm tra dưới đây đều có test tự động (hoặc kiểm chứng trực tiếp) và **PASS 100%**:

### Nhóm 1: Khung dán ảnh, Khoanh vùng & Độ khớp Vector

- [ ] **V1 — Không cắt hiển thị & Chuẩn tỉ lệ 1:1 trên mọi khung ảnh**:
  - Kiểm tra với 4 tỉ lệ ảnh cực đoan: siêu ngang (`2400×600`), ngang chuẩn (`1920×1080`), vuông (`1500×1500`), siêu dọc (`800×2400`) khi mở đồng thời bảng *Bộ lọc & Nguồn* và có `>= 8` chip YOLO:
  - `.dropzone` không cắt mất đỉnh/đáy ảnh, các nút `Khoanh vùng lớn` / `Bỏ vùng chọn` / `Bỏ ảnh` hiển thị trọn vẹn; tỉ lệ `getBoundingClientRect().width / height` của `#query-canvas` lệch `< 1%` so với `naturalWidth / naturalHeight`.
- [ ] **V2 — Click không dính Micro-Crop & Chuẩn khung YOLO trên ảnh 4K**:
  - Giả lập sự kiện `mousedown → mousemove (dịch 5 CSS px trên ảnh 4000×3000) → mouseup`: `state.cropNorm` phải giữ nguyên `null`.
  - Giả lập `/api/detect_query` trả `b.box` hệ `1024px` và `b.norm` `[0.25, 0.25, 0.75, 0.75]` cho ảnh gốc `4000×3000`: khung vẽ trên canvas phải nằm đúng `[1000, 750, 3000, 2250]` (sai số `<= 1px`).
- [ ] **V3 — Kéo thả ảnh gốc trùng trong Index đạt độ khớp `>= 0.99`**:
  - Index ảnh không vuông (`1600×900` và `900×1600`), sau đó truyền chính ảnh đó vào `SearchEngine.search()` ở cả chế độ *Toàn ảnh* lẫn *Theo vật thể* (với `box_index = -1` / bỏ chọn vùng): kết quả đứng đầu **bắt buộc là chính ảnh đó** với `score >= 0.99` (không bị YOLO cắt ngầm làm tụt xuống 70–80%).
- [ ] **V4 — Multi-Window `Max-Sim` cứu điểm cho ảnh chụp màn hình lệch tâm & vùng khoanh chữ nhật dài**:
  - Với một ảnh rộng `1800×600` (tỉ lệ `3:1`) có chi tiết đặc trưng nằm ở **1/3 bên trái** (nằm ngoài vùng `CenterCrop` của toàn ảnh hoặc là một vùng khoanh dài `3:1`):
  - Kiểm chứng `build_query_views()` sinh đủ các cửa sổ phủ 2 đầu + cửa sổ ngữ cảnh vuông, và điểm tìm kiếm với `Max-Sim` cao hơn rõ rệt so với chỉ dùng `CenterCrop` đơn lẻ, đồng thời `score_multi` trên ảnh khớp chính xác luôn `>= score_single`.
- [ ] **V5 — Hybrid Search khi khoanh chi tiết nhỏ ở tab *Toàn ảnh***:
  - Một ảnh phòng lớn chứa một vật thể nhỏ ở góc (chiếm `5%` diện tích ảnh, đã được index trong `objects`). Khi người dùng đứng ở chế độ *Toàn ảnh* nhưng truyền `crop_box` khoanh đúng vật thể góc đó: `SearchEngine.search()` tự truy vấn kết hợp `objects + global`, tìm trúng bức ảnh đó ở Top 1 kèm `box_norm` trỏ đúng vào góc chứa vật thể.

### Nhóm 2: Index Đa Máy, Copy Qua Lại & Nhận diện Chữ cái ổ ↔ Path NAS/Local

- [ ] **V6 — Kịch bản cốt lõi Máy A (`[Path 1, Path 2]`) ↔ Máy B (`[Path 1, Path 3]`) copy đè qua lại**:
  - Giả lập `MACHINE_A` có `[Path1, Path2]`, `MACHINE_B` có `[Path1, Path3]`:
    1. Máy A index `Path1` (10 ảnh) + `Path2` (5 ảnh).
    2. Máy B độc lập index `Path1` (10 ảnh chung + 4 ảnh mới chỉ B vừa thêm) + `Path3` (6 ảnh).
    3. Mô phỏng **copy đè file kiểu Windows Explorer** từ `index_A` sang `index_B` (chép đè mọi file trùng tên từ A sang B, giữ các file tên khác ở B).
    4. Kiểm tra trên Máy B: tìm thấy đủ **14 ảnh của `Path1` (không trùng lặp)** + **6 ảnh của `Path3`**; chạy cập nhật index trên Máy B với `embedder` gắn bộ đếm → **`embed_calls == 0`** (không ảnh nào của `Path1` hay `Path3` phải tính lại!).
    5. Trên Máy B: thêm 2 ảnh mới vào `Path1`, xoá 1 ảnh cũ trong `Path1`, sửa 1 ảnh trong `Path1`, chạy cập nhật index (chỉ tính đúng `3` ảnh mới/sửa), kèm chạy `doctor repair --prune-missing`.
    6. Mô phỏng **copy đè kiểu Windows Explorer ngược lại** từ `index_B` về `index_A`.
    7. Kiểm tra trên Máy A: `Path2` (5 ảnh riêng của A) **còn nguyên vẹn 100%**; `Path1` trên A tự động có đủ **15 ảnh hiện hành** (gồm ảnh B thêm, vector mới của ảnh B sửa, và ảnh B xoá không còn xuất hiện); `Shard 3` của B cũng nằm an toàn trên đĩa A!
- [ ] **V7 — Nhận diện đồng nhất Chữ cái ổ mạng (`Z:\...`) ↔ Đường dẫn UNC IP (`\\192.168.1.50\Share\...`)**:
  - Mock `netdrive.to_unc("Z:\\Design") -> "\\\\192.168.1.50\\Share\\Design"` trên Máy A, và trên Máy B dùng thẳng `"\\\\192.168.1.50\\Share\\Design"` (hoặc ổ map `"Y:\\Design"`).
  - Kiểm chứng: Máy A và Máy B sinh ra **cùng một `shard_id`**, Máy B đọc index của Máy A không phải chạy lại AI (`embed_calls == 0`), kết quả trả về trên Máy A mang đường dẫn mở được theo binding của A, trên Máy B mở được theo binding của B, và bộ lọc `folder_prefix` lọc trúng bằng cả `Z:\Design`, `Y:\Design` lẫn `\\192.168.1.50\Share\Design`.
- [ ] **V8 — Cách ly an toàn 2 ổ cứng Local trùng chữ cái `D:\` khác `vol_serial` & Tự nhận ổ rời đổi chữ cái `E:` → `F:`**:
  - **Ổ rời đổi chữ cái**: Index `E:\Archive` với `vol_serial = "CAFE1234"`, sau đó đổi mock sang `F:\Archive` cùng `vol_serial = "CAFE1234"` → `SearchEngine` và `Indexer` tự nhận ra `F:\Archive`, tìm thấy ảnh ở `F:\Archive\...` với `embed_calls == 0`.
  - **Hai ổ `D:\` nội bộ khác nhau**: Máy A index cả ổ `D:\` (`vol_serial = "11111111"`), copy index sang Máy B cũng có ổ `D:\` (`vol_serial = "22222222"`) chứa dữ liệu khác → Máy B tạo shard riêng cho `D:\` của B; chạy `indexer(prune=True)` và `doctor repair --prune-missing` trên B **không làm mất bất kỳ bản ghi nào** trong shard `D:\` (`vol_serial = "11111111"`) của Máy A.
- [ ] **V9 — Tái sử dụng Vector giữa Cấp Ổ đĩa (`Z:\` / `E:\`) và Cấp Đường dẫn Thư mục (`Z:\Sub` / `E:\Sub`)**:
  - Máy A đã index cả `\\192.168.1.50\Share` (gồm thư mục con `Sub` có 8 ảnh). Khi Máy B chỉ cấu hình root `\\192.168.1.50\Share\Sub` và chạy index: toàn bộ 8 ảnh được rút vector tái sử dụng từ shard cha (`embed_calls == 0`), và khi tìm kiếm không xuất hiện kết quả trùng lặp.
- [ ] **V10 — Chống hồi sinh Segment cũ sau khi Compaction (`superseded` CRDT test)**:
  - Máy A tạo 9 segment nhỏ rồi chạy compaction gộp thành `seg_A_000010` (ghi `superseded: [000001..000009]`, xoá `000001..000009`). Sau đó chép nhầm file `seg_A_000001.{faiss,jsonl,meta.json}` cũ (từ bản lưu trên Máy B) quay lại thư mục shard của A: `SearchEngine` và `Indexer` bỏ qua hoàn toàn `000001`, không nhân đôi vector, không làm sống lại ảnh đã xoá, và tự dọn `000001` ở lần mở ghi kế tiếp.
- [ ] **V11 — Nâng cấp tự động `v2 → v3` không chạy lại AI**:
  - Tạo một index `v2` chuẩn (có `global/index.faiss`, `paths.jsonl`, `objects/index.faiss`, `objects.jsonl`, `processed.jsonl`), chạy nâng cấp sang `v3`: có bản backup trong `index/backups/`, tổng số vector và giá trị từng vector khớp `np.allclose(..., atol=1e-6)`, `embed_calls == 0`.
- [ ] **V12 — `doctor merge --two-way` & Chặn gộp nhầm Model khác loại**:
  - Kiểm chứng `doctor merge --two-way` đồng bộ chính xác 2 thư mục index rời nhau.
  - Kiểm chứng khi gộp index `ViT-B-32 (512d)` với index `ViT-B-32-SigLIP2-256 (768d)`: lệnh trả lỗi rõ ràng, không chép bất kỳ file nào làm bẩn index đích.
- [ ] **V13 — Toàn bộ bộ test hồi quy hiện có (`pytest -q tests`) PASS 100%**.
