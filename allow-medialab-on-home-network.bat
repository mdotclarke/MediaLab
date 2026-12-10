@echo off
REM MediaLab: let phones, tablets and the TV on your HOME network reach MediaLab (port 8000).
REM Adds one Windows Firewall rule, for Private (home) networks only. Public Wi-Fi stays closed.
REM To undo:  netsh advfirewall firewall delete rule name="MediaLab (home network)"

net session >nul 2>&1
if %errorlevel% neq 0 (
  echo Asking Windows for permission to add the firewall rule...
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
  exit /b
)

netsh advfirewall firewall delete rule name="MediaLab (home network)" >nul 2>&1
netsh advfirewall firewall add rule name="MediaLab (home network)" dir=in action=allow protocol=TCP localport=8000 profile=private
if %errorlevel% neq 0 (
  echo Could not add the rule.
) else (
  echo Done. Phones and the TV on your home network can now reach MediaLab.
  echo If they still can't, make sure Windows calls your Wi-Fi a Private network:
  echo Settings ^> Network ^& internet ^> Wi-Fi ^> your network ^> Private network.
)
pause
