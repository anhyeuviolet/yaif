# Image Finder

Tìm ảnh theo nội dung (CLIP + FAISS) và theo vật thể (YOLOv8), giao diện launcher Tkinter + web Gradio.

## Yêu cầu

- Windows, Python 3.11 trở lên (có lệnh `py` hoặc `python` trong PATH).
- Kết nối mạng ở lần chạy đầu để tải thư viện và model.

## Cài đặt và chạy

Sau khi clone, chạy một trong hai:

- `0.launcher.vbs` — chạy ẩn cửa sổ console.
- `run_portable.bat` — chạy có console, dễ xem lỗi.

Script sẽ tự:

1. Tạo `.venv` nếu chưa có.
2. Cài `torch`, `torchvision` bản CPU.
3. Cài `requirements.txt`.
4. Mở `launcher_gui.py`.

## Dữ liệu không nằm trong repo

Các thứ sau được tạo lại khi chạy, nên không đưa lên git:

| Thứ | Tạo lại thế nào |
|---|---|
| `.venv/` | `run_portable.bat` tự tạo và cài thư viện. |
| Model CLIP `ViT-B-32 / laion2b_s34b_b79k` | `open_clip` tự tải lần đầu (lưu trong cache Hugging Face của user). |
| `yolov8s.pt` | Code tìm `models/yolov8s.pt` hoặc `yolov8s.pt` cạnh app; không có thì `ultralytics` tự tải. |
| `index/` | Mở launcher, chọn thư mục ảnh, bấm quét. Thư mục index mặc định là `./index`. |
| `imagefinder_config.ini` | `config_manager.py` tự tạo với giá trị mặc định nếu thiếu. |

Muốn dùng lại index cũ: chép thư mục `index/` từ máy cũ sang, rồi trỏ launcher tới đó.

## Dùng GPU (CUDA)

Script mặc định cài torch bản CPU. Để dùng GPU, sau khi chạy lần đầu:

```bat
.venv\Scripts\activate
pip install --force-reinstall --index-url https://download.pytorch.org/whl/cu121 torch torchvision
```

Rồi chọn `cuda` trong ô thiết bị của launcher. Đổi `cu121` theo bản CUDA của máy.

## Build file exe

`build_exe.bat` — tạo venv, cài thư viện và PyInstaller, build theo `ImageFinderYOLO.spec`.

## Cấu trúc

- `launcher_gui.py` — giao diện chính: quét, di chuyển index, mở app tìm kiếm.
- `indexer.py` — quét ảnh, tạo index CLIP (`index/global`) và vật thể (`index/objects`).
- `app.py` — web Gradio để tìm ảnh.
- `config_manager.py`, `path_utils.py` — cấu hình và xử lý đường dẫn.
- `tools/` — script kiểm tra và sửa index.
- `SendToDesigner/` — gói sửa lỗi gửi cho người dùng.
- `image_finder_portable_cuda/` — bản portable cũ, giữ lại để đối chiếu, sẽ refactor sau. Không có `index/` và config của máy cũ.
