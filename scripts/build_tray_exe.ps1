<#
.SYNOPSIS
    Build the standalone single-file Windows System Tray executable (dist\DevArchitectBridgeTray.exe).
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\build_tray_exe.ps1
    powershell -ExecutionPolicy Bypass -File .\scripts\build_tray_exe.ps1 -SkipInstall
#>
[CmdletBinding()]
param(
    [switch]$SkipInstall
)

$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$kitRoot = Split-Path -Parent $scriptDir
$venvPy = Join-Path $kitRoot ".venv\Scripts\python.exe"

if (-not (Test-Path -LiteralPath $venvPy)) {
    throw "Virtualenv Python not found at $venvPy. Run scripts\setup.ps1 first."
}

Push-Location -LiteralPath $kitRoot
try {
    $hasPyInstaller = & $venvPy -c "import importlib.util; print('1' if importlib.util.find_spec('PyInstaller') else '0')"
    if ($LASTEXITCODE -ne 0 -or ($hasPyInstaller | Out-String).Trim() -ne "1") {
        if ($SkipInstall) {
            throw "PyInstaller is not installed in .venv and -SkipInstall was specified."
        }
        Write-Host "[INFO] Installing pyinstaller>=6.0.0 into .venv..." -ForegroundColor Cyan
        & $venvPy -m pip install "pyinstaller>=6.0.0"
        if ($LASTEXITCODE -ne 0) {
            throw "Failed to install pyinstaller>=6.0.0 (exit code $LASTEXITCODE)."
        }
    }

    Write-Host "[INFO] Building dist\DevArchitectBridgeTray.exe..." -ForegroundColor Cyan
    # PyInstaller writes progress INFO lines to stderr; relax ErrorActionPreference during native execution.
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $venvPy -m PyInstaller `
            --noconfirm `
            --onefile `
            --noconsole `
            --clean `
            --name DevArchitectBridgeTray `
            --paths src `
            --add-data "scripts\BridgeTrayApp.ps1;scripts" `
            --add-data "scripts\register_dak_protocol.ps1;scripts" `
            --hidden-import dev_architect_kit.tray_state `
            --hidden-import dev_architect_kit.dispatch_click `
            --hidden-import dev_architect_kit.watcher `
            --hidden-import dev_architect_kit.workspace `
            --hidden-import dev_architect_kit.config `
            src\dev_architect_kit\tray_exe_entry.py
        $buildExit = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEap
    }

    if ($buildExit -ne 0) {
        throw "PyInstaller build failed (exit code $buildExit)."
    }

    $exePath = Join-Path $kitRoot "dist\DevArchitectBridgeTray.exe"
    if (-not (Test-Path -LiteralPath $exePath)) {
        throw "Expected build output missing: $exePath"
    }

    $info = Get-Item -LiteralPath $exePath
    $sizeMb = [Math]::Round($info.Length / 1MB, 2)
    Write-Host "[OK] Built standalone tray executable: $exePath ($sizeMb MB, $($info.Length) bytes)" -ForegroundColor Green
} finally {
    Pop-Location
}
