@echo off
rem Build ban cai dat (dist\ImageFinder-Setup-x.y.z.exe). Khong can quyen Admin.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0packaging\build_windows.ps1" %*
pause
