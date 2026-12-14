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
- [x] (Tuỳ chọn, sau) Index trực tiếp qua API (Microsoft Graph / Google Drive API) cho
      máy không cài client đồng bộ — cần OAuth, lưu token trong Credential Manager.
      Google Drive: xem mục 4. OneDrive (Microsoft Graph): xem mục 5.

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
- [ ] Kiểm thử thật nguồn ảnh qua API (mục 4, 5) — CI không có tài khoản / giao diện:
  - Google: tạo OAuth client *Desktop app* → nạp `client_secret_*.json` → đăng nhập → chọn thư
    mục (cả Shared drive) → index → tìm, xem trước, *Mở ảnh*; khởi động lại máy vẫn không phải
    đăng nhập; client ở chế độ *Testing* → sau 7 ngày báo cần đăng nhập lại, không prune ảnh.
  - OneDrive: đăng ký app Entra → nhập client ID → đăng nhập 1 tài khoản cá nhân + 1 tài khoản
    công ty cùng lúc; tenant chặn tự đồng ý → thông báo dễ hiểu (AADSTS90094…).
  - Đo: thời gian liệt kê ~10k ảnh, lượng tải về (thumbnail 1024 px), có gặp 429 không; chất
    lượng tìm kiếm thumbnail so với ảnh gốc.
  - Giao diện *Google Drive / OneDrive (API)* (Desktop Studio) chưa kiểm thử thật với tài khoản người dùng.
- [ ] Đo chất lượng tìm kiếm với model CLIP thật trên bộ ảnh thực tế (môi trường phát
      triển trước không tải được model).
- [x] Nâng các action GitHub lên bản chạy Node 24 (checkout@v5, setup-python@v6, cache@v5,
      upload-artifact@v6, action-gh-release@v3).

---

## 4. Kết nối thẳng Google Drive qua API

**Mục tiêu:** index ảnh trên Google Drive mà không cần cài Google Drive for desktop, không
cần map ổ (kiểu RaiDrive nhưng không gắn ổ đĩa). Đăng nhập Google một lần trong app, chọn
thư mục Drive, app tự liệt kê và đọc ảnh qua API. Vẫn chạy bằng tài khoản User thường.

**Hiện trạng:** đã làm (xem *Đã làm*), **chưa kiểm thử với tài khoản Google thật** — xem mục 3.

### 4a. Research — kết quả
- [x] **OAuth app desktop:** luồng *installed app*: trình duyệt hệ thống + loopback
      `http://127.0.0.1:<cổng ngẫu nhiên>` + PKCE S256, `access_type=offline`, `prompt=consent`.
      Google coi `client_secret` của client loại *Desktop app* là không bí mật (được nhúng),
      nhưng endpoint token **vẫn bắt buộc gửi** secret kể cả khi dùng PKCE. Access token sống
      ~1 giờ; refresh token không xoay vòng, mất hiệu lực khi bị thu hồi / 6 tháng không dùng.
- [x] **Thư viện:** `google-api-python-client` + `google-auth-oauthlib` thêm ~175 MB
      (`discovery_cache` 109 MB, `cryptography` 16 MB) → **không dùng**; tự viết REST bằng
      `urllib` (thư viện chuẩn) → exe không tăng thêm byte thư viện nào.
- [x] **Scope:** `drive.readonly` là scope *restricted* → app phát hành công khai cần Google xác
      minh + đánh giá bảo mật CASA hằng năm (tốn phí). `drive.metadata.readonly` cũng
      restricted và không cho thumbnail. `drive.file` (+ Google Picker) không cấp quyền đệ quy
      cho file trong thư mục được chọn (chưa có tài liệu chính thức nói khác) → không dùng
      được để index cả thư mục. **Chọn:** `drive.readonly` + `openid email`, với OAuth client
      do user tự tạo (*bring your own client*) hoặc client đóng gói khi build
      (`packaging/cloud_clients.json` tạo từ secrets CI). Chế độ *Testing*: tối đa 100 test
      user, **refresh token hết hạn sau 7 ngày** → hướng dẫn user chuyển *In production* (không
      cần xác minh khi chỉ mình dùng, chỉ hiện cảnh báo "unverified app"); tài khoản Workspace
      chọn *Internal* thì không bị cả hai hạn chế.
- [x] **Liệt kê:** `files.list` không có truy vấn đệ quy → BFS, gộp tối đa 40 thư mục cha vào
      một truy vấn `('a' in parents or 'b' in parents …) and trashed=false and (folder or
      image/* or shortcut)`, `pageSize=1000`, `supportsAllDrives`/`includeItemsFromAllDrives`/
      `corpora=allDrives` (Shared drives). Mỗi file nay chỉ có 1 thư mục cha. Shortcut
      (`application/vnd.google-apps.shortcut`) tới thư mục được đi theo (chống vòng lặp), tới
      ảnh thì lấy file đích. "Được chia sẻ với tôi" không có cây thư mục → không hỗ trợ trực
      tiếp; user thêm lối tắt vào My Drive.
- [x] **Cập nhật tăng dần:** `changes.getStartPageToken` / `changes.list` dùng được nhưng phải
      tự dựng lại cây thư mục để biết file còn thuộc thư mục đã chọn không. Bản đầu **liệt kê
      lại metadata** mỗi lần cập nhật (1 lượt gọi / 1000 file, chỉ metadata) và chỉ tải ảnh
      mới / đã đổi (khoá: `fileId` trong URI + `modifiedTime` + `size`; `md5Checksum` lưu kèm).
      `changes.list` để dành tối ưu sau (mục 6).
- [x] **Băng thông:** dùng `thumbnailLink` (đã xoay đúng chiều), đổi hậu tố `=s220` →
      `=s1024` (không có trong tài liệu nhưng dùng phổ biến; cỡ chỉnh được ở *Cài đặt*:
      `[CLOUD] index_image_size`). CLIP chỉ cần 224 px, YOLO 640 px → đủ. thumbnailLink sống
      vài giờ và **cần header `Authorization`** với file không công khai; hết hạn → lấy lại
      metadata một lần. Không có thumbnail → tải bản gốc `files.get?alt=media`.
      Chưa đo chất lượng tìm kiếm thumbnail so với ảnh gốc (cần model thật — mục 3).
- [x] **Giới hạn API:** ~12.000 truy vấn / 60 s / user (dự án mới từ 05/2026 có thể theo mô
      hình "quota unit" — chưa xác minh). Lỗi `403 userRateLimitExceeded / rateLimitExceeded`,
      `429`, `5xx` → backoff luỹ thừa + jitter (tối đa 32 s), tôn trọng `Retry-After`; 4 luồng
      tải / tài khoản (`--cloud-workers`).
- [x] **Lưu token:** Credential Manager giới hạn blob 2560 byte — đủ cho Google nhưng **không
      đủ cho Microsoft** → dùng chung một cách: file mã hoá **DPAPI** của user
      (`%LOCALAPPDATA%\ImageFinder\cloud\<dịch vụ>\*.tok`) — không cần Admin, còn sau khi khởi
      động lại, user khác / máy khác không giải mã được.
- [x] **Hiển thị:** ảnh xem trước lấy qua API, cache trên đĩa
      (`%LOCALAPPDATA%\ImageFinder\cache\thumbs`, giới hạn `[CLOUD] thumb_cache_mb`, mặc định
      512 MB); *Mở ảnh* = mở `webViewLink` trong trình duyệt, *Mở thư mục* = trang thư mục cha.
- [x] **Kích thước exe:** không thêm thư viện → không tăng.

### 4b. Làm
- [x] Kiểu nguồn ảnh mới: `gdrive://<email>/<rootFolderId>/<fileId>/<tên>` (root trong
      `image_roots`: `gdrive://<email>/<folderId>#<tên hiển thị>`). Không đụng tới bản ghi cũ.
- [x] Giao diện: *☁ Google Drive / OneDrive (API)* trong tab *Thư viện & Nguồn*:
      nhập OAuth client (file `client_secret_*.json`), đăng nhập / đăng xuất nhiều tài khoản,
      duyệt cây thư mục, thêm thư mục.
- [x] Indexer đọc ảnh qua API; mất mạng / hết lượt / token hết hạn → không prune, lưu phần đã
      làm, phần còn lại để lần sau (như ổ mạng rớt). Liệt kê thiếu (một nhánh lỗi) → không prune.
- [x] Test với API giả lập (`tests/test_gdrive.py`, `tests/test_cloud_index.py`).
- [ ] Kiểm thử thật với một tài khoản Google (mục 3).

**Tiêu chí xong:** máy không cài Google Drive for desktop → đăng nhập Google trong app →
chọn thư mục → index → tìm được ảnh, xem trước và mở được ảnh gốc; khởi động lại máy vẫn
không phải đăng nhập lại; cập nhật index chỉ tải ảnh mới.

---

## 5. Kết nối thẳng OneDrive qua API (Microsoft Graph)

**Mục tiêu:** như mục 4 nhưng cho OneDrive cá nhân và OneDrive công ty / trường học
(Microsoft 365): đăng nhập Microsoft trong app, chọn thư mục, index không cần client
OneDrive đồng bộ. Vẫn chạy bằng tài khoản User thường.

**Hiện trạng:** đã làm, dùng chung khung với mục 4; **chưa kiểm thử với tài khoản thật** — mục 3.

### 5a. Research — kết quả
- [x] **Đăng ký app Entra:** *public client* (không secret), "Accounts in any organizational
      directory and personal Microsoft accounts" (authority `common`), nền tảng *Mobile and
      desktop applications* với redirect `http://localhost` (cổng loopback được bỏ qua khi so
      khớp), *Allow public client flows = Yes*. App đa tenant đăng ký sau 11/2020 mà **chưa
      publisher verification** (cần tài khoản Microsoft Partner) thường bị tenant công ty chặn
      user tự đồng ý → user công ty có thể cần admin phê duyệt. Lỗi AADSTS (65001, 65004,
      90094/90095, 50105, 53003, 50076/50079, 700016/50194, 7000218, 70008/700082) được đổi
      thành thông báo tiếng Việt dễ hiểu (`cloud/oauth.py: friendly_error`).
- [x] **Luồng đăng nhập:** MSAL Python kéo theo `cryptography` (~11 MB) — không cần cho public
      client → **tự viết** auth code + PKCE + loopback bằng thư viện chuẩn (dùng chung với
      Google). Device code: nhiều tenant chặn bằng Conditional Access → không dùng. WAM
      (`msal[broker]`, `pymsalruntime` native) chưa rõ hỗ trợ PyInstaller → để sau.
- [x] **Scope:** `Files.Read User.Read offline_access openid profile`. **Không** dùng
      `Files.Read.All`: từ 08/2025 chính sách đồng ý mặc định do Microsoft quản lý chặn user tự
      cấp `Files.Read.All` / `Sites.Read.All` cho app bên thứ ba. Ghi đè được bằng
      `[CLOUD] microsoft_scopes`.
- [x] **Liệt kê / cập nhật tăng dần:** delta theo thư mục chỉ chạy trên OneDrive cá nhân (công
      ty báo "delta can only be called on the root") → bản đầu duyệt BFS `children`
      (`$top=200`, `@odata.nextLink`, 4 thư mục song song) và chỉ tải ảnh mới / đã đổi
      (khoá: `driveId~itemId` + `lastModifiedDateTime` + `size`). Delta trên root + lọc theo tổ
      tiên để dành tối ưu sau (mục 6). Hash: chỉ `quickXorHash` chắc chắn có ở cả hai loại tài
      khoản; `sha1Hash` "nếu có" — lưu `sha1Hash` hoặc `quickXorHash`.
- [x] **Ảnh thu nhỏ:** `/drives/{d}/items/{i}/thumbnails/0/c1024x1024/content` → 302 tới URL
      đã ký sẵn (không gửi kèm token sang host khác). `$expand=thumbnails` không chạy trên
      OneDrive công ty. Không có thumbnail → `/content` (bản gốc, 302 tới `downloadUrl` sống
      ~1 giờ — không lưu lại).
- [x] **Giới hạn gọi API:** 429/503 + `Retry-After` (bắt buộc tôn trọng, không thì bị chặn);
      `$batch` tối đa 20 yêu cầu (chưa dùng).
- [x] **Shared / SharePoint:** `/me/drive/sharedWithMe` đã deprecated, ngừng trả dữ liệu sau
      11/2026; thư viện SharePoint cần `Files.Read.All`/`Sites.Read.All` (vướng admin consent)
      → **ngoài phạm vi lần đầu**. Thư mục chia sẻ đã "Thêm lối tắt vào My files" (remoteItem)
      vẫn được duyệt nếu quyền cho phép.
- [x] **Lưu token:** cache token MSAL thường 4–10 KB, refresh token Microsoft 1–2 KB+ và
      **xoay vòng mỗi lần làm mới** → file DPAPI (như mục 4), luôn lưu refresh token mới nhất.
- [x] **Hiển thị:** *Mở ảnh* = `webUrl`; cache thumbnail dùng chung mục 4.
- [x] **Kích thước exe:** không thêm thư viện.

### 5b. Làm
- [x] Kiểu nguồn ảnh: `onedrive://<email>/<rootRef>/<driveId>~<itemId>/<tên>` (dùng `~` vì id
      ổ công ty bắt đầu bằng `b!` và id mục cá nhân chứa `!`); chung khung với mục 4
      (`imagefinder/cloud/`).
- [x] Giao diện: *Kết nối OneDrive (không cần cài app)…*: nhập Application (client) ID, đăng
      nhập nhiều tài khoản (cá nhân + công ty) cùng lúc, duyệt cây thư mục, đăng xuất.
- [x] Ảnh vừa có trong thư mục đồng bộ (mục 2b) vừa qua API → chỉ index bản trên máy (khớp tên +
      kích thước + thời gian sửa ±2 s). File chỉ-trên-mây bị bỏ qua ở thư mục đồng bộ thì bản
      qua API vẫn được index (không phải tải cả file về máy).
- [x] Indexer đọc ảnh qua Graph; mất mạng / token hết hạn → không prune.
- [x] Test với API giả lập (`tests/test_onedrive.py`, `tests/test_cloud_index.py`).
- [ ] Kiểm thử thật với một tài khoản cá nhân và một tài khoản công ty (mục 3).

**Tiêu chí xong:** máy không đồng bộ OneDrive → đăng nhập Microsoft trong app → chọn thư mục
→ index → tìm được ảnh, xem trước và mở được ảnh gốc; khởi động lại máy không phải đăng nhập
lại; cập nhật index chỉ tải ảnh mới; chạy được với cả tài khoản cá nhân và công ty.

**Đã làm (mục 4 + 5):** `imagefinder/cloud/` — `http.py` (REST + retry/backoff/Retry-After,
không chuyển token qua redirect khác host), `oauth.py` (loopback + PKCE, làm mới token, thông
báo lỗi), `tokens.py` (DPAPI), `clients.py` (OAuth client: biến môi trường › INI › file đóng
gói), `gdrive.py`, `onedrive.py`, `registry.py`, `cache.py` (cache ảnh xem trước); indexer
`--cloud-size`, `--cloud-workers`; bản ghi ảnh mây có thêm `url`, `purl`, (vật thể) `ref`.

---

## 6. Sau này (tối ưu nguồn ảnh trên mây)

- [ ] Cập nhật tăng dần bằng `changes.list` (Google) / `delta` trên root (OneDrive) thay cho
      liệt kê lại toàn bộ metadata — đáng làm khi thư viện > ~100k ảnh.
- [ ] Đăng ký OAuth client chính thức cho bản phát hành (Google: xác minh + CASA;
      Microsoft: publisher verification) để user không phải tự tạo client.
- [ ] Thư viện SharePoint / Shared drives của Microsoft 365 (cần `Files.Read.All`, admin consent).
- [ ] Đăng nhập Microsoft bằng WAM (tài khoản Windows sẵn có) nếu `pymsalruntime` đóng gói được.

---

## 7. Kế hoạch v3.1 — Sửa khung dán/khoanh vùng ảnh & Kiến trúc Index đa máy (`PLAN_V3_1.md`)

**Đặc tả chi tiết, Contract dữ liệu/API & Ma trận kiểm thử V1–V13:** xem đầy đủ trong [PLAN_V3_1.md](PLAN_V3_1.md).

**Tóm tắt hạng mục cho phiên code kế tiếp:**
- [ ] **UI & Canvas khoanh vùng**: sửa `.dropzone` không bị Flexbox + `overflow: hidden` cắt ảnh; bỏ `object-fit: contain` trên `#query-canvas` để khớp toạ độ chuột 1:1; tính ngưỡng kéo theo CSS px (không bị micro-crop khi click); vẽ/click khung YOLO theo `b.norm`; thêm Modal **`⤢ Phóng to khoanh vùng`** có 8 tay nắm chỉnh biên.
- [ ] **Vector truy vấn & Tìm kiếm**: bỏ ép cắt YOLO ngầm khi bỏ chọn vùng (`box_index = -1`); tương thích `yolov8s.pt` cho index `v2` cũ; Multi-Window `Max-Sim` chống mất rìa `CenterCrop(224)` cho ảnh chụp màn hình / vùng khoanh chữ nhật dài mà vẫn giữ `>= 99%` khi kéo thả file gốc; Hybrid search (`objects + global`) khi khoanh vùng chi tiết nhỏ.
- [ ] **Sharded + Machine-Segmented Index `v3`**: tách `index/shards/<shard_id>/` theo nguồn gốc + segment bất biến `seg_<machine_id>_<gen>` có `.meta.json` commit seal & `superseded` + `tomb_<machine_id>.json` + `bindings/<machine_id>.json`; copy đè qua lại giữa Máy A (`[1, 2]`) và Máy B (`[1, 3]`) tự động merge đường dẫn chung `1` và bảo toàn tuyệt đối đường dẫn riêng `2`, `3`.
- [ ] **Nhận diện kép Chữ cái ổ ↔ Path (NAS IP & Local)**: đồng nhất `Z:\...` ↔ `\\192.168.x.y\share\...`; theo dõi `vol_serial` (`GetVolumeInformationW`) để tự nhận ổ rời đổi chữ cái và cách ly an toàn 2 ổ nội bộ cùng tên `D:\` trên 2 máy; tái sử dụng vector giữa cấp ổ đĩa và thư mục con; nâng cấp tự động `v2 → v3` không chạy lại AI; thêm `doctor merge [--two-way]` & giao diện **`⇄ Đồng bộ / Gộp Index`**.
- [ ] **Kiểm thử nghiệm thu**: vượt qua toàn bộ 13 điều kiện kiểm tra **V1 → V13** trong `PLAN_V3_1.md` + 100% test suite hiện có.
