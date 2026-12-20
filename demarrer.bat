@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Premiere utilisation : installation...
    powershell -NoProfile -ExecutionPolicy Bypass -File ".\installer.ps1"
    if errorlevel 1 (
        echo.
        echo L'installation a echoue. Lis le message ci-dessus.
        pause
        exit /b 1
    )
)

".venv\Scripts\python.exe" main.py %*
if errorlevel 1 pause
endlocal
