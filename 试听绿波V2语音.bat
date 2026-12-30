@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONPATH=%~dp0src
echo === 试听 RHODES NAV 绿波 V2 三条动作语音 (HachiMic kimi 预设) ===
python -m ets2_greenlight --mode test-audio --event greenwave_v2_all
pause
