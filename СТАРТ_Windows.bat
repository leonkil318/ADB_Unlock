@echo off
cd /d "%~dp0"
mode con: cols=120 lines=42 >nul 2>&1

echo ===================================================
echo   Starting Geely Unlock Master v4.0...
echo ===================================================
echo.

title Geely Unlock Master v4.0

if exist "core\geely_unlock.exe" (
    start "Geely Unlock Master v4.0" "core\geely_unlock.exe"
    exit /b 0
)

where python >nul 2>&1
if not errorlevel 1 (
    start "Geely Unlock Master v4.0" python "core\main.py"
    exit /b 0
)

where py >nul 2>&1
if not errorlevel 1 (
    start "Geely Unlock Master v4.0" py "core\main.py"
    exit /b 0
)

echo ERROR: Neither core\geely_unlock.exe nor Python was found.
pause
exit /b 1
