@echo off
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

if not exist "%KIT_ROOT%\scripts\BridgeTrayApp.ps1" (
    echo [ERROR] Missing %KIT_ROOT%\scripts\BridgeTrayApp.ps1.
    pause
    exit /b 1
)

start "" powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%KIT_ROOT%\scripts\BridgeTrayApp.ps1" %*
exit /b 0
