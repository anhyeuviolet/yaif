@echo off
chcp 65001 >nul 2>&1
setlocal enabledelayedexpansion
where py >nul 2>nul
if %errorlevel% neq 0 ( set "PYTHON=python" ) else ( set "PYTHON=py -3" )

if not exist .venv (
  %PYTHON% -m venv .venv >nul 2>&1
)
call .venv\Scripts\activate >nul 2>&1
python -m pip install --upgrade pip wheel setuptools >nul 2>&1
pip install --index-url https://download.pytorch.org/whl/cpu torch torchvision >nul 2>&1
pip install -r requirements.txt >nul 2>&1

python launcher_gui.py
exit