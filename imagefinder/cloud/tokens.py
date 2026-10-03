"""Lưu token OAuth (refresh token...) của từng tài khoản mây.

Vị trí: ``<data_dir>/cloud/<scheme>/<sha1(account)[:16]>.tok``; nội dung JSON
``{"account": ..., "data": {...}}``.

* Windows: mã hoá bằng DPAPI (``CryptProtectData``, phạm vi user hiện tại). Không
  cần quyền Admin, còn nguyên sau khi khởi động lại, user khác / máy khác không giải
  mã được. Không dùng Windows Credential Manager vì blob tối đa 2560 byte — quá nhỏ
  cho refresh token của Microsoft (thường vài nghìn ký tự).
* Hệ điều hành khác (chạy test / dev): JSON thường, quyền file 0600.

File hỏng / không giải mã được (copy từ máy khác...) -> ``load`` trả về None, tức
là coi như chưa đăng nhập.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional

from .. import paths

IS_WINDOWS = os.name == "nt"
MAGIC = b"IFDPAPI1\n"  # tiền tố file đã mã hoá DPAPI
_ENTROPY = b"ImageFinder-cloud-v1"
_REPLACE_TRIES = 5


def _dir(scheme: str) -> Path:
    return paths.data_dir() / "cloud" / scheme


def _file(scheme: str, account: str) -> Path:
    h = hashlib.sha1(account.strip().lower().encode("utf-8")).hexdigest()[:16]
    return _dir(scheme) / f"{h}.tok"


# ---------------------------------------------------------------------------
# DPAPI
# ---------------------------------------------------------------------------
if IS_WINDOWS:  # pragma: no cover - chỉ chạy trên Windows
    import ctypes
    from ctypes import wintypes

    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    CRYPTPROTECT_UI_FORBIDDEN = 0x1

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    _PBLOB = ctypes.POINTER(DATA_BLOB)
    _crypt32.CryptProtectData.argtypes = [_PBLOB, wintypes.LPCWSTR, _PBLOB, ctypes.c_void_p,
                                          ctypes.c_void_p, wintypes.DWORD, _PBLOB]
    _crypt32.CryptProtectData.restype = wintypes.BOOL
    _crypt32.CryptUnprotectData.argtypes = [_PBLOB, ctypes.c_void_p, _PBLOB, ctypes.c_void_p,
                                            ctypes.c_void_p, wintypes.DWORD, _PBLOB]
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p

    def _blob(b: bytes):
        buf = ctypes.create_string_buffer(b, len(b))
        return DATA_BLOB(len(b), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    def _dpapi(fn, data: bytes) -> bytes:
        src, _keep1 = _blob(data)
        ent, _keep2 = _blob(_ENTROPY)
        out = DATA_BLOB()
        args = (ctypes.byref(src), None, ctypes.byref(ent), None, None,
                CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out))
        if fn is _crypt32.CryptProtectData:
            args = (ctypes.byref(src), "ImageFinder") + args[2:]
        if not fn(*args):
            raise OSError(ctypes.get_last_error(), "DPAPI lỗi")
        try:
            return ctypes.string_at(out.pbData, out.cbData)
        finally:
            _kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))

    def _protect(data: bytes) -> bytes:
        return MAGIC + _dpapi(_crypt32.CryptProtectData, data)

    def _unprotect(data: bytes) -> bytes:
        return _dpapi(_crypt32.CryptUnprotectData, data)
else:
    def _protect(data: bytes) -> bytes:
        return data

    def _unprotect(data: bytes) -> bytes:
        raise OSError("DPAPI chỉ có trên Windows")


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
def save(scheme: str, account: str, data: Dict) -> None:
    p = _file(scheme, account)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"account": account.strip().lower(), "data": data},
                         ensure_ascii=False).encode("utf-8")
    blob = _protect(payload)
    # Tên tạm riêng cho mỗi lần lưu: nhiều tiến trình / luồng lưu cùng lúc không ghi đè
    # file tạm của nhau (mkstemp tạo file quyền 0600).
    fd, tmp_name = tempfile.mkstemp(prefix=p.stem + ".", suffix=".tmp", dir=str(p.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
        for attempt in range(_REPLACE_TRIES):
            try:
                os.replace(tmp, p)
                break
            except PermissionError:
                # Windows: file đích đang được tiến trình khác mở / thay -> thử lại.
                if attempt == _REPLACE_TRIES - 1:
                    raise
                time.sleep(0.05 * (attempt + 1))
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _read(p: Path) -> Optional[Dict]:
    try:
        raw = p.read_bytes()
        if raw.startswith(MAGIC):
            raw = _unprotect(raw[len(MAGIC):])
        d = json.loads(raw.decode("utf-8"))
        if isinstance(d, dict) and isinstance(d.get("data"), dict) and d.get("account"):
            return d
    except (OSError, ValueError, UnicodeDecodeError):
        pass
    return None


def load(scheme: str, account: str) -> Optional[Dict]:
    d = _read(_file(scheme, account))
    if d is None or str(d["account"]).lower() != account.strip().lower():
        return None
    return d["data"]


def exists(scheme: str, account: str) -> bool:
    """Còn file token (chưa đăng xuất) không — rẻ, không giải mã."""
    return _file(scheme, account).is_file()


def delete(scheme: str, account: str) -> None:
    try:
        _file(scheme, account).unlink()
    except FileNotFoundError:
        pass


def list_accounts(scheme: str) -> List[str]:
    d = _dir(scheme)
    if not d.is_dir():
        return []
    out = {str(x["account"]) for p in d.glob("*.tok") if (x := _read(p))}
    return sorted(out)
