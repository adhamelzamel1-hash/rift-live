@echo off
cd /d "%~dp0"
title Rift Live bridge
if exist "RiftLive.exe" (
  "RiftLive.exe" %*
) else (
  python bridge.py %*
)
echo.
echo Bridge stopped.
pause
