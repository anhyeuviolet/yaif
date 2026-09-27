"""Mở Image Finder (không hiện console). Cũng là entry point cho PyInstaller."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from imagefinder.__main__ import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
