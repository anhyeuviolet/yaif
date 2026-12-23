"""Điểm vào chung:

    ImageFinder.exe [--autostart]           -> giao diện launcher
    ImageFinderWorker.exe index  ...        -> tạo/cập nhật index
    ImageFinderWorker.exe search ...        -> web UI tìm kiếm
    ImageFinderWorker.exe doctor ...        -> kiểm tra/sửa index
    ImageFinderWorker.exe catalog ...       -> danh mục tệp: quét và theo dõi thư mục (tìm theo tên)
    python -m imagefinder <lệnh> ...        -> tương tự khi chạy từ source
"""

from __future__ import annotations

import multiprocessing
import sys
from typing import List, Optional

COMMANDS = ("launcher", "index", "search", "doctor", "catalog", "gpu")


def main(argv: Optional[List[str]] = None) -> int:
    multiprocessing.freeze_support()
    from .paths import fix_console_encoding
    fix_console_encoding()
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv and argv[0] in COMMANDS else "launcher"
    rest = argv[1:] if argv and argv[0] in COMMANDS else argv

    if cmd == "index":
        from .indexer import main as run
    elif cmd == "search":
        from .search_app import main as run
    elif cmd == "doctor":
        from .doctor import main as run
    elif cmd == "catalog":
        from .catalog.service import main as run
    elif cmd == "gpu":
        from .gpu.worker import main as run
    else:
        from .launcher import main as run
    return int(run(rest) or 0)


if __name__ == "__main__":
    sys.exit(main())
