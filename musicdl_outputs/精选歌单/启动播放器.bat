@echo off
setlocal
set "PLAYER_DIR=%~dp0"
if not defined PORT set "PORT=8765"

rem If the player is already running, just open the page.
powershell -NoProfile -Command "if (Get-NetTCPConnection -LocalPort %PORT% -State Listen -ErrorAction SilentlyContinue) { exit 0 } else { exit 1 }" >nul 2>nul
if not errorlevel 1 (
  start "" "http://127.0.0.1:%PORT%/player.html"
  exit /b 0
)

rem Try project venv, then local Python 3.11, then python on PATH.
set "PYTHON=%PLAYER_DIR%..\..\.venv\Scripts\python.exe"
if not exist "%PYTHON%" set "PYTHON=%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
if not exist "%PYTHON%" set "PYTHON="

if defined PYTHON (
  "%PYTHON%" "%PLAYER_DIR%player_server.py" --port %PORT% --open
  exit /b %errorlevel%
)

where python >nul 2>nul
if not errorlevel 1 (
  python "%PLAYER_DIR%player_server.py" --port %PORT% --open
  exit /b %errorlevel%
)

echo Python 3 not found. Please install Python 3 first, then run this file again.
pause
exit /b 1
