@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================
echo   Find the database of the local system
echo   (read only - nothing is changed)
echo ============================================
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0detect_database.ps1"
echo.
echo The result was saved to: %~dp0detect_result.txt
echo Send this file (or a photo of this window) to the person setting up Marsad.
pause
