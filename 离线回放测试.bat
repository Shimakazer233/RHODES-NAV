@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONPATH=%~dp0src
python -m unittest discover -s tests -v
echo.
python -m ets2_greenlight --mode replay --input samples\synthetic_ab_demo.jsonl
pause
