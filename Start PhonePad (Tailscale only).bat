@echo off
title PhonePad (Tailscale only)
cd /d "%~dp0"
where python >nul 2>nul
if %errorlevel%==0 (
    python server.py --tailscale
) else (
    py -3 server.py --tailscale
)
pause
