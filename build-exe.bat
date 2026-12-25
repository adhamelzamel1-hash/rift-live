@echo off
cd /d "%~dp0"
echo Building RiftLive.exe ...
python -m PyInstaller --noconfirm --clean --onefile --console --name RiftLive ^
  --icon "%~dp0icon\riftlive.ico" ^
  --add-data "%~dp0web;web" ^
  --distpath dist --workpath build\pyi --specpath build "%~dp0bridge.py"
if errorlevel 1 goto fail
move /y "dist\RiftLive.exe" "RiftLive.exe" >nul
if errorlevel 1 (
  echo Could not replace RiftLive.exe - close the running bridge window first.
  pause
  exit /b 1
)
rmdir /s /q dist
echo Done: RiftLive.exe
pause
exit /b 0
:fail
echo Build failed.
pause
exit /b 1
