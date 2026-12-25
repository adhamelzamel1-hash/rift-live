@echo off
setlocal
cd /d "%~dp0"
set ISCC=%LOCALAPPDATA%\Programs\Inno\ISCC.exe
if not exist "%ISCC%" set ISCC=%ProgramFiles(x86)%\Inno Setup 7\ISCC.exe
if not exist "%ISCC%" set ISCC=%ProgramFiles%\Inno Setup 7\ISCC.exe
if not exist "%ISCC%" (
  echo Inno Setup 7 not found. Free download: https://jrsoftware.org/isdl.php
  pause
  exit /b 1
)
"%ISCC%" "%~dp0RiftLive.iss"
if errorlevel 1 (
  echo Installer build failed.
  pause
  exit /b 1
)
echo Done: RiftLive-Setup.exe is in the project root.
pause
