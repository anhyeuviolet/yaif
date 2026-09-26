@echo off
chcp 65001 >nul 2>&1
setlocal enabledelayedexpansion
where py >nul 2>nul
if %errorlevel% neq 0 ( set "PYTHON=python" ) else ( set "PYTHON=py -3" )

if not exist .venv (
  echo Creating virtual environment...
  %PYTHON% -m venv .venv
  if !errorlevel! neq 0 (
    echo ERROR: Failed to create venv. Make sure Python is installed.
    pause
    exit /b 1
  )
)
call .venv\Scripts\activate
if %errorlevel% neq 0 (
  echo ERROR: Failed to activate venv.
  pause
  exit /b 1
)

python -m pip install --upgrade pip wheel setuptools
if %errorlevel% neq 0 (
  echo ERROR: pip upgrade failed.
  pause
  exit /b 1
)

pip install --index-url https://download.pytorch.org/whl/cpu torch torchvision
if %errorlevel% neq 0 (
  echo ERROR: torch install failed.
  pause
  exit /b 1
)

pip install -r requirements.txt
if %errorlevel% neq 0 (
  echo ERROR: requirements install failed.
  pause
  exit /b 1
)

python launcher_gui.py
exit
