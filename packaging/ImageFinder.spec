# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec — build 2 exe dùng chung thư viện:
#   ImageFinder.exe        (GUI, không console)  -> launcher
#   ImageFinderWorker.exe  (console, chạy ẩn)    -> index / search / doctor
# Chạy: pyinstaller packaging/ImageFinder.spec --noconfirm   (từ thư mục gốc repo)

import os
from PyInstaller.utils.hooks import collect_all, collect_data_files, copy_metadata

ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))

datas = [(os.path.join(ROOT, "assets"), "assets")]
binaries = []
hiddenimports = ["imagefinder.indexer", "imagefinder.search_app", "imagefinder.doctor",
                 "imagefinder.launcher", "imagefinder.legacy", "imagefinder.netdrive",
                 "imagefinder.clouddrives", "imagefinder.cloud", "imagefinder.cloud.registry",
                 "imagefinder.cloud.http", "imagefinder.cloud.oauth", "imagefinder.cloud.tokens",
                 "imagefinder.cloud.clients", "imagefinder.cloud.cache", "imagefinder.cloud.gdrive",
                 "imagefinder.cloud.onedrive", "pystray._win32"]

# OAuth client của bản phát hành (tuỳ chọn): packaging/cloud_clients.json — CI tạo từ secrets.
# Không có file -> user tự nhập client của mình trong app.
_clients = os.path.join(ROOT, "packaging", "cloud_clients.json")
if os.path.exists(_clients):
    datas.append((_clients, "."))

for pkg in ("faiss", "torchvision", "gradio", "gradio_client", "safehttpx", "groovy", "open_clip", "ultralytics"):
    try:
        d, b, h = collect_all(pkg)
        datas += d
        binaries += b
        hiddenimports += h
    except Exception as e:  # gói tuỳ chọn không có
        print(f"[spec] skip {pkg}: {e}")

for pkg in ("gradio", "gradio_client", "open_clip_torch", "ultralytics", "torch", "torchvision",
            "safetensors", "huggingface_hub", "tqdm", "regex", "requests", "packaging", "filelock",
            "numpy", "tokenizers", "timm", "ftfy"):
    try:
        datas += copy_metadata(pkg)
    except Exception:
        pass

datas += collect_data_files("timm")

# gradio ghi gradio/hash_seed.txt vào chính thư mục cài đặt ở lần chạy đầu nếu file
# chưa có -> đóng gói sẵn để app không bao giờ ghi vào thư mục chương trình.
import tempfile
import uuid
_seed_dir = tempfile.mkdtemp(prefix="if_gradio_seed_")
_seed = os.path.join(_seed_dir, "hash_seed.txt")
with open(_seed, "w") as _f:
    _f.write(uuid.uuid4().hex)
datas = [d for d in datas if os.path.basename(d[0]) != "hash_seed.txt"]
datas.append((_seed, "gradio"))

# faiss-cpu (delvewheel) để DLL phụ thuộc (openblas, libomp...) trong site-packages/faiss_cpu.libs
import glob
import site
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
    # gradio đọc mã nguồn .py của chính nó lúc chạy -> phải giữ dạng .py
    module_collection_mode={"gradio": "py", "gradio_client": "py"},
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
