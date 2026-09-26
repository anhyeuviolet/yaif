@echo off
setlocal
if not exist .venv ( py -3 -m venv .venv )
call .venv\Scripts\activate
python -m pip install --upgrade pip wheel setuptools
pip install --index-url https://download.pytorch.org/whl/cpu torch torchvision
pip install -r requirements.txt
pip install pyinstaller
pyinstaller ImageFinderYOLO.spec
pause
