@echo off
cd /d "%~dp0"

if not exist ".env" (
    echo [ERROR] File .env not found!
    pause
    exit /b 1
)

set "PY_BIN=%~dp0venv\Scripts\pythonw.exe"
if not exist "%PY_BIN%" set "PY_BIN=%~dp0venv\Scripts\python.exe"
if not exist "%PY_BIN%" (
    echo [ERROR] Virtual environment venv not found in %~dp0venv
    pause
    exit /b 1
)

taskkill /F /IM pythonw.exe /T >nul 2>&1
timeout /t 1 /nobreak >nul
del /f /q "data\*.db-wal" "data\*.db-shm" "data\startup_error.log" >nul 2>&1

start "" /B cmd /c ""%PY_BIN%" "%~dp0agent.py" > "data\startup_error.log" 2>&1"
timeout /t 3 /nobreak >nul

tasklist /FI "IMAGENAME eq pythonw.exe" 2>nul | find /I "pythonw.exe" >nul
if errorlevel 1 (
    tasklist /FI "IMAGENAME eq python.exe" 2>nul | find /I "python.exe" >nul
    if errorlevel 1 (
        echo.
        echo [ERROR] Agent failed to start! Log from data\startup_error.log:
        echo ------------------------------------------------------------
        if exist "data\startup_error.log" type "data\startup_error.log"
        echo ------------------------------------------------------------
        pause
        exit /b 1
    )
)

echo.
echo [OK] AI Job Agent successfully started in background!
echo Press any key to close this window...
pause >nul
