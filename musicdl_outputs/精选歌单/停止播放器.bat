@echo off
setlocal
if not defined PORT set "PORT=8765"
powershell -NoProfile -Command "$c = Get-NetTCPConnection -LocalPort %PORT% -State Listen -ErrorAction SilentlyContinue; if ($c) { $c | Select-Object -ExpandProperty OwningProcess -Unique | ForEach-Object { Stop-Process -Id $_ -Force }; Write-Host 'Player stopped.' } else { Write-Host 'Player is not running.' }"
ping -n 2 127.0.0.1 >nul
