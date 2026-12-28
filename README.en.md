<div align="center">

<img src="assets/icon.png" alt="Yet Another Image Finder Logo" width="96" />

# Yet Another Image Finder

**Semantic, Object-Level & Multilingual Image Search — across Local Drives, SMB/NAS Shares, Synced Cloud Folders, Google Drive & OneDrive.**  
*Unified Desktop App · 100% Standard Windows User-Mode (Zero-Admin) · Fast, Private & Crash-Safe.*

[![Version](https://img.shields.io/badge/version-4.1.0-f59e0b?style=for-the-badge)](imagefinder/__init__.py)
[![Platform](https://img.shields.io/badge/Windows-10%20%2F%2011%20(User--mode)-0284c7?style=for-the-badge&logo=windows)](installer/ImageFinder.iss)
[![Python](https://img.shields.io/badge/Python-3.11%2B-10b981?style=for-the-badge&logo=python&logoColor=white)](requirements.txt)
[![AI](https://img.shields.io/badge/CLIP%20%C2%B7%20SigLIP%202%20%C2%B7%20YOLOv8%20%C2%B7%20FAISS-8b5cf6?style=for-the-badge)](imagefinder/models.py)
[![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL--3.0-blue?style=for-the-badge)](LICENSE)

<p>
  <a href="README.md">🇻🇳 Tiếng Việt</a> &middot; <strong>🇬🇧 English</strong>
</p>

</div>

---

> *"Stop memorizing file names — find that wooden armchair, pendant lamp, architectural facade, or tiny detail inside tens of thousands of images in milliseconds."*

**Yet Another Image Finder (v4.1.0)** combines CLIP / SigLIP 2 + YOLO + FAISS semantic and object-level retrieval with a **single unified Desktop Studio App** (FastAPI + WebView2 / Edge App Mode + System Tray). It works out of the box under a standard non-admin Windows account, supports **600-class Open Images V7 object detection** (`yolov8s-oiv7.pt` by default for interior/exterior & 3D asset libraries), interactive query region cropping, persistent disk thumbnail caching, and verified 1-click GitHub Releases self-updates.

---

## Key Features

<table>
<tr>
<td width="50%" valign="top">

### Native Desktop Studio UI
- **Single-window experience**: runs via native `pywebview` (WebView2) with automatic Edge/Chrome `--app=` fallback and proper window, taskbar, and tray icons.
- **System Tray & HKCU Autostart**: minimize to tray (`pystray`) and optional user-level Windows startup without UAC/Admin prompts.
- **Responsive Darkroom / Light UI**: adapts cleanly across window widths, supports Lightbox keyboard navigation (`←` `→` `Esc`), `Ctrl+V` clipboard paste, and drag-and-drop.
- **Live SSE Progress & 1-Click Auto-Update**: real-time throughput (`img/s`), ETA, logs, plus background release checks with **SHA-256 verification** before silent upgrade.

</td>
<td width="50%" valign="top">

### Multimodal Semantic & Object Search
- **Text, Image & Hybrid Queries**: blend image + text similarity with an adjustable balance slider and **Negative Prompts** to exclude unwanted elements.
- **Multilingual Support**: switch between classic English `CLIP ViT-B/32` (100% compatible with v1/v2 indexes) and **Google SigLIP 2** / **Multilingual CLIP XLM-R**.
- **600-Class Object Detection & Query Cropping**: defaults to `yolov8s-oiv7.pt` (lamps, cabinetry, furniture, fixtures, architecture, etc.); click detected boxes or drag a custom crop on the query canvas.
- **Practical Filters**: filter by source/drive, subfolder prefix, YOLO class label, minimum similarity `%`, and perceptual-hash (`pHash`) near-duplicate suppression.

</td>
</tr>
<tr>
<td width="50%" valign="top">

### Flexible Sources (Local · NAS · Cloud)
- **1-Click Quick Suggestions & Long Paths**: suggests `Pictures`, synced cloud drives, and mapped SMB shares; handles `\\?\` paths (`> 260` chars) and EXIF orientation accurately.
- **NAS / SMB Shares**: connect UNC paths like `\\nas\library` via `WNetAddConnection2W` without mapping drive letters; stores credentials in **Windows Credential Manager**, auto-reconnects on startup, and checkpoints safely on network drops.
- **Synced Cloud Drives**: auto-detects OneDrive, Google Drive for desktop, and Dropbox; skips cloud-only placeholders (Files On-Demand) by default so indexing won't download your entire cloud.
- **Cloud API (Advanced)**: optional direct OAuth 2.0 PKCE + DPAPI-encrypted tokens for Google Drive API & OneDrive (Microsoft Graph) without installing sync clients.

</td>
<td width="50%" valign="top">

### Crash-Safe Index Core & Doctor
- **Atomic Commit + Journal**: FAISS vectors and JSONL metadata commit through `rewrite.pending` + `fsync`, keeping indexes consistent even on abrupt termination.
- **`IndexLock`**: non-blocking file lock prevents concurrent writers from corrupting an index.
- **Disk WebP `ThumbCache`**: LRU cache keeps local, NAS, and cloud browsing snappy.
- **Built-in `doctor` Toolkit**: `check`, `repair`, `verify --fix`, `remap` (migrate `Z:\` to `\\nas\library` without re-indexing), and `import` (upgrade legacy portable indexes).

</td>
</tr>
</table>

### Find files by name

The **Tìm tệp** (Files) tab searches file and folder names across local drives and NAS shares as you type. Selecting an image in the image search also lists the other files in its folder: drawings, 3D models, quotes.

- **Enabled by default:** PDF, Office, AutoCAD / Revit / Navisworks / IFC, 3D (3ds Max, SketchUp, Rhino, Blender, FBX, STEP, SolidWorks, Inventor...), images and graphics (PSD, AI, SVG, EXR...). Other types (CNC, archives, video, source code & text...) are scanned only when you turn them on.
- **Accent-insensitive, any word order.** Syntax: `"exact phrase"`, `*.dwg`, `a|b`, `!exclude`, `ext:max;skp`, `size:>10mb`, `dm:thisweek`, `path:client`, `folder:sofa`, `file:sofa`. Folders whose name matches are listed together with files.
- **Act on results:** drag files into Teams, email or Explorer (always a copy, the original stays), right-click menu, Ctrl / Shift multi-select, copy and cut files (Ctrl+C, Ctrl+X), rename (F2), delete to the Recycle Bin (Delete). Network drives have no Recycle Bin, so the app asks separately before deleting for good.
- **Whole drives:** add `C:\` or `D:\` to search the entire PC, no admin rights needed. *Skipped folders* (editable) leave out `node_modules`, `.git`, `AppData\Local`... by default. A whole drive is used for file search only, not for the image index.
- **Stays current:** uses Windows change notifications, and re-checks on start, on reconnect and every 6 hours. Local NTFS drives use the volume's change journal to re-read only what changed while the app was closed. If the network drops, the last known list is kept.
- **Light and private:** reads names, sizes and dates only, never file contents, and writes nothing to the share on its own (only when you rename or delete a file yourself). The list lives in `<data dir>\catalog` on your PC and can be deleted at any time.
- **Per source:** each source can be used for **images** (AI index), **files** (names), or both.

---

## Architecture Overview

```mermaid
flowchart LR
    UI["Desktop Studio UI (HTML/CSS/JS)"] <-->|REST + SSE| API["FastAPI Backend (127.0.0.1)"]
    Shell["Desktop Shell (WebView2 / Edge App Mode + Tray)"] --> UI
    API --> Search["SearchEngine (CLIP / SigLIP 2 + YOLO + FAISS)"]
    API --> Updater["Auto-Updater (GitHub Releases + SHA-256)"]
    API --> Cache["ThumbCache (WebP & Cloud LRU)"]
    API -->|Spawn + @@Events| Worker["Worker Subprocess (indexer / doctor)"]
    Worker --> Store["VectorStore (FAISS + JSONL + IndexLock)"]
    Worker --> Sources["Local Disk · SMB/NAS · Synced Cloud · Cloud API"]
    Search --> Store
```

---

## Supported AI Models

Select models directly in **Settings & AI Models**:

### Semantic Embedding Models

| Preset | Model / Pretrained | Languages | Dim | Notes |
|---|---|---|---:|---|
| **CLIP ViT-B/32** *(Default)* | `ViT-B-32` / `laion2b_s34b_b79k` | English | 512 | Fast, lightweight, compatible with legacy v1/v2 indexes |
| **CLIP ViT-B/16** | `ViT-B-16` / `laion2b_s34b_b88k` | English | 512 | Better fine-detail accuracy than ViT-B/32 |
| **Google SigLIP 2 B/32** | `ViT-B-32-SigLIP2-256` / `webli` | **Multilingual (incl. VI/EN)** | 768 | Great balance of multilingual understanding and speed |
| **Google SigLIP 2 B/16** | `ViT-B-16-SigLIP2-256` / `webli` | **Multilingual (incl. VI/EN)** | 768 | Highest retrieval accuracy |
| **Multilingual CLIP XLM-R** | `xlm-roberta-base-ViT-B-32` / `laion5b_s13b_b90k` | **100+ Languages** | 512 | XLM-RoBERTa text backbone |

> [!NOTE]
> Switching embedding models (for example from `ViT-B-32` to `SigLIP 2`) requires choosing a new index folder or rebuilding the existing index because vector dimensions and embedding spaces differ.

### Object Detection Models (YOLO)

| Preset | Weights | Classes | Notes |
|---|---|---:|---|
| **YOLOv8s OpenImages V7** *(Default)* | `yolov8s-oiv7.pt` | **600** | Ideal for interior/exterior design, fixtures, furniture & 3D asset libraries |
| **YOLO11s COCO** | `yolo11s.pt` | 80 | Compact and fast on CPU |
| **YOLOv8s COCO** | `yolov8s.pt` | 80 | Compatible with legacy v1/v2 object indexes |

---

## Quick Start

### Option 1: Windows Installer (Recommended)
1. Download `ImageFinder-Setup-x.y.z.exe` from **Releases** (or GitHub Actions artifacts).
2. Run the installer — **zero Admin prompts**, installs per-user into `%LOCALAPPDATA%\Programs\ImageFinder`.
   - Bundles Python, dependencies, default CLIP model, and `yolov8s-oiv7.pt` for immediate offline use.
   - Optionally import an older portable setup (`run_portable.bat`) on the wizard page (or `/LEGACYDIR="D:\ImageFinder"` in silent mode).
   - **1-Click Auto-Update**: checks GitHub Releases, verifies `SHA-256` against `SHA256SUMS.txt`, and performs an unattended per-user upgrade.
3. Open **Yet Another Image Finder** → **Library & Sources** → add folders / SMB shares / synced cloud folders → **Update index** → start searching.

### Option 2: Run from Source (Portable / Dev)
Requires **Python 3.11+** (*Install for me only* is sufficient, no Admin rights needed):

- **First-time setup & launch:** run `run_portable.bat` (creates `.venv`, installs dependencies, and launches without a console window)
- **Quick launch (after `.venv` exists):** double-click `ImageFinder.pyw` (or run `run_portable.bat`)

When running from source, `imagefinder_config.ini` and `index/` stay inside the repo folder for full portable compatibility.

#### GPU acceleration (automatic)
Nothing to install: with **Device** set to automatic, indexing 64 or more images tries the discrete GPU through DirectML (NVIDIA, AMD, Intel Arc). The card is used only if it gives the same results as the CPU and is clearly faster. If it does not fit, hangs or fails midway, the app switches to the CPU and carries on without losing images. The first run takes about 20 seconds of preparation and 400 MB in the data folder.

#### CUDA (optional, when running from source)
```bat
.venv\Scripts\python.exe -m pip install --force-reinstall --index-url https://download.pytorch.org/whl/cu121 torch torchvision
```
Then set **Device** to `auto` or `cuda` in **Settings & AI Models**.

---

## Connecting NAS Shares & Cloud Folders

### 1. NAS / SMB Network Shares
- Use **SMB Network…** to connect UNC paths like `\\nas\library` (or pick a mapped drive such as `Z:` from Quick Suggestions).
- Credentials are stored safely in **Windows Credential Manager**, never in plain-text INI files.
- Previously indexed mapped drives (`Z:\`) are detected automatically with a one-click **Remap** prompt to UNC paths without re-indexing.

### 2. Locally Synced Cloud Folders (Recommended)
- If you already have **OneDrive**, **Google Drive for desktop**, or **Dropbox** installed, click **Synced Cloud Folders** (or use the quick-add chips) → **Add now** or browse a subfolder.
- No OAuth Cloud Console setup required; cloud-only Files On-Demand placeholders are skipped by default to avoid unexpected downloads.

### 3. Cloud API (Advanced — Optional)
- Under **Cloud API (Advanced)**, you can optionally supply your own Google Cloud Desktop OAuth JSON (`client_secret_*.json`) or Microsoft Entra Public Client ID to index Google Drive / OneDrive via API.
- Tokens are encrypted with **Windows DPAPI** (`CryptProtectData`) per Windows user account.

---

## Command-Line Tools (CLI)

Run via `.venv\Scripts\python.exe -m imagefinder <command>` (or `ImageFinderWorker.exe <command>` in installed builds):

```bat
python -m imagefinder                                  # Launch Desktop App
python -m imagefinder index  --root D:\Assets --out index --mode both --yolo-model yolov8s-oiv7.pt
python -m imagefinder search --index index --port 7860 --open-browser
python -m imagefinder doctor check  --index index
python -m imagefinder doctor repair --index index [--prune-missing]
python -m imagefinder doctor verify --index index [--fix] [--device cpu]
python -m imagefinder doctor import --from D:\OldPortable [--copy] [--index <dest>]
python -m imagefinder doctor remap  --index index --from Z:\ --to \\nas\library
```

---

## Why Zero Admin Rights Are Needed

| Component | Mechanism / Location | Admin Required? |
|---|---|---|
| Application binaries | `%LOCALAPPDATA%\Programs\ImageFinder` (`PrivilegesRequired=lowest`) | No |
| Index, config, cache, DPAPI tokens | `%LOCALAPPDATA%\ImageFinder` | No |
| Windows startup | `HKCU\...\CurrentVersion\Run` (fallback: user Startup folder) | No |
| Local backend | Bound exclusively to `127.0.0.1` (no Windows Firewall prompt) | No |
| SMB & OAuth secrets | Windows Credential Manager (`CredWriteW`) & DPAPI (`CryptProtectData`) | No |
| Single instance lock | `Local\` mutex + `127.0.0.1` loopback socket | No |
| Long paths (> 260 chars) | Win32 `\\?\` extended-length path prefix (no HKLM edits) | No |
| Auto-updater | Downloads to `%LOCALAPPDATA%\ImageFinder\tmp`, verifies SHA-256, runs per-user installer | No |

---

## Project Structure & Index Layout

```text
ImageFinder.pyw              GUI Desktop App entry point (also PyInstaller entry)
imagefinder/
  desktop.py                 Desktop shell (pywebview / Edge App Mode + pystray + Win32 icons)
  server.py                  FastAPI backend (REST + SSE real-time events + native dialogs)
  web/                       Offline Studio UI (index.html, app.css, app.js)
  search_app.py              Search engine (CLIP / SigLIP 2 + FAISS + YOLO + crops/filters)
  indexer.py                 Parallel indexer (Local / SMB / Synced Cloud / Cloud API)
  cloud/                     Shared Google Drive API & OneDrive (Microsoft Graph) providers
  thumbs.py                  On-disk WebP LRU thumbnail cache
  shellicons.py              File type icons read from Windows by extension
  index_store.py             FAISS + JSONL atomic commits, journal & IndexLock
  doctor.py                  Index integrity check, repair, deep verify, import & remap
  models.py                  CLIP / SigLIP 2 / XLM-R / YOLO model loading & prompt templates
  imaging.py                 Safe image decoding (EXIF transpose, JPEG draft, long_path)
  drives.py                  Drive / SMB / cloud URI normalization
  netdrive.py                SMB mounting (WNetAddConnection2W) & Credential Manager
  clouddrives.py             Local OneDrive / Google Drive / Dropbox detection & placeholder check
  legacy.py                  Legacy portable config & index migration
  config.py                  INI configuration manager
  paths.py                   Per-user & portable path resolution + console/stdio hardening
  autostart.py               Per-user Windows startup (HKCU)
  updater.py                 GitHub Releases auto-updater with SHA-256 verification
  winutil.py                 Subprocess management, SingleInstance & free port finder
packaging/                   PyInstaller spec, model fetcher, Windows build script
installer/                   Inno Setup script (Vietnamese + English)
tests/                       Pytest suite (149+ tests, runs without torch/GPU)
```

<details>
<summary>On-disk index storage layout</summary>

```text
index/global/index.faiss       IndexFlatIP (L2-normalized global embeddings)
index/global/paths.jsonl       {"path","drive","phash","mtime","size",...} — line i ↔ vector i
index/objects/index.faiss      IndexFlatIP for YOLO-cropped object regions
index/objects/objects.jsonl    {"path","box","wh","ref","label","conf","drive","mtime","size",...}
index/objects/processed.jsonl  Images already scanned by YOLO (avoids re-scanning empty ones)
index/*/meta.json              Format version, embedding/YOLO model metadata, count, dim
```

</details>

---

## Testing & Building

```bat
:: Run automated unit tests (runs without torch/GPU)
python -m pytest -q tests

:: Build Windows installer locally (requires Python 3.11+ and Inno Setup 6.5+)
build_installer.bat
```

GitHub Actions (`.github/workflows/build-windows.yml`) runs `pytest`, builds the PyInstaller bundle, downloads bundled models, smoke-tests `ImageFinderWorker.exe` (verifying zero writes into the install folder), builds `ImageFinder-Setup-*.exe` + `SHA256SUMS.txt`, and verifies per-user silent install/uninstall.

---

## License

Released under the **[GNU Affero General Public License v3.0 (AGPL-3.0)](LICENSE)** (compatible with the bundled `ultralytics` dependency).

---

## Next Steps

See [TODO.md](TODO.md) for the remaining manual verification checklist on standard Windows accounts.
