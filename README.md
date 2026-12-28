<div align="center">

<img src="assets/icon.png" alt="Yet Another Image Finder Logo" width="96" />

# Yet Another Image Finder

**Tìm ảnh bằng ngữ nghĩa, vật thể và tiếng Việt — ngay trên máy, NAS SMB, Google Drive và OneDrive.**  
*Desktop App hiện đại · Chạy hoàn toàn với tài khoản Windows thường (Zero-Admin) · Nhanh, riêng tư, bền bỉ.*

[![Version](https://img.shields.io/badge/version-4.1.0-f59e0b?style=for-the-badge)](imagefinder/__init__.py)
[![Platform](https://img.shields.io/badge/Windows-10%20%2F%2011%20(User--mode)-0284c7?style=for-the-badge&logo=windows)](installer/ImageFinder.iss)
[![Python](https://img.shields.io/badge/Python-3.11%2B-10b981?style=for-the-badge&logo=python&logoColor=white)](requirements.txt)
[![AI](https://img.shields.io/badge/CLIP%20%C2%B7%20SigLIP%202%20%C2%B7%20YOLOv8%20%C2%B7%20FAISS-8b5cf6?style=for-the-badge)](imagefinder/models.py)
[![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL--3.0-blue?style=for-the-badge)](LICENSE)

<p>
  <strong>🇻🇳 Tiếng Việt</strong> &middot; <a href="README.en.md">🇬🇧 English</a>
</p>

</div>

---

> *"Đừng nhớ tên file nữa — hãy tìm mẫu ghế gỗ, đèn thả trần, mặt tiền kiến trúc, hay một chi tiết nhỏ nằm góc ảnh trong hàng chục nghìn tấm hình chỉ trong vài mili-giây."*

**Yet Another Image Finder (v4.1.0)** kết hợp sức mạnh tìm kiếm ảnh ngữ nghĩa & vật thể với một **Desktop App Studio thống nhất** (FastAPI + WebView2 / Edge App Mode + System Tray), hỗ trợ **tìm kiếm tiếng Việt** (SigLIP 2 / XLM-RoBERTa), **khoanh vùng vật thể trực tiếp trên ảnh mẫu**, **cache thumbnail trên đĩa**, và **kết nối trực tiếp Google Drive API + OneDrive (Microsoft Graph)** không cần cài client đồng bộ.

---

## Tính năng nổi bật

<table>
<tr>
<td width="50%" valign="top">

### Desktop Studio gọn & mượt
- **1 cửa sổ duy nhất**: chạy trên `pywebview` (WebView2 native) hoặc tự fallback sang Edge/Chrome `--app=`, đồng bộ icon trên thanh tiêu đề, taskbar & khay hệ thống.
- **Khay hệ thống & Autostart**: thu nhỏ xuống System Tray (`pystray`), tự khởi động cùng Windows qua `HKCU` không cần quyền Admin.
- **Darkroom / Light Theme**: giao diện studio co giãn linh hoạt theo kích thước cửa sổ, phím tắt Lightbox (`←` `→` `Esc`), dán ảnh `Ctrl+V` hoặc kéo thả mọi nơi.
- **Tiến độ real-time & Tự cập nhật 1 chạm**: thanh trạng thái SSE nổi hiển thị tốc độ (`ảnh/s`), ETA, log trực tiếp và kiểm tra bản cập nhật từ GitHub Releases có xác thực `SHA-256`.

</td>
<td width="50%" valign="top">

### Tìm kiếm đa phương thức thông minh
- **Chữ · Ảnh · Kết hợp Ảnh + Chữ**: tuỳ chỉnh thanh trượt trọng số Ảnh ↔ Chữ và **Negative Prompt** để loại trừ nội dung không mong muốn.
- **Hỗ trợ tiếng Việt tự nhiên**: chọn preset **Google SigLIP 2** hoặc **Multilingual CLIP XLM-R** ngay trong cài đặt (vẫn giữ tương thích 100% index `ViT-B-32` cũ).
- **Khoanh vùng & chọn vật thể tương tác**: YOLOv8 tự phát hiện các vật thể trên ảnh mẫu để bạn click chọn, hoặc kéo chuột **crop vùng bất kỳ** trên canvas.
- **Bộ lọc thực chiến**: lọc theo nguồn (Local / SMB / Google Drive / OneDrive), thư mục con, nhãn YOLO, ngưỡng độ khớp (`%`), khử ảnh gần trùng (`pHash`).

</td>
</tr>
<tr>
<td width="50%" valign="top">

### Đa nguồn dữ liệu (Local · NAS · Cloud)
- **Thêm nhanh 1 chạm & Đường dẫn dài**: tự gợi ý `Pictures`, thư mục Cloud đang đồng bộ và ổ NAS đã map; hỗ trợ chuẩn `\\?\` cho đường dẫn `> 260` ký tự và tự xoay ảnh đúng chuẩn EXIF.
- **NAS / Ổ mạng SMB**: kết nối UNC `\\nas\library` qua `WNetAddConnection2W` không cần gán ký tự ổ, lưu mật khẩu an toàn trong **Windows Credential Manager**, tự kết nối lại khi khởi động, mất mạng giữa chừng tự lưu phần đã index.
- **Cloud đồng bộ sẵn**: dùng nút **☁ Thư mục Cloud trên máy** để tự dò OneDrive, Google Drive for desktop, Dropbox; mặc định bỏ qua file *chỉ-trên-mây* (Files On-Demand) để không kéo hàng trăm GB về máy.
- **Cloud API (Nâng cao)**: tuỳ chọn kết nối trực tiếp Google Drive API & OneDrive (Microsoft Graph) qua OAuth 2.0 PKCE + mã hoá token DPAPI cho nhu cầu nâng cao.

</td>
<td width="50%" valign="top">

### Lõi index bền bỉ & Doctor tự sửa
- **Atomic Commit + Crash-safe**: vector FAISS và metadata JSONL ghi theo giao thức journal `rewrite.pending` + `fsync`, tắt ngang/mất điện không hỏng index.
- **`IndexLock` chống xung đột**: khoá file non-blocking ngăn 2 tiến trình ghi đè index cùng lúc.
- **Cache thumbnail LRU trên đĩa**: lưu đệm ảnh thu nhỏ trên đĩa giúp duyệt lại ảnh trên NAS, Google Drive và OneDrive tức thì.
- **Bộ công cụ `doctor`**: `check`, `repair`, `verify --fix` (kiểm tra lệch nội dung), `remap` (đổi `Z:\` sang `\\nas\share` không phải index lại), `import` (kế thừa bản portable cũ).

</td>
</tr>
</table>

### Tìm tệp theo tên

Tab **Tìm tệp** tìm mọi tệp liên quan theo tên tệp và tên thư mục, trên ổ máy lẫn NAS, ra kết quả trong lúc gõ. Bấm một ảnh ở tab **Tìm ảnh** thì cột phải hiện luôn các tệp cùng thư mục: bản vẽ, mô hình 3D, báo giá.

- **Loại tệp bật sẵn:** PDF, Office, AutoCAD / Revit / Navisworks / IFC, 3D (3ds Max, SketchUp, Rhino, Blender, FBX, STEP, SolidWorks, Inventor...), ảnh và đồ hoạ (PSD, AI, SVG, EXR...). Các loại khác (CNC, tệp nén, video, mã nguồn & văn bản...) chỉ được quét khi bạn bật.
- **Không cần dấu, thứ tự từ tuỳ ý:** `phong khach 1234`. Cú pháp: `"đúng cụm"`, `*.dwg`, `a|b`, `!loại trừ`, `ext:max;skp`, `size:>10mb`, `dm:thisweek`, `path:khách`, `folder:sofa`, `file:sofa`. Thư mục có tên khớp nằm chung kết quả với tệp.
- **Thao tác ngay trên kết quả:** kéo thả tệp sang Teams, email, Explorer (luôn là chép, không dời tệp gốc), chuột phải, chọn nhiều bằng Ctrl / Shift, chép và cắt tệp (Ctrl+C, Ctrl+X), đổi tên (F2), xoá vào Thùng rác (Delete). Ổ mạng không có Thùng rác nên app hỏi riêng trước khi xoá hẳn.
- **Dùng cho cả ổ đĩa:** thêm `C:\`, `D:\` để tìm trên toàn máy, không cần quyền Admin. *Thư mục bỏ qua* (sửa được) loại sẵn `node_modules`, `.git`, `AppData\Local`... Cả ổ đĩa mặc định chỉ dùng để tìm tệp, không đưa vào index ảnh.
- **Tự cập nhật:** theo dõi thư mục bằng thông báo của Windows, quét đối soát khi mở app, khi có mạng lại và mỗi 6 giờ. Ổ NTFS trong máy dùng nhật ký của ổ để chỉ đọc lại phần đã đổi lúc app tắt. Mất mạng thì giữ danh sách cũ.
- **Nhẹ và riêng tư:** chỉ đọc tên, kích thước, ngày sửa; không mở nội dung, không tự ghi gì lên NAS (trừ khi chính bạn đổi tên / xoá tệp). Danh sách nằm ở `<thư mục dữ liệu>\catalog` trên máy bạn, xoá đi lúc nào cũng được.
- **Chọn theo nguồn:** ở *Thư viện & Nguồn*, mỗi nguồn dùng cho **Ảnh** (index AI), **Tệp** (tìm tên), hoặc cả hai.

---

## Kiến trúc tổng quan

```mermaid
flowchart LR
    UI["Desktop Studio UI (HTML/CSS/JS)"] <-->|REST + SSE| API["FastAPI Backend (127.0.0.1)"]
    Shell["Desktop Shell (WebView2 / Edge App Mode + Tray)"] --> UI
    API --> Search["SearchEngine (CLIP / SigLIP 2 + YOLO + FAISS)"]
    API --> Updater["Auto-Updater (GitHub Releases + SHA-256)"]
    API --> Cache["ThumbCache (WebP & Cloud LRU)"]
    API -->|Spawn + @@Events| Worker["Worker Subprocess (indexer / doctor)"]
    Worker --> Store["VectorStore (FAISS + JSONL + IndexLock)"]
    Worker --> Sources["Local Disk · SMB/NAS · Google Drive API · OneDrive API"]
    Search --> Store
```

---

## Các Model AI hỗ trợ

Chọn trực tiếp trong tab **Cài đặt & Model** của ứng dụng:

| Preset | Model / Pretrained | Ngôn ngữ | Dim | Ghi chú |
|---|---|---|---:|---|
| **CLIP ViT-B/32** *(Mặc định)* | `ViT-B-32` / `laion2b_s34b_b79k` | Tiếng Anh | 512 | Nhanh, nhẹ, tương thích 100% index v1/v2 cũ |
| **CLIP ViT-B/16** | `ViT-B-16` / `laion2b_s34b_b88k` | Tiếng Anh | 512 | Chi tiết tốt hơn ViT-B/32 |
| **Google SigLIP 2 B/32** | `ViT-B-32-SigLIP2-256` / `webli` | **Tiếng Việt** + Đa ngôn ngữ | 768 | Khuyên dùng nếu tìm bằng tiếng Việt |
| **Google SigLIP 2 B/16** | `ViT-B-16-SigLIP2-256` / `webli` | **Tiếng Việt** + Đa ngôn ngữ | 768 | Chính xác rất cao cho tiếng Việt & Anh |
| **Multilingual CLIP XLM-R** | `xlm-roberta-base-ViT-B-32` / `laion5b_s13b_b90k` | **Tiếng Việt** + 100+ ngôn ngữ | 512 | Nền tảng XLM-RoBERTa |

> [!NOTE]
> Đổi sang model khác (ví dụ từ `ViT-B-32` sang `SigLIP 2`) yêu cầu chọn thư mục index mới hoặc tạo lại index cũ vì số chiều / không gian vector khác nhau.

### Model nhận diện vật thể (YOLO Detector)

| Preset | Trọng số | Số lớp | Ghi chú |
|---|---|---:|---|
| **YOLOv8s OpenImages V7** *(Mặc định)* | `yolov8s-oiv7.pt` | **600** | Nhận diện phong phú đồ nội thất, ngoại thất, đèn, tủ kệ, kiến trúc… |
| **YOLO11s COCO** | `yolo11s.pt` | 80 | Gọn nhẹ, xử lý nhanh trên CPU |
| **YOLOv8s COCO** | `yolov8s.pt` | 80 | Tương thích index v1/v2 cũ |

---

## Cài đặt & Sử dụng nhanh

### Cách 1: Dùng bản cài đặt Windows (Khuyên dùng)
1. Tải `ImageFinder-Setup-x.y.z.exe` từ trang **Releases** (hoặc artifact của GitHub Actions).
2. Chạy cài đặt — **không hỏi quyền Admin**, cài vào `%LOCALAPPDATA%\Programs\ImageFinder`.
   - Bản cài đã đóng gói sẵn Python, thư viện, model CLIP mặc định và `yolov8s-oiv7.pt` — chạy offline ngay lập tức.
   - Ở trang *Dữ liệu từ bản portable cũ*, bạn có thể chọn thư mục bản cũ để kế thừa index và cài đặt (hỗ trợ cài im lặng với `/LEGACYDIR="D:\ImageFinder"`).
   - **Tự kiểm tra & cập nhật 1 chạm**: khi có bản Release mới trên GitHub, app tự kiểm tra mã `SHA-256` từ `SHA256SUMS.txt` trước khi chạy bộ cài cập nhật.
3. Mở **Yet Another Image Finder** → tab **Thư viện & Nguồn** → thêm thư mục / NAS / Google Drive / OneDrive → **Cập nhật index** → chuyển sang **Tìm kiếm**.

### Cách 2: Chạy từ Source (Portable / Dev)
Yêu cầu **Python 3.11+** (cài chế độ *Install for me only* là đủ, không cần Admin):

- **Tạo `.venv`, cài thư viện lần đầu & mở app:** chạy `run_portable.bat`
- **Mở nhanh không hiện console (khi đã có `.venv`):** chạy đúp `ImageFinder.pyw` (hoặc `run_portable.bat`)

Khi chạy từ source, file cấu hình `imagefinder_config.ini` và `index/` nằm ngay trong thư mục repo để giữ tương thích hoàn toàn với bản portable cũ.

#### Tăng tốc bằng card đồ hoạ (tự động)
Không phải cài gì thêm: ở chế độ **Tự động**, khi index từ 64 ảnh trở lên app thử card rời có sẵn qua DirectML (NVIDIA, AMD, Intel Arc). Card chỉ được dùng nếu cho đúng kết quả như CPU và nhanh hơn rõ rệt. Card không hợp, treo hay gặp sự cố giữa chừng thì app tự chuyển sang CPU và làm tiếp, không mất ảnh nào. Lần đầu mất khoảng 20 giây chuẩn bị và 400 MB trong thư mục dữ liệu.

#### Dùng CUDA (tuỳ chọn, chạy từ mã nguồn)
```bat
.venv\Scripts\python.exe -m pip install --force-reinstall --index-url https://download.pytorch.org/whl/cu121 torch torchvision
```
Sau đó vào **Cài đặt & Model › Thiết bị** chọn `auto` hoặc `cuda`.

---

## Kết nối Ổ mạng NAS, Cloud đồng bộ & Cloud API

### 1. Ổ mạng NAS / SMB
- Dùng **🌐 Ổ mạng SMB…** để nhập `\\nas\library` (hoặc chọn nhanh từ ổ đã map `Z:` trong mục gợi ý).
- Mật khẩu lưu vào **Windows Credential Manager**, không nằm trong file INI. Có nút **Ngắt & xoá mật khẩu** ngay trong hộp thoại khi cần đổi tài khoản.
- Nếu trước đây bạn từng index qua ổ map `Z:\`, app tự nhận diện và đề nghị **Remap** sang `\\nas\library` để không phải index lại.

### 2. Thư mục Cloud đang đồng bộ trên máy (Khuyên dùng)
- Nếu bạn đã cài **OneDrive**, **Google Drive for desktop** hoặc **Dropbox**, bấm **☁ Thư mục Cloud trên máy** (hoặc chọn chip gợi ý dưới danh sách nguồn) → **➕ Thêm ngay** hoặc chọn thư mục con.
- Không cần tạo OAuth Client trên Cloud Console; app tự bỏ qua file *chỉ-trên-mây* (Files On-Demand) để tránh tải tràn ổ cứng.

### 3. Cloud API (Nâng cao — không cần cài app đồng bộ)
1. Trong **Thư viện & Nguồn › 🔗 Cloud API (Nâng cao)**:
   - **Google Drive**: nhập file `client_secret_*.json` (OAuth Desktop app đã bật Google Drive API) hoặc Client ID/Secret.
   - **OneDrive (Microsoft 365)**: nhập Application (client) ID từ Microsoft Entra (Public client, redirect `http://localhost`, quyền `Files.Read` + `offline_access`).
2. Bấm **🔑 Đăng nhập tài khoản mới** → duyệt thư mục **My Drive / Shared drives / OneDrive** → **Thêm thư mục đang mở vào thư viện**.

> [!TIP]
> Token Cloud API được mã hoá bằng **Windows DPAPI** (`CryptProtectData`) theo tài khoản Windows của bạn. Nếu mất mạng hoặc token hết hạn lúc index, app tự giữ nguyên dữ liệu cũ (không xoá nhầm ảnh khỏi index), và tự bỏ qua các file đã có bản đồng bộ trên đĩa.

---

## Công cụ dòng lệnh (CLI)

Chạy bằng `.venv\Scripts\python.exe -m imagefinder <lệnh>` (hoặc `ImageFinderWorker.exe <lệnh>` với bản cài đặt):

```bat
python -m imagefinder                                  # Mở Desktop App
python -m imagefinder index  --root D:\Assets --out index --mode both --yolo-model yolov8s-oiv7.pt
python -m imagefinder search --index index --port 7860 --open-browser
python -m imagefinder doctor check  --index index
python -m imagefinder doctor repair --index index [--prune-missing]
python -m imagefinder doctor verify --index index [--fix] [--device cpu]
python -m imagefinder doctor import --from D:\ImageFinder_cu [--copy] [--index <đích>]
python -m imagefinder doctor remap  --index index --from Z:\ --to \\nas\library
```

---

## Vì sao chạy được hoàn toàn không cần Admin?

| Thành phần | Cơ chế / Vị trí | Cần Admin? |
|---|---|---|
| Chương trình | `%LOCALAPPDATA%\Programs\ImageFinder` (`PrivilegesRequired=lowest`) | Không |
| Dữ liệu, index, cache, token DPAPI | `%LOCALAPPDATA%\ImageFinder` | Không |
| Khởi động cùng Windows | `HKCU\...\CurrentVersion\Run` (dự phòng: Startup folder của user) | Không |
| Backend nội bộ | Chỉ lắng nghe `127.0.0.1` (không kích hoạt Firewall) | Không |
| Mật khẩu NAS & Token Cloud | Windows Credential Manager (`CredWriteW`) & DPAPI (`CryptProtectData`) | Không |
| Chỉ 1 phiên chạy | Mutex `Local\` + socket loopback `127.0.0.1` | Không |
| Đường dẫn dài > 260 ký tự | Tiền tố Win32 `\\?\` (không cần sửa Registry HKLM) | Không |
| Tự động cập nhật | Tải vào `%LOCALAPPDATA%\ImageFinder\tmp`, xác thực SHA-256, cài đè per-user | Không |

---

## Cấu trúc mã nguồn & Định dạng Index

```text
ImageFinder.pyw              Điểm vào GUI Desktop App (cũng là entry PyInstaller)
imagefinder/
  desktop.py                 Vỏ Desktop App (pywebview / Edge App Mode + pystray)
  server.py                  Backend FastAPI (REST + SSE real-time + dialogs)
  web/                       Giao diện Studio offline (index.html, app.css, app.js)
  search_app.py              Lõi tìm kiếm CLIP/SigLIP + FAISS + YOLO + crop/filter
  indexer.py                 Quét ảnh (Local/SMB/Cloud/API) & tạo index
  cloud/                     Google Drive API & OneDrive (Microsoft Graph) dùng chung
  thumbs.py                  Cache thumbnail WebP LRU trên đĩa
  shellicons.py              Icon loại tệp đọc từ Windows theo đuôi
  index_store.py             FAISS + JSONL atomic commit, journal & IndexLock
  doctor.py                  Kiểm tra / sửa / verify / import / remap index
  models.py                  Nạp CLIP / SigLIP 2 / XLM-R / YOLO, tối ưu prompt
  imaging.py                 Đọc ảnh an toàn (EXIF transpose, JPEG draft, long_path)
  drives.py                  Chuẩn hoá ổ đĩa / SMB / gdrive:// / onedrive://
  netdrive.py                Kết nối SMB (WNetAddConnection2W) & Credential Manager
  clouddrives.py             Dò OneDrive / Google Drive / Dropbox & nhận diện placeholder
  legacy.py                  Kế thừa cài đặt & index từ bản portable cũ
  config.py                  Cấu hình INI
  paths.py                   Quản lý thư mục chương trình / dữ liệu (per-user & portable)
  autostart.py               Khởi động cùng Windows (HKCU)
  updater.py                 Kiểm tra & tự cập nhật từ GitHub Releases (xác thực SHA-256)
  winutil.py                 Quản lý tiến trình con, SingleInstance, cổng trống
packaging/                   PyInstaller spec, script tải model
installer/                   Inno Setup script (Tiếng Việt + Tiếng Anh)
tests/                       Bộ kiểm thử pytest (149+ test cases, không cần torch)
```

<details>
<summary>Chi tiết định dạng lưu trữ Index trên đĩa</summary>

```text
index/global/index.faiss       IndexFlatIP (vector CLIP/SigLIP đã chuẩn hoá L2)
index/global/paths.jsonl       {"path","drive","phash","mtime","size",...} — dòng i ↔ vector i
index/objects/index.faiss      IndexFlatIP cho từng vật thể YOLO đã crop
index/objects/objects.jsonl    {"path","box","wh","ref","label","conf","drive","mtime","size",...}
index/objects/processed.jsonl  Ảnh đã chạy YOLO (tránh quét lại ảnh không có vật thể)
index/*/meta.json              Phiên bản định dạng, model, pretrained, số lượng, dim
```

</details>

---

## Kiểm thử & Build bản cài

```bat
:: Chạy bộ test tự động (không cần torch/GPU)
python -m pytest -q tests

:: Build bộ cài Windows thủ công (cần Python 3.11+ và Inno Setup 6.5+)
build_installer.bat
```

GitHub Actions (`.github/workflows/build-windows.yml`) tự động chạy `pytest`, đóng gói PyInstaller, tải model, chạy smoke test `ImageFinderWorker.exe` (xác minh app không ghi vào thư mục cài đặt), build `ImageFinder-Setup-*.exe` và thử cài/gỡ per-user.

---

## Giấy phép (License)

Dự án được phát hành theo giấy phép **[GNU Affero General Public License v3.0 (AGPL-3.0)](LICENSE)** (tương thích với thư viện `ultralytics`).

---

## Việc tiếp theo

Xem [TODO.md](TODO.md) để theo dõi danh sách kiểm thử thực tế trên Windows User thường với tài khoản Google / OneDrive thật.
