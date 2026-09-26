@echo off
chcp 65001 > nul
setlocal enabledelayedexpansion

REM ============================================================
REM  Fix-ImageFinder.bat
REM  Sua loi "anh moi index khong tim duoc" cho Image Finder.
REM  Doi xu: an toan, co backup, co the chay lai nhieu lan.
REM ============================================================

cd /d "%~dp0"
title Fix Image Finder - Sua loi tim kiem anh moi

echo.
echo ============================================================
echo   Image Finder - Sua loi tim kiem anh moi
echo ============================================================
echo.

REM --- Buoc 1: Kiem tra dung thu muc cai dat ---
if not exist "run_portable.bat" (
    echo [LOI] Khong tim thay run_portable.bat trong thu muc nay.
    echo.
    echo Vui long copy TAT CA noi dung trong SendToDesigner vao
    echo dung thu muc cai Image Finder ^(thu muc co cac file:^)
    echo   - run_portable.bat
    echo   - launcher_gui.py
    echo   - indexer.py
    echo   - .venv\
    echo.
    echo Sau do double-click lai Fix-ImageFinder.bat.
    echo.
    pause
    exit /b 1
)
if not exist "indexer.py" (
    echo [LOI] Khong tim thay indexer.py canh script nay.
    echo File nay can chay tu thu muc cai Image Finder.
    echo.
    pause
    exit /b 1
)
if not exist "_fix_payload\indexer_fixed.py" (
    echo [LOI] Khong tim thay _fix_payload\indexer_fixed.py.
    echo Co ve ban giai nen thieu file. Vui long giai nen lai
    echo TAT CA noi dung tu SendToDesigner vao day.
    echo.
    pause
    exit /b 1
)
if not exist "tools\repair_alignment.py" (
    echo [LOI] Khong tim thay tools\repair_alignment.py.
    echo Vui long giai nen lai TAT CA noi dung tu SendToDesigner.
    echo.
    pause
    exit /b 1
)

echo [1/4] Kiem tra moi truong... OK
echo.

REM --- Buoc 2: Activate .venv ---
if not exist ".venv\Scripts\python.exe" (
    echo [LOI] Khong tim thay .venv. Vui long chay run_portable.bat
    echo it nhat 1 lan de tao moi truong, sau do chay lai Fix.
    echo.
    pause
    exit /b 1
)

set "PYTHON=.venv\Scripts\python.exe"
echo [2/4] Da xac dinh Python: %PYTHON%
echo.

REM --- Buoc 3: Chay diagnostic + repair ---
echo [3/4] Chay diagnostic va sua chua...
echo ------------------------------------------------------------
"%PYTHON%" tools\check_alignment.py
echo ------------------------------------------------------------
echo.
"%PYTHON%" tools\repair_alignment.py
set REPAIR_EXIT=!errorlevel!
echo ------------------------------------------------------------
echo.

if not "!REPAIR_EXIT!"=="0" (
    if not "!REPAIR_EXIT!"=="1" (
        echo [LOI] Repair tra ve ma loi !REPAIR_EXIT!. Khong thay file indexer.py.
        echo File backup .bak.* van con neu can rollback.
        echo.
        pause
        exit /b !REPAIR_EXIT!
    )
)

REM --- Buoc 4: Backup va swap indexer.py ---
echo [4/4] Cap nhat indexer.py...

REM Tao timestamp YYYYMMDD_HHMMSS
for /f "tokens=2 delims==" %%I in ('wmic os get localdatetime /value 2^>nul ^| find "="') do set "DT=%%I"
if "!DT!"=="" set "DT=%date:~10,4%%date:~4,2%%date:~7,2%_%time:~0,2%%time:~3,2%%time:~6,2%"
set "DT=!DT: =0!"
set "TS=!DT:~0,8!_!DT:~8,6!"

REM Kiem tra indexer.py hien tai co phai la ban da fix chua (tranh swap thua)
findstr /c:"FIX: chunk_id resume tu disk" indexer.py > nul 2>&1
if !errorlevel! equ 0 (
    echo   indexer.py da la ban da sua. Khong can thay.
) else (
    copy /Y indexer.py "indexer.py.bak.!TS!" > nul
    if errorlevel 1 (
        echo [LOI] Khong backup duoc indexer.py. Khong thay.
        pause
        exit /b 2
    )
    echo   Backup: indexer.py.bak.!TS!
    copy /Y "_fix_payload\indexer_fixed.py" "indexer.py" > nul
    if errorlevel 1 (
        echo [LOI] Khong copy duoc indexer_fixed.py. Hay rollback bang
        echo       cach rename indexer.py.bak.!TS! ve indexer.py.
        pause
        exit /b 2
    )
    echo   Da thay: indexer.py ^<- _fix_payload\indexer_fixed.py
)

echo.
echo ============================================================
echo   HOAN TAT
echo ============================================================
echo.
echo - Index da duoc sua tinh nhat quan ^(neu can^).
echo - File backup .bak.!TS! da duoc tao truoc moi thay doi.
echo - Indexer.py moi se ngan loi tai phat khi an DUNG indexer.
echo.
echo Mo Image Finder nhu binh thuong ^(double-click 0.launcher.vbs
echo hoac chay run_portable.bat^). Cac anh moi index tu day se
echo tim duoc binh thuong.
echo.
pause
endlocal
exit /b 0
