# Technology Stack

**Analysis Date:** 2026-05-10

## Languages

**Primary:**
- Python 3 (>=3.7 required for `sys.stdout.reconfigure`) — All application code (`app.py`, `indexer.py`, `launcher_gui.py`, `config_manager.py`, `migrate_drive_info.py`, `fix_object_boundaries.py`, `validate_index.py`, `launcher_debug.py`, `launcher_gui_safe.py`)

**Secondary:**
- Windows Batch (`.bat`) — Build/run automation: `build_exe.bat`, `run_portable.bat`, `fix_index.bat`, `run_launcher_debug.bat`
- VBScript — `0.launcher.vbs` (silent launcher for Windows)
- INI — Configuration format used by `imagefinder_config.ini` via `configparser`

## Runtime

**Environment:**
- CPython 3 (Windows-first, `os.name == 'nt'` branches throughout `indexer.py` and `launcher_gui.py`)
- UTF-8 forced via `PYTHONIOENCODING=utf-8` and `PYTHONUTF8=1` in `indexer.py:21-22`
- Local virtual environment expected at `.venv/` (created by `build_exe.bat:3`, `run_portable.bat:7`)

**Package Manager:**
- pip (used directly in `build_exe.bat:5-8` and `run_portable.bat:11-13`)
- No lockfile (`requirements.txt` uses `>=` minimum-version pins only)

## Frameworks

**Web UI:**
- Gradio >=4.31.0 — `gr.Blocks` + `demo.launch(server_port=..., share=False)` in `app.py:211, 448`

**Desktop GUI / Launcher:**
- Tkinter (stdlib) + `tkinter.ttk`, `filedialog`, `messagebox` — `launcher_gui.py:3-4`
- pystray (optional, soft import) — System-tray icon support in `launcher_gui.py:64-68`

**Deep Learning:**
- PyTorch (`torch`) — Installed CPU-only by default via `--index-url https://download.pytorch.org/whl/cpu` (`build_exe.bat:6`, `run_portable.bat:12`); CUDA selectable per `imagefinder_config.ini` `device` setting
- torchvision — Installed alongside torch from PyTorch CPU index
- open_clip_torch >=2.24.0 — CLIP model loader (`open_clip.create_model_and_transforms`)
- ultralytics >=8.1.0 — YOLOv8 detector (`from ultralytics import YOLO`)

**Vector Search:**
- faiss-cpu >=1.8.0 — `IndexFlatIP`, `read_index`, `write_index` in `indexer.py` and `indexer_BAK.py`

**Image Processing:**
- Pillow (PIL) >=9.4.0 — Image I/O, `ImageDraw`, `ImageFile.LOAD_TRUNCATED_IMAGES`
- imagehash >=4.3.1 — Perceptual image hashing
- numpy >=1.24.0 — Array math for embeddings
- tqdm >=4.66.0 — Progress bars during indexing

**Testing:**
- Not detected (no test framework, no `tests/` directory, no test config files)

**Build/Dev:**
- PyInstaller — Bundled-app builder, configured in `ImageFinderYOLO.spec`; invoked via `build_exe.bat:9`
  - Mode: `--onedir --noconsole --windowed`
  - Entry: `launcher_gui.py`
  - Bundled data files: `requirements.txt`, `indexer.py`, `app.py`, `migrate_drive_info.py`, `fix_object_boundaries.py`, `validate_index.py` (`ImageFinderYOLO.spec:8`)
  - UPX compression enabled (`upx=True`)

## Key Dependencies

**Critical (from `requirements.txt`):**
- `open_clip_torch>=2.24.0` — Provides CLIP model `ViT-B-32` with `laion2b_s34b_b79k` pretrained weights (`indexer.py:130`, `app.py:191`)
- `faiss-cpu>=1.8.0` — Hard requirement; `SystemExit` raised if missing (`app.py:11-12`, `indexer.py:32-33`)
- `Pillow>=9.4.0` — Image decoding pipeline; truncated images tolerated
- `tqdm>=4.66.0` — CLI progress reporting in indexer
- `imagehash>=4.3.1` — Duplicate / near-duplicate detection
- `numpy>=1.24.0` — Embedding arithmetic
- `gradio>=4.31.0` — Search web UI
- `ultralytics>=8.1.0` — YOLOv8 object detection (soft-imported; falls back to `YOLO=None` if unavailable, `indexer.py:34-37`, `app.py:13-16`)

**Infrastructure / Stdlib (notable):**
- `configparser` — INI config persistence (`config_manager.py`)
- `subprocess`, `threading`, `socket`, `signal`, `webbrowser` — Launcher process management (`launcher_gui.py:1`)
- `ctypes` (Windows) — Console hiding and window-positioning Win32 API calls (`launcher_gui.py:9-13, 31-36`)
- `pathlib.Path` — Used everywhere for path handling

**Bundled model weight (binary, not via pip):**
- `yolov8s.pt` — YOLOv8 small detection weights checked in at project root; loaded preferentially next to executable (`indexer.py:476-487`, `app.py:341`)

## Configuration

**Application config:**
- `imagefinder_config.ini` — Sections `[SCAN]`, `[DETECTION]`, `[UI]`, `[MIGRATION]`, `[RECENT]`
- Managed by `config_manager.py:ConfigManager` — Auto-locates next to `sys.executable` (frozen) or `__file__` (script) (`config_manager.py:17-22`)
- Defaults set in `config_manager.py:_set_defaults` (`config_manager.py:31-67`)

**Environment variables:**
- `IMAGEFINDER_DEBUG` — Toggles debug logging in launcher (`launcher_gui.py:16`)
- `PYTHONIOENCODING=utf-8`, `PYTHONUTF8=1` — Set programmatically in `indexer.py:21-22`

**Build:**
- `ImageFinderYOLO.spec` — PyInstaller spec
- `build_exe.bat` — One-shot build script (creates venv, installs deps, runs PyInstaller)

## Platform Requirements

**Development:**
- Windows (primary target — `chcp 65001`, `ctypes.windll`, UNC path handling, `.bat`/`.vbs` launchers)
- Python 3 with `py -3` launcher available (fallback to `python` in `run_portable.bat:4-5`)
- Internet access for first-run dependency install and PyTorch CPU wheel download

**Production:**
- Windows desktop, distributed as PyInstaller `--onedir` bundle named `ImageFinderYOLO`
- CPU-only by default; CUDA optional (config `device = cpu|cuda|auto`, `imagefinder_config.ini:6`)
- Local web UI hosted by Gradio on configurable port range (default 7860–9000, `imagefinder_config.ini:15-16`)

---

*Stack analysis: 2026-05-10*
