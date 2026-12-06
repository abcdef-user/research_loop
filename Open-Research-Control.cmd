@echo off
setlocal
if "%~1"=="" (
    python -B "%~dp0research-control\control.py" open --workspace "%~dp0." --all-workspaces --browser
) else (
    python -B "%~dp0research-control\control.py" open --workspace "%~f1" --browser
)
if errorlevel 1 (
    pause
    exit /b 1
)
