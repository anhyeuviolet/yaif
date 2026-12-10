@echo off
rem Chay Yet Another Image Finder tu source (portable). Khong can quyen Admin:
rem   - .venv duoc tao ngay trong thu muc nay (thu muc phai ghi duoc)
rem   - Python cai cho rieng user (python.org > "Install for me only") la du.
chcp 65001 >nul 2>&1
setlocal enabledelayedexpansion
cd /d "%~dp0"

set "PY="
py -3.11 -c "import sys" >nul 2>nul && set "PY=py -3.11"
if not defined PY ( where py >nul 2>nul && set "PY=py -3" )
if not defined PY ( where python >nul 2>nul && set "PY=python" )
if not defined PY (
  echo [LOI] Khong tim thay Python 3. Cai Python 3.11+ tu python.org, chon "Install for me only".
  pause & exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo Tao moi truong ao .venv ...
  %PY% -m venv .venv || ( echo [LOI] Khong tao duoc .venv & pause & exit /b 1 )
  set "FRESH=1"
)
set "VPY=.venv\Scripts\python.exe"

rem Chi cai thu vien khi moi tao venv hoac requirements.txt thay doi.
set "STAMP=.venv\.requirements.stamp"
fc /b requirements.txt "%STAMP%" >nul 2>nul || set "FRESH=1"
if defined FRESH (
  "%VPY%" -m pip install --upgrade pip wheel setuptools || goto :pipfail
  "%VPY%" -m pip install --extra-index-url https://download.pytorch.org/whl/cpu torch torchvision -r requirements.txt || goto :pipfail
  copy /y requirements.txt "%STAMP%" >nul
)

if exist ".venv\Scripts\pythonw.exe" (
  start "" ".venv\Scripts\pythonw.exe" ImageFinder.pyw %*
) else (
  "%VPY%" ImageFinder.pyw %*
)
exit /b 0

:pipfail
echo [LOI] Cai thu vien that bai. Kiem tra Internet / proxy roi chay lai.
pause
exit /b 1
