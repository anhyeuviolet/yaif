"""OAuth client (client id / secret) để đăng nhập Google Drive và OneDrive.

Lấy theo thứ tự, nguồn đầu tiên có client id thắng (id + secret / tenant đi cùng
nhau từ cùng một nguồn, không trộn):

1. Biến môi trường ``IMAGEFINDER_GOOGLE_CLIENT_ID`` / ``IMAGEFINDER_GOOGLE_CLIENT_SECRET``
   / ``IMAGEFINDER_MS_CLIENT_ID`` / ``IMAGEFINDER_MS_TENANT``.
2. INI, mục ``[CLOUD]`` (user tự nhập hoặc nạp file ``client_secret_*.json`` của Google).
3. ``cloud_clients.json`` đóng gói kèm chương trình (``app_dir`` rồi ``bundle_dir``)::

       {"google": {"client_id": "...", "client_secret": "..."},
        "microsoft": {"client_id": "...", "tenant": "common"}}

Client secret của ứng dụng desktop Google không được coi là bí mật (Google ghi rõ),
nhưng endpoint token vẫn bắt buộc gửi kèm.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Dict, Optional, Tuple

from .. import paths
from ..config import Config
from .oauth import OAuthClient

BUNDLED_FILENAME = "cloud_clients.json"

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"
GOOGLE_SCOPES = ["openid", "email", "https://www.googleapis.com/auth/drive.readonly"]

MS_LOGIN = "https://login.microsoftonline.com"
# Files.Read (không phải Files.Read.All): từ 8/2025 chính sách đồng ý mặc định của
# Microsoft chặn user tự đồng ý Files.Read.All ở nhiều tổ chức.
MS_SCOPES = ["offline_access", "openid", "profile", "User.Read", "Files.Read"]


def _bundled() -> Dict:
    for d in (paths.app_dir(), paths.bundle_dir()):
        p = Path(d) / BUNDLED_FILENAME
        try:
            if p.is_file():
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except (OSError, ValueError):
            continue
    return {}


def _cfg(cfg: Optional[Config]) -> Config:
    return cfg if cfg is not None else Config()


def _google_creds(cfg: Optional[Config] = None) -> Tuple[str, str]:
    env_id = os.environ.get("IMAGEFINDER_GOOGLE_CLIENT_ID", "").strip()
    if env_id:
        return env_id, os.environ.get("IMAGEFINDER_GOOGLE_CLIENT_SECRET", "").strip()
    c = _cfg(cfg)
    cid = c.get_cloud("google_client_id").strip()
    if cid:
        return cid, c.get_cloud("google_client_secret").strip()
    g = _bundled().get("google") or {}
    if isinstance(g, dict) and str(g.get("client_id") or "").strip():
        return str(g["client_id"]).strip(), str(g.get("client_secret") or "").strip()
    return "", ""


def _ms_creds(cfg: Optional[Config] = None) -> Tuple[str, str]:
    env_id = os.environ.get("IMAGEFINDER_MS_CLIENT_ID", "").strip()
    if env_id:
        return env_id, os.environ.get("IMAGEFINDER_MS_TENANT", "").strip() or "common"
    c = _cfg(cfg)
    cid = c.get_cloud("microsoft_client_id").strip()
    if cid:
        return cid, c.get_cloud("microsoft_tenant").strip() or "common"
    m = _bundled().get("microsoft") or {}
    if isinstance(m, dict) and str(m.get("client_id") or "").strip():
        return str(m["client_id"]).strip(), str(m.get("tenant") or "").strip() or "common"
    return "", "common"


def google_client(cfg: Optional[Config] = None) -> Optional[OAuthClient]:
    cid, secret = _google_creds(cfg)
    if not cid:
        return None
    return OAuthClient(
        name="google", auth_url=GOOGLE_AUTH_URL, token_url=GOOGLE_TOKEN_URL,
        client_id=cid, client_secret=secret, scopes=list(GOOGLE_SCOPES),
        revoke_url=GOOGLE_REVOKE_URL,
        extra_auth_params={"access_type": "offline", "prompt": "consent"},
    )


def microsoft_client(cfg: Optional[Config] = None) -> Optional[OAuthClient]:
    c = _cfg(cfg)
    cid, tenant = _ms_creds(c)
    if not cid:
        return None
    scopes = c.get_cloud("microsoft_scopes").split() or list(MS_SCOPES)
    base = f"{MS_LOGIN}/{tenant}/oauth2/v2.0"
    return OAuthClient(
        name="microsoft", auth_url=f"{base}/authorize", token_url=f"{base}/token",
        client_id=cid, scopes=scopes, redirect_host="localhost",
        extra_auth_params={"prompt": "select_account"}, send_scope_on_refresh=True,
    )


def parse_google_client_json(path) -> Tuple[str, str]:
    """(client_id, client_secret) từ file ``client_secret_*.json`` tải ở Google Cloud Console."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except OSError as e:
        raise ValueError(f"Không đọc được file: {e}") from None
    except ValueError:
        raise ValueError("File không phải JSON hợp lệ.") from None
    if not isinstance(data, dict):
        raise ValueError("File JSON không đúng định dạng OAuth client của Google.")
    obj = data.get("installed") or data.get("web") or data
    if not isinstance(obj, dict):
        raise ValueError("File JSON không đúng định dạng OAuth client của Google.")
    cid = str(obj.get("client_id") or "").strip()
    secret = str(obj.get("client_secret") or "").strip()
    if not cid:
        raise ValueError("Không tìm thấy client_id trong file — hãy tải file JSON của "
                         "OAuth client loại 'Desktop app' trong Google Cloud Console.")
    if not cid.endswith(".apps.googleusercontent.com"):
        raise ValueError("client_id không phải của Google (phải kết thúc bằng "
                         ".apps.googleusercontent.com).")
    return cid, secret


def save_google_client(client_id: str, secret: str, cfg: Optional[Config] = None) -> bool:
    c = _cfg(cfg)
    c.set_cloud("google_client_id", (client_id or "").strip())
    c.set_cloud("google_client_secret", (secret or "").strip())
    return c.save()


def save_microsoft_client(client_id: str, tenant: str = "common",
                          cfg: Optional[Config] = None) -> bool:
    c = _cfg(cfg)
    c.set_cloud("microsoft_client_id", (client_id or "").strip())
    c.set_cloud("microsoft_tenant", (tenant or "").strip() or "common")
    return c.save()
