@echo off
setlocal
set "PLAYER_DIR=%~dp0"
if not defined PORT set "PORT=8765"

rem Already running: just open the page.
powershell -NoProfile -Command "if (Get-NetTCPConnection -LocalPort %PORT% -State Listen -ErrorAction SilentlyContinue) { exit 0 } else { exit 1 }" >nul 2>nul
if not errorlevel 1 (
  start "" "http://127.0.0.1:%PORT%/player.html"
  exit /b 0
)

rem Find pythonw: project venv -> local Python 3.11 -> PATH.
set "PYTHONW=%PLAYER_DIR%..\..\.venv\Scripts\pythonw.exe"
if not exist "%PYTHONW%" set "PYTHONW=%LOCALAPPDATA%\Programs\Python\Python311\pythonw.exe"
if exist "%PYTHONW%" goto :launch
for /f "delims=" %%i in ('where pythonw 2^>nul') do (
  set "PYTHONW=%%i"
  goto :launch
)
goto :nopython

:launch
rem Run in background without a console window.
start "" "%PYTHONW%" "%PLAYER_DIR%player_server.py" --port %PORT% --open
exit /b 0

:nopython
echo Python 3 was not found. Install Python 3 first, then run this file again.
pause
exit /b 1
