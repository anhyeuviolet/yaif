"""Tự kiểm tra & cập nhật Yet Another Image Finder từ GitHub Releases (Mức B).

* Kiểm tra bản phát hành mới qua GitHub Releases API (repo công khai, không cần token).
* Chỉ tự tải từ tên miền GitHub Release hợp lệ và BẮT BUỘC kiểm tra SHA-256 từ
  file ``SHA256SUMS.txt`` đi kèm trước khi chạy bộ cài Inno Setup (per-user, không cần Admin).
* Khi chạy từ source (``run_portable.bat``), chỉ thông báo và gợi ý ``git pull`` / trang Release.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

import httpx

from . import APP_DISPLAY_NAME, __version__, paths

DEFAULT_REPO = "anhyeuviolet/yaif"
ALLOWED_HOSTS = (
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
)
FIRST_CHECK_SECONDS = 12.0
CHECK_INTERVAL_SECONDS = 6 * 3600
RETRY_SECONDS = 3600  # lần trước lỗi (mất mạng, GitHub giới hạn tần suất)
FORCE_EXIT_SECONDS = 10.0
_INSTALLER_RE = re.compile(r"^ImageFinder-Setup-.*\.exe$", re.IGNORECASE)
_SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")
_VERSION_RE = re.compile(r"^v?(\d+(?:\.\d+)*)(?:[-+.]?(.+))?$", re.IGNORECASE)


class UpdateError(RuntimeError):
    pass


def repo_slug() -> str:
    return os.environ.get("IMAGEFINDER_UPDATE_REPO", DEFAULT_REPO).strip() or DEFAULT_REPO


def parse_version(tag: str) -> Tuple[Tuple[int, ...], int, str]:
    """Chuyển chuỗi tag ('v3.0.1', '3.1.0-rc1') sang tuple so sánh được."""
    s = (tag or "").strip()
    m = _VERSION_RE.match(s)
    if not m:
        return (0,), 0, s.lower()
    nums = [int(p) for p in m.group(1).split(".")]
    while len(nums) > 1 and nums[-1] == 0:
        nums.pop()
    suffix = (m.group(2) or "").strip().lower()
    is_final = 0 if suffix else 1
    return tuple(nums), is_final, suffix


def is_newer(remote_tag: str, current_version: str = __version__) -> bool:
    if not (remote_tag or "").strip():
        return False
    return parse_version(remote_tag) > parse_version(current_version)


def parse_sha256sums(text: str, filename: str) -> str:
    """Lấy mã SHA-256 hex (64 ký tự chữ thường) của ``filename`` trong SHA256SUMS.txt."""
    target = Path(str(filename or "").replace("\\", "/")).name.casefold()
    if not target:
        return ""
    for line in (text or "").splitlines():
        m = _SHA256_LINE_RE.match(line.strip())
        if not m:
            continue
        digest, fname = m.group(1).lower(), m.group(2).strip()
        if Path(fname.replace("\\", "/")).name.casefold() == target:
            return digest
    return ""


def validate_download_url(url: str, repo: Optional[str] = None) -> bool:
    """Chỉ cho phép HTTPS tới GitHub Releases của đúng repository."""
    try:
        u = urllib.parse.urlsplit((url or "").strip())
    except ValueError:
        return False
    if u.scheme.lower() != "https" or not u.hostname:
        return False
    host = u.hostname.lower()
    if host not in ALLOWED_HOSTS:
        return False
    if host == "github.com":
        slug = (repo or repo_slug()).strip("/")
        if not u.path.startswith(f"/{slug}/releases/download/"):
            return False
    return True


def _headers() -> Dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"YetAnotherImageFinder/{__version__}",
    }


def _make_client(timeout: float = 15.0) -> httpx.Client:
    return httpx.Client(headers=_headers(), timeout=timeout, follow_redirects=True)


def check_latest(current_version: str = __version__,
                 client: Optional[httpx.Client] = None) -> dict:
    """Kiểm tra bản phát hành mới nhất từ GitHub Releases."""
    repo = repo_slug()
    frozen = paths.is_frozen()
    base = {
        "current_version": current_version,
        "repo": repo,
        "frozen": frozen,
        "available": False,
        "latest_version": current_version,
        "release_url": f"https://github.com/{repo}/releases",
        "release_notes": "",
        "published_at": "",
        "installer_name": "",
        "installer_url": "",
        "installer_size": 0,
        "sha256": "",
        "can_auto_install": False,
        "status": "up_to_date",
        "error": "",
    }
    own = client is None
    cli = client or _make_client(12.0)
    try:
        r = cli.get(f"https://api.github.com/repos/{repo}/releases/latest")
        if r.status_code == 404:
            base["status"] = "no_release"
            return base
        if r.status_code == 403:
            raise UpdateError("GitHub API tạm giới hạn tần suất (rate limit). Hãy thử lại sau.")
        r.raise_for_status()
        data = r.json()
        tag = str(data.get("tag_name") or "").strip()
        latest_clean = tag[1:] if tag.lower().startswith("v") else tag
        assets = data.get("assets") or []

        inst = None
        sums = None
        for a in assets:
            name = str(a.get("name") or "")
            if inst is None and _INSTALLER_RE.match(name):
                inst = a
            elif sums is None and name.lower() == "sha256sums.txt":
                sums = a

        sha256 = ""
        if inst and sums:
            sums_url = str(sums.get("browser_download_url") or "")
            if validate_download_url(sums_url, repo):
                sr = cli.get(sums_url)
                if sr.status_code == 200:
                    sha256 = parse_sha256sums(sr.text, str(inst.get("name") or ""))

        inst_url = str((inst or {}).get("browser_download_url") or "")
        inst_name = str((inst or {}).get("name") or "")
        inst_size = int((inst or {}).get("size") or 0)
        avail = is_newer(tag, current_version)
        can_auto = bool(
            avail
            and frozen
            and os.name == "nt"
            and inst_url
            and validate_download_url(inst_url, repo)
            and len(sha256) == 64
        )
        base.update({
            "available": avail,
            "latest_version": latest_clean or current_version,
            "tag": tag,
            "release_url": str(data.get("html_url") or base["release_url"]),
            "release_notes": str(data.get("body") or "").strip(),
            "published_at": str(data.get("published_at") or ""),
            "installer_name": inst_name,
            "installer_url": inst_url,
            "installer_size": inst_size,
            "sha256": sha256,
            "can_auto_install": can_auto,
            "status": "available" if avail else "up_to_date",
        })
        return base
    except UpdateError:
        raise
    except (httpx.HTTPError, ValueError, OSError) as e:
        raise UpdateError(f"Không kiểm tra được bản cập nhật: {e}") from e
    finally:
        if own:
            cli.close()


def download_installer(info: dict, dest_dir: Optional[Path] = None,
                       on_progress: Optional[Callable[[int, int], None]] = None,
                       cancel: Optional[threading.Event] = None,
                       client: Optional[httpx.Client] = None) -> Path:
    """Tải bộ cài về thư mục tạm và kiểm tra khớp SHA-256."""
    repo = str(info.get("repo") or repo_slug())
    url = str(info.get("installer_url") or "")
    expected_sha = str(info.get("sha256") or "").strip().lower()
    raw_name = Path(str(info.get("installer_name") or "ImageFinder-Setup.exe").replace("\\", "/")).name
    if not raw_name or not _INSTALLER_RE.match(raw_name):
        raw_name = "ImageFinder-Setup-update.exe"

    if not validate_download_url(url, repo):
        raise UpdateError("Đường dẫn tải bộ cài không hợp lệ.")
    if not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
        raise UpdateError("Thiếu mã kiểm tra SHA-256 hợp lệ từ Release — vui lòng tải thủ công.")

    target_dir = Path(dest_dir) if dest_dir else (paths.temp_dir() / "updates")
    target_dir.mkdir(parents=True, exist_ok=True)
    dst = target_dir / raw_name
    part = dst.with_name(dst.name + ".part")

    own = client is None
    cli = client or _make_client(60.0)
    try:
        hasher = hashlib.sha256()
        downloaded = 0
        with cli.stream("GET", url) as resp:
            final_host = (resp.url.host or "").lower()
            if resp.url.scheme.lower() != "https" or final_host not in ALLOWED_HOSTS:
                raise UpdateError(f"Máy chủ chuyển hướng không hợp lệ: {resp.url.host}")
            resp.raise_for_status()
            total = int(resp.headers.get("content-length") or info.get("installer_size") or 0)
            with open(part, "wb") as fh:
                for chunk in resp.iter_bytes(chunk_size=131072):
                    if cancel and cancel.is_set():
                        raise UpdateError("Đã huỷ tải bản cập nhật.")
                    if not chunk:
                        continue
                    fh.write(chunk)
                    hasher.update(chunk)
                    downloaded += len(chunk)
                    if on_progress:
                        on_progress(downloaded, total)
        actual = hasher.hexdigest().lower()
        if actual != expected_sha:
            raise UpdateError("Mã kiểm tra SHA-256 không khớp — đã huỷ cập nhật để đảm bảo an toàn.")
        part.replace(dst)
        return dst
    except Exception as e:
        try:
            if part.exists():
                part.unlink()
        except OSError:
            pass
        if isinstance(e, UpdateError):
            raise
        raise UpdateError(f"Lỗi tải bản cập nhật: {e}") from e
    finally:
        if own:
            cli.close()


def launch_installer(exe_path: Path) -> subprocess.Popen:
    """Chạy bộ cài Inno Setup ở chế độ cài đè êm (per-user, tự mở lại app)."""
    p = Path(exe_path)
    if os.name != "nt":
        raise UpdateError("Tự cài đặt cập nhật chỉ hỗ trợ trên Windows.")
    if not p.is_file():
        raise UpdateError("Không tìm thấy file bộ cài đã tải.")
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    return subprocess.Popen(
        [str(p), "/SILENT", "/CLOSEAPPLICATIONS", "/NORESTART", "/RELAUNCH=1"],
        cwd=str(p.parent),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
        close_fds=True,
    )


class UpdateManager:
    """Quản lý trạng thái kiểm tra, tải và cài bản cập nhật kèm phát SSE."""

    def __init__(self, bus=None, on_quit: Optional[Callable[[], None]] = None):
        self.bus = bus
        self.on_quit = on_quit
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._downloaded_path: Optional[Path] = None
        self._state: dict = {
            "state": "idle",  # idle | checking | available | up_to_date | downloading | ready | error
            "current_version": __version__,
            "latest_version": __version__,
            "available": False,
            "frozen": paths.is_frozen(),
            "repo": repo_slug(),
            "release_url": f"https://github.com/{repo_slug()}/releases",
            "release_notes": "",
            "published_at": "",
            "installer_name": "",
            "installer_url": "",
            "installer_size": 0,
            "sha256": "",
            "can_auto_install": False,
            "downloaded_bytes": 0,
            "total_bytes": 0,
            "progress": 0,
            "message": "",
            "error": "",
            "checked_at": self._load_last_checked_at(),
        }

    def _stamp_path(self) -> Path:
        return paths.data_dir() / ".update_check.json"

    def _load_last_checked_at(self) -> float:
        try:
            data = json.loads(self._stamp_path().read_text(encoding="utf-8"))
            return float(data.get("checked_at") or 0.0)
        except (OSError, ValueError, TypeError):
            return 0.0

    def _save_last_checked_at(self, ts: float) -> None:
        try:
            self._stamp_path().write_text(json.dumps({"checked_at": ts}), encoding="utf-8")
        except OSError:
            pass

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._state)

    def _publish(self) -> dict:
        snap = self.snapshot()
        if self.bus is not None:
            self.bus.publish("update_status", snap)
        return snap

    def check_now(self) -> dict:
        with self._lock:
            if self._state["state"] == "downloading":
                return dict(self._state)
            self._state["state"] = "checking"
            self._state["error"] = ""
            self._state["message"] = "Đang kiểm tra bản cập nhật…"
        self._publish()
        try:
            info = check_latest(__version__)
            now = time.time()
            self._save_last_checked_at(now)
            with self._lock:
                self._state.update(info)
                self._state["checked_at"] = now
                self._state["error"] = ""
                if info["available"]:
                    self._state["state"] = "ready" if (self._downloaded_path and self._downloaded_path.is_file() and self._state.get("installer_name") == self._downloaded_path.name) else "available"
                    self._state["message"] = f"Có bản mới v{info['latest_version']} (hiện tại v{__version__})."
                elif info.get("status") == "no_release":
                    self._state["state"] = "up_to_date"
                    self._state["message"] = f"Đang dùng v{__version__} (chưa có Release trên GitHub)."
                else:
                    self._state["state"] = "up_to_date"
                    self._state["message"] = f"Đang ở phiên bản mới nhất (v{__version__})."
            if info["available"] and self.bus is not None:
                self.bus.log(f"★ Có bản cập nhật mới {APP_DISPLAY_NAME} v{info['latest_version']}")
            return self._publish()
        except UpdateError as e:
            with self._lock:
                self._state["state"] = "error"
                self._state["error"] = str(e)
                self._state["message"] = str(e)
            return self._publish()

    def watch(self, stop: threading.Event, enabled: Callable[[], bool]) -> None:
        """Kiểm tra mỗi lần mở app rồi định kỳ, vì app thường nằm dưới khay nhiều ngày.

        Không bỏ qua theo lần kiểm tra trước: kết quả chỉ giữ trong bộ nhớ, mở lại app là mất thông báo."""
        wait = FIRST_CHECK_SECONDS
        while not stop.wait(wait):
            wait = CHECK_INTERVAL_SECONDS
            if not enabled() or self.snapshot()["state"] in ("downloading", "ready"):
                continue
            if self.check_now()["state"] == "error":
                wait = RETRY_SECONDS

    def start_download(self) -> dict:
        with self._lock:
            if self._state["state"] == "downloading":
                return dict(self._state)
            if not self._state.get("available"):
                raise UpdateError("Hiện chưa có bản cập nhật mới để tải.")
            if not self._state.get("can_auto_install"):
                raise UpdateError("Bản hiện tại không hỗ trợ tự cài đặt — hãy tải từ trang Release.")
            info = dict(self._state)
            self._cancel.clear()
            self._state.update({
                "state": "downloading",
                "downloaded_bytes": 0,
                "total_bytes": int(info.get("installer_size") or 0),
                "progress": 0,
                "error": "",
                "message": f"Đang tải {info.get('installer_name') or 'bộ cài'}…",
            })
        self._publish()
        threading.Thread(target=self._download_worker, args=(info,), daemon=True, name="update-dl").start()
        return self.snapshot()

    def _download_worker(self, info: dict) -> None:
        last_emit = [0.0]

        def on_prog(done: int, total: int) -> None:
            pct = int(min(100, (done * 100) // total)) if total > 0 else 0
            with self._lock:
                self._state["downloaded_bytes"] = done
                if total > 0:
                    self._state["total_bytes"] = total
                self._state["progress"] = pct
                self._state["message"] = f"Đang tải… {pct}% ({done / 1048576:.1f} MB)" if total > 0 else f"Đang tải… {done / 1048576:.1f} MB"
            now = time.monotonic()
            if now - last_emit[0] >= 0.25 or (total > 0 and done >= total):
                last_emit[0] = now
                self._publish()

        try:
            exe = download_installer(info, on_progress=on_prog, cancel=self._cancel)
            with self._lock:
                self._downloaded_path = exe
                self._state["state"] = "ready"
                self._state["progress"] = 100
                self._state["message"] = "✔ Đã tải và xác thực SHA-256 xong — sẵn sàng cài đặt."
            if self.bus is not None:
                self.bus.log(f"✔ Đã tải bản cập nhật {exe.name} (SHA-256 hợp lệ).")
            self._publish()
        except UpdateError as e:
            with self._lock:
                self._downloaded_path = None
                self._state["state"] = "available" if self._cancel.is_set() else "error"
                self._state["error"] = "" if self._cancel.is_set() else str(e)
                self._state["message"] = str(e)
            if self.bus is not None:
                self.bus.log(f"⚠ Cập nhật: {e}")
            self._publish()

    def cancel_download(self) -> dict:
        self._cancel.set()
        return self.snapshot()

    def install_and_quit(self, quit_cb: Optional[Callable[[], None]] = None) -> dict:
        with self._lock:
            exe = self._downloaded_path
            st = self._state["state"]
        if st != "ready" or exe is None or not exe.is_file():
            raise UpdateError("Chưa tải xong bộ cài hợp lệ.")
        launch_installer(exe)
        # Luồng đang kẹt (vd ổ mạng treo) giữ app lại thì bộ cài không thay được tệp: quá hạn là thoát hẳn.
        killer = threading.Timer(FORCE_EXIT_SECONDS, os._exit, args=(0,))
        killer.daemon = True
        killer.start()
        cb = quit_cb or self.on_quit
        if cb is not None:
            threading.Timer(0.4, cb).start()
        with self._lock:
            self._state["message"] = "Đang khởi chạy bộ cài cập nhật…"
        return self._publish()
