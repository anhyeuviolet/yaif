"""Tạo / nhớ đối tượng Provider theo (scheme, account).

Test (và các module khác) có thể đăng ký factory giả bằng ``register_factory``.
"""

from __future__ import annotations

import threading
from typing import Callable, Dict, Tuple

from . import CloudAuthError, CloudURI, Provider
from . import tokens as _tokens

Factory = Callable[[str], Provider]

_factories: Dict[str, Factory] = {}
_cache: Dict[Tuple[str, str], Provider] = {}
_lock = threading.Lock()


def register_factory(scheme: str, factory: Factory) -> None:
    with _lock:
        _factories[scheme] = factory
        for k in [k for k in _cache if k[0] == scheme]:
            del _cache[k]


def _default_factory(scheme: str) -> Factory:
    if scheme == "gdrive":
        from .gdrive import GoogleDriveProvider
        return GoogleDriveProvider.for_account
    if scheme == "onedrive":
        from .onedrive import OneDriveProvider
        return OneDriveProvider.for_account
    raise ValueError(scheme)


def get_provider(scheme: str, account: str) -> Provider:
    """Provider đã đăng nhập cho tài khoản. Chưa đăng nhập / token mất -> CloudAuthError."""
    key = (scheme, account.lower())
    with _lock:
        p = _cache.get(key)
        custom = scheme in _factories
        if p is not None:
            # Tiến trình khác (launcher) đã đăng xuất -> bỏ provider đã nhớ.
            if custom or _tokens.exists(scheme, account.lower()):
                return p
            del _cache[key]
        factory = _factories.get(scheme) or _default_factory(scheme)
    p = factory(account.lower())
    if p is None:
        raise CloudAuthError(f"Chưa đăng nhập {scheme}://{account}")
    with _lock:
        return _cache.setdefault(key, p)


def provider_for(uri: str) -> Provider:
    u = CloudURI.parse(uri)
    return get_provider(u.scheme, u.account)


def clear() -> None:
    with _lock:
        _cache.clear()


def reset_factories() -> None:
    with _lock:
        _factories.clear()
        _cache.clear()
