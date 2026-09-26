@echo off
setlocal
if not exist .venv ( py -3 -m venv .venv )
call .venv\Scripts\activate
python -m pip install --upgrade pip wheel setuptools
pip install --index-url https://download.pytorch.org/whl/cpu torch torchvision
pip install -r requirements.txt
pip install pyinstaller
pyinstaller --onedir --noconsole --windowed --name ImageFinderYOLO --add-data "requirements.txt;." --add-data "indexer.py;." --add-data "app.py;." --add-data "migrate_drive_info.py;." --add-data "fix_object_boundaries.py;." --add-data "validate_index.py;." launcher_gui.py
pause