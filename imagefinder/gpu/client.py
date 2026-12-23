"""Phía gọi của tiến trình con ``gpu``. Không import torch, không đụng tới driver."""

from __future__ import annotations

import json
import queue
import subprocess
import threading
import time
from collections import deque
from typing import Callable, Dict, List, Optional

import numpy as np

from ..winutil import spawn, terminate_tree
from .worker import PREFIX

IN_BYTES = 64 << 20
OUT_BYTES = 128 << 20
Spawn = Callable[[List[str]], subprocess.Popen]


class GpuError(RuntimeError):
    """Card hoặc tiến trình con có vấn đề: bên gọi phải làm lại bằng CPU và thôi dùng card."""


class GpuTooBig(RuntimeError):
    """Riêng lô này không vừa bộ nhớ chung: làm bằng CPU, card vẫn dùng tiếp được."""


def _spawn(args: List[str]) -> subprocess.Popen:
    return spawn("gpu", args, stdin=True)


def _reader(proc: subprocess.Popen, q: "queue.Queue", tail: deque) -> None:
    try:
        for raw in iter(proc.stdout.readline, b""):
            s = raw.decode("utf-8", errors="replace").rstrip()
            if s.startswith(PREFIX):
                try:
                    q.put(json.loads(s[len(PREFIX):]))
                except ValueError:
                    continue
            elif s:
                tail.append(s)
    except (OSError, ValueError):
        pass
    q.put(None)  # tiến trình đã đóng đầu ra


def list_adapters(timeout: float = 15.0, spawn_fn: Spawn = _spawn) -> List[dict]:
    p = spawn_fn(["--list"])
    q: "queue.Queue" = queue.Queue()
    threading.Thread(target=_reader, args=(p, q, deque(maxlen=5)), daemon=True).start()
    try:
        r = q.get(timeout=timeout)
        return list((r or {}).get("adapters") or [])
    except queue.Empty:
        return []
    finally:
        terminate_tree(p, timeout=1)


class GpuClient:
    """Một tiến trình con giữ sẵn các model trên một card. ``run`` ném GpuError khi có bất cứ chuyện gì lạ."""

    def __init__(self, device: int, models: Dict[str, str], background: bool = False, load_timeout: float = 60.0,
                 run_timeout: float = 30.0, spawn_fn: Spawn = _spawn):
        from multiprocessing.shared_memory import SharedMemory

        self.run_timeout = run_timeout
        self._lock = threading.Lock()
        self._tail: deque = deque(maxlen=12)
        self._q: "queue.Queue" = queue.Queue()
        self._proc: Optional[subprocess.Popen] = None
        self._in = self._out = None
        try:
            self._in = SharedMemory(create=True, size=IN_BYTES)
            self._out = SharedMemory(create=True, size=OUT_BYTES)
            args = ["--device", str(device), "--shm-in", self._in.name, "--shm-out", self._out.name]
            for k, v in models.items():
                args += ["--model", f"{k}={v}"]
            if background:
                args.append("--background")
            self._proc = spawn_fn(args)
            threading.Thread(target=_reader, args=(self._proc, self._q, self._tail), daemon=True).start()
            r = self._answer(load_timeout, "nạp model")
            if not r.get("ready"):
                raise GpuError(str(r.get("error") or "tiến trình con trả lời lạ"))
        except (OSError, ValueError) as e:
            self.close()
            raise GpuError(f"không khởi động được: {e}") from e
        except GpuError:
            self.close()
            raise

    def _answer(self, timeout: float, what: str) -> dict:
        try:
            r = self._q.get(timeout=timeout)
        except queue.Empty:
            raise GpuError(f"treo khi {what} (quá {timeout:.0f} giây)") from None
        if r is None:
            try:
                rc = self._proc.wait(3)
            except subprocess.TimeoutExpired:
                rc = None
            last = f": {self._tail[-1][:200]}" if self._tail else ""
            code = f"0x{rc & 0xFFFFFFFF:08X}" if rc is not None else "?"
            raise GpuError(f"tiến trình con dừng đột ngột khi {what} (mã {code}){last}")
        return r

    def run(self, model: str, x: np.ndarray, conf: Optional[float] = None, timeout: Optional[float] = None,
            raw_top: bool = False) -> np.ndarray:
        x = np.ascontiguousarray(x, dtype=np.float32)
        if x.nbytes > IN_BYTES:
            raise GpuTooBig(f"{x.nbytes >> 20} MB")
        with self._lock:
            if self._proc is None:
                raise GpuError("đã đóng")
            np.ndarray(x.shape, dtype=np.float32, buffer=self._in.buf)[...] = x
            try:
                self._proc.stdin.write(json.dumps({"model": model, "shape": list(x.shape), "conf": conf, "raw_top": raw_top}).encode() + b"\n")
                self._proc.stdin.flush()
            except (OSError, ValueError) as e:
                self._answer(1.0, "tính")  # thường cho biết lý do tiến trình đã chết
                raise GpuError(f"mất liên lạc với tiến trình con: {e}") from e
            r = self._answer(timeout or self.run_timeout, "tính")
            if r.get("too_big"):
                raise GpuTooBig(str(r.get("error")))
            if "shape" not in r:
                raise GpuError(str(r.get("error") or "trả lời lạ"))
            shape = tuple(int(n) for n in r["shape"])
            if len(shape) < 2 or shape[0] != x.shape[0] or int(np.prod(shape)) * 4 > OUT_BYTES:
                raise GpuError(f"kích thước kết quả lạ: {shape}")
            return np.ndarray(shape, dtype=np.float32, buffer=self._out.buf).copy()

    def close(self) -> None:
        p, self._proc = self._proc, None
        if p is not None:
            try:
                p.stdin.close()
            except (OSError, ValueError):
                pass
            end = time.monotonic() + 2.0
            while p.poll() is None and time.monotonic() < end:
                time.sleep(0.02)
            terminate_tree(p, timeout=1)
        for s in (self._in, self._out):
            if s is not None:
                try:
                    s.close()
                    s.unlink()
                except (OSError, BufferError):
                    pass
        self._in = self._out = None
