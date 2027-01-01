@echo off
chcp 65001 >nul
title dev-architect-kit Bridge Watcher

set "KIT_ROOT="
if defined DEV_ARCHITECT_KIT_ROOT (
    if exist "%DEV_ARCHITECT_KIT_ROOT%\.venv\Scripts\python.exe" (
        set "KIT_ROOT=%DEV_ARCHITECT_KIT_ROOT%"
    )
)

if not defined KIT_ROOT (
    for %%I in ("%~dp0..") do (
        if exist "%%~fI\.venv\Scripts\python.exe" (
            set "KIT_ROOT=%%~fI"
        )
    )
)

if not defined KIT_ROOT (
    echo [ERROR] Could not locate dev-architect-kit root with .venv\Scripts\python.exe.
    echo Set DEV_ARCHITECT_KIT_ROOT or run scripts\setup.ps1 first.
    pause
    exit /b 1
)

set "VENV_PY=%KIT_ROOT%\.venv\Scripts\python.exe"
set "PYTHONUTF8=1"

cd /d "%KIT_ROOT%"
echo [dev-architect-kit] Bridge Watcher running (interval=2s)...
echo Close this window or press Ctrl+C to stop.
echo.
"%VENV_PY%" -m dev_architect_kit.watcher --interval 2 %*

if errorlevel 1 (
    echo.
    echo [ERROR] Watcher exited with code %errorlevel%.
    pause
)
