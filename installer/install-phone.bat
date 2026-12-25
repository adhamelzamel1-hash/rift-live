@echo off
rem Installs RiftLive.apk on the phone connected over USB (adb).
rem Exit codes: 0 installed, 1 no phone, 2 not allowed yet, 3 offline,
rem             4 install failed, 5 adb missing.
setlocal EnableExtensions
cd /d "%~dp0"
set "QUIET="
if /i "%~1"=="/quiet" set "QUIET=1"

if not exist "adb\adb.exe" (
  if not defined QUIET (
    echo The USB tool is missing from this folder ^(adb\adb.exe^).
    pause
  )
  exit /b 5
)

set "SERIAL="
set "UNAUTH="
set "OFFLINE="
for /f "skip=1 tokens=1,2" %%a in ('adb\adb.exe devices 2^>nul') do (
  if "%%b"=="device" if not defined SERIAL set "SERIAL=%%a"
  if "%%b"=="unauthorized" set "UNAUTH=%%a"
  if "%%b"=="offline" set "OFFLINE=%%a"
)

if defined SERIAL goto install

adb\adb.exe kill-server >nul 2>&1
if defined UNAUTH (
  if not defined QUIET (
    echo Your phone is connected but not allowed yet.
    echo Unlock the phone -^> tap "Allow" on the USB debugging prompt -^> run this again.
    pause
  )
  exit /b 2
)
if defined OFFLINE (
  if not defined QUIET (
    echo The phone is connected but offline.
    echo Unplug and plug the USB cable again, then run this again.
    pause
  )
  exit /b 3
)
if not defined QUIET (
  echo No phone detected over USB.
  echo 1. On the phone: Settings -^> About phone -^> tap "Build number" 7 times.
  echo 2. Turn on "USB debugging" in Developer options.
  echo 3. Connect the phone with a USB data cable, unlock it, and tap "Allow".
  echo 4. Run this again.
  pause
)
exit /b 1

:install
if not defined QUIET echo Installing Rift Live on phone %SERIAL% ...
adb\adb.exe -s %SERIAL% install -r "RiftLive.apk" > "%TEMP%\riftlive_adb_install.log" 2>&1
if errorlevel 1 goto installfail
adb\adb.exe -s %SERIAL% reverse tcp:8080 tcp:8080 >nul 2>&1
adb\adb.exe -s %SERIAL% shell am start -n org.adham.riftlive/.MainActivity >nul 2>&1
if not defined QUIET (
  echo Rift Live is installed on phone %SERIAL% and the app is now open on it.
  pause
)
exit /b 0

:installfail
adb\adb.exe kill-server >nul 2>&1
if not defined QUIET (
  echo Installing on the phone failed. The phone said:
  type "%TEMP%\riftlive_adb_install.log"
  pause
)
exit /b 4
