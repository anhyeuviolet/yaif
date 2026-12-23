"""Quyết định có dùng card đồ hoạ không, và lùi về CPU khi có chuyện.

Card chỉ được dùng khi: là card rời đủ bộ nhớ, chạy ra đúng đáp án CPU trên dữ liệu mẫu, và nhanh hơn
CPU rõ rệt. Đáp án mẫu được đối chiếu lại ở mỗi lần khởi động. Kết luận được nhớ theo card, phiên bản
driver, thư viện và model (``gpu.json``); đổi một trong các thứ đó thì kiểm lại từ đầu.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import time
import warnings
from importlib import metadata, util
from pathlib import Path
from typing import Callable, Dict, List, Optional

import numpy as np

from .. import paths
from .client import IN_BYTES, GpuClient, GpuError, GpuTooBig, Spawn, _spawn, list_adapters
from .worker import TOP

Log = Callable[[str], None]

FORMAT = 4  # tăng khi đổi cách xuất / cách kiểm
MIN_IMAGES = 64  # ít ảnh hơn thì chưa bù được thời gian khởi động
MIN_VRAM = 2 << 30  # card tích hợp báo bộ nhớ riêng rất nhỏ
MIN_SPEEDUP = 1.5
CLIP_BATCH = 32
DAY = 86400
REST = (DAY, 7 * DAY, 30 * DAY)  # nghỉ dùng card sau sự cố thứ 1, 2, 3+ liên tiếp


# ---------------------------------------------------------------- sổ ghi kết luận
def _book_path() -> Path:
    return paths.data_dir() / "gpu.json"


def _read_book() -> dict:
    try:
        d = json.loads(_book_path().read_text(encoding="utf-8"))
        return {str(k): v for k, v in d.items() if isinstance(v, dict)} if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _num(v, default: float = 0) -> float:
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else default


def _write_book(key: str, **change) -> None:
    """Giá trị None nghĩa là xoá mục đó."""
    d = _read_book()
    e = {**d.get(key, {}), **change, "at": int(time.time())}
    d[key] = {k: v for k, v in e.items() if v is not None}
    d = dict(sorted(d.items(), key=lambda kv: -_num(kv[1].get("at")))[:20])
    try:
        tmp = _book_path().with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, _book_path())
    except OSError:
        pass


def forget() -> None:
    """Người dùng bấm "Thử lại card"."""
    try:
        _book_path().unlink()
    except OSError:
        pass


def _note_failure(key: str, reason: str, at_least: float = 0) -> None:
    """Card từng chạy tốt được bỏ qua sự cố đầu (có thể chỉ do game đang chiếm bộ nhớ card)."""
    e = _read_book().get(key, {})
    n = int(_num(e.get("fails"))) + 1
    i = n - 2 if "speedup" in e else n - 1
    rest = 0 if i < 0 else REST[min(i, len(REST) - 1)]
    _write_book(key, fails=n, until=int(time.time() + max(rest, at_least)), reason=str(reason)[:300], open=None)


def _boot_time() -> float:
    if os.name != "nt":
        return 0.0
    import ctypes

    f = ctypes.windll.kernel32.GetTickCount64
    f.restype = ctypes.c_ulonglong
    return time.time() - f() / 1000


def _allowed(key: str) -> bool:
    e = _read_book().get(key, {})
    # Dấu "đang mở card" còn sót mà máy đã khởi động lại: có thể chính card làm treo cả máy.
    if _num(e.get("open")) and _num(e.get("open")) < _boot_time() - 5:
        _note_failure(key, "máy khởi động lại khi đang dùng card", at_least=DAY if "speedup" in e else 7 * DAY)
        return False
    return _num(e.get("until")) <= time.time()


def _digest(*parts) -> str:
    return hashlib.sha1(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:16]


def runtime_available() -> bool:
    return os.name == "nt" and util.find_spec("onnxruntime") is not None


def _runtime_version() -> str:
    for name in ("onnxruntime-directml", "onnxruntime"):
        try:
            return f"{name} {metadata.version(name)}"
        except metadata.PackageNotFoundError:
            continue
    return "?"


# ---------------------------------------------------------------- model ONNX + đáp án mẫu
def _noise(shape) -> np.ndarray:
    return np.random.default_rng(12345).random(shape, dtype=np.float32)


def onnx_dir() -> Path:
    d = paths.data_dir() / "models" / "onnx"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _discard(*files: Path) -> None:
    for f in files:
        try:
            f.unlink()
        except OSError:
            pass


def _load_prepared(m, f: Path, ref: Path) -> Optional[dict]:
    """None nếu chưa có, hoặc tệp hỏng / ghi dở."""
    try:
        with np.load(ref) as z:
            if int(z["size"]) != f.stat().st_size:
                return None
            return {"name": m.accel_name, "path": str(f), "ref": str(ref), "x": z["x"], "y": z["y"],
                    "cpu_ms": float(z["cpu_ms"]), "big": m.accel_shape(m.accel_batch), "same": m.accel_same,
                    "top": bool(getattr(m, "accel_top", False))}
    except Exception:  # thiếu tệp, zip cụt, khoá lạ...
        return None


def prepare_model(m, log: Log) -> dict:
    """``m``: ClipEmbedder hoặc Detector. Xuất ONNX và đáp án mẫu bằng CPU (một lần cho mỗi model)."""
    key = _digest(FORMAT, m.accel_name, m.accel_key())
    f, ref = onnx_dir() / f"{m.accel_name}-{key}.onnx", onnx_dir() / f"{m.accel_name}-{key}.npz"
    got = _load_prepared(m, f, ref)
    if got is not None:
        return got
    log("Chuẩn bị model cho card đồ hoạ (chỉ làm một lần)…")
    _discard(ref, f)
    # Tên tạm riêng cho từng tiến trình: hai lượt index cùng lúc không ghi đè nhau.
    tmp, tref = f.with_suffix(f".{os.getpid()}.tmp"), ref.with_suffix(f".{os.getpid()}.tmp.npz")
    try:
        with contextlib.redirect_stdout(io.StringIO()), warnings.catch_warnings():
            warnings.simplefilter("ignore")  # khi hỏng, torch in cả sơ đồ mạng dài hàng nghìn dòng
            m.export_onnx(str(tmp))
        x = np.ascontiguousarray(m.accel_sample(), dtype=np.float32)
        y = m.run_cpu(x)
        if not np.isfinite(y).all():
            raise RuntimeError("đáp án mẫu của CPU không hợp lệ")
        big = _noise(m.accel_shape(m.accel_batch))
        t = time.perf_counter()
        m.run_cpu(big)
        cpu_ms = (time.perf_counter() - t) * 1000 / m.accel_batch
        np.savez(tref, x=x, y=y, cpu_ms=cpu_ms, size=tmp.stat().st_size)
        os.replace(tmp, f)
        os.replace(tref, ref)
    finally:
        _discard(tmp, Path(f"{tmp}.data"), tref)
    got = _load_prepared(m, f, ref)
    if got is None:
        raise RuntimeError("không ghi được model cho card đồ hoạ")
    return got


# ---------------------------------------------------------------- dùng card
def run_split(client: GpuClient, model: str, x: np.ndarray, conf: Optional[float] = None,
              raw_top: bool = False) -> np.ndarray:
    """Chia lô lớn thành từng phần vừa bộ nhớ chung."""
    n = max(1, IN_BYTES // max(1, x[:1].nbytes))
    if len(x) <= n:
        return client.run(model, x, conf, raw_top=raw_top)
    parts = [client.run(model, x[i:i + n], conf, raw_top=raw_top) for i in range(0, len(x), n)]
    if parts[0].ndim == 3 and len({p.shape[2] for p in parts}) > 1:
        k = max(p.shape[2] for p in parts)
        parts = [np.pad(p, ((0, 0), (0, 0), (0, k - p.shape[2]))) for p in parts]
    return np.concatenate(parts, axis=0)


class Accel:
    def __init__(self, client: GpuClient, book_key: str, name: str, log: Log):
        self._client: Optional[GpuClient] = client
        self._key, self._log, self.name = book_key, log, name

    @property
    def alive(self) -> bool:
        return self._client is not None

    def run(self, model: str, x: np.ndarray, conf: Optional[float] = None) -> Optional[np.ndarray]:
        """Kết quả, hoặc None: bên gọi tự làm bằng CPU. Không bao giờ ném lỗi."""
        if self._client is None:
            return None
        try:
            return run_split(self._client, model, x, conf)
        except GpuTooBig:
            return None
        except Exception as e:  # kể cả lỗi không lường trước: không được để hỏng việc index
            self.fail(e)
            return None

    def fail(self, e: Exception) -> None:
        try:
            self._shut()
            _note_failure(self._key, str(e))
        except Exception:
            pass
        self._log(f"⚠ Card đồ hoạ gặp sự cố ({e}). Chuyển sang CPU, không mất ảnh nào.")

    def _shut(self) -> None:
        c, self._client = self._client, None
        if c is not None:
            c.close()

    def close(self) -> None:
        """Đóng bình thường sau khi dùng xong: xoá các sự cố cũ."""
        if self._client is not None:
            self._shut()
            _write_book(self._key, open=None, fails=None, until=None, reason=None)


def usable(a: dict) -> bool:
    return not a.get("software") and not a.get("remote") and int(a.get("vram") or 0) >= MIN_VRAM


def _check_top(top: np.ndarray, ref: np.ndarray, same) -> bool:
    """``top`` (phần card tự chọn, cũng là phần dùng thật) phải gồm đúng những ô điểm cao nhất của CPU."""
    if top.shape != (ref.shape[0], ref.shape[1], TOP):
        return False
    for t, r in zip(top, ref):
        st, sr = t[4:].max(axis=0), r[4:].max(axis=0)
        k = min(TOP, r.shape[1])
        if np.abs(np.sort(st)[::-1][:k] - np.sort(sr)[::-1][:k]).max() > 0.01:
            return False
        ix = np.argsort(-st)[:64]  # các ô quan trọng nhất phải nguyên vẹn, cả hộp lẫn điểm từng lớp
        for j in ix[st[ix] > 0]:
            far = np.abs(r[:4] - t[:4, j:j + 1]).max(axis=0) + np.abs(r[4:] - t[4:, j:j + 1]).max(axis=0) * 100
            i = int(far.argmin())
            if not same(t[None, :, j:j + 1], r[None, :, i:i + 1]):
                return False
    return True


def _verify(client: GpuClient, models: List[dict], measure: bool) -> float:
    """Đối chiếu với đáp án CPU; trả về số lần nhanh hơn CPU (0 nếu không đo). Ném GpuError nếu sai."""
    gpu = cpu = 0.0
    for m in models:
        y = run_split(client, m["name"], m["x"])
        if y.shape != m["y"].shape or not m["same"](y, m["y"]):
            raise GpuError(f"kết quả {m['name']} không khớp với CPU")
        if m["top"] and not _check_top(run_split(client, m["name"], m["x"], raw_top=True), m["y"], m["same"]):
            raise GpuError(f"kết quả {m['name']} (phần card tự chọn) không khớp với CPU")
        if measure:
            big, conf, ts = _noise(m["big"]), 0.25 if m["top"] else None, []
            for _ in range(4):  # lần đầu gồm cả thời gian biên dịch cho cỡ mới, không tính
                t = time.perf_counter()
                run_split(client, m["name"], big, conf)
                ts.append((time.perf_counter() - t) * 1000 / len(big))
            gpu += sorted(ts[1:])[1]
            cpu += m["cpu_ms"]
    return cpu / gpu if gpu else 0.0


def setup(models: list, log: Log, background: bool = False, spawn_fn: Spawn = _spawn,
          load_timeout: float = 60.0, run_timeout: float = 30.0) -> Optional[Accel]:
    """Trả về Accel đã qua kiểm tra, hoặc None. Không bao giờ ném lỗi."""
    try:
        return _setup(models, log, background, spawn_fn, load_timeout, run_timeout)
    except Exception as e:
        log(f"Không dùng được card đồ hoạ ({type(e).__name__}: {str(e)[:200]}). Dùng CPU.")
        return None


def _setup(models, log, background, spawn_fn, load_timeout, run_timeout) -> Optional[Accel]:
    if not runtime_available():
        return None
    # Màn hình ảo (điều khiển từ xa) làm Windows báo cùng một card nhiều lần: giữ lần đầu.
    unique: Dict[tuple, dict] = {}
    for a in list_adapters(spawn_fn=spawn_fn):
        if usable(a):
            unique.setdefault((a["name"], a["vendor"], a["device"], a["driver"]), a)
    cards = sorted(unique.values(), key=lambda a: -a["vram"])
    if not cards:
        log("Máy không có card đồ hoạ rời phù hợp, dùng CPU.")
        return None
    names = [(m.accel_name, m.accel_key()) for m in models]
    keys: Dict[int, str] = {a["index"]: _digest(FORMAT, a["name"], a["vendor"], a["device"], a["driver"], a["vram"],
                                                _runtime_version(), names) for a in cards}
    left = [a for a in cards if _allowed(keys[a["index"]])]
    if not left:
        log("Card đồ hoạ vừa gặp sự cố hoặc không hợp nên đang tạm nghỉ, dùng CPU. "
            "Bấm “Thử lại card” trong Cài đặt để thử ngay.")
        return None
    for a in left:
        ready = [prepare_model(m, log) for m in models]
        key = keys[a["index"]]
        known = _read_book().get(key, {})
        client = None
        try:
            _write_book(key, name=a["name"], open=int(time.time()))
            client = GpuClient(a["index"], {m["name"]: m["path"] for m in ready}, background, load_timeout,
                               run_timeout, spawn_fn)
            times = _verify(client, ready, measure=not _num(known.get("speedup")))
            if times and times < MIN_SPEEDUP:
                raise GpuError(f"không nhanh hơn CPU (gấp {times:.1f} lần)")
            if times:
                _write_book(key, speedup=round(times, 1))
            log(f"Dùng card đồ hoạ {a['name']}: phần AI nhanh gấp khoảng "
                f"{times or _num(known.get('speedup')):.0f} lần CPU.")
            return Accel(client, key, a["name"], log)
        except Exception as e:
            if client is not None:
                client.close()
            else:  # hỏng ngay lúc nạp: có thể tệp model hỏng, lần sau xuất lại
                for m in ready:
                    _discard(Path(m["path"]), Path(m["ref"]))
            _note_failure(key, str(e))
            log(f"Card {a['name']} không dùng được: {e}.")
    log("Dùng CPU.")
    return None
