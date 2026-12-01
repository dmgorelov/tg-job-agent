@echo off
cd /d "%~dp0"
taskkill /F /IM pythonw.exe /T >nul 2>&1
taskkill /F /IM python.exe /T >nul 2>&1
timeout /t 1 /nobreak >nul
del /f /q "data\*.db-wal" "data\*.db-shm" >nul 2>&1
echo [OK] AI Job Agent stopped.
pause
