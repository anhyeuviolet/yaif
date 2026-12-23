"""Tiến trình con ``gpu``: chạy model ONNX trên card đồ hoạ. KHÔNG được import torch ở đây.

  gpu --list                                    in danh sách card rồi thoát
  gpu --device N --shm-in A --shm-out B --model tên=đường_dẫn ...

Dữ liệu ảnh đi qua bộ nhớ chung; lệnh và trả lời là từng dòng JSON (trả lời có tiền tố ``@G``).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import List, Optional

PREFIX = "@G "


def reply(d: dict) -> None:
    sys.stdout.write(PREFIX + json.dumps(d, ensure_ascii=True) + "\n")
    sys.stdout.flush()


def list_adapters() -> List[dict]:
    """Card theo đúng thứ tự ``device_id`` của DirectML (IDXGIFactory1::EnumAdapters1)."""
    import ctypes
    import uuid
    from ctypes import wintypes

    class DESC1(ctypes.Structure):
        _fields_ = [("name", wintypes.WCHAR * 128), ("vendor", wintypes.UINT), ("device", wintypes.UINT),
                    ("subsys", wintypes.UINT), ("rev", wintypes.UINT), ("vram", ctypes.c_size_t),
                    ("sysmem", ctypes.c_size_t), ("shared", ctypes.c_size_t), ("luid_lo", wintypes.DWORD),
                    ("luid_hi", wintypes.LONG), ("flags", wintypes.UINT)]

    def guid(s: str):
        return (ctypes.c_byte * 16).from_buffer_copy(uuid.UUID(s).bytes_le)

    def call(obj, index: int, *argtypes):
        vtbl = ctypes.cast(ctypes.cast(obj, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
        return ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)(vtbl[index])

    out: List[dict] = []
    factory = ctypes.c_void_p()
    iid = guid("770aae78-f26f-4dba-a829-253c83d1b387")
    if ctypes.WinDLL("dxgi").CreateDXGIFactory1(ctypes.byref(iid), ctypes.byref(factory)) < 0:
        return out
    try:
        for i in range(16):
            a = ctypes.c_void_p()
            if call(factory, 12, wintypes.UINT, ctypes.c_void_p)(factory, i, ctypes.byref(a)) < 0:
                break
            try:
                d = DESC1()
                if call(a, 10, ctypes.c_void_p)(a, ctypes.byref(d)) < 0:
                    continue
                ver, drv = ctypes.c_int64(), ""
                dev = guid("54ec77fa-1377-44e6-8c32-88fd5f44c84c")
                if call(a, 9, ctypes.c_void_p, ctypes.c_void_p)(a, ctypes.byref(dev), ctypes.byref(ver)) >= 0:
                    drv = ".".join(str((ver.value >> s) & 0xFFFF) for s in (48, 32, 16, 0))
                out.append({"index": i, "name": d.name, "vendor": d.vendor, "device": d.device, "vram": int(d.vram),
                            "driver": drv, "software": bool(d.flags & 2), "remote": bool(d.flags & 1)})
            finally:
                call(a, 2)(a)
    finally:
        call(factory, 2)(factory)
    return out


TOP = 1024  # số ô card giữ lại cho mỗi ảnh
MIN_CELLS = 8  # ultralytics coi mảng có đúng 6 cột là dạng kết quả khác (đã lọc sẵn) và bỏ qua NMS


def pack_boxes(y, conf: float):
    """Chỉ giữ các ô có điểm trên ngưỡng, giữ nguyên thứ tự, phần thiếu là 0. NMS phía sau cho kết quả
    y hệt vì nó cũng bỏ các ô dưới ngưỡng ngay bước đầu."""
    import numpy as np

    keep = y[:, 4:, :].max(axis=1) > conf - 1e-4
    if y.shape[2] == TOP and keep.all(axis=1).any():
        return None  # ảnh quá dày vật thể, có thể còn ô bị card bỏ lại
    k = max(MIN_CELLS, int(keep.sum(axis=1).max()))
    out = np.zeros((y.shape[0], y.shape[1], k), dtype=np.float32)
    for i in range(y.shape[0]):
        ix = np.flatnonzero(keep[i])
        out[i, :, :len(ix)] = y[i][:, ix]
    return out


def serve(a) -> int:
    import numpy as np
    import onnxruntime as ort
    from multiprocessing.shared_memory import SharedMemory

    if a.background and os.name == "nt":
        from ..catalog._win32 import lower_priority

        lower_priority()
    shm_in, shm_out = SharedMemory(name=a.shm_in), SharedMemory(name=a.shm_out)
    try:
        sessions = {}
        for spec in a.model:
            name, _, path = spec.partition("=")
            so = ort.SessionOptions()
            so.log_severity_level = 3
            so.enable_mem_pattern = False  # DirectML bắt buộc
            so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
            s = ort.InferenceSession(path, so, providers=[("DmlExecutionProvider", {"device_id": a.device})])
            if "DmlExecutionProvider" not in s.get_providers():
                reply({"error": "DirectML không nhận card này"})
                return 3
            sessions[name] = (s, s.get_inputs()[0].name)
        reply({"ready": True, "ort": ort.__version__})
        for line in sys.stdin.buffer:
            q = json.loads(line)
            try:
                s, inp = sessions[q["model"]]
                x = np.ndarray(tuple(q["shape"]), dtype=np.float32, buffer=shm_in.buf)
                t = time.perf_counter()
                top = q.get("conf") is not None or q.get("raw_top")
                y = s.run(["top" if top else s.get_outputs()[0].name], {inp: x})[0]
                ms = (time.perf_counter() - t) * 1000
                # Phải xét trước khi lọc: ô mang NaN bị coi là dưới ngưỡng và biến mất lặng lẽ.
                if not np.isfinite(y).all():
                    reply({"error": "card trả về số không hợp lệ (NaN / vô cực)"})
                    continue
                if q.get("conf") is not None:
                    y = pack_boxes(y, float(q["conf"]))
                if y is None:
                    reply({"error": "quá nhiều vật thể trong một ảnh", "too_big": True})
                    continue
                y = np.ascontiguousarray(y, dtype=np.float32)
                if y.nbytes > shm_out.size:
                    reply({"error": "kết quả quá lớn", "too_big": True})
                else:
                    np.ndarray(y.shape, dtype=np.float32, buffer=shm_out.buf)[...] = y
                    reply({"shape": list(y.shape), "ms": ms})
                del x
            except Exception as e:
                reply({"error": f"{type(e).__name__}: {str(e)[:300]}"})
        return 0
    finally:
        # Phiên DirectML đôi khi kẹt lúc dọn; kết quả đã trả hết nên thoát thẳng.
        sys.stdout.flush()
        os._exit(0)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="imagefinder gpu")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--device", type=int, default=0)
    ap.add_argument("--shm-in", default="")
    ap.add_argument("--shm-out", default="")
    ap.add_argument("--model", action="append", default=[])
    ap.add_argument("--background", action="store_true")
    a = ap.parse_args(argv)
    if a.list:
        reply({"adapters": list_adapters() if os.name == "nt" else []})
        return 0
    return serve(a)
