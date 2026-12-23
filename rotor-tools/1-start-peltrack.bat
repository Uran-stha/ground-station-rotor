@echo off
rem Starts Peltrack (the Pelco-D driver + rotctld-style server on localhost:4533 or the next free port).
rem Usage: 1-start-peltrack.bat [COMx]   (no COM given = auto-find the CH340 adapter)
call "%~dp0_env.bat"
set "PORT=%~1"
if "%PORT%"=="" for /f "usebackq delims=" %%P in (`powershell -NoProfile -Command "$m = Get-CimInstance Win32_PnPEntity | Where-Object { $_.Name -match 'CH340.*\((COM\d+)\)' } | Select-Object -First 1; if ($m) { [regex]::Match($m.Name,'COM\d+').Value }"`) do set "PORT=%%P"
if "%PORT%"=="" (
  echo Adapter not found. Plug in the USB-RS485 adapter, or give the port: 1-start-peltrack.bat COM3
  pause
  exit /b 1
)
echo Using %PORT%. Keep this window open while you use the rotor.
rem Peltrack itself parks the antenna (station.json park_rotor_az / park_el) when the rotor answers: at start and after a rotor power off/on.
call "%PELTRACK%\start-peltrack.bat" %PORT%
