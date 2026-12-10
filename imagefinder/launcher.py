"""Điểm vào GUI Launcher — mở Desktop App thống nhất."""

from __future__ import annotations

from typing import List, Optional

from .desktop import main as _desktop_main


def main(argv: Optional[List[str]] = None) -> int:
    return _desktop_main(argv)
