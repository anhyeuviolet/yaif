# Testing Patterns

**Analysis Date:** 2026-05-10

## Test Framework

**Runner:** None. There is no `pytest`, `unittest`, or any other test framework installed or referenced.
- No `pytest.ini`, `pyproject.toml`, `tox.ini`, or `conftest.py` at the repo root.
- No `tests/`, `test/`, or `__tests__/` directory.
- `requirements.txt` lists only runtime deps (`open_clip_torch`, `faiss-cpu`, `Pillow`, `tqdm`, `imagehash`, `numpy`, `gradio`, `ultralytics`) — no `pytest`, `pytest-cov`, `hypothesis`, `mock`, etc.
- No `*_test.py`, `test_*.py`, or `*.spec.py` files exist outside `.venv/`.

**Assertion library:** None. There are no `assert` statements used as tests anywhere in repo source. Production code occasionally validates inputs with `if/raise` but does not use `assert` for verification.

**Run commands:** None defined. There is no Makefile, no `npm test`-style entry point, no CI configuration (`.github/workflows/`, `.gitlab-ci.yml`, `azure-pipelines.yml` all absent).

## Ad-Hoc Validation Scripts

The project relies on **standalone validator/fixer scripts** as a substitute for an automated test suite. These are intended to be run manually by the developer (or by `fix_index.bat`) against an existing index directory and exit non-zero on failure.

| Script | Role | Entry |
|--------|------|-------|
| `validate_index.py` | Read-only sanity check of `index/global/*` and `index/objects/*` | `python validate_index.py --index <dir>` |
| `fix_object_boundaries.py` | Detect + repair invalid YOLO bounding boxes in `objects.jsonl`; supports `--dry-run` | `python fix_object_boundaries.py --index <dir> [--dry-run]` |
| `migrate_drive_info.py` | Backfills the `drive` field on legacy index records; supports `--dry-run` | `python migrate_drive_info.py --index <dir> [--dry-run]` |
| `fix_index.bat` | Orchestrates all three scripts as an 8-step recovery pipeline with logging and backups | Double-click or `fix_index.bat` |

### `validate_index.py` as a Test Harness

`validate_index.py:19-99` (`validate_global_index`) and `validate_index.py:101-181` (`validate_object_index`) act like a single big assertion suite:

```python
issues = []
if not paths_file.exists():
    issues.append("CRITICAL: Thieu file global/paths.jsonl")
    return issues
...
if total_paths != total_hashes and hashes_file.exists():
    issues.append(f"WARNING: So paths ({total_paths}) khac so hashes ({total_hashes})")
return issues
```

Issues are tagged with severity prefixes (`CRITICAL`, `MAJOR`, `ERROR`, `WARNING`) and the script's exit code reflects the worst severity found (`validate_index.py:218-229`). A green run is "all expectations passed".

**Things it asserts:**
- Required files exist (`paths.jsonl`, `index.faiss`, optionally `hashes.jsonl`, `objects.jsonl`).
- Each JSONL line is valid JSON.
- Each record uses the new dict format (not legacy bare strings).
- Each record carries a `drive` key.
- Object records have a 4-tuple `box` with `x2 > x1` and `y2 > y1`.
- Counts of paths and hashes match.
- A 10-record sample of object paths physically exists on disk (`validate_index.py:152-155`).

### `fix_index.bat` as an Integration Test

`fix_index.bat` runs an 8-step pipeline that doubles as a smoke test for the validator + fixer pair:

1. Initial `validate_index.py` run (logs result, prompts to continue if already clean).
2. `xcopy` backup of the index to `<INDEX>.backup.<timestamp>`.
3. `fix_object_boundaries.py --dry-run` — must succeed before the wet run.
4. `fix_object_boundaries.py` — actual repair.
5. `migrate_drive_info.py --dry-run`.
6. `migrate_drive_info.py` — actual migration.
7. Final `validate_index.py` — round-trip check that fixers produced a clean index.
8. Summary written to `fix.log`, with non-zero `errorlevel` checked at every step (`goto :error_exit`).

The dry-run-then-wet-run pattern in steps 3/4 and 5/6 is the closest thing the project has to "preview vs apply" testing.

## Manual Testing Entry Points

There is no automated UI/integration test. Manual smoke testing is supported via dedicated launcher variants:

| Entry | Purpose |
|-------|---------|
| `launcher_debug.py` | Forces `IMAGEFINDER_DEBUG=True`, shows the Windows console (`ctypes.windll.user32.ShowWindow`), installs a `sys.excepthook` that prints full tracebacks, then runs `App().mainloop()`. Use this when reproducing GUI bugs. |
| `run_launcher_debug.bat` | Batch wrapper that activates the venv and runs `launcher_debug.py`. |
| `launcher_gui_safe.py` | Alternate "safe" Tk launcher; sibling to `launcher_gui.py`. Manually exercised when the main launcher misbehaves. |
| `0.launcher.vbs` | Silent VBS launcher used to start the app without a console window — useful for verifying the production no-console code path. |
| `run_portable.bat` | Runs the app using the bundled venv; verifies portable distribution works. |
| `app.py` directly | `python app.py --index <dir>` opens the Gradio UI on the configured port for manual search testing. |
| `indexer.py` directly | `python indexer.py --roots <dir> --index <dir> --mode both` exercises the indexing pipeline end-to-end. |

The `IMAGEFINDER_DEBUG` env var (`launcher_gui.py:16`) gates verbose `[DEBUG]` stderr logging via `debug_print()`. Manual testers set this before reproducing an issue.

## Test File Organization

Not applicable — no tests exist. If tests are introduced, follow the flat repo-root convention used by every other script:
- Place `test_<module>.py` next to the module being tested (project has no `src/` layout).
- Or create a top-level `tests/` directory and add `pytest` to `requirements.txt`.

## Mocking, Fixtures, Coverage

- **Mocking framework:** None.
- **Fixtures:** None. The validator/fixer scripts operate against a real `index/` directory checked into the repo (`D:\AppDev\img_finder\index`), which is the de-facto fixture set.
- **Test data:** The live `index/` directory + the sample images it points at on disk. Backup snapshots created by `fix_index.bat` (named `index.backup.<timestamp>`) preserve previous "good" states for comparison.
- **Coverage:** Not measured. No `coverage.py`, no `--cov` flag, no `.coveragerc`.

## Common Patterns When Verifying Changes

**Async / process-based testing:**
- The GUI parses `indexer.py` stdout for sentinel tokens like `STOP_REQUESTED` (`indexer.py:116`). Verify by running `indexer.py` in a terminal and watching for the markers.

**Error-path testing:**
- Trigger optional-dep fallbacks by uninstalling `ultralytics` (sets `YOLO=None` in `indexer.py:37` / `app.py:16`) and re-running the indexer with `--mode global` only.
- Trigger the encoding shim by running on a CP1252 console; printed Vietnamese should not raise `UnicodeEncodeError`.

**Config round-trip:**
- Edit `imagefinder_config.ini`, launch the app, change a setting, exit, re-open INI and confirm it persisted via `ConfigManager.save_config()` (`config_manager.py:79-91`).

## Gaps and Risks

The absence of automated tests means several classes of regression are caught only at runtime by an end user:

1. **`canonical_drive` duplication drift.** The function is copy-pasted into `app.py:23-94`, `indexer.py:46-111`, `fix_object_boundaries.py:15-71`, and `migrate_drive_info.py:4-51`. There is no test asserting the four copies remain in sync. A single shared `drive_utils.py` + a parametrized test would close this gap.
2. **Config schema drift.** `imagefinder_config.ini` already contains `port_range_start` / `port_range_end` keys that `ConfigManager._set_defaults` does not declare. No test catches this; the values are silently ignored on round-trip.
3. **Indexer happy-path.** No fixture-based test for `indexer.py` end-to-end (build index from N images → assert FAISS file exists, paths.jsonl line count == hashes.jsonl line count). The validator catches this **after** indexing, not before regressions land.
4. **Search-result correctness.** `app.py` query → top-K results path has no regression test. Manual visual inspection in Gradio is the only check.
5. **Migration scripts are destructive.** `fix_object_boundaries.py` and `migrate_drive_info.py` both `rename()` files. Their only safety net is the `--dry-run` flag and the `xcopy` backup in `fix_index.bat`. Unit tests over a temp directory would let these be exercised on every change.
6. **Launcher subprocess plumbing.** `launcher_gui.py` `PortManager`, port allocation, and process lifecycle are completely untested; bugs surface only when a user tries to start two web UIs.
7. **YOLO / CLIP integration.** Optional imports (`ultralytics`, `open_clip`, `faiss`) all have fallback paths. There is no test that exercises the degraded mode (`YOLO is None`).
8. **Cross-platform fallbacks.** Code is heavily Windows-specific (`os.name == 'nt'`, `ctypes.windll`). Behavior on Linux/macOS is unverified.

**Recommended first tests** (ordered by ROI):
- Pure-function unit tests for `canonical_drive` covering UNC, `smb://`, `nfs://`, `/mnt/`, drive letters, IP literals — single test file shared across all four copies.
- Round-trip test for `ConfigManager`: write defaults, read back, mutate, save, reload, assert equality.
- Tempdir-based integration test for `fix_object_boundaries.py --dry-run` against a synthetic `objects.jsonl` containing known-bad boxes.

---

*Testing analysis: 2026-05-10*
