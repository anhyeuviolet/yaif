"""Tăng tốc bằng card đồ hoạ qua DirectML (không cần CUDA, chạy với driver có sẵn của Windows).

Nguyên tắc: không bao giờ làm hỏng việc index. Mọi thứ đụng tới driver chạy trong tiến trình con
(``worker.py``), vì ba chuyện đã gặp thật khi đo (2026-12-23):
  * driver NVIDIA sập trong DirectML khi có biến CUDA_VISIBLE_DEVICES=-1, mà ultralytics tự đặt biến đó
    cho cả tiến trình mỗi khi chạy YOLO bằng CPU;
  * GPU Intel tích hợp treo khi chạy YOLO;
  * card lạ có thể trả số sai mà không báo lỗi.

  worker.py  Tiến trình con: liệt kê card, chạy model ONNX. Không nạp PyTorch.
  client.py  Nói chuyện với tiến trình con; mọi yêu cầu có hạn giờ.
  accel.py   Xuất model sang ONNX, chọn card, đối chiếu với CPU, nhớ kết quả, lùi về CPU.
"""
