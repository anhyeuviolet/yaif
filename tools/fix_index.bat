@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul

pip install Pillow

REM ================================================================
REM SCRIPT FIX INDEX - Full Recovery Process
REM Usage: fix_index.bat [--force]
REM   --force : continue even if backup creation fails (NOT RECOMMENDED)
REM ================================================================

set "FORCE_NO_BACKUP=0"
if /i "%~1"=="--force" set "FORCE_NO_BACKUP=1"

set "SCRIPT_DIR=%~dp0"
set "PROJECT_DIR=%SCRIPT_DIR%.."
set "INDEX_DIR=%PROJECT_DIR%\index"
set "LOG_FILE=%PROJECT_DIR%\fix.log"
set "TIMESTAMP=%date:~-4%-%date:~3,2%-%date:~0,2%_%time:~0,2%-%time:~3,2%-%time:~6,2%"
set "TIMESTAMP=!TIMESTAMP: =0!"

echo ================================================================ > "%LOG_FILE%"
echo IMAGE FINDER INDEX FIX PROCESS >> "%LOG_FILE%"
echo Started at: %TIMESTAMP% >> "%LOG_FILE%"
echo Index directory: %INDEX_DIR% >> "%LOG_FILE%"
echo ================================================================ >> "%LOG_FILE%"
echo. >> "%LOG_FILE%"

echo [%time%] Starting Image Finder Index Fix Process...
echo [%time%] Logging to: %LOG_FILE%
echo [%time%] Index directory: %INDEX_DIR%
echo.

REM Check if index directory exists
if not exist "%INDEX_DIR%" (
    echo [ERROR] Index directory not found: %INDEX_DIR%
    echo [ERROR] Index directory not found: %INDEX_DIR% >> "%LOG_FILE%"
    echo Press any key to exit...
    pause >nul
    exit /b 1
)

REM Check if Python is available
python --version >nul 2>&1
if %errorlevel% neq 0 (
    echo [ERROR] Python not found in PATH
    echo [ERROR] Python not found in PATH >> "%LOG_FILE%"
    echo Press any key to exit...
    pause >nul
    exit /b 1
)

REM ================================================================
REM STEP 1: Initial Validation
REM ================================================================
echo [%time%] STEP 1: Initial validation of index...
echo [%time%] STEP 1: Initial validation of index... >> "%LOG_FILE%"
echo. >> "%LOG_FILE%"

python "%SCRIPT_DIR%validate_index.py" --index "%INDEX_DIR%" >> "%LOG_FILE%" 2>&1
set "VALIDATION_RESULT=%errorlevel%"

if %VALIDATION_RESULT% equ 0 (
    echo [%time%] Index is already in good condition!
    echo [%time%] Index is already in good condition! >> "%LOG_FILE%"
    echo.
    echo Do you still want to continue with the fix process? (y/N):
    set /p "CONTINUE="
    if /i not "!CONTINUE!"=="y" (
        echo [%time%] Process cancelled by user >> "%LOG_FILE%"
        echo Process cancelled. Press any key to exit...
        pause >nul
        exit /b 0
    )
) else (
    echo [%time%] Issues found in index, proceeding with fix...
    echo [%time%] Issues found in index, proceeding with fix... >> "%LOG_FILE%"
)

echo. >> "%LOG_FILE%"

REM ================================================================
REM STEP 2: Backup Creation
REM ================================================================
echo [%time%] STEP 2: Creating backup...
echo [%time%] STEP 2: Creating backup... >> "%LOG_FILE%"

set "BACKUP_DIR=%INDEX_DIR%.backup.%TIMESTAMP%"
xcopy "%INDEX_DIR%" "%BACKUP_DIR%\" /E /I /Q >nul 2>&1
if %errorlevel% equ 0 (
    echo [%time%] Backup created: %BACKUP_DIR%
    echo [%time%] Backup created: %BACKUP_DIR% >> "%LOG_FILE%"
) else (
    echo [%time%] ERROR: Backup creation failed
    echo [%time%] ERROR: Backup creation failed >> "%LOG_FILE%"
    if "%FORCE_NO_BACKUP%"=="1" (
        echo [%time%] --force flag set, proceeding without backup
        echo [%time%] --force flag set, proceeding without backup >> "%LOG_FILE%"
    ) else (
        echo.
        echo Backup is mandatory. Aborting to protect your index.
        echo Re-run with --force to bypass ^(NOT RECOMMENDED^).
        echo [%time%] Process aborted - backup failed and --force not set >> "%LOG_FILE%"
        pause
        exit /b 1
    )
)

echo. >> "%LOG_FILE%"

REM ================================================================
REM STEP 3: Fix Object Boundaries (Dry Run)
REM ================================================================
echo [%time%] STEP 3: Checking object boundaries (dry run)...
echo [%time%] STEP 3: Checking object boundaries (dry run)... >> "%LOG_FILE%"
echo. >> "%LOG_FILE%"

python "%SCRIPT_DIR%fix_object_boundaries.py" --index "%INDEX_DIR%" --dry-run >> "%LOG_FILE%" 2>&1
set "DRY_RUN_RESULT=%errorlevel%"

if %DRY_RUN_RESULT% neq 0 (
    echo [%time%] ERROR: Object boundaries dry run failed
    echo [%time%] ERROR: Object boundaries dry run failed >> "%LOG_FILE%"
    goto :error_exit
)

echo. >> "%LOG_FILE%"

REM ================================================================
REM STEP 4: Fix Object Boundaries (Actual)
REM ================================================================
echo [%time%] STEP 4: Fixing object boundaries...
echo [%time%] STEP 4: Fixing object boundaries... >> "%LOG_FILE%"
echo. >> "%LOG_FILE%"

python "%SCRIPT_DIR%fix_object_boundaries.py" --index "%INDEX_DIR%" >> "%LOG_FILE%" 2>&1
set "FIX_BOUNDARIES_RESULT=%errorlevel%"

if %FIX_BOUNDARIES_RESULT% neq 0 (
    echo [%time%] ERROR: Object boundaries fix failed
    echo [%time%] ERROR: Object boundaries fix failed >> "%LOG_FILE%"
    goto :error_exit
) else (
    echo [%time%] Object boundaries fixed successfully
    echo [%time%] Object boundaries fixed successfully >> "%LOG_FILE%"
)

echo. >> "%LOG_FILE%"

REM ================================================================
REM STEP 5: Migration Drive Info (Dry Run)
REM ================================================================
echo [%time%] STEP 5: Checking drive info migration (dry run)...
echo [%time%] STEP 5: Checking drive info migration (dry run)... >> "%LOG_FILE%"
echo. >> "%LOG_FILE%"

python "%SCRIPT_DIR%migrate_drive_info.py" --index "%INDEX_DIR%" --dry-run >> "%LOG_FILE%" 2>&1
set "MIGRATE_DRY_RESULT=%errorlevel%"

if %MIGRATE_DRY_RESULT% neq 0 (
    echo [%time%] ERROR: Drive migration dry run failed
    echo [%time%] ERROR: Drive migration dry run failed >> "%LOG_FILE%"
    goto :error_exit
)

echo. >> "%LOG_FILE%"

REM ================================================================
REM STEP 6: Migration Drive Info (Actual)
REM ================================================================
echo [%time%] STEP 6: Migrating drive info...
echo [%time%] STEP 6: Migrating drive info... >> "%LOG_FILE%"
echo. >> "%LOG_FILE%"

python "%SCRIPT_DIR%migrate_drive_info.py" --index "%INDEX_DIR%" >> "%LOG_FILE%" 2>&1
set "MIGRATE_RESULT=%errorlevel%"

if %MIGRATE_RESULT% neq 0 (
    echo [%time%] ERROR: Drive migration failed
    echo [%time%] ERROR: Drive migration failed >> "%LOG_FILE%"
    goto :error_exit
) else (
    echo [%time%] Drive info migration completed successfully
    echo [%time%] Drive info migration completed successfully >> "%LOG_FILE%"
)

echo. >> "%LOG_FILE%"

REM ================================================================
REM STEP 7: Final Validation
REM ================================================================
echo [%time%] STEP 7: Final validation...
echo [%time%] STEP 7: Final validation... >> "%LOG_FILE%"
echo. >> "%LOG_FILE%"

python "%SCRIPT_DIR%validate_index.py" --index "%INDEX_DIR%" >> "%LOG_FILE%" 2>&1
set "FINAL_VALIDATION_RESULT=%errorlevel%"

echo. >> "%LOG_FILE%"

REM ================================================================
REM STEP 8: Results Summary
REM ================================================================
echo [%time%] STEP 8: Summary of results...
echo [%time%] STEP 8: Summary of results... >> "%LOG_FILE%"
echo. >> "%LOG_FILE%"

echo ================================================================ >> "%LOG_FILE%"
echo PROCESS SUMMARY >> "%LOG_FILE%"
echo ================================================================ >> "%LOG_FILE%"
echo Initial validation: !VALIDATION_RESULT! >> "%LOG_FILE%"
echo Object boundaries fix: !FIX_BOUNDARIES_RESULT! >> "%LOG_FILE%"
echo Drive info migration: !MIGRATE_RESULT! >> "%LOG_FILE%"
echo Final validation: !FINAL_VALIDATION_RESULT! >> "%LOG_FILE%"
echo ================================================================ >> "%LOG_FILE%"

if %FINAL_VALIDATION_RESULT% equ 0 (
    echo [%time%] SUCCESS: Index fix completed successfully!
    echo [%time%] SUCCESS: Index fix completed successfully! >> "%LOG_FILE%"
    echo.
    echo Your index is now ready to use with the updated app.py
    echo Backup is available at: %BACKUP_DIR%
    echo.
    echo [%time%] PROCESS COMPLETED SUCCESSFULLY >> "%LOG_FILE%"
) else (
    echo [%time%] WARNING: Index still has issues after fix
    echo [%time%] WARNING: Index still has issues after fix >> "%LOG_FILE%"
    echo.
    echo The index may still have some issues. Check the log for details.
    echo You may need to re-index completely for best results.
    echo Backup is available at: %BACKUP_DIR%
    echo.
    echo [%time%] PROCESS COMPLETED WITH WARNINGS >> "%LOG_FILE%"
)

echo. >> "%LOG_FILE%"
echo Completed at: %date% %time% >> "%LOG_FILE%"
echo ================================================================ >> "%LOG_FILE%"

echo.
echo Full log saved to: %LOG_FILE%
echo Press any key to exit...
pause >nul
exit /b 0

REM ================================================================
REM ERROR HANDLING
REM ================================================================
:error_exit
echo. >> "%LOG_FILE%"
echo [%time%] CRITICAL ERROR: Process terminated >> "%LOG_FILE%"
echo. >> "%LOG_FILE%"
echo ================================================================ >> "%LOG_FILE%"
echo ERROR SUMMARY >> "%LOG_FILE%"
echo ================================================================ >> "%LOG_FILE%"
echo The fix process encountered a critical error. >> "%LOG_FILE%"
echo Your original index should be intact. >> "%LOG_FILE%"
if exist "%BACKUP_DIR%" (
    echo Backup is available at: %BACKUP_DIR% >> "%LOG_FILE%"
)
echo Check the log above for specific error details. >> "%LOG_FILE%"
echo ================================================================ >> "%LOG_FILE%"

echo.
echo [ERROR] Process failed! Check %LOG_FILE% for details.
if exist "%BACKUP_DIR%" (
    echo Backup is available at: %BACKUP_DIR%
)
echo.
echo Press any key to exit...
pause >nul
exit /b 1