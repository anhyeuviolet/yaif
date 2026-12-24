"""Thư mục bỏ qua: không quét, không nghe, không lưu.

Mỗi dòng là một luật, không phân biệt hoa thường:
  node_modules           mọi thư mục có đúng tên này
  $windows.*             tên có ký tự đại diện * và ?
  D:\\Sao lưu\\Cũ          đúng thư mục này (và mọi thứ bên trong)
  %LOCALAPPDATA%\\Temp    dùng được biến môi trường
  *\\AppData\\Local       đường dẫn có ký tự đại diện, so với cả đường dẫn
Luật chỉ xét các thư mục nằm TRONG nguồn. Người dùng thêm thẳng một thư mục có tên bị bỏ qua thì
thư mục đó vẫn được quét.
"""

from __future__ import annotations

import os
import re
from typing import Dict, Iterable, List, Optional, Set, Tuple

# Thư mục do máy tự sinh ra. Đo ngày 2026-12-24 trên một máy thật: bỏ 7,2 triệu trong 11 triệu tệp,
# trong khi chỉ 3 trong 149 tệp người dùng từng mở nằm ở đó.
DEFAULT_EXCLUDES: Tuple[str, ...] = (
    "node_modules", ".git", ".svn", ".hg", "__pycache__", ".venv", "venv", "site-packages", ".cache", ".gradle",
    ".godot", ".next", ".tox", "$windows.~*", "$winreagent", "winsxs", "*\\AppData\\Local")
MAX_RULES = 500


def clean_rules(values: Iterable[str]) -> List[str]:
    """Bỏ dòng trống, dòng lặp và luật sẽ loại hết mọi thứ."""
    out: List[str] = []
    seen: Set[str] = set()
    for v in values:
        r = str(v or "").strip().strip('"').strip().replace("/", "\\").replace("|", "").replace("\0", "")
        r = "".join(c for c in r if c >= " ").rstrip("\\ ")
        k = r.lower()
        if not r or k in seen or r.startswith("#") or len(r) > 1000:
            continue
        if not k.strip("*?.\\ ") or re.fullmatch(r"[a-z]:", k):  # "*", "*\\*", "C:"
            continue
        seen.add(k)
        out.append(r)
    return out[:MAX_RULES]


def _rx(pats: List[str]) -> Optional["re.Pattern[str]"]:
    if not pats:
        return None
    one = ["".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in p) for p in pats]
    return re.compile("|".join(f"(?:{x})" for x in one), re.DOTALL)


class Excluder:
    def __init__(self, rules: Iterable[str] = ()):
        self.rules = clean_rules(rules)
        self.names: Set[str] = set()
        self.paths: Set[str] = set()
        globs, path_globs = [], []
        for r in self.rules:
            low = os.path.expandvars(r).replace("/", "\\").rstrip("\\").lower()
            if low.startswith("\\\\?\\"):
                low = low[4:]
            wild = "*" in low or "?" in low
            if "\\" in low:
                (path_globs.append if wild else self.paths.add)(low)
            else:
                (globs.append if wild else self.names.add)(low)
        self._name_rx, self._path_rx = _rx(globs), _rx(path_globs)
        # Tên cuối của các luật đường dẫn: tên khác thì khỏi ghép đường dẫn đầy đủ.
        last = [p.rpartition("\\")[2] for p in [*self.paths, *path_globs]]
        self._tails = {t for t in last if "*" not in t and "?" not in t}
        self._tail_any = len(self._tails) < len(set(last))
        self._memo: Dict[Tuple[str, str], bool] = {}

    def __bool__(self) -> bool:
        return bool(self.rules)

    def signature(self) -> str:
        return "|".join(sorted([*self.names, *self.paths, self._name_rx.pattern if self._name_rx else "",
                                self._path_rx.pattern if self._path_rx else ""]))

    def hit(self, folder: str, name: str) -> bool:
        """Thư mục ``name`` nằm trong ``folder`` có bị bỏ qua không (không xét các thư mục cha)."""
        low = name.lower()
        if low in self.names or (self._name_rx and self._name_rx.fullmatch(low)):
            return True
        if not (self._tail_any or low in self._tails):
            return False
        full = folder.rstrip("\\").lower() + "\\" + low
        return full in self.paths or bool(self._path_rx and self._path_rx.fullmatch(full))

    def covers(self, root: str, rel: str) -> bool:
        """``rel`` (trong nguồn ``root``) là, hoặc nằm trong, một thư mục bị bỏ qua."""
        if not rel or not self.rules:
            return False
        k = (root, rel.lower())
        m = self._memo.get(k)
        if m is None:
            parent, _, name = rel.rpartition("\\")
            m = self.covers(root, parent) or self.hit(f"{root.rstrip(chr(92))}\\{parent}" if parent else root, name)
            if len(self._memo) > 50_000:
                self._memo.clear()
            self._memo[k] = m
        return m
