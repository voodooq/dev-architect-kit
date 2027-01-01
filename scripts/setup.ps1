<#
.SYNOPSIS
    Initialize the dev-architect-kit virtualenv, install lightweight deps, run pytest, and inspect Antigravity config paths.
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1
#>
[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$kitRoot = Split-Path -Parent $scriptDir
Set-Location -LiteralPath $kitRoot

Write-Host "=== 1. Check Python 3.10+ ===" -ForegroundColor Cyan
$pythonCmd = $null
if (Get-Command py -ErrorAction SilentlyContinue) {
    $ver = & py -3 -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')" 2>$null
    if ($LASTEXITCODE -eq 0 -and ([version]$ver -ge [version]"3.10")) {
        $pythonCmd = @("py", "-3")
    }
}
if (-not $pythonCmd -and (Get-Command python -ErrorAction SilentlyContinue)) {
    $ver = & python -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')" 2>$null
    if ($LASTEXITCODE -eq 0 -and ([version]$ver -ge [version]"3.10")) {
        $pythonCmd = @("python")
    }
}
if (-not $pythonCmd) {
    throw "Python 3.10+ was not found. Please install Python 3.10 or newer first."
}
Write-Host "[OK] Using Python ($ver): $($pythonCmd -join ' ')" -ForegroundColor Green

Write-Host ""
Write-Host "=== 2. Create .venv and install lightweight deps (mcp / pydantic / pytest) ===" -ForegroundColor Cyan
$venvDir = Join-Path $kitRoot ".venv"
if (-not (Test-Path -LiteralPath $venvDir)) {
    if ($pythonCmd.Count -eq 2) {
        & $pythonCmd[0] $pythonCmd[1] -m venv $venvDir
    } else {
        & $pythonCmd[0] -m venv $venvDir
    }
}
$venvPy = Join-Path $venvDir "Scripts\python.exe"
& $venvPy -m pip install --upgrade pip
& $venvPy -m pip install -e ".[dev]"

$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$envExample = Join-Path $kitRoot ".env.example"
$defaultEnvContent = @(
    "ALLOWED_WORKSPACE_ROOTS=C:\path\to\your-workspace"
    "MAX_REVIEW_ROUNDS=3"
    "MAX_DIFF_CHARS=50000"
    "DEV_ARCHITECT_REVIEW_MODE=strict"
) -join "`r`n"
if (-not (Test-Path -LiteralPath $envExample)) {
    [System.IO.File]::WriteAllText($envExample, $defaultEnvContent + "`r`n", $utf8NoBom)
    Write-Host "[OK] Created .env.example" -ForegroundColor Green
}
$envFile = Join-Path $kitRoot ".env"
if (-not (Test-Path -LiteralPath $envFile)) {
    Copy-Item -LiteralPath $envExample -Destination $envFile
    Write-Host "[OK] Created .env (please edit ALLOWED_WORKSPACE_ROOTS to your workspace)" -ForegroundColor Yellow
}

Write-Host ""
Write-Host "=== 3. Run pytest ===" -ForegroundColor Cyan
& $venvPy -m pytest -v

Write-Host ""
Write-Host "=== 4. Read-only probe of Antigravity config paths ===" -ForegroundColor Cyan
$candidates = @(
    (Join-Path $env:USERPROFILE ".gemini\config\mcp_config.json"),
    (Join-Path $env:USERPROFILE ".gemini\config\skills\arch-loop\SKILL.md"),
    (Join-Path $env:USERPROFILE ".gemini\antigravity\mcp_config.json"),
    (Join-Path $env:USERPROFILE ".gemini\antigravity-ide\mcp_config.json")
)
foreach ($p in $candidates) {
    $exists = Test-Path -LiteralPath $p
    $tag = if ($exists) { "[FOUND]" } else { "[MISS ]" }
    $color = if ($exists) { "Green" } else { "DarkGray" }
    Write-Host "$tag $p" -ForegroundColor $color
}

Write-Host ""
Write-Host "Done! Merge templates\antigravity_mcp_snippet.json into your global mcp_config.json," -ForegroundColor Green
Write-Host "and copy templates\arch-loop.md to %USERPROFILE%\.gemini\config\skills\arch-loop\SKILL.md (with name: arch-loop)." -ForegroundColor Green
