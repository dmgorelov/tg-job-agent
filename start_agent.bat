@echo off
cd /d "%~dp0"
if not exist ".env" exit /b 1
if not exist "venv\Scripts\pythonw.exe" exit /b 1
timeout /t 25 /nobreak >nul
start "" "%~dp0venv\Scripts\pythonw.exe" "%~dp0agent.py" 2>> "data\startup_error.log"
