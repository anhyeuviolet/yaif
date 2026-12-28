# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec — build 2 exe dùng chung thư viện:
#   ImageFinder.exe        (GUI, không console)  -> desktop app (pywebview / App Mode + FastAPI)
#   ImageFinderWorker.exe  (console, chạy ẩn)    -> index / search / doctor / catalog / gpu
# Chạy: pyinstaller packaging/ImageFinder.spec --noconfirm   (từ thư mục gốc repo)

import glob
import os
import site
from PyInstaller.utils.hooks import collect_all, collect_data_files, copy_metadata

os.environ.setdefault("YOLO_AUTOINSTALL", "false")
ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))

datas = [
    (os.path.join(ROOT, "assets"), "assets"),
    (os.path.join(ROOT, "imagefinder", "web"), os.path.join("imagefinder", "web")),
]
binaries = []
hiddenimports = [
    "imagefinder.indexer",
    "imagefinder.search_app",
    "imagefinder.doctor",
    "imagefinder.launcher",
    "imagefinder.desktop",
    "imagefinder.server",
    "imagefinder.updater",
    "imagefinder.legacy",
    "onnx",  # torch.onnx.export cần, chỉ nạp bên trong hàm
    "imagefinder.gpu",
    "imagefinder.gpu.worker",
    "imagefinder.gpu.client",
    "imagefinder.gpu.accel",
    "imagefinder.autoindex",
    "imagefinder.catalog",
    "imagefinder.catalog.filetypes",
    "imagefinder.catalog.store",
    "imagefinder.catalog.query",
    "imagefinder.catalog.engine",
    "imagefinder.catalog.scan",
    "imagefinder.catalog.watch",
    "imagefinder.catalog.usn",
    "imagefinder.catalog.exclude",
    "imagefinder.fileops",
    "imagefinder.shellicons",
    "imagefinder.catalog._win32",
    "imagefinder.catalog.service",
    "imagefinder.catalog.manager",
    "imagefinder.root_identity",
    "imagefinder.shard_store",
    "imagefinder.netdrive",
    "imagefinder.clouddrives",
    "imagefinder.thumbs",
    "imagefinder.cloud",
    "imagefinder.cloud.registry",
    "imagefinder.cloud.http",
    "imagefinder.cloud.oauth",
    "imagefinder.cloud.tokens",
    "imagefinder.cloud.clients",
    "imagefinder.cloud.cache",
    "imagefinder.cloud.gdrive",
    "imagefinder.cloud.onedrive",
    "pystray._win32",
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.loops.asyncio",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "h11",
]

# OAuth client của bản phát hành (tuỳ chọn): packaging/cloud_clients.json — CI tạo từ secrets.
# Không có file -> user tự nhập client của mình trong app.
_clients = os.path.join(ROOT, "packaging", "cloud_clients.json")
if os.path.exists(_clients):
    datas.append((_clients, "."))

for pkg in ("faiss", "torchvision", "open_clip", "ultralytics", "webview", "pythonnet", "clr_loader",
            "transformers", "sentencepiece", "onnxruntime"):
    try:
        d, b, h = collect_all(pkg)
        datas += d
        binaries += b
        hiddenimports += h
    except Exception as e:
        print(f"[spec] skip {pkg}: {e}")

for pkg in ("fastapi", "uvicorn", "httpx", "python-multipart", "open_clip_torch", "ultralytics",
            "torch", "torchvision", "safetensors", "huggingface_hub", "tqdm", "regex", "requests",
            "packaging", "filelock", "numpy", "tokenizers", "timm", "ftfy", "transformers",
            "sentencepiece", "pywebview", "onnxruntime-directml"):
    try:
        datas += copy_metadata(pkg)
    except Exception:
        pass

datas += collect_data_files("timm")

# faiss-cpu (delvewheel) để DLL phụ thuộc (openblas, libomp...) trong site-packages/faiss_cpu.libs
for sp in site.getsitepackages():
    for libdir in glob.glob(os.path.join(sp, "faiss_cpu*.libs")):
        for dll in glob.glob(os.path.join(libdir, "*.dll")):
            binaries.append((dll, os.path.basename(libdir)))
            binaries.append((dll, "."))

excludes = ["matplotlib.tests", "numpy.tests", "PyQt5", "PyQt6", "PySide2", "PySide6",
            "IPython", "jupyter", "notebook", "tensorflow", "tensorboard", "pytest"]

a = Analysis(
    [os.path.join(ROOT, "ImageFinder.pyw")],
    pathex=[ROOT],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)
pyz = PYZ(a.pure)

icon = os.path.join(ROOT, "assets", "icon.ico")
common = dict(debug=False, bootloader_ignore_signals=False, strip=False, upx=False,
              icon=icon, version=None)

gui = EXE(pyz, a.scripts, [], exclude_binaries=True, name="ImageFinder",
          console=False, **common)
worker = EXE(pyz, a.scripts, [], exclude_binaries=True, name="ImageFinderWorker",
             console=True, **common)

coll = COLLECT(gui, worker, a.binaries, a.datas, strip=False, upx=False, name="ImageFinder")
