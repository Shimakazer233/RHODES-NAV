@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONPATH=%~dp0src
python -m ets2_greenlight --mode selfcheck
echo.
python -m ets2_greenlight --mode test-audio
pause
