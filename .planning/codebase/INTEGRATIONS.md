# External Integrations

**Analysis Date:** 2026-05-10

## APIs & External Services

**No remote SaaS / HTTP APIs are called by the application.** The system is fully local: image scanning, embedding, indexing, and search all happen on-device.

**Outbound network usage is limited to first-run setup only:**
- PyPI (`pip install -r requirements.txt`) — `build_exe.bat:7`, `run_portable.bat:13`
- PyTorch CPU wheel index `https://download.pytorch.org/whl/cpu` — `build_exe.bat:6`, `run_portable.bat:12`, `launcher_gui.py:376`
- Hugging Face / open_clip model cache — Implicit download of `ViT-B-32` `laion2b_s34b_b79k` pretrained weights on first model load (`indexer.py:130`, `app.py:191`)
- Ultralytics may auto-download YOLO weights if `yolov8s.pt` is not present locally (preference for local file in `indexer.py:476-480`)

## ML Models

**Embedding model (CLIP):**
- Architecture: `ViT-B-32`
- Pretrained tag: `laion2b_s34b_b79k` (LAION-2B, 34B samples, 79k batch)
- Loader: `open_clip.create_model_and_transforms("ViT-B-32", pretrained="laion2b_s34b_b79k", device=dev)` (`indexer.py:130`, `app.py:191`)
- Device: CPU by default; `cuda` selectable via `imagefinder_config.ini` `[SCAN] device`
- Image preprocess size: `MAX_SIDE_FOR_EMB = 1024` (`indexer.py:41`, `app.py:18`)

**Object detection model (YOLOv8):**
- Weights file: `yolov8s.pt` (committed to project root)
- Loader: `ultralytics.YOLO(weights)` (`indexer.py:487`, `app.py:341`)
- Loading strategy: prefers `yolov8s.pt` next to the executable/script before falling back to ultralytics auto-download (`indexer.py:476-487`)
- Inference parameters (configurable via `imagefinder_config.ini` `[DETECTION]`):
  - `confidence = 0.25`
  - `iou_threshold = 0.45`
  - `image_size = 1024`
- Soft dependency: `from ultralytics import YOLO` is wrapped in try/except; `YOLO=None` fallback disables object-search mode (`indexer.py:34-37`, `app.py:13-16`)

**Perceptual hashing:**
- Library: `imagehash` — Used alongside CLIP embeddings for duplicate detection

## Data Storage

**Vector index (FAISS, on-disk):**
- Engine: `faiss-cpu`
- Index type: `faiss.IndexFlatIP` (inner-product / cosine on normalized vectors) — `indexer.py:159+`
- On-disk format: `index.faiss` (final), `index_chunk_{id}.faiss.tmp` (chunked build), `index.faiss.tmp` (atomic write)
- I/O: `faiss.write_index(...)`, `faiss.read_index(...)` (`indexer.py`, `indexer_BAK.py:137-627`)
- Default location: `<app_dir>/index/` (override via `[SCAN] index_directory` in `imagefinder_config.ini`)
- Index layout (observed on disk):
  - `index/global/` — Whole-image embeddings
  - `index/objects/` — Per-detected-object embeddings (YOLO-cropped regions)

**Metadata sidecar files** (referenced by `validate_index.py`, `migrate_drive_info.py`, `fix_object_boundaries.py`):
- JSON metadata accompanying FAISS indices (paths, drive info, object boundaries)
- Maintenance scripts orchestrated by `fix_index.bat` (validate → backup → fix boundaries → migrate drive info → re-validate)

**Caches:**
- HuggingFace / open_clip model cache (default user cache dir; not configured explicitly)
- Ultralytics weights cache (default user cache dir)

## File System / OS Integrations

**Drive / share canonicalization** (`canonical_drive` in `app.py:23-100+` and `indexer.py:46-100+`):
- Windows drive letters (`C:\...` → `C:`)
- UNC paths (`\\server\share\...` → `\\server\share`)
- SMB URLs (`smb://server/share/...` → `\\server\share`)
- NFS / FTP / SFTP URL schemes (`nfs://`, `ftp://`, `sftp://`)
- Unix mounts (`/mnt/<name>/...`, `/media/<name>/...`)
- Bare IP-based shares (`(\d{1,3}\.){3}\d{1,3}` detection)

**Image file ingestion:**
- Allowed extensions: `.jpg, .jpeg, .png, .bmp, .webp, .tif, .tiff` (`indexer.py:39`)
- `Image.MAX_IMAGE_PIXELS = None` and `ImageFile.LOAD_TRUNCATED_IMAGES = True` to tolerate large/corrupt files (`app.py:7`, `indexer.py:26`)

**Windows-specific OS integrations:**
- `ctypes.windll.user32` — Window visibility (`SetWindowPos`, `GetForegroundWindow`) and console-hiding (`launcher_gui.py:31-60`)
- `ctypes.windll.kernel32.GetConsoleWindow()` — Hide console for windowed/frozen builds (`launcher_gui.py:60`)
- `chcp 65001` — Force UTF-8 codepage in `.bat` scripts (`run_portable.bat:2`, `fix_index.bat:3`)
- `subprocess.STARTUPINFO` with `STARTF_USESHOWWINDOW` / `SW_HIDE` to spawn hidden child processes (`launcher_gui.py:404-406`)
- VBScript launcher `0.launcher.vbs` for fully silent app start

**System tray (optional):**
- `pystray` + `PIL.Image` for tray icon when available (`launcher_gui.py:64-68`); gracefully falls back when not installed (`TRAY_AVAILABLE = False`)

## Authentication & Identity

- None. The Gradio web UI is launched on `localhost` with `share=False` (`app.py:448`); no login, no token, no remote auth provider.

## Monitoring & Observability

**Error tracking:**
- None (no Sentry, no remote telemetry)

**Logs:**
- Local stderr `[DEBUG]` / `[ERROR]` prints in `launcher_gui.py:43-52`
- `fix.log` written by `fix_index.bat` for index-repair runs
- No structured logging framework

## CI/CD & Deployment

**Hosting:**
- Local desktop only — Gradio server bound to localhost on a port from the configured range (`port_range_start = 7860`, `port_range_end = 9000` in `imagefinder_config.ini:15-16`)

**CI Pipeline:**
- None detected (no `.github/`, no GitLab CI, no Jenkinsfile)

**Distribution:**
- Manual: `build_exe.bat` → PyInstaller `--onedir` bundle `ImageFinderYOLO/` (`ImageFinderYOLO.spec`)

## Environment Configuration

**Required environment variables:**
- None at runtime (all config via `imagefinder_config.ini`)

**Optional environment variables:**
- `IMAGEFINDER_DEBUG=true|1|yes` — Enables debug logging and shows console (`launcher_gui.py:16`)
- `PYTHONIOENCODING`, `PYTHONUTF8` — Set programmatically by `indexer.py:21-22` for child processes

**Secrets location:**
- None — No `.env`, no credentials, no API keys are used

## Webhooks & Callbacks

**Incoming:**
- None

**Outgoing:**
- None

## Inter-Process Communication

**Launcher → Worker:**
- `launcher_gui.py` spawns `app.py` and `indexer.py` (and maintenance scripts) via `subprocess.Popen` with hidden window (`launcher_gui.py:404-409`)
- Port allocation managed by `PortManager` in `launcher_gui.py:71+`, probing availability via `socket`
- Browser handoff: `webbrowser.open(...)` opens the Gradio URL once the server is ready

**Maintenance scripts orchestrated by `fix_index.bat`:**
- `validate_index.py --index <dir>`
- `fix_object_boundaries.py --index <dir> [--dry-run]`
- `migrate_drive_info.py --index <dir> [--dry-run]`

---

*Integration audit: 2026-05-10*
