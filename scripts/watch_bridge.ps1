<#
.SYNOPSIS
    Start the dev-architect-kit zero-dependency File Bridge desktop popup watcher.
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\watch_bridge.ps1
    powershell -ExecutionPolicy Bypass -File .\scripts\watch_bridge.ps1 -Interval 2 -Background
    powershell -ExecutionPolicy Bypass -File .\scripts\watch_bridge.ps1 -RepoPath C:\path\to\your-project
    powershell -ExecutionPolicy Bypass -File .\scripts\watch_bridge.ps1 -RepoSlug my-repo-12345678 -NoPopup
#>
[CmdletBinding()]
param(
    [double]$Interval = 2.0,
    [string]$RepoPath = "",
    [string]$RepoSlug = "",
    [switch]$Background,
    [switch]$NoPopup
)

$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$kitRoot = Split-Path -Parent $scriptDir
$venvPy = Join-Path $kitRoot ".venv\Scripts\python.exe"

if (-not (Test-Path -LiteralPath $venvPy)) {
    throw "Virtualenv Python not found at $venvPy. Run scripts\setup.ps1 first."
}

$pyArgs = @("-m", "dev_architect_kit.watcher", "--interval", "$Interval")
if ($RepoPath -and $RepoPath.Trim()) {
    $pyArgs += @("--repo-path", "`"$($RepoPath.Trim())`"")
}
if ($RepoSlug -and $RepoSlug.Trim()) {
    $pyArgs += @("--repo-slug", $RepoSlug.Trim())
}
if ($NoPopup) {
    $pyArgs += "--no-popup"
}

if ($Background) {
    $proc = Start-Process -FilePath $venvPy -ArgumentList $pyArgs -WorkingDirectory $kitRoot -WindowStyle Hidden -PassThru
    Write-Host "[OK] File Bridge watcher started in background (PID=$($proc.Id))" -ForegroundColor Green
} else {
    $directArgs = @("-m", "dev_architect_kit.watcher", "--interval", "$Interval")
    if ($RepoPath -and $RepoPath.Trim()) {
        $directArgs += @("--repo-path", $RepoPath.Trim())
    }
    if ($RepoSlug -and $RepoSlug.Trim()) {
        $directArgs += @("--repo-slug", $RepoSlug.Trim())
    }
    if ($NoPopup) {
        $directArgs += "--no-popup"
    }
    Push-Location -LiteralPath $kitRoot
    try {
        & $venvPy @directArgs
    } finally {
        Pop-Location
    }
}
