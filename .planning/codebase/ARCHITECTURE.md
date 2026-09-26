<!-- refreshed: 2026-05-10 -->
# Architecture

**Analysis Date:** 2026-05-10

## System Overview

Image Finder is a Windows-first desktop application that performs visual image search over user-selected folders/drives. It combines a Tkinter launcher GUI, a Python CLI indexer, and a Gradio Web UI search app. The pipeline is: **Indexer (CLIP + YOLO) → On-disk FAISS index → Search App (Gradio Web UI)**, all coordinated by a Tkinter launcher that owns the venv, settings, and child processes.

```text
┌─────────────────────────────────────────────────────────────┐
│  USER ENTRY (Windows desktop)                               │
│   `0.launcher.vbs`  →  `run_portable.bat`                   │
│   `run_launcher_debug.bat` → `launcher_debug.py`            │
│   PyInstaller EXE  → `ImageFinderYOLO.spec` (launcher_gui)  │
└──────────────────────────────┬──────────────────────────────┘
                               ▼
┌─────────────────────────────────────────────────────────────┐
│  LAUNCHER (Tkinter GUI, single process)                     │
│   `launcher_gui.py`  (ConfigManager + PortManager + App)    │
│   - Manages `.venv/`, pip install, child subprocesses       │
│   - Reads/writes `imagefinder_config.ini`                   │
│   - Spawns indexer / migrator / web-ui via `runpy`          │
└──────┬──────────────────┬───────────────────┬───────────────┘
       │ subprocess       │ subprocess        │ subprocess
       ▼                  ▼                   ▼
┌───────────────┐  ┌────────────────┐  ┌──────────────────────┐
│  INDEXER      │  │  MAINTENANCE   │  │  SEARCH WEB UI       │
│ `indexer.py`  │  │ `migrate_      │  │  `app.py`            │
│ CLIP+YOLO →   │  │  drive_info`   │  │  Gradio on           │
│ FAISS chunks  │  │ `fix_object_   │  │  127.0.0.1:<port>    │
│ + JSONL meta  │  │  boundaries`   │  │  CLIP query +        │
│               │  │ `validate_     │  │  optional YOLO crop  │
│               │  │  index`        │  │                      │
└──────┬────────┘  └────────┬───────┘  └──────────┬───────────┘
       │ writes             │ rewrites            │ reads
       ▼                    ▼                     ▼
┌─────────────────────────────────────────────────────────────┐
│  ON-DISK INDEX  `index/`                                    │
│   `index/global/`  index.faiss + paths.jsonl + hashes.jsonl │
│                    + meta.json (+ index_chunk_*.faiss tmp)  │
│   `index/objects/` index.faiss + objects.jsonl + meta.json  │
└─────────────────────────────────────────────────────────────┘
                               ▲
                               │ scans (read-only)
┌─────────────────────────────────────────────────────────────┐
│  USER FILESYSTEM ROOTS (local drives, UNC \\server\share,   │
│  /mnt/*, smb://, ftp://, sftp://, nfs://)                   │
└─────────────────────────────────────────────────────────────┘
```

## Component Responsibilities

| Component | Responsibility | File |
|-----------|----------------|------|
| Launcher GUI | Tkinter desktop UI; venv bootstrap; spawn/monitor child processes; system tray | `launcher_gui.py` |
| Launcher (safe variant) | Same UI as above without ctypes/window-visibility hacks for non-admin users | `launcher_gui_safe.py` |
| Debug launcher | Forces `IMAGEFINDER_DEBUG=True`, shows console, imports `App` from `launcher_gui` | `launcher_debug.py` |
| Config manager | Read/write `imagefinder_config.ini` (SCAN, DETECTION, UI, MIGRATION, RECENT) | `config_manager.py`, embedded copy in `launcher_gui.py` |
| Indexer | Walks roots, runs CLIP ViT-B-32 (open_clip) + optional YOLOv8s, writes FAISS chunks and JSONL metadata, supports stop/resume | `indexer.py` |
| Search app | Loads FAISS + JSONL, hosts Gradio Blocks UI, runs CLIP query embedding, optional YOLO crop on query | `app.py` |
| Drive migrator | Rewrites `paths.jsonl` / `objects.jsonl` to add canonical `drive` field | `migrate_drive_info.py` |
| Boundary fixer | Clamps invalid YOLO crop boxes in `objects.jsonl` | `fix_object_boundaries.py` |
| Index validator | Checks index files for missing/old-format records | `validate_index.py` |
| Recovery script | Sequenced batch runner for the three maintenance scripts | `fix_index.bat` |
| PyInstaller spec | Bundles launcher_gui + sibling .py scripts into onedir EXE | `ImageFinderYOLO.spec` |
| VBS bootstrapper | Silent launch of `run_portable.bat` (no console window) | `0.launcher.vbs` |
| Portable runner | Creates `.venv`, installs CPU torch + requirements, runs `launcher_gui.py` | `run_portable.bat` |

## Pattern Overview

**Overall:** Multi-process desktop app with a "launcher-as-orchestrator" pattern.

**Key Characteristics:**
- One long-lived Tkinter process (`launcher_gui.py:App`) manages ephemeral child subprocesses for indexer and Gradio web UI.
- Children are launched via `python -u -c "runpy.run_path(...)"` so the same code path works whether running from source or from a PyInstaller `_MEIPASS` bundle (`launcher_gui.py:381-482`).
- Inter-process communication is line-oriented: children print `PROGRESS GLOBAL <done> <total>`, `CHUNK_SAVED ...`, `STOP_REQUESTED`, etc., parsed by `App._stream_logs_and_progress` (`launcher_gui.py:1127`).
- Persistence is plain files on disk (FAISS + JSONL + INI). No database, no daemon, no network services other than the local Gradio server.
- Drive identity (`canonical_drive`) is duplicated across `app.py`, `indexer.py`, `migrate_drive_info.py`, `fix_object_boundaries.py`, `validate_index.py` to keep each script standalone.

## Layers

**Presentation (desktop):**
- Purpose: User selects roots, runs scan, launches one or more search Web UIs.
- Location: `launcher_gui.py` (`class App(tk.Tk)` starting `launcher_gui.py:484`), `launcher_gui_safe.py`, `launcher_debug.py`.
- Contains: Tkinter widgets, `PortManager`, `ConfigManager`, subprocess control, optional `pystray` tray icon.
- Depends on: `subprocess`, `tkinter`, `configparser`, `socket`, optionally `pystray`, `ctypes`.
- Used by: End user via `0.launcher.vbs`/EXE/debug bat.

**Presentation (web):**
- Purpose: Image-query search UI served per-launch on a free port from the configured range.
- Location: `app.py:build_ui` (`app.py:209`).
- Contains: Gradio Blocks (`gr.Image`, `gr.Radio`, `gr.CheckboxGroup`, `gr.Gallery`, `gr.Dataframe`).
- Depends on: `gradio`, `PIL`, the in-memory FAISS indices and JSONL records loaded by `app.main`.

**Embedding / detection:**
- Purpose: Convert images and crops into 512-d L2-normalized vectors; detect objects.
- Location: `indexer.py` (`load_clip`, `embed_batch`, `obj_index`, `global_index`) and `app.py` (`load_model`, `embed_img`, YOLO predict in `main.search`).
- Models: open_clip `ViT-B-32` pretrained `laion2b_s34b_b79k`; Ultralytics `YOLO("yolov8s.pt")` (weight file `yolov8s.pt` shipped at repo root).
- Depends on: `torch`, `open_clip`, `ultralytics`, `imagehash` (for pHash near-duplicate filter on global mode).

**Index / storage:**
- Purpose: Persist vectors and metadata to disk for offline reuse and incremental updates.
- Location: `index/global/` and `index/objects/` (path is configurable via `imagefinder_config.ini` → `SCAN.index_directory`).
- Depends on: `faiss-cpu` (`faiss.IndexFlatIP`), `json`, plain files.

**Maintenance / migration:**
- Purpose: One-shot scripts to upgrade legacy indices to the current `{path, drive}` schema and to clamp out-of-bounds object boxes.
- Location: `migrate_drive_info.py`, `fix_object_boundaries.py`, `validate_index.py`, orchestrated by `fix_index.bat`.

## Data Flow

### Indexing flow

1. User picks roots and clicks "Scan" in `launcher_gui.py:App` (`launcher_gui.py:484+`).
2. Launcher saves settings via `ConfigManager.save_config()` and calls `run_index(...)` (`launcher_gui.py:381`).
3. A subprocess runs `indexer.py:main` via `runpy` (`launcher_gui.py:392-396`).
4. `indexer.py:list_images` walks roots filtering `ALLOWED_EXTS = {.jpg,.jpeg,.png,.bmp,.webp,.tif,.tiff}` (`indexer.py:39, 137`).
5. `global_index` (`indexer.py:232`) batches images, computes CLIP embeddings, writes per-batch `index_chunk_<n>.faiss` + appends `paths.jsonl` (`{"path","drive"}`) and `hashes.jsonl` (`{"phash"}`).
6. After all batches, `merge_index_chunks` (`indexer.py:174`) reconstructs into a single `index.faiss` and merges with any pre-existing index, then writes `meta.json`.
7. If `--mode` includes `object`, `obj_index` (`indexer.py:445`) runs YOLOv8s, crops detections, embeds with CLIP, writes `objects.jsonl` (`{path,box,label,drive}`) and merges chunks into `index/objects/index.faiss`.
8. Throughout, the indexer prints status tokens (`PROGRESS GLOBAL`, `CHUNK_SAVED`, `STOP_REQUESTED`, `DONE ALL`) consumed by `App._stream_logs_and_progress` (`launcher_gui.py:1127`).

### Search flow

1. User clicks "Launch Web UI" in launcher; `App` calls `run_app` (`launcher_gui.py:449`) which picks a port via `PortManager.find_available_port` (`launcher_gui.py:89`).
2. `app.py:main` (`app.py:287`) loads `index/global/index.faiss` + `paths.jsonl` + `hashes.jsonl`, and `index/objects/index.faiss` + `objects.jsonl` if present.
3. CLIP model is loaded once via `load_model` (`app.py:189`); YOLO `yolov8s.pt` is loaded if available.
4. `build_ui` (`app.py:209`) constructs Gradio Blocks; available drives are condensed via `condense_drives` (`app.py:116`) for the filter checkboxes.
5. On query (`run` → `search`, `app.py:251, 343`): query image is embedded; FAISS `IndexFlatIP.search` returns top candidates; results are filtered by `drive_matches` (`app.py:141`), optionally near-duplicate-filtered with pHash Hamming, then rendered to gallery + dataframe.
6. Object mode runs YOLO on the query, crops the largest detection, embeds the crop, and searches `index/objects/index.faiss` (`app.py:389`).

### Maintenance flow

1. `fix_index.bat` runs `validate_index.py --index <dir>` (`fix_index.bat:54`).
2. Backs up the index directory with `xcopy`.
3. Runs `fix_object_boundaries.py --dry-run` then real run (clamps boxes to image extents in `objects.jsonl`).
4. Runs `migrate_drive_info.py --dry-run` then real run (rewrites JSONL records to dict form with `drive` field).
5. Runs `validate_index.py` again as a final check; logs all output to `fix.log`.

**State Management:**
- Persistent: `imagefinder_config.ini` (settings, recent paths, window geometry), `index/global/*`, `index/objects/*`.
- In-process: FAISS index objects + parallel python lists `g_paths`, `g_drives`, `g_hash`, `o_meta`, `o_drives` in `app.py:main` (positional alignment with the FAISS row id is load-bearing).
- Cross-process: stdout token protocol; `_stop_requested` `threading.Event` inside the indexer triggered by stdin signal pattern (see `indexer.py:113`).

## Key Abstractions

**`canonical_drive(path_str)`:**
- Purpose: Reduce any path to a stable "volume identity" string used for the drive filter and as a stored field.
- Defined in: `app.py:23`, `indexer.py:46`, `migrate_drive_info.py`, `fix_object_boundaries.py:15`, `validate_index.py` (duplicated).
- Pattern: Handles UNC `\\server\share`, `smb://`, `nfs://`, `ftp://`, `sftp://`, `/mnt/<name>`, `/media/<name>`, Windows drive letters, raw IPv4 hosts, and `Path(...).anchor` fallback.

**`condense_drives` / `drive_matches`:**
- Purpose: Hide bare `\\server` entries when a `\\server\share` exists; soft-match selections so users picking the server cover all its shares (`app.py:116, 141`).

**`PortManager`:**
- Purpose: Allocate free TCP ports in `[port_range_start, port_range_end]` and track child processes; allows multiple concurrent Web UIs.
- Location: `launcher_gui.py:71`, `launcher_gui_safe.py:22`.

**`ConfigManager`:**
- Purpose: Typed accessors over `imagefinder_config.ini` with defaults and recent-paths rotation.
- Location: `config_manager.py:6` (full version) and an embedded reduced copy in `launcher_gui.py:163` to keep the launcher self-contained inside PyInstaller bundles.

**FAISS chunked write:**
- Purpose: Crash-safety. Vectors of each batch are written to `index_chunk_<n>.faiss` via tmp+rename (`indexer.py:156`), then `merge_index_chunks` (`indexer.py:174`) builds the final `index.faiss`.

## Entry Points

**`0.launcher.vbs`:**
- Location: repo root (`0.launcher.vbs`).
- Triggers: User double-click; calls `cmd /c run_portable.bat` with hidden window (second arg `0`).
- Responsibilities: Console-less bootstrap of the portable runner.

**`run_portable.bat`:**
- Location: repo root.
- Triggers: From the VBS or directly.
- Responsibilities: Create `.venv`, install CPU `torch`/`torchvision` + `requirements.txt`, then `python launcher_gui.py`.

**`launcher_gui.py`:**
- Location: repo root; class `App(tk.Tk)` at `launcher_gui.py:484`; `if __name__ == "__main__"` at file end.
- Responsibilities: Main GUI; the PyInstaller spec uses this as the analysis script (`ImageFinderYOLO.spec:5`).

**`launcher_debug.py`:**
- Location: repo root.
- Triggers: `run_launcher_debug.bat`.
- Responsibilities: Forces `IMAGEFINDER_DEBUG=True`, shows console, instantiates `App` from `launcher_gui` and runs `mainloop()`.

**`launcher_gui_safe.py`:**
- Location: repo root.
- Triggers: Manual; alternative when ctypes calls in `launcher_gui.py` fail under restricted user accounts.
- Responsibilities: Same UI without ctypes/window-visibility tricks.

**`indexer.py`:**
- Location: repo root.
- Triggers: Subprocess spawned by the launcher (`launcher_gui.py:381`); `python indexer.py --root ... --out ... --mode {global,object,both}`.
- Responsibilities: Build/extend the FAISS index.

**`app.py`:**
- Location: repo root.
- Triggers: Subprocess spawned by the launcher (`launcher_gui.py:449`); `python app.py --index <dir> --topk N --server-port P --device cpu|cuda|auto`.
- Responsibilities: Serve the Gradio search UI on `127.0.0.1:<port>`.

**PyInstaller bundle:**
- Spec: `ImageFinderYOLO.spec` analyzes `launcher_gui.py`; bundles `requirements.txt`, `indexer.py`, `app.py`, `migrate_drive_info.py`, `fix_object_boundaries.py`, `validate_index.py` as data files at `_MEIPASS`. The launcher detects `sys.frozen` and routes `DATA_DIR` to `_MEIPASS` while keeping `APP_DIR` next to the EXE for `.venv/` and `imagefinder_config.ini` (`launcher_gui.py:335-346`).

## Architectural Constraints

- **Threading:** Launcher uses Tk main loop + worker threads for log streaming (`App._stream_logs_and_progress`, `launcher_gui.py:1127`). Indexer is single-threaded with a `threading.Event` (`_stop_requested`, `indexer.py:44`) for cooperative cancellation. The Gradio app runs on Gradio's own event loop in a single process.
- **Process model:** One launcher process; one indexer subprocess at a time (gated by UI); zero or more web-ui subprocesses (one per active port, tracked in `PortManager.active_processes`).
- **Global state:** Module-level constants in `app.py` (`MAX_SIDE_FOR_EMB=1024`, `PREVIEW_MAX_SIDE=512`) and `indexer.py` (`ALLOWED_EXTS`, `MAX_SIDE_FOR_EMB`, `_stop_requested`). `app.py:main` keeps `g_index/g_paths/g_drives/g_hash/o_index/o_meta/o_drives` as closures used by `search`.
- **Order coupling:** FAISS row index `i` must equal the index of the corresponding entry in `paths.jsonl` / `objects.jsonl` / `hashes.jsonl`. Any rewrite of these files must preserve order (this is why migrations rewrite line-by-line and never reorder).
- **Drive function duplication:** Five copies of `canonical_drive` exist; they must be kept in sync. Source of truth for behavior is `app.py:23` / `indexer.py:46`.
- **Platform:** Windows-first. Console-encoding fixups (`sys.stdout.reconfigure('utf-8')`, `chcp 65001`, `PYTHONUTF8=1`) are present in `indexer.py`, `migrate_drive_info.py`, `validate_index.py`, `fix_index.bat`, `run_portable.bat`. ctypes Win32 calls in `launcher_gui.py` show/hide console windows.
- **Network:** No outbound services; Gradio binds to `127.0.0.1:<port>` with `share=False` (`app.py:448`).
- **GPU:** `device="auto"` selects CUDA when available; default in `imagefinder_config.ini` is `cpu`; portable installer pins CPU torch wheels (`run_portable.bat:12`, `build_exe.bat:6`).

## Anti-Patterns

### Duplicated `canonical_drive` across modules

**What happens:** Five files re-implement the same drive-canonicalization logic (`app.py:23`, `indexer.py:46`, `migrate_drive_info.py:4`, `fix_object_boundaries.py:15`, `validate_index.py`).
**Why it's wrong:** Any behavior change must be applied in five places; drift produces silent index/query mismatches because the `drive` field stored at index time must equal the value computed at query time.
**Do this instead:** Extract a single `drive_utils.py` module imported by all scripts. The PyInstaller spec already ships sibling .py files together, so a shared module is bundle-safe.

### Embedded duplicate `ConfigManager` in the launcher

**What happens:** `launcher_gui.py:163` redefines a slimmer `ConfigManager` while `config_manager.py:6` defines the canonical one (with extra getters: server_port singular, recent_index_dirs, export/import). The two diverge: launcher uses `port_range_start/end`, `config_manager.py` uses `server_port`.
**Why it's wrong:** Settings names disagree depending on which class loads the INI.
**Do this instead:** Import `ConfigManager` from `config_manager.py` in the launcher and add port-range methods there.

### Stale backup file `indexer_BAK.py` in source root

**What happens:** A 708-line backup of `indexer.py` lives next to the live one.
**Why it's wrong:** Future readers cannot tell which is canonical; PyInstaller spec only ships `indexer.py`, so the backup is dead weight.
**Do this instead:** Move to a separate `archive/` folder or delete; rely on git history.

### Closure-bound state in `app.py:main`

**What happens:** The `search` function closes over module-loaded lists (`g_paths`, `g_drives`, `g_hash`, `o_meta`, ...) defined inside `main` (`app.py:287-345`).
**Why it's wrong:** Hard to unit-test; cannot reload the index without restarting the process.
**Do this instead:** Wrap loaded state in a small class (e.g. `IndexBundle`) and pass it to a free `search(bundle, ...)` function.

## Error Handling

**Strategy:** Defensive try/except around every disk and torch call; failures log to stdout with `print(..., flush=True)` and continue. The indexer never raises into the parent; it returns counts.

**Patterns:**
- Atomic writes: `*.tmp` then rename for FAISS files (`indexer.py:156-167`, merge step `indexer.py:208-216`).
- Cooperative stop: `_stop_requested` event polled inside the file walk and per-batch loop.
- UnidentifiedImageError / OSError swallowed with a warning to keep the scan progressing across bad files.
- Stop-token contract on stdout: `STOP_REQUESTED`, `STOPPED BY USER`, `INDEXING STOPPED`, `DONE ALL`.

## Cross-Cutting Concerns

**Logging:** Plain `print(..., flush=True)` from children consumed by the launcher; launcher uses `debug_print` / `error_print` gated on `IMAGEFINDER_DEBUG` (`launcher_gui.py:43-52`).

**Validation:** `validate_index.py` checks for missing files and old (string-form) JSONL records.

**Authentication:** None. Local-only Gradio server, no auth required.

**Encoding:** UTF-8 forced on Windows in every script that does I/O on stdout.

---

*Architecture analysis: 2026-05-10*
