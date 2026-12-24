"""Câu tìm -> cây điều kiện (``engine.py`` thực hiện).

  de truc 1234      đủ các từ, thứ tự bất kỳ; mỗi từ khớp tên tệp HOẶC tên thư mục
  "bao gia"         đúng cụm
  *.dwg khuon?2*    ký tự đại diện, khớp cả tên tệp
  a|b   !2025       hoặc (ưu tiên hơn "và"), loại trừ
  ext:step;stp  size:>10mb  size:1mb..5mb  dm:thisweek  dm:2026-12  dm:>01/12/2026
  path:khach        chỉ khớp đường dẫn thư mục
  folder:khuon      chỉ tìm thư mục;  file:khuon  chỉ tìm tệp
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Callable, List, Optional, Tuple

from .filetypes import clean_exts, ext_of, fold


class QueryError(ValueError):
    """Câu tìm sai cú pháp; nội dung hiển thị thẳng cho người dùng."""


@dataclass(frozen=True)
class Term:
    """kind: word | glob | path | full | ext | size | mtime | all

    full: đường dẫn có tên tệp ở cuối (``du an\\sofa*.dwg``); ``text`` là phần thư mục, ``tail`` là phần tên."""

    kind: str
    text: str = ""
    exts: Tuple[str, ...] = ()
    lo: Optional[int] = None  # nửa mở: lo <= giá trị < hi
    hi: Optional[int] = None
    neg: bool = False
    tail: str = ""


@dataclass
class Parsed:
    clauses: List[List[Term]]  # VÀ giữa các dòng, HOẶC trong một dòng
    folders: bool = False  # tìm thư mục thay cho tệp
    words: List[str] = field(default_factory=list)  # từ để tô đậm
    files: bool = False  # chỉ tìm tệp

    def names_something(self) -> bool:
        """Câu có nói tới tên, chứ không chỉ lọc theo ngày hay kích thước."""
        return any(t.kind in ("word", "glob", "path", "full") and not t.neg for alts in self.clauses for t in alts)


MAX_TERMS = 24
_TOKEN = re.compile(r'"[^"]*"|\||[^\s"|]+')
_FUNC = re.compile(r"^([a-z]{2,}):(.*)$", re.IGNORECASE | re.DOTALL)
_UNITS = {"": 1, "b": 1, "k": 1024, "kb": 1024, "m": 1024 ** 2, "mb": 1024 ** 2,
          "g": 1024 ** 3, "gb": 1024 ** 3, "t": 1024 ** 4, "tb": 1024 ** 4}


def _parse_size(s: str) -> int:
    m = re.fullmatch(r"(\d{1,15}(?:[.,]\d{1,6})?)\s*([a-z]*)", s.strip().lower())
    if not m or m.group(2) not in _UNITS:
        raise QueryError(f"Không hiểu kích thước “{s}”. Ví dụ: size:>10mb hoặc size:1mb..5mb")
    return min(int(float(m.group(1).replace(",", ".")) * _UNITS[m.group(2)]), 2 ** 62)


def _day(d: date) -> int:
    return int(time.mktime(datetime(d.year, d.month, d.day).timetuple()))


def _next_month(y: int, m: int) -> date:
    return date(y + (m == 12), m % 12 + 1, 1)


def _date_span(s: str, today: Optional[date] = None) -> Tuple[int, int]:
    """[đầu, cuối) theo giờ máy."""
    t = today or date.today()
    w = t - timedelta(days=t.weekday())
    m0 = t.replace(day=1)
    pm = (m0 - timedelta(days=1)).replace(day=1)
    named = {
        "today": (t, t + timedelta(days=1)),
        "yesterday": (t - timedelta(days=1), t),
        "thisweek": (w, w + timedelta(days=7)),
        "lastweek": (w - timedelta(days=7), w),
        "thismonth": (m0, _next_month(t.year, t.month)),
        "lastmonth": (pm, m0),
        "thisyear": (date(t.year, 1, 1), date(t.year + 1, 1, 1)),
        "lastyear": (date(t.year - 1, 1, 1), date(t.year, 1, 1)),
    }
    s = s.strip().lower()
    try:
        if s in named:
            a, b = named[s]
        elif re.fullmatch(r"\d{4}", s):
            a, b = date(int(s), 1, 1), date(int(s) + 1, 1, 1)
        elif re.fullmatch(r"\d{4}-\d{1,2}", s) or re.fullmatch(r"\d{1,2}/\d{4}", s):
            p = [int(x) for x in re.split(r"[-/]", s)]
            y, mo = (p[0], p[1]) if p[0] > 31 else (p[1], p[0])
            a, b = date(y, mo, 1), _next_month(y, mo)
        elif re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}", s):
            y, mo, d = (int(x) for x in s.split("-"))
            a = date(y, mo, d)
            b = a + timedelta(days=1)
        elif re.fullmatch(r"\d{1,2}/\d{1,2}/\d{4}", s):
            d, mo, y = (int(x) for x in s.split("/"))
            a = date(y, mo, d)
            b = a + timedelta(days=1)
        else:
            raise ValueError(s)
        return _day(a), _day(b)
    except (ValueError, OverflowError):
        raise QueryError(f"Không hiểu ngày “{s}”. Ví dụ: dm:thisweek, dm:2026-12, dm:>01/12/2026") from None


def _range(kind: str, val: str, span: Callable[[str], Tuple[int, int]]) -> Term:
    """``span(text) -> (đầu, cuối)`` nửa mở."""
    v = val.strip()
    if ".." in v:
        a, b = v.split("..", 1)
        if not a.strip() and not b.strip():
            raise QueryError("Khoảng giá trị đang trống.")
        return Term(kind, lo=span(a)[0] if a.strip() else None, hi=span(b)[1] if b.strip() else None)
    for op in (">=", "<=", ">", "<"):
        if v.startswith(op):
            lo, hi = span(v[len(op):])
            return {">=": Term(kind, lo=lo), "<": Term(kind, hi=lo), ">": Term(kind, lo=hi), "<=": Term(kind, hi=hi)}[op]
    lo, hi = span(v)
    return Term(kind, lo=lo, hi=hi)


def _func(name: str, val: str, folders: bool) -> Term:
    name = name.lower()
    val = val.replace('"', "")
    if not val.strip():
        raise QueryError(f"“{name}:” cần có giá trị phía sau.")
    if name == "path":
        return Term("path", fold(val).replace("/", "\\"))
    if name not in ("ext", "size", "dm", "datemodified"):
        raise QueryError(f"Chưa hỗ trợ “{name}:”. Dùng được: ext:, size:, dm:, path:, folder:, file:")
    if folders and name in ("ext", "size"):
        raise QueryError(f"“{name}:” không dùng chung với folder: được.")
    if name == "ext":
        exts = clean_exts([val])
        if not exts:
            raise QueryError("“ext:” cần có đuôi tệp, ví dụ ext:dwg;dxf")
        return Term("ext", exts=tuple(dict.fromkeys(ext_of("x." + e) or e for e in exts)))
    if name == "size":
        return _range("size", val, lambda s: (_parse_size(s), _parse_size(s) + 1))
    return _range("mtime", val, _date_span)


def _full_path(w: str, quoted: bool, folders: bool) -> Term:
    head, _, tail = w.rpartition("\\")
    wild = not quoted and ("*" in w or "?" in w)
    if wild and (folders or "*" in head or "?" in head):
        raise QueryError("Dấu * và ? chỉ dùng được cho tên tệp ở cuối đường dẫn.")
    if folders or not tail:
        return Term("path", w)
    return Term("full", head, tail=tail, exts=("*",) if wild else ())


def _tokens(q: str) -> List[str]:
    """Tách theo khoảng trắng; giữ nguyên phần trong ngoặc kép, kể cả ``path:"a b"`` và ``!"a b"``."""
    out: List[str] = []
    end = -1
    for m in _TOKEN.finditer(q):
        t = m.group(0)
        if out and m.start() == end and t[0] == '"' and out[-1][-1:] in (":", "!"):
            out[-1] += t
        else:
            out.append(t)
        end = m.end()
    return out


def parse(q: str) -> Parsed:
    q = (q or "").replace("\n", " ").replace("\0", " ").strip()
    if q.count('"') % 2:
        q += '"'
    toks = _tokens(q)
    if len(toks) > MAX_TERMS * 2:
        raise QueryError("Câu tìm quá dài.")
    folders = any(t.lower().lstrip("!").startswith("folder:") for t in toks)
    files = any(t.lower().startswith("file:") for t in toks)
    if folders and files:
        raise QueryError("“file:” và “folder:” không dùng chung được.")
    words: List[str] = []

    def atom(tok: str) -> Term:
        neg = False
        while tok.startswith("!"):
            neg = not neg
            tok = tok[1:]
        if not tok:
            raise QueryError("Sau dấu ! cần có từ để loại trừ.")
        m = None if tok.startswith('"') else _FUNC.match(tok)
        if m and m.group(1).lower() in ("folder", "file"):
            tok, m = m.group(2) or "*", None
        if m:
            t = _func(m.group(1), m.group(2), folders)
        else:
            quoted = tok.startswith('"')
            w = fold(tok.replace('"', ""))
            if not w.strip():
                raise QueryError("Cụm trong ngoặc kép đang trống.")
            w = re.sub(r"\*{2,}", "*", w) if not quoted else w
            if not quoted and w == "*":
                t = Term("all")
            elif "\\" in w or "/" in w:
                t = _full_path(w.replace("/", "\\"), quoted, folders)
            elif not quoted and ("*" in w or "?" in w):
                e = re.fullmatch(r"\*\.([\w\-]{1,16})", w)
                # Đuôi có số phiên bản (.mcx-9, .prt.12) được lưu ở dạng gọn, nên so thẳng tên tệp.
                plain = e and not e.group(1).isdigit() and ext_of("x." + e.group(1)) == e.group(1)
                t = Term("ext", exts=(e.group(1),)) if plain and not folders else Term("glob", w)
            else:
                t = Term("word", w)
                if not neg:
                    words.append(w)
        return replace(t, neg=neg)

    clauses: List[List[Term]] = []
    i = 0
    while i < len(toks):
        if toks[i] == "|":
            raise QueryError("Dấu | cần có từ ở cả hai bên.")
        alts = [atom(toks[i])]
        i += 1
        while i < len(toks) and toks[i] == "|":
            if i + 1 >= len(toks) or toks[i + 1] == "|":
                raise QueryError("Dấu | cần có từ ở cả hai bên.")
            alts.append(atom(toks[i + 1]))
            i += 2
        clauses.append(alts)
    if sum(map(len, clauses)) > MAX_TERMS:
        raise QueryError("Câu tìm có quá nhiều từ.")
    return Parsed(clauses, folders, words, files)
