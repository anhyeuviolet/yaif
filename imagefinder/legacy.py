"""Kế thừa dữ liệu từ thư mục cài bản portable cũ.

Bản portable cũ nằm trong một thư mục kiểu::

    <thư mục>\\run_portable.bat
    <thư mục>\\imagefinder_config.ini      (có thể có [SCAN] index_directory)
    <thư mục>\\index\\global\\...           (index mặc định)

Hai cách dùng lại:

* **Tại chỗ** — trỏ ``index_directory`` vào index cũ (cần quyền ghi ở đó, vì
  lần cập nhật đầu tiên sẽ chuyển đổi định dạng cũ: gộp chunk, gộp hashes.jsonl).
* **Sao chép** — chép index sang thư mục index mặc định của user rồi dùng bản chép.

Cài đặt (thư mục ảnh, YOLO, thiết bị...) trong INI cũ được nhập vào cấu hình
hiện tại; khoá không còn dùng bị bỏ qua (xem ``Config._migrate_legacy``).
Module này không cần torch/faiss để dùng được trong launcher.
"""

from __future__ import annotations

import configparser
import json
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from . import paths
from .config import DEFAULT_CLIP_MODEL, DEFAULT_CLIP_PRETRAINED, Config
from .drives import canonical_drive, condense_drives

# (thư mục con, file metadata)
SUBDIRS = (("global", "paths.jsonl"), ("objects", "objects.jsonl"))
# Chỉ chép dữ liệu index — không chép backups/, file tạm.
_COPY_SUFFIXES = (".faiss", ".jsonl", ".json", ".pending", ".new")

# Khoá trong INI cũ được nhập: (section, key)
IMPORT_KEYS: Tuple[Tuple[str, str], ...] = (
    ("SCAN", "last_scan_mode"),
    ("SCAN", "batch_size"),
    ("SCAN", "device"),
    ("SCAN", "workers"),
    ("SCAN", "clip_model"),
    ("SCAN", "clip_pretrained"),
    ("DETECTION", "confidence"),
    ("DETECTION", "iou_threshold"),
    ("DETECTION", "image_size"),
    ("DETECTION", "min_box_ratio"),
    ("UI", "default_topk"),
    ("UI", "port"),
)
# Một số bản cũ lưu danh sách thư mục ảnh dưới tên khác.
_ROOT_KEYS = ("image_roots", "scan_paths", "image_root", "last_scan_path", "last_scan_dir")

_DRIVE_RE = re.compile(r'"drive"\s*:\s*"((?:[^"\\]|\\.)*)"')

Progress = Callable[[int, int], None]


class LegacyError(Exception):
    pass


@dataclass
class StoreInfo:
    count: int = 0
    vectors_file: bool = False
    chunks: int = 0
    legacy_hashes: bool = False
    model: Optional[Tuple[str, str]] = None


@dataclass
class LegacyInstall:
    folder: Path
    config_path: Optional[Path]
    index_dir: Path
    image_roots: List[str] = field(default_factory=list)
    stores: Dict[str, StoreInfo] = field(default_factory=dict)
    drives: List[str] = field(default_factory=list)
    size_bytes: int = 0

    @property
    def has_index(self) -> bool:
        return any(s.vectors_file or s.chunks for s in self.stores.values())

    def summary(self) -> str:
        lines = [f"Thư mục bản cũ: {self.folder}",
                 f"Cấu hình: {self.config_path or '(không có)'}",
                 f"Index: {self.index_dir}" + ("" if self.has_index else "  (không tìm thấy index)")]
        for sub, st in self.stores.items():
            extra = []
            if st.chunks:
                extra.append(f"{st.chunks} chunk cũ")
            if st.legacy_hashes:
                extra.append("hashes.jsonl")
            name = "toàn ảnh" if sub == "global" else "vật thể"
            lines.append(f"  • {name}: {st.count} mục" + (f" ({', '.join(extra)})" if extra else ""))
        if self.size_bytes:
            lines.append(f"  Dung lượng index: {fmt_size(self.size_bytes)}")
        lines.append("Thư mục ảnh:" if self.image_roots else "Thư mục ảnh: (không có trong cấu hình cũ)")
        lines += [f"  • {r}" for r in self.image_roots]
        if self.drives:
            lines.append("Ổ đĩa trong index: " + ", ".join(self.drives))
        return "\n".join(lines)


def fmt_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


# ---------------------------------------------------------------------------
# Nhận diện
# ---------------------------------------------------------------------------
def _read_ini(p: Path) -> configparser.ConfigParser:
    cp = configparser.ConfigParser(interpolation=None, strict=False)
    for enc in ("utf-8-sig", "cp1252"):
        try:
            cp.read(p, encoding=enc)
            return cp
        except UnicodeDecodeError:
            cp = configparser.ConfigParser(interpolation=None, strict=False)
        except configparser.Error as e:
            raise LegacyError(f"File cấu hình cũ bị hỏng: {p}\n{e}") from e
    return cp


def _resolve(folder: Path, value: str) -> Path:
    p = Path(os.path.expandvars(value.strip().strip('"'))).expanduser()
    return p if p.is_absolute() or str(p).startswith("\\\\") else (folder / p)


def _split_roots(value: str) -> List[str]:
    sep = "|" if "|" in value else (";" if ";" in value else "\n")
    return [v.strip().strip('"') for v in value.split(sep) if v.strip().strip('"')]


def _index_dir_of(folder: Path, raw: Optional[configparser.ConfigParser]) -> Path:
    if raw is not None:
        v = raw.get("SCAN", "index_directory", fallback="").strip()
        if v:
            return _resolve(folder, v)
    return folder / "index"


def _looks_like_index(d: Path) -> bool:
    return (d / "shards").is_dir() or any((d / sub).is_dir() for sub, _ in SUBDIRS)


def _count_lines(p: Path, drives: set) -> int:
    n = 0
    with open(p, "rb") as f:
        for line in f:
            if not line.strip():
                continue
            n += 1
            m = _DRIVE_RE.search(line.decode("utf-8", errors="replace"))
            if m:
                try:
                    d = json.loads(f'"{m.group(1)}"')
                except ValueError:
                    continue
                if d:
                    drives.add(canonical_drive(d))
    return n


def _read_meta(p: Path) -> dict:
    try:
        with open(p, "r", encoding="utf-8") as f:
            v = json.load(f)
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def _index_model(meta: dict) -> Tuple[str, str]:
    # Giống index_store.index_model — nhắc lại để launcher không phải nạp faiss/numpy.
    if meta.get("model") is None:
        return DEFAULT_CLIP_MODEL, DEFAULT_CLIP_PRETRAINED
    return meta["model"], meta.get("pretrained")


def _store_info(folder: Path, meta_name: str, drives: set) -> StoreInfo:
    st = StoreInfo()
    st.vectors_file = (folder / "index.faiss").exists()
    st.chunks = len(list(folder.glob("index_chunk_*.faiss")))
    st.legacy_hashes = (folder / "hashes.jsonl").exists()
    meta = _read_meta(folder / "meta.json")
    rec = folder / meta_name
    if rec.exists():
        try:
            st.count = _count_lines(rec, drives)
        except OSError:
            st.count = int(meta.get("count") or 0)
    if st.count or st.vectors_file:
        st.model = _index_model(meta)
    return st


def _dir_size(d: Path) -> int:
    total = 0
    for sub, _ in SUBDIRS:
        for p in (d / sub).glob("*"):
            if p.is_file() and p.suffix in _COPY_SUFFIXES:
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
    shards_dir = d / "shards"
    if shards_dir.is_dir():
        for p in shards_dir.rglob("*"):
            if p.is_file() and p.suffix in _COPY_SUFFIXES:
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
    return total


def detect(folder) -> LegacyInstall:
    """Đọc thư mục bản cũ. Chấp nhận cả khi người dùng chọn thẳng thư mục ``index``."""
    folder = Path(folder).expanduser()
    if not folder.is_dir():
        raise LegacyError(f"Không tồn tại thư mục: {folder}")
    cfg_path = folder / paths.CONFIG_FILENAME
    if not cfg_path.exists() and _looks_like_index(folder) and (folder.parent / paths.CONFIG_FILENAME).exists():
        folder = folder.parent  # chọn nhầm vào <bản cũ>\index
        cfg_path = folder / paths.CONFIG_FILENAME
    raw = _read_ini(cfg_path) if cfg_path.exists() else None
    index_dir = _index_dir_of(folder, raw)
    if not _looks_like_index(index_dir) and _looks_like_index(folder):
        index_dir = folder  # người dùng chọn thẳng thư mục index
    if raw is None and not _looks_like_index(index_dir):
        raise LegacyError(f"Không thấy {paths.CONFIG_FILENAME} hay thư mục index trong:\n{folder}")

    info = LegacyInstall(folder=folder, config_path=cfg_path if raw is not None else None, index_dir=index_dir)
    if raw is not None:
        for key in _ROOT_KEYS:
            v = raw.get("SCAN", key, fallback="").strip()
            if v:
                info.image_roots = list(dict.fromkeys(_split_roots(v)))
                break
    drives: set = set()
    for sub, meta_name in SUBDIRS:
        d = index_dir / sub
        if d.is_dir():
            info.stores[sub] = _store_info(d, meta_name, drives)
    shards_dir = index_dir / "shards"
    if shards_dir.is_dir() and not info.stores:
        for sub, _meta_name in SUBDIRS:
            st = StoreInfo()
            for sd in shards_dir.iterdir():
                if not sd.is_dir():
                    continue
                smeta = _read_meta(sd / "shard.json")
                if smeta.get("model") and st.model is None:
                    st.model = (smeta["model"], smeta.get("pretrained") or "")
                md = sd / sub
                if md.is_dir():
                    for mp in md.glob("seg_*.meta.json"):
                        mm = _read_meta(mp)
                        cnt = int(mm.get("count") or 0)
                        if cnt > 0:
                            st.vectors_file = True
                            st.count += cnt
                bdir = sd / "bindings"
                if bdir.is_dir():
                    for bp in bdir.glob("*.json"):
                        bd = _read_meta(bp)
                        if bd.get("configured_root"):
                            drives.add(canonical_drive(bd["configured_root"]))
            if st.count or st.vectors_file:
                info.stores[sub] = st
    drives.update(canonical_drive(r) for r in info.image_roots)
    info.drives = condense_drives(drives)
    info.size_bytes = _dir_size(index_dir)
    return info


def model_warnings(info: LegacyInstall, model: str, pretrained: str) -> List[str]:
    out = []
    for sub, st in info.stores.items():
        if st.model and st.count and tuple(st.model) != (model, pretrained):
            out.append(f"Index {sub} được tạo bằng model {st.model[0]}/{st.model[1]}, khác model "
                       f"hiện tại {model}/{pretrained} — tìm kiếm sẽ không dùng được, cần index lại.")
    return out


# ---------------------------------------------------------------------------
# Nhập cấu hình
# ---------------------------------------------------------------------------
def import_settings(cfg: Config, info: LegacyInstall) -> List[str]:
    """Nhập thư mục ảnh + cài đặt từ INI cũ vào cfg (chưa lưu). Trả về danh sách thay đổi."""
    changes: List[str] = []
    roots = cfg.image_roots
    new_roots = [r for r in info.image_roots if r not in roots]
    if new_roots:
        cfg.image_roots = roots + new_roots
        changes.append(f"thêm {len(new_roots)} thư mục ảnh")
    for r in reversed(info.image_roots):
        cfg.add_recent_scan_path(r)
    if info.config_path is None:
        return changes

    raw = _read_ini(info.config_path)
    # Config "ảo" (không đọc/ghi file) chứa giá trị cũ đã chuẩn hoá: port_range_* -> port...
    old = Config(info.config_path.with_name(".legacy-does-not-exist.ini"))
    old.cp.read_dict(raw)
    old._migrate_legacy(raw)
    for section, key in IMPORT_KEYS:
        present = raw.has_option(section, key) or (
            section == "UI" and key == "port"
            and any(raw.has_option("UI", k) for k in ("port_range_start", "server_port")))
        if not present:
            continue
        value = old.cp.get(section, key, fallback="").strip()
        if value and value != cfg.cp.get(section, key, fallback=""):
            cfg.cp.set(section, key, value)
            changes.append(f"{section}/{key}={value}")
    # Chuẩn hoá lại qua getter/setter (giá trị hỏng -> mặc định / kẹp khoảng).
    cfg.device, cfg.batch_size, cfg.workers = cfg.device, cfg.batch_size, cfg.workers
    cfg.det_conf, cfg.det_iou, cfg.det_imgsz = cfg.det_conf, cfg.det_iou, cfg.det_imgsz
    cfg.topk, cfg.port, cfg.scan_mode = cfg.topk, cfg.port, cfg.scan_mode
    for d in reversed(old.recent_index_dirs):
        cfg.add_recent_index_dir(str(_resolve(info.folder, d)))
    for p in reversed(old.recent_scan_paths):
        cfg.add_recent_scan_path(p)
    return changes


# ---------------------------------------------------------------------------
# Sao chép index
# ---------------------------------------------------------------------------
def _files_to_copy(src: Path) -> List[Path]:
    out = []
    for sub, _ in SUBDIRS:
        d = src / sub
        if d.is_dir():
            out += sorted(p for p in d.iterdir() if p.is_file() and p.suffix in _COPY_SUFFIXES)
    shards_dir = src / "shards"
    if shards_dir.is_dir():
        if (src / "version.json").is_file():
            out.append(src / "version.json")
        out += sorted(p for p in shards_dir.rglob("*") if p.is_file() and p.suffix in _COPY_SUFFIXES)
    return out


def free_space(d: Path) -> Optional[int]:
    p = Path(d)
    while not p.exists() and p != p.parent:
        p = p.parent
    try:
        return shutil.disk_usage(str(p)).free
    except OSError:
        return None


def copy_index(src: Path, dst: Path, progress: Optional[Progress] = None,
               cancelled: Callable[[], bool] = lambda: False) -> int:
    """Chép dữ liệu index sang dst (phải chưa có index). Chép vào thư mục tạm
    cạnh dst rồi đổi tên — bị ngắt giữa chừng thì dst không ở trạng thái dở dang."""
    src, dst = Path(src), Path(dst)
    if src.resolve() == dst.resolve():
        raise LegacyError("Thư mục nguồn và đích trùng nhau.")
    if _files_to_copy(dst):
        raise LegacyError(f"Thư mục đích đã có index:\n{dst}\nHãy chọn “Dùng tại chỗ” hoặc thư mục khác.")
    files = _files_to_copy(src)
    if not files:
        raise LegacyError(f"Không có dữ liệu index trong {src}")
    total = sum(p.stat().st_size for p in files)
    free = free_space(dst)
    if free is not None and free < total + 64 * 1024 * 1024:
        raise LegacyError(f"Không đủ dung lượng trống: cần {fmt_size(total)}, còn {fmt_size(free)} "
                          f"tại {dst}.")
    tmp = dst.with_name(dst.name + ".importing")
    if tmp.exists():
        shutil.rmtree(tmp, ignore_errors=True)
    done = 0
    buf = 4 * 1024 * 1024
    try:
        for p in files:
            rel = p.relative_to(src)
            (tmp / rel.parent).mkdir(parents=True, exist_ok=True)
            with open(p, "rb") as fi, open(tmp / rel, "wb") as fo:
                while True:
                    if cancelled():
                        raise LegacyError("Đã huỷ sao chép.")
                    chunk = fi.read(buf)
                    if not chunk:
                        break
                    fo.write(chunk)
                    done += len(chunk)
                    if progress:
                        progress(done, total)
                fo.flush()
                os.fsync(fo.fileno())
            shutil.copystat(p, tmp / rel)
        if dst.exists():
            # Chỉ còn thư mục rỗng / file lặt vặt (đã kiểm tra không có index ở trên).
            for sub, _ in SUBDIRS:
                if (dst / sub).is_dir():
                    shutil.rmtree(dst / sub)
            if (dst / "shards").is_dir():
                shutil.rmtree(dst / "shards")
            for child in tmp.iterdir():
                os.replace(child, dst / child.name)
            tmp.rmdir()
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.replace(tmp, dst)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return total


# ---------------------------------------------------------------------------
# Toàn bộ quy trình
# ---------------------------------------------------------------------------
def take_pending_marker() -> Optional[str]:
    """Đọc rồi xoá file đánh dấu installer ghi (thư mục bản cũ đã chọn lúc cài)."""
    p = paths.legacy_marker_path()
    try:
        text = p.read_text(encoding="utf-8-sig")
    except OSError:
        return None
    try:
        p.unlink()
    except OSError:
        pass
    lines = [ln.strip().strip('"') for ln in text.splitlines() if ln.strip()]
    return lines[0] if lines else None


def dir_writable(d: Path) -> bool:
    try:
        d.mkdir(parents=True, exist_ok=True)
        t = d / ".imagefinder_write_test"
        t.write_text("ok", encoding="ascii")
        t.unlink()
        return True
    except OSError:
        return False


def import_legacy(folder, cfg: Config, copy: bool, dest: Optional[Path] = None,
                  settings: bool = True, progress: Optional[Progress] = None,
                  cancelled: Callable[[], bool] = lambda: False,
                  log: Callable[[str], None] = print) -> Tuple[LegacyInstall, Path]:
    """Nhập bản cũ vào cfg và lưu cfg. Trả về (thông tin, thư mục index sẽ dùng)."""
    info = detect(folder)
    if copy:
        target = Path(dest) if dest else paths.default_index_dir()
        if info.has_index:
            n = copy_index(info.index_dir, target, progress, cancelled)
            log(f"Đã sao chép {fmt_size(n)} dữ liệu index sang {target}")
    else:
        target = info.index_dir
        if info.has_index and not dir_writable(target):
            raise LegacyError(f"Tài khoản hiện tại không ghi được vào index cũ:\n{target}\n"
                              "Hãy chọn “Sao chép” thay vì “Dùng tại chỗ”.")
    if settings:
        changes = import_settings(cfg, info)
        if changes:
            log("Đã nhập cài đặt: " + "; ".join(changes))
    if info.has_index:
        cfg.index_directory = str(target)
        cfg.add_recent_index_dir(str(target))
    for w in model_warnings(info, cfg.clip_model, cfg.clip_pretrained):
        log("⚠ " + w)
    if not cfg.save():
        raise LegacyError(f"Không ghi được cấu hình vào {cfg.path}")
    return info, target
