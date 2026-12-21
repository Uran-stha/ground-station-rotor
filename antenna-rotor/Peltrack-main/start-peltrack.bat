@echo off
rem Usage: start-peltrack.bat COM3 [baud]
cd /d "%~dp0"
if "%~1"=="" (
  echo Usage: start-peltrack.bat COM3 [baud]
  echo Available COM ports:
  powershell -NoProfile -Command "[System.IO.Ports.SerialPort]::GetPortNames()"
  pause
  exit /b 1
)
set BAUD=%~2
if "%BAUD%"=="" set BAUD=2400
echo Starting Peltrack on %~1 at %BAUD% baud. Open http://localhost:5000
venv\Scripts\python.exe peltrack.py --port %~1 --baud %BAUD%
pause
