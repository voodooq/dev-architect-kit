<#
.SYNOPSIS
    Initialize the .architect/ guardrails template directory for any project repository.
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\init_repo_architect.ps1 -RepoPath C:\path\to\your-project
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$RepoPath,
    [switch]$Force
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path -LiteralPath $RepoPath -PathType Container)) {
    throw "Target repository directory does not exist: $RepoPath"
}

$resolvedRepo = (Resolve-Path -LiteralPath $RepoPath).Path
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$kitRoot = Split-Path -Parent $scriptDir
$templateDir = Join-Path $kitRoot "templates"

$archDir = Join-Path $resolvedRepo ".architect"
$inboxDir = Join-Path $archDir "inbox"
$outboxDir = Join-Path $archDir "outbox"

New-Item -ItemType Directory -Path $archDir -Force | Out-Null
New-Item -ItemType Directory -Path $inboxDir -Force | Out-Null
New-Item -ItemType Directory -Path $outboxDir -Force | Out-Null

$guardrailsSrc = Join-Path $templateDir "guardrails.example.md"
$guardrailsDst = Join-Path $archDir "guardrails.md"
if ($Force -or -not (Test-Path -LiteralPath $guardrailsDst)) {
    Copy-Item -LiteralPath $guardrailsSrc -Destination $guardrailsDst -Force
    Write-Host "[OK] Created: $guardrailsDst" -ForegroundColor Green
} else {
    Write-Host "[SKIP] Already exists (use -Force to overwrite): $guardrailsDst" -ForegroundColor Yellow
}

$rulesSrc = Join-Path $templateDir "rules.example.json"
$rulesDst = Join-Path $archDir "rules.json"
if ($Force -or -not (Test-Path -LiteralPath $rulesDst)) {
    Copy-Item -LiteralPath $rulesSrc -Destination $rulesDst -Force
    Write-Host "[OK] Created: $rulesDst" -ForegroundColor Green
} else {
    Write-Host "[SKIP] Already exists (use -Force to overwrite): $rulesDst" -ForegroundColor Yellow
}

Write-Host ""
Write-Host "Tip: add these two lines to your target repo's .gitignore to avoid committing temp handoff packets:" -ForegroundColor Cyan
Write-Host "  .architect/inbox/"
Write-Host "  .architect/outbox/"
