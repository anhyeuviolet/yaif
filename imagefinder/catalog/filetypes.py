"""Nhóm loại tệp. Chỉ nhóm đang bật mới được quét và lưu."""

from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from typing import Dict, FrozenSet, Iterable, List, Sequence, Tuple

from ..imaging import ALLOWED_EXTS


@dataclass(frozen=True)
class Group:
    id: str
    name: str
    default: bool
    exts: Tuple[str, ...]


def _x(s: str) -> Tuple[str, ...]:
    return tuple(s.split())


OTHER = "other"
CUSTOM = "custom"

GROUPS: Tuple[Group, ...] = (
    Group("pdf", "PDF", True, _x("pdf")),
    Group("office", "Office", True, _x(
        "doc docx docm dot dotx rtf xls xlsx xlsm xlsb csv ppt pptx pptm pps ppsx vsd vsdx odt ods odp")),
    # AutoCAD; Revit (mẫu, family); Navisworks; IFC; ArchiCAD; LayOut của SketchUp
    Group("cad", "AutoCAD / Revit", True, _x(
        "dwg dxf dwt dws dwf dwfx dgn rvt rfa rte rft nwd nwc nwf ifc ifczip pln layout")),
    # 3ds Max, SketchUp, Rhino, Blender, Cinema 4D...; định dạng trao đổi; cơ khí; đèn IES, vật liệu V-Ray
    Group("3d", "3D / STEP", True, _x(
        "max 3ds fbx skp skb 3dm blend c4d dae gltf glb usd usdz ma mb lxo vrscene vrmat ies sbsar "
        "step stp stpz igs iges x_t x_b sat stl 3mf obj jt "
        "ipt iam idw ipn f3d f3z sldprt sldasm slddrw catpart catproduct catdrawing prt asm drw par psm")),
    Group("image", "Ảnh & đồ hoạ", True, tuple(sorted(e[1:] for e in ALLOWED_EXTS)) + _x(
        "heic heif avif psd psb ai eps svg cdr indd afdesign afphoto tga exr hdr dds raw cr2 cr3 nef arw dng")),
    Group("cnc", "Gia công CNC", False, _x("nc eia tap mcam mcx mc9")),
    Group("archive", "Tệp nén", False, _x("zip rar 7z tar gz iso")),
    Group("media", "Video, âm thanh", False, _x("mp4 mov mts m2ts avi mkv wmv mp3 wav m4a")),
    Group("code", "Mã nguồn & văn bản", False, _x(
        "txt md markdown rst log ini cfg conf env toml yaml yml json jsonc xml html htm css scss less js mjs cjs jsx ts tsx vue "
        "svelte py pyi ipynb lua luau c h cc cpp cxx hpp hh cs java kt kts go rs swift dart php rb pl r jl m mm scala sql "
        "sh bash zsh ps1 psm1 bat cmd vbs ahk gd gdshader hlsl glsl shader cmake gradle diff patch lsp scr mnl tex srt")),
    Group(OTHER, "Loại khác", False, ()),
)

GROUP_IDS: Tuple[str, ...] = tuple(g.id for g in GROUPS)
DEFAULT_GROUPS: Tuple[str, ...] = tuple(g.id for g in GROUPS if g.default)
_BY_EXT: Dict[str, str] = {e: g.id for g in GROUPS for e in g.exts}

# Không cho mở thẳng từ app (chỉ "Mở thư mục"): chạy được mã, hoặc gắn ổ đĩa ảo.
BLOCKED_OPEN_EXTS: FrozenSet[str] = frozenset(_x(
    "exe com bat cmd ps1 ps1xml ps2 psm1 psd1 psc1 pssc cdxml msh mshxml vbs vbe vb js jse wsf wsh ws wsc sct shb "
    "msi msp mst msu scr lnk url pif cpl hta reg jar jnlp py pyw pyc pyo pyz pyzw rb rbw sh csh ksh pl bas "
    "dll sys ocx application appref-ms appx appxbundle msix msixbundle appinstaller xbap vsto winget msc inf ins isp "
    "scf gadget chm hlp its iso img vhd vhdx settingcontent-ms library-ms search-ms appcontent-ms searchconnector-ms "
    "website diagcab ppkg webpnp printerexport xnk xll wll ade adp mde mda mdb mdw mam maq mar mas mat mav maw ops "
    "prg fxp pcd grp crt cer der theme themepack deskthemepack udl xaml ms mse mcr mzp"))

# Creo ghi số phiên bản sau đuôi (de_truc.prt.12); Mastercam cũ ghi .mcx-9.
_VERSIONED = re.compile(r"\.(prt|asm|drw)\.\d+$")
_MCX = re.compile(r"\.mcx-\d+$")


def ext_of(name: str) -> str:
    """Đuôi tệp chữ thường, không dấu chấm ('' nếu không có)."""
    low = name.lower()
    m = _VERSIONED.search(low)
    if m:
        return m.group(1)
    if _MCX.search(low):
        return "mcx"
    e = os.path.splitext(low)[1][1:]
    return e if 0 < len(e) <= 16 else ""


def _long_name(path: str) -> str:
    """Tên ngắn 8.3 cắt cụt đuôi (x.library-ms -> XD363~1.LIB): đổi về tên thật nếu tệp tồn tại."""
    if os.name != "nt" or "~" not in path:
        return path
    import ctypes

    buf = ctypes.create_unicode_buffer(32768)
    n = ctypes.windll.kernel32.GetLongPathNameW(ctypes.c_wchar_p(path), buf, len(buf))
    return buf.value if 0 < n < len(buf) else path


@lru_cache(maxsize=4096)
def _dangerous(ext: str) -> bool:
    if ext in BLOCKED_OPEN_EXTS:
        return True
    if os.name != "nt" or not ext:
        return False
    try:  # danh sách riêng của Windows, thay đổi theo máy
        import ctypes

        return bool(ctypes.windll.shlwapi.AssocIsDangerous(ctypes.c_wchar_p("." + ext)))
    except (OSError, AttributeError):
        return False


def is_blocked_open(path: str) -> bool:
    # Windows bỏ dấu chấm / khoảng trắng cuối và luồng phụ (a.exe::$DATA) khi mở tệp,
    # và coi ".exe" là tệp có đuôi exe (os.path.splitext thì không).
    name = re.split(r"[\\/]", _long_name(str(path)))[-1].split(":")[0].rstrip(". ")
    return _dangerous(name.lower().rpartition(".")[2]) if "." in name else False


def clean_exts(values: Iterable[str]) -> List[str]:
    out: List[str] = []
    for v in values:
        for e in re.split(r"[\s,;|]+", str(v or "").lower()):
            e = e.strip().lstrip("*").lstrip(".")
            if re.fullmatch(r"[\w\-]{1,16}", e) and e not in out:
                out.append(e)
    return out


def clean_groups(values: Iterable[str]) -> List[str]:
    want = {str(v).strip() for v in values}
    return [g for g in GROUP_IDS if g in want]


class Classifier:
    """Đuôi -> nhóm; ``None`` nếu nhóm đang tắt."""

    def __init__(self, groups: Sequence[str], custom_exts: Sequence[str] = ()):
        self.groups = frozenset(clean_groups(groups))
        self.custom = frozenset(clean_exts(custom_exts))

    def group_of(self, ext: str) -> str:
        return _BY_EXT.get(ext, OTHER)

    def keep(self, ext: str) -> bool:
        return ext in self.custom or self.group_of(ext) in self.groups

    def signature(self) -> str:
        return "|".join(sorted(self.groups)) + "#" + "|".join(sorted(self.custom))


def fold(s: str) -> str:
    """Chữ thường, bỏ dấu, 'đ' -> 'd': dùng chung cho kho và câu tìm."""
    if s.isascii():
        return s.lower()
    s = unicodedata.normalize("NFKD", s.lower().replace("đ", "d"))
    return "".join(c for c in s if not unicodedata.combining(c))
