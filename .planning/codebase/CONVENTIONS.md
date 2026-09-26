# Coding Conventions

**Analysis Date:** 2026-05-10

## Naming Patterns

**Files:**
- Top-level scripts use `snake_case.py` matching their role: `app.py` (Gradio web UI), `indexer.py` (CLI indexer), `launcher_gui.py` (Tk launcher), `config_manager.py` (settings), `validate_index.py`, `fix_object_boundaries.py`, `migrate_drive_info.py`.
- Companion batch/VBS launchers share the same stem and use lowercase + dots: `fix_index.bat`, `run_portable.bat`, `run_launcher_debug.bat`, `0.launcher.vbs`.
- Backup / WIP variants are suffixed `_BAK` (e.g., `indexer_BAK.py`) and kept alongside live files rather than under version control history.
- The PyInstaller spec uses PascalCase: `ImageFinderYOLO.spec`.

**Functions:**
- `snake_case` for all module-level functions: `canonical_drive`, `get_drive_from_path`, `detect_network_path`, `validate_global_index`, `validate_object_index`, `validate_index`, `fix_object_boundaries`, `process_jsonl`, `request_stop`, `is_stop_requested`, `force_window_visible`, `debug_print`, `error_print`.
- Internal helpers prefixed with single underscore: `_set_defaults` in `config_manager.py:31`, `_stop_requested` (module-level `threading.Event` in `indexer.py:44`).

**Variables:**
- Locals are `snake_case`: `paths_file`, `index_file`, `total_paths`, `missing_drive`, `fixed_count`, `removed_count`, `drive_added_count`.
- Module constants are `UPPER_SNAKE_CASE`: `ALLOWED_EXTS` (`indexer.py:39`), `MAX_SIDE_FOR_EMB` (`indexer.py:41`, `app.py:18`), `PREVIEW_MAX_SIDE` (`app.py:18`), `DEBUG_MODE` (`launcher_gui.py:16`), `TRAY_AVAILABLE` (`launcher_gui.py:68`).
- Private aliases use leading underscore: `_Image` (re-import alias of `PIL.Image`), `_stop_requested`.

**Types / Classes:**
- `PascalCase` for classes: `ConfigManager` (`config_manager.py:6`), `PortManager` (`launcher_gui.py:71`), `App` (`launcher_gui.py`).

**Sections:**
- INI sections in `imagefinder_config.ini` are `UPPER_CASE`: `[SCAN]`, `[DETECTION]`, `[UI]`, `[MIGRATION]`, `[RECENT]`. Keys are `lower_snake_case`.

## Code Style

**Formatting:**
- No formatter config detected (no `pyproject.toml`, no `.flake8`, no `ruff.toml`, no `.pre-commit-config.yaml`).
- Indentation is 4 spaces, consistent across files.
- Mixed line styles: some files use compact comma imports on a single line (`import argparse, json, sys, os` in `app.py:1`, `indexer.py:1`, `validate_index.py:1`), others use one-import-per-line. Prefer the compact style only for stdlib bundles already used in this codebase; keep third-party imports on separate lines.
- Some files use multiple statements per line with semicolons, e.g. `Image.MAX_IMAGE_PIXELS=None; ImageFile.LOAD_TRUNCATED_IMAGES=True` (`app.py:7`) and `import numpy as np, gradio as gr` (`app.py:5`). This is tolerated but not required for new code.
- No type hints in most files; `config_manager.py` is the exception and uses `typing.List`, `typing.Dict`, `typing.Any` plus return-type annotations on every public method.

**Linting:**
- No linter configured. Style is enforced by convention only.

## Import Organization

**Order observed (top of `app.py`, `indexer.py`, `validate_index.py`):**
1. Stdlib bundle on a single line (`import argparse, json, sys, os, signal, threading, time`).
2. `from pathlib import Path` and other stdlib `from` imports.
3. Third-party libraries (`numpy`, `PIL`, `torch`, `open_clip`, `imagehash`, `gradio`, `faiss`, `ultralytics`).
4. Optional third-party imports wrapped in `try/except` with a `SystemExit` or `None` fallback (see Error Handling).
5. Late `import re` inside hot helper functions (`canonical_drive`) — kept local rather than top-of-file in `app.py:32`, `indexer.py:50`, `fix_object_boundaries.py:17`.

**Path Aliases:**
- None. Everything is imported relatively from the flat repo root (no package; no `src/` layout).

**Special pre-import block:**
- Windows console UTF-8 fix is applied **before** importing modules that may print Unicode (`indexer.py:5-22`, `validate_index.py:6-17`, `fix_object_boundaries.py:5-13`):
  ```python
  if os.name == 'nt':
      try:
          sys.stdout.reconfigure(encoding='utf-8')
          sys.stderr.reconfigure(encoding='utf-8')
      except (AttributeError):
          import codecs
          sys.stdout = codecs.getwriter('utf-8')(sys.stdout.buffer, 'strict')
          sys.stderr = codecs.getwriter('utf-8')(sys.stderr.buffer, 'strict')
  ```
- `indexer.py` additionally sets `os.environ['PYTHONIOENCODING'] = 'utf-8'` and `os.environ['PYTHONUTF8'] = '1'` for child processes. Replicate this block verbatim in any new top-level script.

## Error Handling

**Optional dependency pattern:**
- Heavyweight imports are guarded so the module can still load with a degraded feature set:
  ```python
  try:
      import faiss
  except Exception:
      raise SystemExit("FAISS chưa được cài. Hãy: pip install faiss-cpu")
  try:
      from ultralytics import YOLO
  except Exception:
      YOLO = None
  ```
  (`indexer.py:30-37`, `app.py:9-16`). Hard requirements raise `SystemExit` with a Vietnamese hint; optional features fall back to `None` and are checked at call sites.

**Per-record fault tolerance:**
- JSONL processors wrap each line in nested `try/except`: outer `try` for file I/O, inner `try` for `json.JSONDecodeError`, and innermost for image-open errors (`UnidentifiedImageError`, `OSError`, `IOError`) — see `fix_object_boundaries.py:93-167`. Errors increment a counter (`error_count`, `removed_count`) and processing continues.

**User-facing error reporting:**
- Functions return either a list of issue strings (`validate_index.py:19-99` returns `issues`) or a `bool` success flag (`fix_object_boundaries.py:73`, `config_manager.py:88,91`). Severity is encoded as a prefix in the issue string: `CRITICAL`, `MAJOR`, `ERROR`, `WARNING` — sorted in that order before printing (`validate_index.py:209-215`).

**Bare `except:` clauses** appear in encoding/Tk setup blocks (`validate_index.py:13`, `fix_object_boundaries.py:10`, `launcher_gui.py:61`). Acceptable for "best-effort" platform shims but avoid in new business logic.

**Process exit:**
- `if __name__ == "__main__":` blocks call `sys.exit(0 if success else 1)` (`validate_index.py:238-240`, `fix_object_boundaries.py:223`).

## Logging

**Framework:** None. Plain `print()` is used everywhere except `launcher_gui.py`, which defines two helpers:

```python
def debug_print(*args, **kwargs):
    if DEBUG_MODE:
        print("[DEBUG]", *args, **kwargs, file=sys.stderr)
        sys.stderr.flush()

def error_print(*args, **kwargs):
    print("[ERROR]", *args, **kwargs, file=sys.stderr)
    sys.stderr.flush()
```
(`launcher_gui.py:43-52`). `DEBUG_MODE` is read from `IMAGEFINDER_DEBUG` env var.

**Patterns:**
- Status messages prefixed with bracketed level: `[ERROR]`, `[DEBUG]`, `[%time%]` (in `.bat` scripts).
- Section banners use `=== SECTION NAME ===` (e.g., `validate_index.py:83,166,202`, `fix_object_boundaries.py:176`).
- Sentinel tokens for IPC with the GUI: `print("STOP_REQUESTED", flush=True)` (`indexer.py:116`) — the launcher parses stdout for these markers.
- Always pass `flush=True` (or call `sys.stderr.flush()`) when the GUI is consuming the stream.

**Config / state messages** print the resolved path: `print(f"Loaded config from: {self.config_path}")` (`config_manager.py:74`).

## Comments and Docstrings

**Language:** Mixed Vietnamese (often unaccented to survive non-UTF-8 consoles) and English, sometimes within the same function. Examples:
- `# Kiem tra files ton tai` (`validate_index.py:24`).
- `# Lay kich thuoc anh` (`fix_object_boundaries.py:120`).
- `"""Kiem tra global index"""` (`validate_index.py:19`).
- English: `# Global stop flag` (`indexer.py:43`), `# Now safe to import other modules` (`indexer.py:24`).

When writing new code, match the language already present in the surrounding file. New comments aimed at non-Vietnamese contributors should use English.

**Docstrings:**
- One-line triple-quoted docstrings on most public functions and classes. Format is free-text, not Sphinx/Google/Numpy.
- `config_manager.py` is the most thorough: full Google-style with `Args:` block on `__init__` (`config_manager.py:10-15`), one-line summaries on every getter/setter.
- Module-level docstrings are absent. Top of file is reserved for the encoding shim.

**Section banners inside source:**
```python
# =========================
# CANONICAL DRIVE NORMALIZER (Unified version)
# =========================
```
(`app.py:20-22`). Used to delineate logical blocks in long single-file modules.

## Function Design

**Size:** Functions are long and procedural (50–150 lines is common in `app.py`, `indexer.py`, `fix_object_boundaries.py`). No enforced limit. Keep new helpers under ~80 lines unless extending an existing pattern.

**Parameters:**
- Positional with simple defaults. Type hints are optional except in `config_manager.py` where they are mandatory.
- CLI entry points use `argparse` with `--index` (required path) and `--dry-run` (action="store_true") as the canonical flag pair. See `validate_index.py:232-236`, `fix_object_boundaries.py:210-214`, `migrate_drive_info.py`.

**Return values:**
- Tools return `bool` (success) or a `list[str]` of issue strings; `main()` returns `0`/`1` for `sys.exit`.
- Getters in `ConfigManager` always supply a `fallback=` argument so they cannot raise on missing keys.

**Duplication:**
- `canonical_drive` is intentionally duplicated across `app.py`, `indexer.py`, `fix_object_boundaries.py`, and `migrate_drive_info.py` so each script can run standalone without importing from the others. Keep the four copies byte-identical when modifying — comment in `indexer.py:48` explicitly says "matches app.py exactly".

## Module Design

**Exports:**
- No `__all__`. Everything is implicitly public; callers reach in by name.
- No package; the project is a flat collection of scripts at the repo root. Cross-script reuse happens via `subprocess` (the launcher spawns `app.py` / `indexer.py`) rather than `import`.

**Barrel files:** Not applicable.

**Entry points:**
- Every executable script ends with:
  ```python
  if __name__ == "__main__":
      sys.exit(main())
  ```
  or an `App().mainloop()` call for Tk GUIs.

## Configuration Pattern

**Source of truth:** `imagefinder_config.ini` at the application directory (next to the executable when frozen via `Path(sys.executable).resolve().parent`, otherwise next to `config_manager.py`). See `config_manager.py:17-22`.

**Access:** Always go through `ConfigManager` — never read the INI directly from feature code. The class:
1. Calls `_set_defaults()` first so every key has a value (`config_manager.py:31-67`).
2. Overlays the on-disk file via `load_config()` if it exists; loader is wrapped in `try/except` and prints a warning instead of raising (`config_manager.py:69-77`).
3. Exposes one typed getter and one setter per key (e.g., `get_batch_size` returns `int`, `get_remember_window_size` returns `bool`) with `fallback=` defaulted to the same value as `_set_defaults`.
4. Persists with `save_config()`, which `mkdir(parents=True, exist_ok=True)` the parent and writes UTF-8.

**List values:** Stored as `|`-separated strings in INI, parsed/joined by the manager (`get_image_roots`, `add_recent_scan_path` — `config_manager.py:94-103, 216-246`).

**Validation:** Setters whitelist enum-like values (`set_scan_mode` accepts only `'global'|'object'|'both'`; `set_device` accepts only `'cpu'|'cuda'|'auto'`).

**Drift watch:** `imagefinder_config.ini` currently contains `port_range_start` / `port_range_end` (used by `PortManager`) but `ConfigManager._set_defaults` only knows about `server_port`. New keys must be added in **both** the INI defaults and `_set_defaults` to round-trip correctly.

**Environment variables:**
- `IMAGEFINDER_DEBUG` — toggles `DEBUG_MODE` in `launcher_gui.py:16` and is force-set by `launcher_debug.py:5`.
- `PYTHONIOENCODING=utf-8`, `PYTHONUTF8=1` — set by `indexer.py:21-22` for subprocesses.

## Platform-Specific Idioms

- All scripts must assume **Windows-first** execution. The encoding shim, `os.name == 'nt'` guards, `ctypes.windll` calls (`launcher_gui.py:30-35,60`), and `sys.frozen` detection (`config_manager.py:17`) are mandatory in any new entry-point script.
- File paths are stored canonically with `Path(...).resolve()` and serialized as strings; never as `Path` objects. JSONL records carry both `path` (full string) and `drive` (canonicalized prefix).
- Vietnamese-language user output should avoid diacritics in code paths that may be read from a non-UTF-8 console (note `validate_index.py` uses "Kiem tra" rather than "Kiểm tra"). The encoding shim makes diacritics safe in `app.py` / `indexer.py` where it runs first.

---

*Convention analysis: 2026-05-10*
