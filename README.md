# Image Finder

Tìm ảnh theo nội dung (CLIP + FAISS), theo vật thể (YOLOv8) và theo mô tả chữ. Giao diện
launcher (Tkinter) + trang tìm kiếm trên trình duyệt (Gradio, chỉ chạy trong máy).

**Chạy được với tài khoản Windows thường (không có quyền Administrator)** trên Windows 10/11.

## Cài đặt cho người dùng (khuyên dùng)

1. Tải `ImageFinder-Setup-x.y.z.exe` (từ GitHub Actions → artifact, hoặc Releases).
2. Chạy file cài đặt — **không hỏi quyền Admin**, cài vào `%LOCALAPPDATA%\Programs\ImageFinder`.
3. Ở bước *Chọn tác vụ bổ sung* có thể chọn:
   - **Tự chạy Image Finder khi đăng nhập Windows** (ẩn dưới khay hệ thống),
   - **Tự bật Web tìm kiếm** để mở trang tìm ảnh tức thì,
   - **Tự cập nhật index cho ảnh mới** (chạy nền sau khi khởi động 1 phút).
4. Đã dùng bản portable cũ? Ở trang *Dữ liệu từ bản portable cũ* chọn thư mục bản cũ — lần
   mở đầu app dùng tiếp index cũ tại chỗ và nhập danh sách thư mục ảnh, cài đặt (cài im lặng:
   `/LEGACYDIR="D:\ImageFinder"`).
5. Mở app → *Thêm thư mục…* → *Cập nhật index* → *Mở trang tìm kiếm*.

### Kế thừa bản portable cũ

Trong app: *Thư viện ảnh* (hoặc *Bảo trì index*) › **Nhập từ bản cũ…** → chọn thư mục có
`run_portable.bat` / `imagefinder_config.ini`. Hộp thoại xem trước số ảnh trong index, thư mục
ảnh, ổ đĩa, cảnh báo nếu index tạo bằng model khác; chọn **Dùng tại chỗ** (cần quyền ghi vào
thư mục cũ) hoặc **Sao chép** sang `%LOCALAPPDATA%\ImageFinder\index` (kiểm tra dung lượng
trống, có tiến trình, huỷ được). Sau khi nhập app tự *Kiểm tra nhanh*, đề xuất *Sửa index* và
*Kiểm tra sâu & sửa* nếu index cũ bị lệch. Lần cập nhật index sau chỉ xử lý ảnh mới.

### Ổ mạng (SMB / NAS) và OneDrive / Google Drive

- **🌐 Thêm ổ mạng…**: nhập `\\nas\photos` (hoặc chọn ổ đã map), tài khoản/mật khẩu tuỳ chọn.
  Kết nối bằng `WNetAddConnection2W` không gán ký tự ổ; mật khẩu lưu trong **Windows Credential
  Manager** của user (không nằm trong INI). App tự kết nối lại khi khởi động (kể cả chạy cùng
  Windows) trước khi bật Web tìm kiếm / tự cập nhật index; lỗi chỉ báo ở khay hệ thống.
- Thêm thư mục trên ổ map (`Z:\...`) được tự đổi sang đường dẫn UNC gốc; nếu index đã có ảnh
  theo `Z:` app đề nghị đổi đường dẫn trong index (`doctor remap`) thay vì index lại.
- Mất kết nối giữa chừng khi index: phần đã làm được lưu, ảnh còn lại trên share đó để lần sau
  (không bị coi là đã xoá). Số luồng đọc ảnh / share: `[SCAN] network_workers` (mặc định 4).
- **☁ OneDrive / Google Drive ▾**: tự dò thư mục OneDrive (cá nhân + công ty), Google Drive for
  desktop, Dropbox. File *chỉ có trên mây* (Files On-Demand) mặc định **được bỏ qua** — không bị
  tải về máy, không bị gỡ khỏi index; bật *Cài đặt nâng cao › Cho phép tải về các file chỉ có
  trên mây* nếu muốn index cả chúng.

### Google Drive / OneDrive không cần cài app đồng bộ (qua API)

*☁ OneDrive / Google Drive ▾ › Kết nối Google Drive / OneDrive (không cần cài app)…*: đăng nhập
trong trình duyệt (một lần), chọn thư mục trên mây, app liệt kê và đọc ảnh qua API — không gắn
ổ đĩa, không tải cả thư viện về máy (chỉ tải ảnh thu nhỏ ~1024 px để index, chỉnh ở *Cài đặt*).

- **OAuth client:** bản phát hành có thể đóng gói sẵn (`packaging/cloud_clients.json`, CI tạo từ
  secrets `IMAGEFINDER_GOOGLE_CLIENT_ID/SECRET`, `IMAGEFINDER_MS_CLIENT_ID`). Nếu không có, app
  hướng dẫn user tự tạo:
  - Google: Google Cloud Console › bật *Google Drive API* › *OAuth client ID* loại **Desktop app**
    › tải `client_secret_*.json` và chọn nó trong app. Scope `drive.readonly`. Ở chế độ
    *Testing* token hết hạn sau 7 ngày → nên chuyển *In production* (cảnh báo "unverified app"
    là bình thường khi chỉ mình dùng).
  - Microsoft: Entra admin center › *App registrations* › tài khoản "any organizational directory
    and personal Microsoft accounts", nền tảng *Mobile and desktop applications* với redirect
    `http://localhost`, *Allow public client flows = Yes*, quyền `Files.Read`, `User.Read`,
    `offline_access` → nhập *Application (client) ID* vào app.
- Token lưu mã hoá **DPAPI** theo user Windows (`%LOCALAPPDATA%\ImageFinder\cloud`) — khởi động
  lại máy không phải đăng nhập lại; không cần Admin.
- Mất mạng / hết lượt gọi API / token hết hạn khi index: không gỡ ảnh khỏi index, phần còn lại
  để lần sau. Ảnh đã có bản đồng bộ trên máy thì không index lần hai.
- Trang tìm kiếm: ảnh xem trước được cache (`[CLOUD] thumb_cache_mb`, mặc định 512 MB); *Mở ảnh*
  mở ảnh gốc trên Google Drive / OneDrive trong trình duyệt.

Bản cài đã đóng gói sẵn Python, thư viện, model CLIP và YOLO (máy đích không cần Internet,
không cần cài Python hay VC++ Redistributable).

Có thể bật/tắt khởi động cùng Windows bất cứ lúc nào trong tab **Khởi động cùng Windows**
của app. Nếu từng tắt trong *Task Manager › Startup apps*, app sẽ báo và bật lại được.

Gỡ cài đặt: *Settings › Apps* (không cần Admin). Trình gỡ hỏi có xoá luôn dữ liệu index không.

### Vì sao chạy được không cần Admin

| Thành phần | Vị trí / cơ chế | Cần Admin? |
|---|---|---|
| Chương trình | `%LOCALAPPDATA%\Programs\ImageFinder` (Inno Setup `PrivilegesRequired=lowest`) | Không |
| Cấu hình, index, model tải thêm, log, file tạm | `%LOCALAPPDATA%\ImageFinder` | Không |
| Khởi động cùng Windows | `HKCU\...\CurrentVersion\Run` (dự phòng: shortcut trong thư mục Startup của user) | Không |
| Web tìm kiếm | chỉ lắng nghe `127.0.0.1` → không bật hộp thoại Firewall | Không |
| VC++ runtime | DLL đặt cạnh exe (app-local) | Không |
| Chỉ 1 phiên chạy | mutex `Local\` + socket 127.0.0.1 | Không |
| Dừng tiến trình | chỉ tiến trình con của chính app (`taskkill /PID`) | Không |

App không bao giờ ghi vào thư mục cài đặt, không `pip install` lúc chạy, không tạo venv,
và đặt `YOLO_CONFIG_DIR`, `GRADIO_TEMP_DIR`, `HF_HOME`, `TORCH_HOME` về thư mục dữ liệu của user.

Lưu ý: nếu công ty dùng AppLocker/SRP chặn chạy exe trong `%LOCALAPPDATA%`, hãy nhờ IT cho phép
thư mục cài đặt hoặc dùng bản portable đặt ở thư mục được phép.

## Chạy từ source (portable / dev)

Cần Python 3.11+ (cài bản *Install for me only* là đủ, không cần Admin).

- `0.launcher.vbs` — chạy không hiện console (lần đầu sẽ hiện console để cài thư viện).
- `run_portable.bat` — tạo `.venv`, cài torch CPU + `requirements.txt` (chỉ khi thay đổi), mở app.

Ở chế độ này cấu hình và index nằm ngay trong thư mục repo (giữ tương thích bản portable cũ:
`imagefinder_config.ini`, `index/`, `yolov8s.pt` cạnh app vẫn được dùng).

Dòng lệnh (chạy từ thư mục repo):

```bat
.venv\Scripts\python -m imagefinder index  --root D:\Anh --out index --mode both
.venv\Scripts\python -m imagefinder search --index index --port 7860
.venv\Scripts\python -m imagefinder doctor check  --index index
.venv\Scripts\python -m imagefinder doctor repair --index index [--prune-missing]
.venv\Scripts\python -m imagefinder doctor import --from D:\ImageFinder_cu [--copy] [--index <đích>]
.venv\Scripts\python -m imagefinder doctor remap  --index index --from Z:\ --to \\nas\photos
.venv\Scripts\python -m imagefinder doctor verify --index index --fix
```

### GPU (CUDA)

```bat
.venv\Scripts\python -m pip install --force-reinstall --index-url https://download.pytorch.org/whl/cu121 torch torchvision
```

rồi chọn `auto`/`cuda` trong *Cài đặt nâng cao*. Nếu không có GPU, app tự quay về CPU.

## Build bản cài

- Tự động: GitHub Actions `.github/workflows/build-windows.yml` (build PyInstaller, đóng gói
  model, chạy thử exe đã đóng gói, build Inno Setup, cài/gỡ thử ở chế độ per-user).
- Thủ công trên Windows: `build_installer.bat` (cần Python 3.11 và Inno Setup 6.5+, đều cài
  được không cần Admin).

## Cấu trúc

```
ImageFinder.pyw            điểm vào (GUI) — cũng là entry của PyInstaller
imagefinder/
  launcher.py              giao diện launcher (tab Thư viện / Tìm kiếm / Khởi động / Cài đặt / Bảo trì)
  indexer.py               quét ảnh & tạo index (global + vật thể trong 1 lượt)
  search_app.py            web tìm kiếm (Gradio)
  index_store.py           lưu FAISS + JSONL an toàn khi crash, tự sửa lệch
  doctor.py                kiểm tra / sửa / kiểm tra sâu index
  models.py                nạp CLIP / YOLO, chọn thiết bị, tìm trọng số
  imaging.py               đọc ảnh (xoay EXIF, giải mã JPEG nhanh)
  drives.py                chuẩn hoá ổ đĩa / share mạng
  netdrive.py              kết nối share SMB, Credential Manager, ổ map -> UNC
  clouddrives.py           dò OneDrive / Google Drive / Dropbox, nhận diện file chỉ-trên-mây
  cloud/                   Google Drive / OneDrive qua API: OAuth loopback+PKCE, token DPAPI,
                           gdrive.py, onedrive.py, cache ảnh xem trước
  legacy.py                nhập cài đặt + index từ bản portable cũ
  config.py                cấu hình INI
  paths.py                 thư mục chương trình / dữ liệu (per-user hoặc portable)
  autostart.py             khởi động cùng Windows (HKCU)
  winutil.py               tiến trình ẩn, 1 phiên chạy, cổng trống
packaging/                 PyInstaller spec, script build, tải model
installer/                 Inno Setup script + tiếng Việt
tests/                     pytest (không cần torch)
```

## Định dạng index

```
index/global/index.faiss     IndexFlatIP (vector CLIP đã chuẩn hoá)
index/global/paths.jsonl     {"path","drive","phash","mtime","size"} — dòng i ↔ vector i
                             (ảnh trên mây: path = gdrive://… / onedrive://…, thêm "url","purl")
index/objects/index.faiss
index/objects/objects.jsonl  {"path","box","label","conf","drive","mtime","size"}
index/objects/processed.jsonl  ảnh đã chạy YOLO (kể cả ảnh không có vật thể)
index/*/meta.json            phiên bản, model, số lượng
```

Index của bản cũ được đọc trực tiếp và tự chuyển đổi (gộp `index_chunk_*.faiss` còn sót,
gộp `hashes.jsonl` vào `paths.jsonl`, cắt phần lệch) ở lần cập nhật đầu tiên. Nếu index cũ
từng bị lệch nội dung (ảnh mới tìm không ra), dùng *Bảo trì index › Kiểm tra sâu & sửa*.

## Việc tiếp theo

Xem [TODO.md](TODO.md): kiểm thử trên máy Windows thật bằng tài khoản User thường, đo chất
lượng tìm kiếm với model thật, kiểm thử Google Drive / OneDrive qua API với tài khoản thật,
cập nhật tăng dần bằng `changes` / `delta`.
