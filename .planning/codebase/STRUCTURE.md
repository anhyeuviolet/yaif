# Codebase Structure

**Analysis Date:** 2026-05-10

## Directory Layout

```
img_finder/
├── 0.launcher.vbs              # Hidden-window bootstrapper -> run_portable.bat
├── app.py                      # Gradio search Web UI (entry: python app.py)
├── build_exe.bat               # PyInstaller build (creates dist/ImageFinderYOLO/)
├── config_manager.py           # Canonical INI config manager (full feature set)
├── fix_index.bat               # Sequenced recovery: validate -> fix boxes -> migrate
├── fix_object_boundaries.py    # Maintenance: clamp out-of-image YOLO boxes
├── ImageFinderYOLO.spec        # PyInstaller spec (analyses launcher_gui.py)
├── imagefinder_config.ini      # User settings (SCAN/DETECTION/UI/MIGRATION/RECENT)
├── index/                      # On-disk vector index (configurable location)
│   ├── global/                 # Whole-image embeddings
│   └── objects/                # YOLO-detected object embeddings
├── indexer.py                  # CLIP+YOLO indexer (entry: python indexer.py)
├── indexer_BAK.py              # Stale backup of indexer.py (708 lines, unused)
├── launcher_debug.py           # Debug entry: forces console + IMAGEFINDER_DEBUG=True
├── launcher_gui.py             # Main Tkinter launcher GUI (PyInstaller analysis target)
├── launcher_gui_safe.py        # ctypes-free variant of launcher_gui.py
├── migrate_drive_info.py       # Maintenance: add `drive` field to legacy JSONL
├── README_INSTALLER.md         # Installer/build documentation
├── requirements.txt            # Pinned dependency floors (open_clip, faiss-cpu, ...)
├── run_launcher_debug.bat      # Runs launcher_debug.py with visible console
├── run_portable.bat            # Creates .venv, installs deps, runs launcher_gui.py
├── validate_index.py           # Maintenance: report problems in index files
├── yolov8s.pt                  # Bundled Ultralytics YOLOv8s weights (~22 MB)
└── .venv/                      # Generated virtual environment (not in source control)
```

## Directory Purposes

**`index/`:**
- Purpose: Persistent FAISS indices and JSONL metadata. Default location is `<app_dir>/index` per `config_manager.py:38`, but user-configurable via `imagefinder_config.ini` → `[SCAN] index_directory`.
- Contains: Two parallel sub-indices (`global/` and `objects/`).
- Key files: see "`index/global/` substructure" and "`index/objects/` substructure" below.

**`index/global/` substructure:**
- Purpose: Whole-image search index. One FAISS row per source image.
- Files (created by `indexer.global_index`, `indexer.py:232`):
  - `index.faiss` — `faiss.IndexFlatIP` of L2-normalized 512-d CLIP ViT-B-32 vectors.
  - `paths.jsonl` — one JSON object per line: `{"path": "<abs path>", "drive": "<canonical drive>"}`. Position-aligned with FAISS row id. Legacy lines may be bare strings (handled in `app.py:303-313`, fixed by `migrate_drive_info.py`).
  - `hashes.jsonl` — one JSON object per line: `{"phash": "<imagehash hex>"}`. Used for near-duplicate Hamming filtering (`app.py:359-371`).
  - `meta.json` — `{"count": <int>, "mode": "global"}`, written after final merge.
  - `index_chunk_<n>.faiss` — transient per-batch chunks (`indexer.py:156`); merged and deleted by `merge_index_chunks` (`indexer.py:174`). May survive on crashed runs and are picked up on resume.
  - `*.tmp` — atomic-write staging files; safe to delete if present.

**`index/objects/` substructure:**
- Purpose: Object-level search index. One FAISS row per detected bounding box.
- Files (created by `indexer.obj_index`, `indexer.py:445`):
  - `index.faiss` — `faiss.IndexFlatIP` of CLIP embeddings of YOLO crops.
  - `objects.jsonl` — one JSON object per line: `{"path": "...", "box": [x1,y1,x2,y2], "label": "<class name>", "drive": "<canonical>"}`. Position-aligned with FAISS row id.
  - `meta.json` — `{"count": <int>, "mode": "objects"}`.
  - `index_chunk_<n>.faiss`, `*.tmp` — same role as in `global/`.

**`.venv/`:**
- Purpose: Created by `run_portable.bat` or `launcher_gui.ensure_venv_and_deps` (`launcher_gui.py:351`).
- Generated: Yes.
- Committed: No.

## Key File Locations

**Entry Points:**
- `0.launcher.vbs` — Silent shell that runs `run_portable.bat` with hidden window.
- `run_portable.bat` — Provisions `.venv`, installs CPU torch + `requirements.txt`, then `python launcher_gui.py`.
- `launcher_gui.py` — `class App(tk.Tk)` at line 484; main GUI; PyInstaller analysis script (`ImageFinderYOLO.spec:5`).
- `launcher_gui_safe.py` — Same UI without ctypes-based window manipulation; for restricted users.
- `launcher_debug.py` — Forces `IMAGEFINDER_DEBUG=True`, instantiates `App` from `launcher_gui` (`launcher_debug.py:21-30`).
- `run_launcher_debug.bat` — One-line wrapper: `python launcher_debug.py`.
- `indexer.py` — `main()` at line 673; CLI: `--root <path> [--root ...] --out <dir> --mode {global,object,both} --batch-size --device --det-conf --det-iou --det-imgsz`.
- `app.py` — `main()` at line 287; CLI: `--index <dir> --device --topk --server-port`.

**Configuration:**
- `imagefinder_config.ini` — User-editable settings; sections: `[SCAN]`, `[DETECTION]`, `[UI]`, `[MIGRATION]`, `[RECENT]`. Lives next to the executable (`config_manager.py:17-22`).
- `requirements.txt` — `open_clip_torch>=2.24.0`, `faiss-cpu>=1.8.0`, `Pillow>=9.4.0`, `tqdm>=4.66.0`, `imagehash>=4.3.1`, `numpy>=1.24.0`, `gradio>=4.31.0`, `ultralytics>=8.1.0`. Torch is installed separately from PyTorch CPU wheel index.
- `ImageFinderYOLO.spec` — onedir, noconsole, name `ImageFinderYOLO`; `datas` ships `requirements.txt`, `indexer.py`, `app.py`, `migrate_drive_info.py`, `fix_object_boundaries.py`, `validate_index.py`.

**Core Logic:**
- `app.py` — Drive normalization helpers (`canonical_drive`, `condense_drives`, `drive_matches` at lines 23, 116, 141), CLIP loader (`load_model`, line 189), search routine (`main.search`, line 343), Gradio UI (`build_ui`, line 209).
- `indexer.py` — `list_images` (137), `global_index` (232), `obj_index` (445), `save_index_chunk` (156), `merge_index_chunks` (174), stop API (`request_stop`, `is_stop_requested`, `_stop_requested`).
- `launcher_gui.py` — `PortManager` (71), embedded `ConfigManager` (163), `ensure_venv_and_deps` (351), `run_index` (381), `run_migrate` (421), `run_app` (449), `class App(tk.Tk)` (484), `_stream_logs_and_progress` (1127).
- `config_manager.py` — Full `ConfigManager` with `[RECENT]` rotation, export/import.

**Maintenance Logic:**
- `validate_index.py` — `validate_global_index` (line 19); reports missing files, missing `drive` fields, old (string-form) records.
- `migrate_drive_info.py` — `process_jsonl` (line 53); rewrites `paths.jsonl` and `objects.jsonl` to dict-form with `drive`, via `*.tmp` + atomic replace.
- `fix_object_boundaries.py` — Iterates `objects.jsonl`, clamps each `box` to image dimensions, writes back.
- `fix_index.bat` — 8-step recovery flow with backup via `xcopy`, dry-run before actual run, full log to `fix.log`.

**Build / Packaging:**
- `build_exe.bat` — Provisions `.venv`, installs deps and PyInstaller, calls `pyinstaller --onedir --noconsole --windowed --name ImageFinderYOLO ... launcher_gui.py`.
- `ImageFinderYOLO.spec` — Equivalent declarative spec.

**Models / Data:**
- `yolov8s.pt` — YOLOv8s weights at repo root; `indexer.obj_index` (line 477) and `app.main` look here first; falls back to Ultralytics auto-download.
- CLIP weights — Not committed; downloaded by `open_clip` on first run (`ViT-B-32` / `laion2b_s34b_b79k`).

## What Each Top-Level `.py` File Does

| File | Lines | Role |
|------|-------|------|
| `app.py` | 450 | Search Web UI. Loads FAISS + JSONL, runs CLIP query embedding (and YOLO query crop in object mode), serves Gradio Blocks UI on a chosen port. Drive normalization and filter logic live here. |
| `indexer.py` | 730 | Index builder. Walks roots, runs CLIP+YOLO, writes chunked FAISS + JSONL, merges chunks at end, supports stop/resume. Forces UTF-8 stdout on Windows. |
| `indexer_BAK.py` | 708 | Stale backup of an earlier `indexer.py`. Not referenced anywhere; treat as legacy. |
| `launcher_gui.py` | 1404 | Main Tkinter GUI. Owns venv bootstrap, `PortManager`, embedded `ConfigManager`, subprocess spawn (`run_index`, `run_migrate`, `run_app`), log streaming, and optional pystray system tray. |
| `launcher_gui_safe.py` | 1222 | Variant of `launcher_gui.py` with all ctypes/Win32 window-visibility tweaks removed. Used when the standard launcher fails for non-admin users. |
| `launcher_debug.py` | 29 | Tiny entry that forces `IMAGEFINDER_DEBUG=True`, ensures the console window is visible, sets a verbose `excepthook`, and runs `App().mainloop()` from `launcher_gui`. |
| `config_manager.py` | 295 | Canonical `ConfigManager` (typed getters/setters, recent-paths rotation, import/export). Reference implementation; `launcher_gui.py` carries an embedded reduced copy. |
| `migrate_drive_info.py` | 299 | One-shot upgrader: rewrites `paths.jsonl` / `objects.jsonl` so every record is a dict with a canonical `drive`. Supports `--dry-run`. |
| `fix_object_boundaries.py` | 223 | One-shot cleaner: clamps each YOLO box in `objects.jsonl` to within the source image; drops invalid records. Supports `--dry-run`. |
| `validate_index.py` | 239 | Reporter: checks index files exist and records have current schema; exit code drives `fix_index.bat` decisions. |

## Naming Conventions

**Files:**
- Top-level scripts use `snake_case.py` (`launcher_gui.py`, `migrate_drive_info.py`).
- Maintenance scripts are verb-prefixed: `fix_*`, `migrate_*`, `validate_*`.
- Variants use a `_safe` / `_debug` / `_BAK` suffix.
- Batch / VBS launchers use lowercase with descriptive names; the dotted prefix on `0.launcher.vbs` is intentional to sort it first in Explorer.

**Directories:**
- `index/global` and `index/objects` — lowercase, semantic names that match the `--mode` flag of `indexer.py`.

**JSON record shapes:**
- `paths.jsonl` line: `{"path": str, "drive": str}` (legacy: bare string).
- `hashes.jsonl` line: `{"phash": str}`.
- `objects.jsonl` line: `{"path": str, "box": [int,int,int,int], "label": str, "drive": str}`.
- `meta.json`: `{"count": int, "mode": "global"|"objects"}`.

**Index files:**
- `index.faiss` — final merged index.
- `index_chunk_<n>.faiss` — per-batch transient chunk.
- `*.tmp` — staging file for atomic rename.

## Where to Add New Code

**New maintenance script:**
- File: `<verb>_<noun>.py` at repo root.
- Add to `ImageFinderYOLO.spec` `datas` (line 8) and to `--add-data` in `build_exe.bat` (line 9) so PyInstaller bundles it.
- Wire into `fix_index.bat` if it should run as part of recovery.

**New launcher feature (button, setting):**
- UI wiring: `launcher_gui.py:App.__init__` (line 485+) and any related callback method on `App`.
- Persistent setting: add a section/key to embedded `ConfigManager` (`launcher_gui.py:163-332`) AND to `config_manager.py` (`config_manager.py:31-67`) AND to the default `imagefinder_config.ini` shape. Keep the two ConfigManager classes in sync until they are merged.

**New search mode in the Web UI:**
- Index side: add a new sibling under `index/` (e.g. `index/<mode>/`) following the chunk + JSONL + meta.json pattern in `indexer.py:232` / `:445`.
- App side: extend `modes` and the `search` closure in `app.py:330-445`; add a third `if selected_mode and selected_mode.startswith("<Mode>")` branch that mirrors the existing two.
- Drive filter: ensure new metadata records include a canonical `drive` field so `drive_matches` (`app.py:141`) keeps working.

**New CLI flag in indexer:**
- Add `ap.add_argument(...)` in `indexer.main` (line 673).
- Pass through from launcher: `launcher_gui.run_index` (line 381) and the `App` widget that builds the run.

**New drive scheme support:**
- Update `canonical_drive` in **all five** locations (`app.py:23`, `indexer.py:46`, `migrate_drive_info.py`, `fix_object_boundaries.py:15`, `validate_index.py`). Long-term fix is to extract a shared module.

**Shared utilities:**
- No `utils/` package exists today. Add a single-module `drive_utils.py` next to `app.py` and import it from the others; remember to add it to `ImageFinderYOLO.spec` `datas` and `build_exe.bat`.

**Tests:**
- No test directory exists. New tests should go in a new `tests/` directory at repo root using `pytest`. None of the existing scripts assume test infrastructure.

## Special Directories

**`index/`:**
- Purpose: All persisted vector data.
- Generated: Yes — by `indexer.py`.
- Committed: No (large; rebuildable).
- Backup: `fix_index.bat` creates `index.backup.<timestamp>/` siblings before destructive maintenance.

**`.venv/`:**
- Purpose: Per-machine Python environment.
- Generated: Yes — by `run_portable.bat` or `launcher_gui.ensure_venv_and_deps` (`launcher_gui.py:351`).
- Committed: No.

**`build/`, `dist/`:**
- Purpose: PyInstaller output (created by `build_exe.bat` / running pyinstaller against `ImageFinderYOLO.spec`).
- Generated: Yes.
- Committed: No.

**`.planning/codebase/`:**
- Purpose: GSD codebase-mapping documents (this file lives here).
- Generated: By tooling.
- Committed: As project policy dictates.

---

*Structure analysis: 2026-05-10*
