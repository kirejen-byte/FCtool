@echo off
title FCToolPilot - Fleet Member Client
cd /d "%~dp0"
set "FCPY=%LocalAppData%\Programs\Python\Python312\python.exe"
if not exist "%FCPY%" set "FCPY=%LocalAppData%\Programs\Python\Python313\python.exe"
if not exist "%FCPY%" set "FCPY=python"
"%FCPY%" pilot_gui.py
if errorlevel 1 (
    echo.
    echo FCToolPilot exited with an error. Press any key to close.
    pause >nul
)
