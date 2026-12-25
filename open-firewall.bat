@echo off
net session >nul 2>&1
if errorlevel 1 (
  echo Right-click this file and choose "Run as administrator".
  pause
  exit /b 1
)
netsh advfirewall firewall delete rule name="Rift Live bridge" >nul 2>&1
netsh advfirewall firewall add rule name="Rift Live bridge" dir=in action=allow protocol=TCP localport=8080 profile=private,public
echo.
echo Firewall rule added for port 8080 on private networks.
pause
