<#
.SYNOPSIS
    Register or unregister the user-scoped dak:// protocol handler (HKCU, no admin required).
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\register_dak_protocol.ps1
    powershell -ExecutionPolicy Bypass -File .\scripts\register_dak_protocol.ps1 -Unregister
#>
[CmdletBinding()]
param(
    [switch]$Unregister
)

$ErrorActionPreference = "Stop"

$regRoot = "HKCU:\Software\Classes\dak"

if ($Unregister) {
    if (Test-Path -LiteralPath $regRoot) {
        Remove-Item -LiteralPath $regRoot -Recurse -Force
        Write-Host "[OK] Unregistered protocol handler: $regRoot" -ForegroundColor Green
    } else {
        Write-Host "[SKIP] Protocol handler not registered: $regRoot" -ForegroundColor Yellow
    }
    exit 0
}

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$kitRoot = Split-Path -Parent $scriptDir
$pythonw = Join-Path $kitRoot ".venv\Scripts\pythonw.exe"
$python = Join-Path $kitRoot ".venv\Scripts\python.exe"

if (Test-Path -LiteralPath $pythonw) {
    $runner = $pythonw
} elseif (Test-Path -LiteralPath $python) {
    $runner = $python
} else {
    throw "Virtualenv Python not found in $kitRoot\.venv\Scripts\. Run scripts\setup.ps1 first."
}

$cmdKey = Join-Path $regRoot "shell\open\command"
New-Item -Path $cmdKey -Force | Out-Null
Set-Item -LiteralPath $regRoot -Value "URL:dev-architect-kit Protocol"
New-ItemProperty -LiteralPath $regRoot -Name "URL Protocol" -Value "" -PropertyType String -Force | Out-Null

$openCommand = "`"$runner`" -m dev_architect_kit.dispatch_click `"%1`""
Set-Item -LiteralPath $cmdKey -Value $openCommand

Write-Host "[OK] Registered HKCU protocol handler: dak://" -ForegroundColor Green
Write-Host "     Command: $openCommand" -ForegroundColor Cyan
