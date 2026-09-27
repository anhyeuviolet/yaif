# TODO — các phiên làm việc sau

Quy ước: mỗi mục có **Mục tiêu**, **Hiện trạng**, **Việc cần làm**, **Tiêu chí xong**.
Mọi thay đổi phải giữ nguyên nguyên tắc: chạy được với tài khoản User thường (không
Admin), không ghi vào thư mục cài đặt, không phá index hiện có.

---

## 1. Kế thừa dữ liệu từ bản portable cũ

**Mục tiêu:** trỏ vào thư mục cài bản portable cũ (có `run_portable.bat`,
`imagefinder_config.ini`, `index\`) để dùng tiếp index và cài đặt, không phải index lại.

**Hiện trạng:**
- Định dạng index mới đọc được index cũ và tự chuyển đổi ở lần cập nhật đầu
  (`imagefinder/index_store.py`: gộp `index_chunk_*.faiss`, gộp `hashes.jsonl`, cắt phần lệch).
- Đã có thể chọn tay thư mục `index\` cũ bằng nút **Chọn…** ở tab *Thư viện ảnh*,
  nhưng danh sách thư mục ảnh, thông số YOLO… trong `imagefinder_config.ini` cũ
  không được nhập theo.

**Việc cần làm:**
- [x] Nút **"Nhập từ bản cũ…"** (tab *Thư viện ảnh* hoặc *Bảo trì index*): chọn thư mục
      bản cũ → tự nhận diện `imagefinder_config.ini` và thư mục index (đọc
      `SCAN/index_directory`, nếu không có thì dùng `<thư mục>\index`).
- [x] Hộp thoại xem trước: số ảnh trong index global/objects (đọc `meta.json` / đếm
      dòng), danh sách thư mục ảnh, ổ đĩa. Cho chọn:
  - **Dùng tại chỗ** (trỏ `index_directory` tới thư mục cũ — cần kiểm tra ghi được), hoặc
  - **Sao chép** sang `%LOCALAPPDATA%\ImageFinder\index` (có thanh tiến trình, kiểm tra
    dung lượng trống trước khi chép).
- [x] Nhập từ config cũ: `image_roots`, `recent_*`, `DETECTION/*`, `device`, `batch_size`;
      bỏ qua khoá không còn dùng (`MIGRATION`, `port_range_*` → `port`) — tái dùng
      `Config._migrate_legacy()` trong `imagefinder/config.py`.
- [x] Sau khi nhập: tự chạy `doctor check`; nếu lệch thì đề xuất `doctor repair` và
      *Kiểm tra sâu & sửa* (index cũ từng bị lỗi chunk ghi đè).
- [x] Cảnh báo nếu index cũ tạo bằng model khác (`VectorStore.check_model`).
- [x] Hỗ trợ dòng lệnh: `imagefinder doctor import --from <thư mục cũ> [--copy]`.
- [x] Installer: trang tuỳ chọn *"Đã dùng bản portable trước đây? Chọn thư mục để
      kế thừa"* (Inno Setup custom page) → ghi `index_directory` vào INI của user.

**Tiêu chí xong:** chọn thư mục portable cũ → mở tìm kiếm ra kết quả ngay, không
index lại; cập nhật index chỉ xử lý ảnh mới; test tự động với một thư mục portable
giả lập (config cũ + index có chunk mồ côi + `hashes.jsonl`).

**Đã làm:** `imagefinder/legacy.py`, nút *Nhập từ bản cũ…* (tab *Thư viện ảnh* và *Bảo trì
index*), `doctor import`, trang installer + `/LEGACYDIR=`. Installer không ghi thẳng
`index_directory` vào INI (Inno ghi INI theo mã ANSI, hỏng đường dẫn có dấu) mà ghi
`%LOCALAPPDATA%\ImageFinder\legacy_import.txt` (UTF-8); lần mở đầu launcher dùng tại chỗ index
cũ, nhập cài đặt, chạy check → đề xuất repair/verify. Test: `tests/test_legacy.py`; CI chạy
`doctor import` bằng exe đóng gói và cài im lặng với `/LEGACYDIR`.

---

## 2. Ổ mạng SMB và thư mục Drive online

**Mục tiêu:** index được ảnh trên NAS / ổ chia sẻ SMB và thư mục đồng bộ đám mây
(OneDrive, Google Drive for desktop, Dropbox…) mà không cần quyền Admin.

**Hiện trạng:**
- Thư mục ảnh đã nhận đường dẫn UNC `\\server\share\...` và ổ đã map (`Z:\`); lọc theo
  phân vùng hỗ trợ UNC (`imagefinder/drives.py`).
- Ổ mạng mất kết nối: không gỡ ảnh khỏi index (`ScanResult.prunable`), trang tìm kiếm
  bỏ qua nhanh (`SearchEngine.drive_online`).
- Chưa có giao diện kết nối/map ổ mạng, chưa lưu thông tin đăng nhập, chưa xử lý file
  "chỉ có trên mây" (placeholder).

### 2a. SMB / NAS
- [x] Hộp thoại **"Thêm ổ mạng…"**: nhập `\\server\share` (hoặc chọn từ danh sách ổ đã map
      của user), tuỳ chọn tài khoản/mật khẩu.
- [x] Kết nối bằng `WNetAddConnection2W` (ctypes, `mpr.dll`) hoặc `net use` — đều chạy
      được với quyền user; **không** dùng mapping cần Admin. Ưu tiên dùng UNC trực tiếp
      thay vì gán ký tự ổ (tránh ký tự ổ khác nhau giữa các phiên / tác vụ khởi động).
- [x] Lưu mật khẩu vào **Windows Credential Manager** của user (`CredWriteW`, kiểu
      `CRED_TYPE_DOMAIN_PASSWORD`, target `\\server`) — không lưu trong INI.
- [x] Khi khởi động (kể cả `--autostart`): tự kết nối lại các share đã lưu trước khi
      bật Web tìm kiếm / tự cập nhật index; nếu lỗi → thông báo khay, không chặn app.
- [x] Chuẩn hoá: nếu user thêm `Z:\...` là ổ map, lưu kèm UNC gốc
      (`WNetGetUniversalNameW`) để index không phụ thuộc ký tự ổ; cân nhắc migrate
      trường `drive` trong index (doctor).
- [x] Hiệu năng quét qua mạng: dùng `os.scandir` (đã có); thêm giới hạn luồng đọc ảnh
      riêng cho ổ mạng, timeout/thử lại khi mất kết nối giữa chừng (commit phần đã làm).

### 2b. Drive online (OneDrive / Google Drive / Dropbox)
- [x] Nút nhanh **"Thêm thư mục OneDrive / Google Drive"**: tự dò đường dẫn
      (`%OneDrive%`, `%OneDriveCommercial%`, registry
      `HKCU\Software\Microsoft\OneDrive\Accounts\*\UserFolder`,
      `HKCU\Software\Google\DriveFS` / ổ `G:\My Drive`, Dropbox `info.json`).
- [x] Xử lý file placeholder (Files On-Demand): kiểm tra thuộc tính
      `FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS (0x400000)` / `RECALL_ON_OPEN (0x40000)` /
      `OFFLINE (0x1000)` từ `DirEntry.stat().st_file_attributes`. Tuỳ chọn:
  - **Bỏ qua file chưa tải về** (mặc định — tránh kéo hàng trăm GB về máy), hoặc
  - **Cho phép tải về khi index** (cảnh báo dung lượng/băng thông).
- [x] Không coi file placeholder bị bỏ qua là "đã xoá" (không prune).
- [ ] (Tuỳ chọn, sau) Index trực tiếp qua API (Microsoft Graph / Google Drive API) cho
      máy không cài client đồng bộ — cần OAuth, lưu token trong Credential Manager.

**Đã làm:** `imagefinder/netdrive.py` (WNetAddConnection2W không gán ký tự ổ, CredWriteW —
target là *tên server* không kèm `\\`, đúng dạng Windows tự tra khi kết nối lại —,
WNetGetUniversalNameW, liệt kê ổ đã map), `imagefinder/clouddrives.py`, `doctor remap`
(đổi `Z:\...` → UNC trong index), `_NetGuard` trong indexer (giới hạn luồng / share, thử lại
lỗi mạng, share rớt → commit ngay, phần còn lại để lần sau), `[SCAN] download_cloud_files`,
`[NETWORK] shares`. Test: `tests/test_network_cloud.py`. Phần gọi Win32 **chưa được chạy trên
máy Windows thật** — xem mục 3.

**Tiêu chí xong:** thêm được `\\nas\photos` có mật khẩu → index → khởi động lại máy,
app tự kết nối lại và tìm được ảnh; thư mục OneDrive có file chỉ-trên-mây không bị
tải về khi index ở chế độ mặc định; tất cả chạy bằng tài khoản User thường.

---

## 3. Việc còn treo từ phiên trước

- [ ] Kiểm thử installer trên máy Windows 10/11 thật bằng **tài khoản User thường**
      (CI chạy tài khoản Admin): cài/gỡ, khởi động cùng Windows, khay hệ thống, launcher GUI.
- [ ] Kiểm thử trên Windows thật các phần mới (CI không có NAS / OneDrive / giao diện):
  - *Thêm ổ mạng…* với NAS có mật khẩu → khởi động lại máy → app tự kết nối lại (mục trong
    Credential Manager › Windows Credentials, target = tên server); lỗi 1219 khi đã có kết nối
    khác tài khoản.
  - Thêm thư mục trên ổ map `Z:` → tự đổi UNC, đề nghị `remap` khi index cũ có `Z:`.
  - OneDrive Files On-Demand: file *chỉ trên mây* không bị tải về khi index; bật tuỳ chọn thì
    có; Google Drive for desktop (ổ ảo `G:\My Drive`) được dò ra.
  - Trang installer *Dữ liệu từ bản portable cũ* (chọn thư mục, cảnh báo thư mục không hợp lệ)
    với đường dẫn có dấu tiếng Việt.
- [ ] Đo chất lượng tìm kiếm với model CLIP thật trên bộ ảnh thực tế (môi trường phát
      triển trước không tải được model).
- [x] Nâng các action GitHub lên bản chạy Node 24 (checkout@v5, setup-python@v6, cache@v5,
      upload-artifact@v6, action-gh-release@v3).
