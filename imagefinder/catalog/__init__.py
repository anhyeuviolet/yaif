"""Danh mục tệp: chỉ lưu tên / kích thước / ngày, không mở nội dung.

  filetypes.py  Nhóm loại tệp (PDF, Office, AutoCAD, 3D, Ảnh...) và chuẩn hoá đuôi
  store.py      Kho SQLite bền trên đĩa máy, một tệp duy nhất trong <data_dir>/catalog
  query.py      Cú pháp câu tìm
  engine.py     Tìm trên mảng liền khối trong RAM, nạp phần thay đổi từ kho
  scan.py       Quét nhiều luồng, so khớp từng thư mục với kho
  watch.py      Nghe thay đổi bằng ReadDirectoryChangesW
  service.py    Tiến trình con ``catalog``: quét + nghe + đối soát
  manager.py    Phía server: chạy / dừng tiến trình con, đọc kho
"""

from __future__ import annotations

from pathlib import Path


def catalog_db_path() -> Path:
    from .. import paths

    d = paths.data_dir() / "catalog"
    d.mkdir(parents=True, exist_ok=True)
    return d / "files.db"
