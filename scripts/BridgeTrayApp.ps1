<#
.SYNOPSIS
    Zero-dependency Windows System Tray client for dev-architect-kit (Phase 1).
    Launches tray_state.py --stream in the background and renders live project status and event logs.
#>
[CmdletBinding()]
param(
    [double]$Interval = 2.0,
    [string]$BridgeDir = "",
    [string]$EngineExe = "",
    [switch]$NoPopup
)

$ErrorActionPreference = "Stop"

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

[System.Windows.Forms.Application]::EnableVisualStyles()

$script:mutexName = "Local\DevArchitectKitBridgeTray"
$script:createdNew = $false
$script:mutex = New-Object System.Threading.Mutex($true, $script:mutexName, [ref]$script:createdNew)

if (-not $script:createdNew) {
    [void][System.Windows.Forms.MessageBox]::Show(
        "dev-architect-kit Bridge Tray is already running in the system tray.",
        "dev-architect-kit",
        [System.Windows.Forms.MessageBoxButtons]::OK,
        [System.Windows.Forms.MessageBoxIcon]::Information
    )
    $script:mutex.Dispose()
    exit 0
}

Add-Type @"
using System;
using System.Runtime.InteropServices;

public static class DakTrayIconUtil {
    [DllImport("user32.dll", SetLastError = true)]
    public static extern bool DestroyIcon(IntPtr hIcon);
}

public static class DakTrayIdleUtil {
    [StructLayout(LayoutKind.Sequential)]
    public struct LASTINPUTINFO {
        public uint cbSize;
        public uint dwTime;
    }

    [DllImport("user32.dll")]
    public static extern bool GetLastInputInfo(ref LASTINPUTINFO plii);

    public static double GetIdleSeconds() {
        LASTINPUTINFO info = new LASTINPUTINFO();
        info.cbSize = (uint)Marshal.SizeOf(typeof(LASTINPUTINFO));
        if (!GetLastInputInfo(ref info)) {
            return 0.0;
        }
        uint nowTick = unchecked((uint)Environment.TickCount);
        uint elapsedMs = unchecked(nowTick - info.dwTime);
        return elapsedMs / 1000.0;
    }
}
"@

function New-CircleStatusIcon {
    param(
        [System.Drawing.Color]$FillColor,
        [System.Drawing.Color]$BorderColor
    )
    $bmp = New-Object System.Drawing.Bitmap(16, 16)
    $g = [System.Drawing.Graphics]::FromImage($bmp)
    $g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
    $g.Clear([System.Drawing.Color]::Transparent)
    $brush = New-Object System.Drawing.SolidBrush($FillColor)
    $pen = New-Object System.Drawing.Pen($BorderColor, 1.5)
    $g.FillEllipse($brush, 2, 2, 12, 12)
    $g.DrawEllipse($pen, 2, 2, 12, 12)
    $brush.Dispose()
    $pen.Dispose()
    $g.Dispose()
    $hIcon = $bmp.GetHicon()
    $bmp.Dispose()
    return [pscustomobject]@{
        Icon = [System.Drawing.Icon]::FromHandle($hIcon)
        Handle = $hIcon
    }
}

function Dispose-StatusIcon {
    param([object]$IconObj)
    if ($null -eq $IconObj) { return }
    try { $IconObj.Icon.Dispose() } catch {}
    try { [void][DakTrayIconUtil]::DestroyIcon($IconObj.Handle) } catch {}
}

function Format-RelativeTime {
    param([string]$IsoText, [string]$NowIso)
    if (-not $IsoText) { return "-" }
    try {
        $dt = [DateTimeOffset]::Parse($IsoText, [System.Globalization.CultureInfo]::InvariantCulture)
        $nowDt = if ($NowIso) {
            [DateTimeOffset]::Parse($NowIso, [System.Globalization.CultureInfo]::InvariantCulture)
        } else {
            [DateTimeOffset]::UtcNow
        }
        $span = $nowDt - $dt
        if ($span.TotalSeconds -lt 0) { return "just now" }
        if ($span.TotalMinutes -lt 1) { return "$([int]$span.TotalSeconds)s ago" }
        if ($span.TotalHours -lt 1) { return "$([int]$span.TotalMinutes)m ago" }
        if ($span.TotalDays -lt 1) { return "$([int]$span.TotalHours)h ago" }
        return "$([int]$span.TotalDays)d ago"
    } catch {
        return $IsoText
    }
}

function Append-LogLine {
    param(
        [string]$Timestamp,
        [string]$Level,
        [string]$RepoName,
        [string]$Message
    )
    if ($null -eq $script:logBox -or $script:logBox.IsDisposed) { return }

    $timeText = ""
    try {
        $dt = [DateTimeOffset]::Parse($Timestamp, [System.Globalization.CultureInfo]::InvariantCulture).ToLocalTime()
        $timeText = $dt.ToString("HH:mm:ss")
    } catch {
        $timeText = (Get-Date).ToString("HH:mm:ss")
    }

    $levelUpper = if ($Level) { $Level.ToUpperInvariant() } else { "EVENT" }
    $color = switch ($levelUpper) {
        "CHECK-IN" { [System.Drawing.Color]::DarkGreen }
        "WARN"     { [System.Drawing.Color]::DarkOrange }
        "OFFLINE"  { [System.Drawing.Color]::DimGray }
        "ERROR"    { [System.Drawing.Color]::Firebrick }
        default    { [System.Drawing.Color]::RoyalBlue }
    }

    $prefix = "[$timeText] [$levelUpper]"
    $target = if ($RepoName) { " $RepoName :" } else { "" }
    $line = "$prefix$target $Message`r`n"

    $script:logBox.SelectionStart = $script:logBox.TextLength
    $script:logBox.SelectionLength = 0
    $script:logBox.SelectionColor = $color
    $script:logBox.AppendText($line)
    $script:logBox.SelectionColor = $script:logBox.ForeColor

    if ($script:logBox.Lines.Length -gt 1000) {
        $cut = $script:logBox.GetFirstCharIndexFromLine(200)
        if ($cut -gt 0) {
            $script:logBox.Select(0, $cut)
            $script:logBox.ReadOnly = $false
            $script:logBox.SelectedText = ""
            $script:logBox.ReadOnly = $true
        }
    }
    $script:logBox.SelectionStart = $script:logBox.TextLength
    $script:logBox.ScrollToCaret()
}

function Get-SelectedProject {
    if ($script:listView.SelectedItems.Count -eq 0) { return $null }
    $slug = [string]$script:listView.SelectedItems[0].Tag
    if (-not $slug) { return $null }
    return $script:projectsBySlug[$slug]
}

function Invoke-DispatchAction {
    param(
        [string]$Action,
        [string]$Slug = "",
        [string]$RepoName = "",
        [switch]$CopyOnly,
        [switch]$Manual
    )
    if (-not $Slug) {
        $proj = Get-SelectedProject
        if ($null -eq $proj) { return }
        $Slug = [string]$proj.repo_slug
        $RepoName = [string]$proj.repo_name
    }
    if (-not $Slug) { return }
    if (-not $RepoName) { $RepoName = $Slug }

    $useCopyOnly = ($Action -eq "review") -and ($CopyOnly -or ($null -ne $script:chkSafeReview -and $script:chkSafeReview.Checked))
    $uri = "dak://$Action`?slug=$([System.Uri]::EscapeDataString($Slug))"
    $extraCopyFlag = if ($useCopyOnly) { " --copy-only" } else { "" }
    $bridgeFlag = if ($script:bridgeDir) { " --bridge-dir `"$($script:bridgeDir)`"" } else { "" }

    if ($script:hasEngineExe) {
        $runner = $script:engineExePath
        if ($script:engineIsPython) {
            $cliArgs = "-u -m dev_architect_kit.tray_exe_entry --run-dispatch-click `"$uri`"$bridgeFlag$extraCopyFlag"
        } else {
            $cliArgs = "--run-dispatch-click `"$uri`"$bridgeFlag$extraCopyFlag"
        }
    } else {
        $runner = if (Test-Path -LiteralPath $script:venvPythonW) { $script:venvPythonW } else { $script:venvPython }
        $cliArgs = "-m dev_architect_kit.dispatch_click `"$uri`"$bridgeFlag$extraCopyFlag"
    }

    try {
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = $runner
        $psi.Arguments = $cliArgs
        $psi.WorkingDirectory = $script:engineWorkDir
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        $psi.EnvironmentVariables["PYTHONUTF8"] = "1"
        $psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8"
        if ($script:bridgeDir) {
            $psi.EnvironmentVariables["DEV_ARCHITECT_BRIDGE_DIR"] = $script:bridgeDir
        }
        [void][System.Diagnostics.Process]::Start($psi)
        $suffix = if ($useCopyOnly) { " (copy-only)" } else { "" }
        Append-LogLine -Timestamp "" -Level "EVENT" -RepoName $RepoName -Message "Dispatched $uri$suffix"
    } catch {
        Append-LogLine -Timestamp "" -Level "ERROR" -RepoName $RepoName -Message "Dispatch failed: $($_.Exception.Message)"
    }

    if ($Manual) {
        if ($script:pendingAutoAccepts.ContainsKey($Slug)) {
            $script:pendingAutoAccepts.Remove($Slug)
        }
        Reset-AutoRoundCount -Slug $Slug
        if ($null -ne $script:lblAutoRounds) {
            $script:lblAutoRounds.Text = Format-AutoRoundsLabel -Count 0 -MaxRounds (Get-AutoMaxRounds -Slug $Slug)
        }
    }
}

function Reset-PrimaryButtonStyle {
    param([System.Windows.Forms.Button]$Button)
    $Button.Enabled = $false
    $Button.FlatStyle = [System.Windows.Forms.FlatStyle]::Standard
    $Button.UseVisualStyleBackColor = $true
    $Button.ForeColor = [System.Drawing.SystemColors]::ControlText
    $Button.Font = $script:defaultBtnFont
}

function Set-PrimaryButtonStyle {
    param(
        [System.Windows.Forms.Button]$Button,
        [System.Drawing.Color]$BackColor
    )
    $Button.Enabled = $true
    $Button.FlatStyle = [System.Windows.Forms.FlatStyle]::Flat
    $Button.FlatAppearance.BorderSize = 0
    $Button.UseVisualStyleBackColor = $false
    $Button.BackColor = $BackColor
    $Button.ForeColor = [System.Drawing.Color]::White
    $Button.Font = $script:primaryBtnFont
}

function Select-ListViewRowBySlug {
    param([string]$Slug)
    if ($null -eq $script:listView -or -not $Slug) { return $false }
    foreach ($item in $script:listView.Items) {
        if ([string]$item.Tag -eq $Slug) {
            $script:listView.SelectedItems.Clear()
            $item.Selected = $true
            $item.Focused = $true
            return $true
        }
    }
    return $false
}

function Select-DefaultListViewRow {
    if ($null -eq $script:listView -or $script:listView.Items.Count -eq 0) { return }
    $lockedSlug = Get-LockedReviewSlug
    $actionableStates = @("TASK_READY", "NEEDS_REVISION", "READY_FOR_REVIEW")
    $p1 = $null
    $p2 = $null
    $p3 = $null
    $p4 = $null

    foreach ($item in $script:listView.Items) {
        $slug = [string]$item.Tag
        $proj = $script:projectsBySlug[$slug]
        if ($null -eq $proj) { continue }
        $state = ([string]$proj.bridge_state).Trim().ToUpperInvariant()
        $presence = ([string]$proj.presence).Trim().ToUpperInvariant()
        $isActionable = ($actionableStates -contains $state)
        $isLocked = ($lockedSlug -and $slug -eq $lockedSlug)

        if ($isLocked -and $isActionable -and $null -eq $p1) {
            $p1 = $item
            break
        }
        if ($isActionable -and $null -eq $p2) {
            $p2 = $item
        }
        if ($isLocked -and $null -eq $p3) {
            $p3 = $item
        }
        if ($presence -eq "ONLINE" -and $null -eq $p4) {
            $p4 = $item
        }
    }

    $target = if ($null -ne $p1) {
        $p1
    } elseif ($null -ne $p2) {
        $p2
    } elseif ($null -ne $p3) {
        $p3
    } elseif ($null -ne $p4) {
        $p4
    } else {
        $script:listView.Items[0]
    }

    $script:listView.SelectedItems.Clear()
    $target.Selected = $true
    $target.Focused = $true
}

function Update-ActionButtonsState {
    if ($null -eq $script:btnAccept) { return }
    $proj = Get-SelectedProject
    if ($null -eq $proj) {
        Reset-PrimaryButtonStyle -Button $script:btnAccept
        Reset-PrimaryButtonStyle -Button $script:btnReview
        $script:btnOpenReport.Enabled = $false
        $script:btnOpenFolder.Enabled = $false
        $script:btnToggleOffline.Enabled = $false
        $script:btnToggleOffline.Text = "Toggle Offline"
        return
    }

    $state = ([string]$proj.bridge_state).Trim().ToUpperInvariant()
    if ($state -eq "TASK_READY" -or $state -eq "NEEDS_REVISION") {
        Set-PrimaryButtonStyle -Button $script:btnAccept -BackColor ([System.Drawing.Color]::FromArgb(230, 126, 34))
        Reset-PrimaryButtonStyle -Button $script:btnReview
    } elseif ($state -eq "READY_FOR_REVIEW") {
        Reset-PrimaryButtonStyle -Button $script:btnAccept
        Set-PrimaryButtonStyle -Button $script:btnReview -BackColor ([System.Drawing.Color]::FromArgb(37, 99, 235))
    } else {
        Reset-PrimaryButtonStyle -Button $script:btnAccept
        Reset-PrimaryButtonStyle -Button $script:btnReview
    }

    $script:btnOpenReport.Enabled = [bool]($proj.report_path -and (Test-Path -LiteralPath ([string]$proj.report_path)))
    $script:btnOpenFolder.Enabled = [bool]($proj.repo_path -and (Test-Path -LiteralPath ([string]$proj.repo_path)))
    $script:btnToggleOffline.Enabled = $true
    $script:btnToggleOffline.Text = if ([bool]$proj.manually_offline) { "Bring Online" } else { "Mark Offline" }
}

function Update-TrayQuickActions {
    param([object[]]$Projects)
    if ($null -eq $script:trayMenu) { return }

    $pendingItems = New-Object System.Collections.Generic.List[object]
    $sigParts = New-Object System.Collections.Generic.List[string]
    foreach ($proj in $Projects) {
        $state = [string]$proj.bridge_state
        $slug = [string]$proj.repo_slug
        $repoName = [string]$proj.repo_name
        if (-not $slug) { continue }
        if ($state -eq "TASK_READY" -or $state -eq "NEEDS_REVISION") {
            $pendingItems.Add([pscustomobject]@{
                Action = "accept"
                Slug = $slug
                RepoName = $repoName
                Label = "Accept: $repoName"
            })
            $sigParts.Add("accept|$slug|$repoName")
        } elseif ($state -eq "READY_FOR_REVIEW") {
            $pendingItems.Add([pscustomobject]@{
                Action = "review"
                Slug = $slug
                RepoName = $repoName
                Label = "Review: $repoName"
            })
            $sigParts.Add("review|$slug|$repoName")
        }
    }

    $signature = $sigParts -join ";"
    if ($signature -eq $script:lastQuickActionsSignature) {
        return
    }
    $script:lastQuickActionsSignature = $signature

    foreach ($oldItem in $script:dynamicMenuItems) {
        [void]$script:trayMenu.Items.Remove($oldItem)
        try { $oldItem.Dispose() } catch {}
    }
    $script:dynamicMenuItems.Clear()

    if ($pendingItems.Count -eq 0) {
        return
    }

    $insertIndex = 0
    foreach ($entry in $pendingItems) {
        $mi = New-Object System.Windows.Forms.ToolStripMenuItem($entry.Label)
        $mi.Tag = $entry
        # Read metadata from $sender.Tag to avoid loop-variable closure bugs in PowerShell 5.1.
        $mi.Add_Click({
            param($sender, $e)
            $meta = $sender.Tag
            if ($null -ne $meta) {
                Invoke-DispatchAction -Action ([string]$meta.Action) -Slug ([string]$meta.Slug) -RepoName ([string]$meta.RepoName) -Manual
            }
        })
        $script:trayMenu.Items.Insert($insertIndex, $mi)
        $script:dynamicMenuItems.Add($mi)
        $insertIndex++
    }

    $sep = New-Object System.Windows.Forms.ToolStripSeparator
    $script:trayMenu.Items.Insert($insertIndex, $sep)
    $script:dynamicMenuItems.Add($sep)
}

function Get-RawLockedSlug {
    if ($null -eq $script:cmbLockProject -or $script:cmbLockProject.SelectedIndex -lt 0) {
        return ""
    }
    $idx = $script:cmbLockProject.SelectedIndex
    if ($idx -lt $script:lockComboSlugs.Count) {
        return [string]$script:lockComboSlugs[$idx]
    }
    return ""
}

function Is-FollowIdeLockMode {
    return ((Get-RawLockedSlug) -eq $script:AUTO_IDE_LOCK_SENTINEL)
}

function Get-LockedReviewSlug {
    $raw = Get-RawLockedSlug
    if ($raw -eq $script:AUTO_IDE_LOCK_SENTINEL) {
        if ($script:activeIdeSlug) {
            return [string]$script:activeIdeSlug
        }
        foreach ($key in $script:projectsBySlug.Keys) {
            $candidate = $script:projectsBySlug[$key]
            if ($null -ne $candidate -and [string]$candidate.presence -eq "ONLINE" -and [bool]$candidate.window_open) {
                return [string]$key
            }
        }
        return ""
    }
    return $raw
}

function Update-LockProjectOptions {
    param([object[]]$Projects)
    if ($null -eq $script:cmbLockProject) { return }

    $nameCounts = @{}
    $entries = New-Object System.Collections.Generic.List[object]
    $sigParts = New-Object System.Collections.Generic.List[string]

    foreach ($proj in $Projects) {
        $slug = [string]$proj.repo_slug
        $repoName = [string]$proj.repo_name
        if (-not $slug) { continue }
        if (-not $repoName) { $repoName = $slug }
        if ($nameCounts.ContainsKey($repoName)) {
            $nameCounts[$repoName] = [int]$nameCounts[$repoName] + 1
        } else {
            $nameCounts[$repoName] = 1
        }
        $entries.Add([pscustomobject]@{ Slug = $slug; RepoName = $repoName })
        $sigParts.Add("$slug|$repoName")
    }

    $sig = $sigParts -join ";"
    if ($sig -eq $script:lastLockSignature) {
        return
    }
    $script:lastLockSignature = $sig
    $prevRawSlug = Get-RawLockedSlug

    $script:updatingLockOptions = $true
    $script:cmbLockProject.BeginUpdate()
    $restoreIndex = 0
    $restoredSavedLock = $false
    try {
        $script:cmbLockProject.Items.Clear()
        $script:lockComboSlugs.Clear()
        [void]$script:cmbLockProject.Items.Add("Auto (Follow IDE)")
        $script:lockComboSlugs.Add($script:AUTO_IDE_LOCK_SENTINEL)
        [void]$script:cmbLockProject.Items.Add("(None)")
        $script:lockComboSlugs.Add("")

        $targetSlug = if ($script:lockOptionsInitialized) { $prevRawSlug } else { $script:savedLockSlug }
        if ($targetSlug -eq $script:AUTO_IDE_LOCK_SENTINEL) {
            $restoreIndex = 0
        } elseif ($targetSlug -eq "") {
            $restoreIndex = 1
        } else {
            $restoreIndex = 1
        }
        foreach ($entry in $entries) {
            $label = if ([int]$nameCounts[$entry.RepoName] -gt 1) {
                $tail = if ($entry.Slug.Length -gt 8) { $entry.Slug.Substring($entry.Slug.Length - 8) } else { $entry.Slug }
                "$($entry.RepoName) ($tail)"
            } else {
                $entry.RepoName
            }
            $newIdx = $script:cmbLockProject.Items.Add($label)
            $script:lockComboSlugs.Add([string]$entry.Slug)
            if ($targetSlug -and $targetSlug -ne $script:AUTO_IDE_LOCK_SENTINEL -and $entry.Slug -eq $targetSlug) {
                $restoreIndex = $newIdx
            }
        }
        $script:cmbLockProject.SelectedIndex = $restoreIndex
        $script:lockOptionsInitialized = $true
        $restoredSavedLock = ($prevRawSlug -ne $script:savedLockSlug -and $restoreIndex -gt 1 -and [bool]$script:savedLockSlug -and $script:savedLockSlug -ne $script:AUTO_IDE_LOCK_SENTINEL)
    } finally {
        $script:cmbLockProject.EndUpdate()
        $script:updatingLockOptions = $false
    }

    if ($restoredSavedLock -and $script:listView.SelectedItems.Count -eq 0) {
        [void](Select-ListViewRowBySlug -Slug $script:savedLockSlug)
        Sync-LimitControlsForSlug -Slug (Get-ActiveLimitSlug)
    }
}

function Pause-AutoDispatch {
    param(
        [string]$Reason = "Paused by user",
        [switch]$Alert,
        [string]$LabelSuffix = ""
    )
    if ($null -ne $script:chkAutoAccept) { $script:chkAutoAccept.Checked = $false }
    if ($null -ne $script:chkAutoReview) { $script:chkAutoReview.Checked = $false }
    $script:autoQueue.Clear()
    $script:autoWaitLoggedKeys.Clear()
    $script:pendingAutoAccepts.Clear()
    if ($LabelSuffix -and $null -ne $script:lblAutoRounds) {
        $script:lblAutoRounds.Text = $LabelSuffix
    }
    Save-TraySettings
    $level = if ($Alert) { "WARN" } else { "EVENT" }
    Append-LogLine -Timestamp "" -Level $level -RepoName "AUTO" -Message "[AUTO] $Reason"
    if ($Alert -and $null -ne $script:notifyIcon) {
        $script:notifyIcon.ShowBalloonTip(
            4000,
            "dev-architect-kit Auto-Dispatch Halted",
            $Reason,
            [System.Windows.Forms.ToolTipIcon]::Warning
        )
    }
}

function Normalize-LimitString {
    param([string]$Raw)
    $cleaned = if ($Raw) { $Raw.Trim() } else { "" }
    if ($script:validLimitValues -contains $cleaned) {
        return $cleaned
    }
    return "3"
}

function Get-TraySettingsPath {
    if (-not $script:bridgeDir) { return "" }
    return (Join-Path $script:bridgeDir ".tray_settings.json")
}

function Load-TraySettings {
    $safeDefault = ($env:DAK_REVIEW_COPY_ONLY -eq "1")
    $showOfflineDefault = $true
    $autoAcceptDefault = $false
    $autoReviewDefault = $false
    $script:savedLockSlug = $script:AUTO_IDE_LOCK_SENTINEL
    $script:defaultLimit = "3"
    $script:perProjectLimits = @{}

    $settingsPath = Get-TraySettingsPath
    $safeReviewVal = $safeDefault
    $showOfflineVal = $showOfflineDefault
    $autoAcceptVal = $autoAcceptDefault
    $autoReviewVal = $autoReviewDefault

    if ($settingsPath -and (Test-Path -LiteralPath $settingsPath)) {
        try {
            $rawText = [System.IO.File]::ReadAllText($settingsPath, [System.Text.Encoding]::UTF8)
            $parsed = $rawText | ConvertFrom-Json
            if ($null -ne $parsed) {
                if ($null -ne $parsed.PSObject.Properties["safe_review"]) {
                    $safeReviewVal = [bool]$parsed.safe_review
                }
                if ($null -ne $parsed.PSObject.Properties["show_offline"]) {
                    $showOfflineVal = [bool]$parsed.show_offline
                }
                if ($null -ne $parsed.PSObject.Properties["auto_accept"]) {
                    $autoAcceptVal = [bool]$parsed.auto_accept
                }
                if ($null -ne $parsed.PSObject.Properties["auto_review"]) {
                    $autoReviewVal = [bool]$parsed.auto_review
                }
                if ($null -ne $parsed.PSObject.Properties["lock_slug"]) {
                    $script:savedLockSlug = ([string]$parsed.lock_slug).Trim()
                }
                if ($null -ne $parsed.PSObject.Properties["default_limit"]) {
                    $script:defaultLimit = Normalize-LimitString -Raw ([string]$parsed.default_limit)
                }
                if ($null -ne $parsed.PSObject.Properties["per_project_limits"] -and $null -ne $parsed.per_project_limits) {
                    foreach ($prop in $parsed.per_project_limits.PSObject.Properties) {
                        $k = ([string]$prop.Name).Trim()
                        $v = ([string]$prop.Value).Trim()
                        if ($k -and ($script:validLimitValues -contains $v)) {
                            $script:perProjectLimits[$k] = $v
                        }
                    }
                }
            }
        } catch {
            # Ignore corrupt settings JSON and fall back cleanly to defaults.
        }
    }

    $script:loadingSettings = $true
    try {
        if ($null -ne $script:chkSafeReview) { $script:chkSafeReview.Checked = $safeReviewVal }
        if ($null -ne $script:chkShowOffline) { $script:chkShowOffline.Checked = $showOfflineVal }
        if ($null -ne $script:chkAutoAccept) { $script:chkAutoAccept.Checked = $autoAcceptVal }
        if ($null -ne $script:chkAutoReview) { $script:chkAutoReview.Checked = $autoReviewVal }
        if ($null -ne $script:cmbAutoLimit) {
            $script:cmbAutoLimit.SelectedItem = $script:defaultLimit
        }
        if ($null -ne $script:lblAutoRounds) {
            $script:lblAutoRounds.Text = Format-AutoRoundsLabel -Count 0 -MaxRounds (Get-AutoMaxRounds)
        }
    } finally {
        $script:loadingSettings = $false
    }
}

function Save-TraySettings {
    if ($script:loadingSettings -or -not $script:bridgeDir) { return }
    $settingsPath = Get-TraySettingsPath
    if (-not $settingsPath) { return }

    try {
        if (-not (Test-Path -LiteralPath $script:bridgeDir)) {
            [void](New-Item -ItemType Directory -Path $script:bridgeDir -Force)
        }
        $limitsOrdered = [ordered]@{}
        foreach ($key in ($script:perProjectLimits.Keys | Sort-Object)) {
            $val = [string]$script:perProjectLimits[$key]
            if ($script:validLimitValues -contains $val) {
                $limitsOrdered[[string]$key] = $val
            }
        }
        $payload = [ordered]@{
            safe_review = [bool]($null -ne $script:chkSafeReview -and $script:chkSafeReview.Checked)
            show_offline = [bool]($null -ne $script:chkShowOffline -and $script:chkShowOffline.Checked)
            auto_accept = [bool]($null -ne $script:chkAutoAccept -and $script:chkAutoAccept.Checked)
            auto_review = [bool]($null -ne $script:chkAutoReview -and $script:chkAutoReview.Checked)
            lock_slug = [string]$script:savedLockSlug
            default_limit = (Normalize-LimitString -Raw $script:defaultLimit)
            per_project_limits = $limitsOrdered
        }
        $jsonText = ($payload | ConvertTo-Json -Depth 4) + "`n"
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        [System.IO.File]::WriteAllText($settingsPath, $jsonText, $utf8NoBom)
    } catch {
        Append-LogLine -Timestamp "" -Level "ERROR" -RepoName "tray" -Message "Failed to save .tray_settings.json: $($_.Exception.Message)"
    }
}

function Get-ActiveLimitSlug {
    if ($null -ne $script:listView -and $script:listView.SelectedItems.Count -gt 0) {
        $selSlug = [string]$script:listView.SelectedItems[0].Tag
        if ($selSlug) { return $selSlug }
    }
    $lockedSlug = Get-LockedReviewSlug
    if ($lockedSlug) { return $lockedSlug }
    return ""
}

function Get-ProjectLimitString {
    param([string]$Slug = "")
    if ($Slug -and $script:perProjectLimits.ContainsKey($Slug)) {
        return (Normalize-LimitString -Raw ([string]$script:perProjectLimits[$Slug]))
    }
    return (Normalize-LimitString -Raw $script:defaultLimit)
}

function Get-AutoMaxRounds {
    param([string]$Slug = "")
    if ($Slug) {
        $selected = Get-ProjectLimitString -Slug $Slug
    } elseif ($null -ne $script:cmbAutoLimit -and $null -ne $script:cmbAutoLimit.SelectedItem) {
        $selected = [string]$script:cmbAutoLimit.SelectedItem
    } else {
        $selected = Normalize-LimitString -Raw $script:defaultLimit
    }
    if ($selected -eq "Unlimited") {
        return 0
    }
    $parsed = 3
    if ([int]::TryParse($selected, [ref]$parsed) -and $parsed -gt 0) {
        return $parsed
    }
    return 3
}

function Sync-LimitControlsForSlug {
    param([string]$Slug = "")
    if ($null -eq $script:cmbAutoLimit) { return }
    $limitStr = Get-ProjectLimitString -Slug $Slug
    $maxRounds = Get-AutoMaxRounds -Slug $Slug
    $activeCount = 0
    if ($Slug) {
        $proj = $script:projectsBySlug[$Slug]
        $taskId = if ($null -ne $proj) { [string]$proj.task_id } else { "" }
        $roundKey = "$Slug|$taskId"
        if ($script:autoRoundCounts.ContainsKey($roundKey)) {
            $activeCount = [int]$script:autoRoundCounts[$roundKey]
        }
    }
    $script:lastAutoRoundCount = $activeCount

    $script:updatingLimitControl = $true
    try {
        $script:cmbAutoLimit.SelectedItem = $limitStr
    } finally {
        $script:updatingLimitControl = $false
    }

    if ($null -ne $script:lblAutoRounds) {
        $script:lblAutoRounds.Text = Format-AutoRoundsLabel -Count $activeCount -MaxRounds $maxRounds
    }
}

function Reset-AutoRoundCount {
    param([string]$Slug = "")
    if ($Slug) {
        $prefix = "$Slug|"
        $keysToRemove = @($script:autoRoundCounts.Keys | Where-Object { ([string]$_).StartsWith($prefix) })
        foreach ($key in $keysToRemove) {
            $script:autoRoundCounts.Remove($key)
        }
    } else {
        $script:autoRoundCounts.Clear()
    }
    $script:lastAutoRoundCount = 0
}

function Format-AutoRoundsLabel {
    param(
        [int]$Count,
        [int]$MaxRounds,
        [string]$Suffix = ""
    )
    $limitText = if ($MaxRounds -le 0) { "inf" } else { [string]$MaxRounds }
    if ($Suffix) {
        return "Auto: $Count/$limitText ($Suffix)"
    }
    return "Auto: $Count/$limitText"
}

function Queue-AutoDispatchCandidates {
    param([object[]]$Projects)
    $lockedSlug = Get-LockedReviewSlug
    $autoAcceptOn = ($null -ne $script:chkAutoAccept -and $script:chkAutoAccept.Checked)
    $autoReviewOn = ($null -ne $script:chkAutoReview -and $script:chkAutoReview.Checked)

    foreach ($proj in $Projects) {
        $slug = [string]$proj.repo_slug
        if (-not $slug) { continue }
        $maxRounds = Get-AutoMaxRounds -Slug $slug
        $repoName = [string]$proj.repo_name
        if (-not $repoName) { $repoName = $slug }
        $state = [string]$proj.bridge_state
        $taskId = [string]$proj.task_id
        $updatedAt = [string]$proj.updated_at

        $action = ""
        if ($state -eq "TASK_READY" -or $state -eq "NEEDS_REVISION") {
            $action = "accept"
        } elseif ($state -eq "READY_FOR_REVIEW") {
            $action = "review"
        } else {
            continue
        }

        $fp = "$slug|$taskId|$state|$updatedAt"
        if (-not $script:autoBaselineDone) {
            [void]$script:autoDispatchedFingerprints.Add($fp)
            continue
        }
        if ($script:autoDispatchedFingerprints.Contains($fp)) {
            continue
        }

        # Mark seen while disabled so checking a toggle later never replays stale backlog tasks.
        if ($action -eq "accept" -and -not $autoAcceptOn) {
            [void]$script:autoDispatchedFingerprints.Add($fp)
            continue
        }
        if ($action -eq "review" -and -not $autoReviewOn) {
            [void]$script:autoDispatchedFingerprints.Add($fp)
            continue
        }

        if ($action -eq "review" -and (-not $lockedSlug -or $slug -ne $lockedSlug)) {
            [void]$script:autoDispatchedFingerprints.Add($fp)
            Append-LogLine -Timestamp "" -Level "EVENT" -RepoName $repoName -Message "[AUTO] Skipped READY_FOR_REVIEW (not locked project)"
            continue
        }

        $roundKey = "$slug|$taskId"
        $used = if ($script:autoRoundCounts.ContainsKey($roundKey)) { [int]$script:autoRoundCounts[$roundKey] } else { 0 }
        if ($maxRounds -gt 0 -and $used -ge $maxRounds) {
            [void]$script:autoDispatchedFingerprints.Add($fp)
            $script:autoRoundCounts[$roundKey] = 0
            $script:lastAutoRoundCount = 0
            Pause-AutoDispatch `
                -Reason "Circuit breaker reached ($used/$maxRounds) for $repoName ($taskId). Counter reset to 0." `
                -Alert `
                -LabelSuffix (Format-AutoRoundsLabel -Count 0 -MaxRounds $maxRounds -Suffix "PAUSED")
            return
        }

        [void]$script:autoDispatchedFingerprints.Add($fp)
        $script:autoQueue.Add([pscustomobject]@{
            Action = $action
            Slug = $slug
            RepoName = $repoName
            TaskId = $taskId
            Fingerprint = $fp
            RoundKey = $roundKey
        })
    }

    $script:autoBaselineDone = $true
}

function Process-AutoDispatchQueue {
    if ($script:autoQueue.Count -eq 0) { return }

    $item = $script:autoQueue[0]
    $autoAcceptOn = ($null -ne $script:chkAutoAccept -and $script:chkAutoAccept.Checked)
    $autoReviewOn = ($null -ne $script:chkAutoReview -and $script:chkAutoReview.Checked)

    if ($item.Action -eq "accept" -and -not $autoAcceptOn) {
        $script:autoQueue.RemoveAt(0)
        return
    }
    if ($item.Action -eq "review") {
        $lockedSlug = Get-LockedReviewSlug
        if (-not $autoReviewOn -or -not $lockedSlug -or $item.Slug -ne $lockedSlug) {
            $script:autoQueue.RemoveAt(0)
            return
        }
    }

    $idleSec = [DakTrayIdleUtil]::GetIdleSeconds()
    if ($idleSec -lt $script:autoIdleThresholdSeconds) {
        if (-not $script:autoWaitLoggedKeys.Contains($item.Fingerprint)) {
            [void]$script:autoWaitLoggedKeys.Add($item.Fingerprint)
            $rounded = [Math]::Round($idleSec, 1)
            Append-LogLine -Timestamp "" -Level "EVENT" -RepoName $item.RepoName -Message "[AUTO] Waiting for 5s idle... (current=${rounded}s)"
        }
        return
    }

    $script:autoQueue.RemoveAt(0)
    $script:autoWaitLoggedKeys.Remove($item.Fingerprint) | Out-Null

    $maxRounds = Get-AutoMaxRounds -Slug ([string]$item.Slug)
    $roundKey = [string]$item.RoundKey
    $used = if ($script:autoRoundCounts.ContainsKey($roundKey)) { [int]$script:autoRoundCounts[$roundKey] } else { 0 }
    if ($maxRounds -gt 0 -and $used -ge $maxRounds) {
        $script:autoRoundCounts[$roundKey] = 0
        $script:lastAutoRoundCount = 0
        Pause-AutoDispatch `
            -Reason "Circuit breaker reached ($used/$maxRounds) for $($item.RepoName) ($($item.TaskId)). Counter reset to 0." `
            -Alert `
            -LabelSuffix (Format-AutoRoundsLabel -Count 0 -MaxRounds $maxRounds -Suffix "PAUSED")
        return
    }

    $newCount = $used + 1
    $script:autoRoundCounts[$roundKey] = $newCount
    $script:lastAutoRoundCount = $newCount
    $limitText = if ($maxRounds -le 0) { "inf" } else { [string]$maxRounds }
    $script:lblAutoRounds.Text = Format-AutoRoundsLabel -Count $newCount -MaxRounds $maxRounds
    Invoke-DispatchAction -Action ([string]$item.Action) -Slug ([string]$item.Slug) -RepoName ([string]$item.RepoName)
    if ([string]$item.Action -eq "accept") {
        $script:pendingAutoAccepts[[string]$item.Slug] = @{
            Fingerprint = [string]$item.Fingerprint
            TaskId = [string]$item.TaskId
            RepoName = [string]$item.RepoName
            DispatchedAt = [DateTime]::UtcNow
            RetryCount = 0
        }
    }
    Append-LogLine -Timestamp "" -Level "EVENT" -RepoName $item.RepoName -Message "[AUTO] Auto-dispatched $($item.Action) ($newCount/$limitText)"

    if ($maxRounds -gt 0 -and $newCount -ge $maxRounds) {
        $script:autoRoundCounts[$roundKey] = 0
        $script:lastAutoRoundCount = 0
        Pause-AutoDispatch `
            -Reason "Reached auto round limit ($newCount/$maxRounds) for $($item.RepoName) ($($item.TaskId)). Auto-dispatch paused and counter reset to 0." `
            -Alert `
            -LabelSuffix (Format-AutoRoundsLabel -Count 0 -MaxRounds $maxRounds -Suffix "PAUSED")
    }
}

function Toggle-SelectedOffline {
    $proj = Get-SelectedProject
    if ($null -eq $proj) { return }
    $slug = [string]$proj.repo_slug
    $repoName = [string]$proj.repo_name
    $overridesFile = Join-Path $script:bridgeDir ".tray_overrides.json"
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    $map = @{}

    if (Test-Path -LiteralPath $overridesFile) {
        try {
            $rawText = [System.IO.File]::ReadAllText($overridesFile, [System.Text.Encoding]::UTF8)
            $parsed = $rawText | ConvertFrom-Json
            if ($null -ne $parsed) {
                foreach ($prop in $parsed.PSObject.Properties) {
                    $map[$prop.Name] = $prop.Value
                }
            }
        } catch {
            $map = @{}
        }
    }

    $currentlyOffline = [bool]$proj.manually_offline
    if ($currentlyOffline) {
        $map.Remove($slug) | Out-Null
        $logMsg = "Cleared manual offline override"
        $level = "CHECK-IN"
    } else {
        $fp = "$([string]$proj.bridge_state)|$([string]$proj.updated_at)|$([string]$proj.task_id)"
        $map[$slug] = [ordered]@{
            offline = $true
            fingerprint = $fp
        }
        $logMsg = "Marked manually OFFLINE"
        $level = "OFFLINE"
    }

    try {
        $parent = Split-Path -Parent $overridesFile
        if (-not (Test-Path -LiteralPath $parent)) {
            [void](New-Item -ItemType Directory -Path $parent -Force)
        }
        $jsonText = if ($map.Count -eq 0) {
            "{}`n"
        } else {
            ($map | ConvertTo-Json -Depth 5) + "`n"
        }
        [System.IO.File]::WriteAllText($overridesFile, $jsonText, $utf8NoBom)
        Append-LogLine -Timestamp "" -Level $level -RepoName $repoName -Message $logMsg
    } catch {
        Append-LogLine -Timestamp "" -Level "ERROR" -RepoName $repoName -Message "Failed to update overrides: $($_.Exception.Message)"
    }
}

function Invoke-ProtocolScript {
    param([switch]$Unregister)
    $regScript = Join-Path $script:kitRoot "scripts\register_dak_protocol.ps1"
    if (-not (Test-Path -LiteralPath $regScript)) {
        Append-LogLine -Timestamp "" -Level "ERROR" -RepoName "tray" -Message "Missing register_dak_protocol.ps1"
        return
    }
    $extra = if ($Unregister) { " -Unregister" } else { "" }
    try {
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = "powershell.exe"
        $psi.Arguments = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$regScript`"$extra"
        $psi.WorkingDirectory = $script:kitRoot
        $psi.UseShellExecute = $false
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $psi.CreateNoWindow = $true
        $p = [System.Diagnostics.Process]::Start($psi)
        $finished = $p.WaitForExit(10000)
        $label = if ($Unregister) { "Unregistered" } else { "Registered" }
        if (-not $finished) {
            Append-LogLine -Timestamp "" -Level "WARN" -RepoName "dak://" -Message "Protocol script timed out."
        } elseif ($p.ExitCode -eq 0) {
            Append-LogLine -Timestamp "" -Level "EVENT" -RepoName "dak://" -Message "$label dak:// protocol handler"
        } else {
            $err = $p.StandardError.ReadToEnd().Trim()
            Append-LogLine -Timestamp "" -Level "ERROR" -RepoName "dak://" -Message "Protocol script failed: $err"
        }
        $p.Dispose()
    } catch {
        Append-LogLine -Timestamp "" -Level "ERROR" -RepoName "dak://" -Message "Protocol script error: $($_.Exception.Message)"
    }
}

function Update-TraySnapshot {
    param(
        [string]$JsonLine,
        [switch]$SkipEvents
    )
    try {
        $snap = $JsonLine | ConvertFrom-Json
    } catch {
        Append-LogLine -Timestamp "" -Level "ERROR" -RepoName "tray" -Message "Malformed JSON snapshot from engine."
        return
    }

    if ($null -eq $snap) { return }
    $script:lastSnapshotLine = $JsonLine

    $newActiveIdeSlug = if ($null -ne $snap.PSObject.Properties["active_ide_slug"]) {
        ([string]$snap.active_ide_slug).Trim()
    } else {
        ""
    }
    $ideChanged = ($newActiveIdeSlug -and $newActiveIdeSlug -ne $script:activeIdeSlug)
    if ($newActiveIdeSlug) {
        $script:activeIdeSlug = $newActiveIdeSlug
    }

    if (-not $SkipEvents -and $null -ne $snap.events) {
        foreach ($ev in $snap.events) {
            Append-LogLine `
                -Timestamp ([string]$ev.timestamp) `
                -Level ([string]$ev.level) `
                -RepoName ([string]$ev.repo_name) `
                -Message ([string]$ev.message)
        }
    }

    if ($script:chkPause.Checked) { return }

    $counts = $snap.counts
    $onlineCount = [int]$counts.online
    $readyCount = [int]$counts.task_ready
    $progCount = [int]$counts.in_progress
    $reviewCount = [int]$counts.ready_for_review
    $staleCount = [int]$counts.stale

    $script:lblCounts.Text = "Online: $onlineCount   |   Task Ready: $readyCount   |   In Progress: $progCount   |   Ready for Review: $reviewCount   |   Stale: $staleCount"

    if ($readyCount -gt 0 -or $reviewCount -gt 0 -or $staleCount -gt 0) {
        $script:notifyIcon.Icon = $script:iconOrange.Icon
    } elseif ($progCount -gt 0) {
        $script:notifyIcon.Icon = $script:iconBlue.Icon
    } else {
        $script:notifyIcon.Icon = $script:iconGreen.Icon
    }

    # WinForms NotifyIcon.Text enforces a hard 63-character limit.
    $tip = "dev-architect-kit | Online:$onlineCount | Ready:$readyCount | Review:$reviewCount"
    if ($tip.Length -gt 63) {
        $tip = $tip.Substring(0, 63)
    }
    $script:notifyIcon.Text = $tip

    $selectedSlug = ""
    if ($script:listView.SelectedItems.Count -gt 0) {
        $selectedSlug = [string]$script:listView.SelectedItems[0].Tag
    }

    $showOffline = $script:chkShowOffline.Checked
    $nowIso = [string]$snap.generated_at
    $script:projectsBySlug = @{}

    $script:listView.BeginUpdate()
    try {
        $script:listView.Items.Clear()
        foreach ($proj in $snap.projects) {
            $slug = [string]$proj.repo_slug
            $script:projectsBySlug[$slug] = $proj
            $presence = [string]$proj.presence
            if (-not $showOffline -and $presence -eq "OFFLINE") {
                continue
            }

            $stateText = [string]$proj.bridge_state
            if ([bool]$proj.is_stale) {
                $stateText = "$stateText (STALE $([string]$proj.stale_minutes)m)"
            }
            $winText = if ([bool]$proj.window_open) { "Open" } else { "Closed" }
            $lastActive = Format-RelativeTime -IsoText ([string]$proj.updated_at) -NowIso $nowIso

            $item = New-Object System.Windows.Forms.ListViewItem($presence)
            $item.Tag = $slug
            [void]$item.SubItems.Add([string]$proj.repo_name)
            [void]$item.SubItems.Add($stateText)
            [void]$item.SubItems.Add([string]$proj.review_mode)
            [void]$item.SubItems.Add([string]$proj.task_id)
            [void]$item.SubItems.Add($lastActive)
            [void]$item.SubItems.Add($winText)

            if ([bool]$proj.is_stale) {
                $item.BackColor = [System.Drawing.Color]::FromArgb(255, 240, 224)
                $item.ForeColor = [System.Drawing.Color]::DarkRed
            } elseif ($proj.bridge_state -eq "TASK_READY" -or $proj.bridge_state -eq "NEEDS_REVISION") {
                $item.BackColor = [System.Drawing.Color]::FromArgb(255, 248, 220)
            } elseif ($proj.bridge_state -eq "READY_FOR_REVIEW") {
                $item.BackColor = [System.Drawing.Color]::FromArgb(230, 244, 255)
            } elseif ($presence -eq "OFFLINE") {
                $item.ForeColor = [System.Drawing.Color]::Gray
            } elseif ($presence -eq "IDLE") {
                $item.ForeColor = [System.Drawing.Color]::DimGray
            }

            [void]$script:listView.Items.Add($item)
            if ($selectedSlug -and $slug -eq $selectedSlug) {
                $item.Selected = $true
                $item.Focused = $true
            }
        }
    } finally {
        $script:listView.EndUpdate()
    }

    if ($script:pendingAutoAccepts.Count -gt 0) {
        foreach ($pendingSlug in @($script:pendingAutoAccepts.Keys)) {
            $pendingEntry = $script:pendingAutoAccepts[$pendingSlug]
            $pendingProj = $script:projectsBySlug[$pendingSlug]
            if ($null -eq $pendingProj) {
                $script:pendingAutoAccepts.Remove($pendingSlug)
                continue
            }
            $pState = ([string]$pendingProj.bridge_state).Trim().ToUpperInvariant()
            $pFp = "$pendingSlug|$([string]$pendingProj.task_id)|$([string]$pendingProj.bridge_state)|$([string]$pendingProj.updated_at)"
            if (($pState -ne "TASK_READY" -and $pState -ne "NEEDS_REVISION") -or $pFp -ne [string]$pendingEntry.Fingerprint) {
                $script:pendingAutoAccepts.Remove($pendingSlug)
            }
        }
    }

    Update-LockProjectOptions -Projects @($snap.projects)
    if (-not $SkipEvents -and (Is-FollowIdeLockMode) -and $ideChanged) {
        if (Select-ListViewRowBySlug -Slug $newActiveIdeSlug) {
            $activeProj = $script:projectsBySlug[$newActiveIdeSlug]
            $activeName = if ($null -ne $activeProj) { [string]$activeProj.repo_name } else { $newActiveIdeSlug }
            Append-LogLine -Timestamp "" -Level "EVENT" -RepoName $activeName -Message "[AUTO] Follow IDE switched active target to $activeName"
        }
    } elseif ($script:listView.SelectedItems.Count -eq 0 -and $script:listView.Items.Count -gt 0) {
        Select-DefaultListViewRow
    }

    Update-ActionButtonsState
    Sync-LimitControlsForSlug -Slug (Get-ActiveLimitSlug)
    Update-TrayQuickActions -Projects @($snap.projects)
    if (-not $SkipEvents) {
        Queue-AutoDispatchCandidates -Projects @($snap.projects)
    }
}

function Check-PendingAutoAcceptRetries {
    if ($script:pendingAutoAccepts.Count -eq 0) { return }
    if ($null -ne $script:chkPause -and $script:chkPause.Checked) { return }
    if ($null -eq $script:chkAutoAccept -or -not $script:chkAutoAccept.Checked) { return }
    $idleSec = [DakTrayIdleUtil]::GetIdleSeconds()
    if ($idleSec -lt $script:autoIdleThresholdSeconds) { return }

    $nowUtc = [DateTime]::UtcNow
    foreach ($slug in @($script:pendingAutoAccepts.Keys)) {
        $entry = $script:pendingAutoAccepts[$slug]
        if ($null -eq $entry) {
            $script:pendingAutoAccepts.Remove($slug)
            continue
        }
        $proj = $script:projectsBySlug[$slug]
        if ($null -eq $proj) {
            $script:pendingAutoAccepts.Remove($slug)
            continue
        }
        $pState = ([string]$proj.bridge_state).Trim().ToUpperInvariant()
        $pFp = "$slug|$([string]$proj.task_id)|$([string]$proj.bridge_state)|$([string]$proj.updated_at)"
        if (($pState -ne "TASK_READY" -and $pState -ne "NEEDS_REVISION") -or $pFp -ne [string]$entry.Fingerprint) {
            $script:pendingAutoAccepts.Remove($slug)
            continue
        }

        $elapsed = ($nowUtc - [DateTime]$entry.DispatchedAt).TotalSeconds
        if ($elapsed -lt $script:AUTO_ACCEPT_RETRY_SECONDS) {
            continue
        }

        $repoName = if ($entry.RepoName) { [string]$entry.RepoName } else { $slug }
        if ([int]$entry.RetryCount -lt 1) {
            $entry.RetryCount = [int]$entry.RetryCount + 1
            $entry.DispatchedAt = $nowUtc
            Invoke-DispatchAction -Action "accept" -Slug $slug -RepoName $repoName
            Append-LogLine -Timestamp "" -Level "EVENT" -RepoName $repoName -Message "[AUTO] Auto-Accept unacked after $($script:AUTO_ACCEPT_RETRY_SECONDS)s; retrying once for $repoName"
        } else {
            $script:pendingAutoAccepts.Remove($slug)
            $warnMsg = "[AUTO] Auto-Accept still unacked after retry for $repoName; please click Accept Task manually"
            Append-LogLine -Timestamp "" -Level "WARN" -RepoName $repoName -Message $warnMsg
            if ($null -ne $script:notifyIcon) {
                $script:notifyIcon.ShowBalloonTip(
                    4000,
                    "dev-architect-kit Auto-Accept Warning",
                    $warnMsg,
                    [System.Windows.Forms.ToolTipIcon]::Warning
                )
            }
        }
    }
}

$script:isExiting = $false
$script:selfScriptPath = $MyInvocation.MyCommand.Path
$script:scriptDir = Split-Path -Parent $script:selfScriptPath
$script:kitRoot = Split-Path -Parent $script:scriptDir
$script:venvPython = Join-Path $script:kitRoot ".venv\Scripts\python.exe"
$script:venvPythonW = Join-Path $script:kitRoot ".venv\Scripts\pythonw.exe"
$script:hasEngineExe = $false
$script:engineExePath = ""
$script:engineIsPython = $false
if ($EngineExe -and $EngineExe.Trim() -and (Test-Path -LiteralPath $EngineExe.Trim())) {
    $script:hasEngineExe = $true
    $script:engineExePath = (Resolve-Path -LiteralPath $EngineExe.Trim()).Path
    $engineBase = [System.IO.Path]::GetFileName($script:engineExePath).ToLowerInvariant()
    $script:engineIsPython = ($engineBase -eq "python.exe" -or $engineBase -eq "pythonw.exe")
}
$script:engineWorkDir = if ($script:hasEngineExe) {
    Split-Path -Parent $script:engineExePath
} else {
    $script:kitRoot
}
$script:defaultBridgeDir = Join-Path $script:kitRoot "bridge"
$script:bridgeDir = if ($BridgeDir -and $BridgeDir.Trim()) {
    $BridgeDir.Trim()
} else {
    $script:defaultBridgeDir
}
$script:runRegPath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
$script:runValueName = "DevArchitectBridgeTray"
$script:projectsBySlug = @{}
$script:lastSnapshotLine = ""
$script:dynamicMenuItems = New-Object System.Collections.Generic.List[System.Windows.Forms.ToolStripItem]
$script:lastQuickActionsSignature = ""
$script:AUTO_IDE_LOCK_SENTINEL = "__AUTO_IDE__"
$script:activeIdeSlug = ""
$script:lockComboSlugs = New-Object System.Collections.Generic.List[string]
$script:lastLockSignature = ""
$script:lockOptionsInitialized = $false
$script:updatingLockOptions = $false
$script:validLimitValues = @("3", "6", "10", "Unlimited")
$script:loadingSettings = $false
$script:updatingLimitControl = $false
$script:savedLockSlug = $script:AUTO_IDE_LOCK_SENTINEL
$script:defaultLimit = "3"
$script:perProjectLimits = @{}
$script:autoBaselineDone = $false
$script:autoDispatchedFingerprints = New-Object 'System.Collections.Generic.HashSet[string]'
$script:autoRoundCounts = @{}
$script:lastAutoRoundCount = 0
$script:autoQueue = New-Object System.Collections.Generic.List[object]
$script:autoWaitLoggedKeys = New-Object 'System.Collections.Generic.HashSet[string]'
$script:autoIdleThresholdSeconds = 5.0
$script:pendingAutoAccepts = @{}
$script:AUTO_ACCEPT_RETRY_SECONDS = 25
$script:engineProc = $null
$script:stdoutTask = $null
$script:stderrTask = $null
$script:engineExitLogged = $false

function Test-WindowsStartupEnabled {
    try {
        $prop = Get-ItemProperty -LiteralPath $script:runRegPath -Name $script:runValueName -ErrorAction SilentlyContinue
        return ($null -ne $prop -and [bool]([string]$prop.($script:runValueName)).Trim())
    } catch {
        return $false
    }
}

function Get-WindowsStartupCommand {
    if ($script:hasEngineExe -and -not $script:engineIsPython) {
        $cmd = "`"$($script:engineExePath)`""
        if ($BridgeDir -and $BridgeDir.Trim()) {
            $cmd += " --bridge-dir `"$($script:bridgeDir)`""
        }
        return $cmd
    }
    $cmd = "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$($script:selfScriptPath)`""
    if ($BridgeDir -and $BridgeDir.Trim() -and ($script:bridgeDir -ne $script:defaultBridgeDir)) {
        $cmd += " -BridgeDir `"$($script:bridgeDir)`""
    }
    return $cmd
}

function Toggle-WindowsStartup {
    param([System.Windows.Forms.ToolStripMenuItem]$MenuItem)
    $enabled = Test-WindowsStartupEnabled
    try {
        if ($enabled) {
            Remove-ItemProperty -LiteralPath $script:runRegPath -Name $script:runValueName -ErrorAction Stop
            if ($null -ne $MenuItem) { $MenuItem.Checked = $false }
            Append-LogLine -Timestamp "" -Level "EVENT" -RepoName "STARTUP" -Message "[STARTUP] Disabled Windows startup"
        } else {
            if (-not (Test-Path -LiteralPath $script:runRegPath)) {
                [void](New-Item -Path $script:runRegPath -Force)
            }
            $startupCmd = Get-WindowsStartupCommand
            Set-ItemProperty -LiteralPath $script:runRegPath -Name $script:runValueName -Value $startupCmd -Type String -ErrorAction Stop
            if ($null -ne $MenuItem) { $MenuItem.Checked = $true }
            Append-LogLine -Timestamp "" -Level "EVENT" -RepoName "STARTUP" -Message "[STARTUP] Enabled Windows startup"
        }
    } catch {
        if ($null -ne $MenuItem) { $MenuItem.Checked = Test-WindowsStartupEnabled }
        Append-LogLine -Timestamp "" -Level "ERROR" -RepoName "STARTUP" -Message "[STARTUP] Failed to update startup entry: $($_.Exception.Message)"
    }
}

if (-not $script:hasEngineExe -and -not (Test-Path -LiteralPath $script:venvPython)) {
    [void][System.Windows.Forms.MessageBox]::Show(
        "Virtualenv Python not found at $($script:venvPython). Run scripts\setup.ps1 first.",
        "dev-architect-kit",
        [System.Windows.Forms.MessageBoxButtons]::OK,
        [System.Windows.Forms.MessageBoxIcon]::Error
    )
    $script:mutex.ReleaseMutex()
    $script:mutex.Dispose()
    exit 1
}

$script:iconGreen = New-CircleStatusIcon -FillColor ([System.Drawing.Color]::FromArgb(46, 175, 80)) -BorderColor ([System.Drawing.Color]::FromArgb(24, 96, 44))
$script:iconBlue = New-CircleStatusIcon -FillColor ([System.Drawing.Color]::FromArgb(45, 130, 230)) -BorderColor ([System.Drawing.Color]::FromArgb(20, 68, 130))
$script:iconOrange = New-CircleStatusIcon -FillColor ([System.Drawing.Color]::FromArgb(245, 145, 32)) -BorderColor ([System.Drawing.Color]::FromArgb(148, 78, 10))

# Build Monitor Form
$script:form = New-Object System.Windows.Forms.Form
$script:form.Text = "dev-architect-kit Bridge Monitor"
$script:form.Size = New-Object System.Drawing.Size(920, 620)
$script:form.MinimumSize = New-Object System.Drawing.Size(760, 480)
$script:form.StartPosition = [System.Windows.Forms.FormStartPosition]::CenterScreen
$script:form.Icon = $script:iconGreen.Icon

# Top bar (three compact rows so counts, view options, and auto-dispatch controls never overlap)
$topPanel = New-Object System.Windows.Forms.Panel
$topPanel.Dock = [System.Windows.Forms.DockStyle]::Top
$topPanel.Height = 96
$topPanel.Padding = New-Object System.Windows.Forms.Padding(10, 6, 10, 4)

$script:lblCounts = New-Object System.Windows.Forms.Label
$script:lblCounts.Text = "Starting tray engine..."
$script:lblCounts.AutoSize = $true
$script:lblCounts.Font = New-Object System.Drawing.Font("Segoe UI", 9.5, [System.Drawing.FontStyle]::Bold)
$script:lblCounts.Location = New-Object System.Drawing.Point(10, 8)
$topPanel.Controls.Add($script:lblCounts)

$topChecksBar = New-Object System.Windows.Forms.FlowLayoutPanel
$topChecksBar.FlowDirection = [System.Windows.Forms.FlowDirection]::LeftToRight
$topChecksBar.WrapContents = $false
$topChecksBar.AutoSize = $true
$topChecksBar.AutoSizeMode = [System.Windows.Forms.AutoSizeMode]::GrowAndShrink
$topChecksBar.Size = New-Object System.Drawing.Size(0, 0)
$topChecksBar.Location = New-Object System.Drawing.Point(10, 32)

$script:chkSafeReview = New-Object System.Windows.Forms.CheckBox
$script:chkSafeReview.Text = "Safe Review (Copy Only)"
$script:chkSafeReview.AutoSize = $true
$script:chkSafeReview.Checked = $false
$script:chkSafeReview.Margin = New-Object System.Windows.Forms.Padding(0, 0, 16, 0)
$script:chkSafeReview.Add_CheckedChanged({
    Save-TraySettings
})

$script:chkShowOffline = New-Object System.Windows.Forms.CheckBox
$script:chkShowOffline.Text = "Show Offline"
$script:chkShowOffline.AutoSize = $true
$script:chkShowOffline.Checked = $true
$script:chkShowOffline.Margin = New-Object System.Windows.Forms.Padding(0, 0, 16, 0)
$script:chkShowOffline.Add_CheckedChanged({
    Save-TraySettings
    if ($script:lastSnapshotLine) {
        Update-TraySnapshot -JsonLine $script:lastSnapshotLine -SkipEvents
    }
})

$script:chkPause = New-Object System.Windows.Forms.CheckBox
$script:chkPause.Text = "Pause Refresh"
$script:chkPause.AutoSize = $true
$script:chkPause.Margin = New-Object System.Windows.Forms.Padding(0, 0, 0, 0)

$topChecksBar.Controls.AddRange(@($script:chkSafeReview, $script:chkShowOffline, $script:chkPause))
$topPanel.Controls.Add($topChecksBar)

$topAutoBar = New-Object System.Windows.Forms.FlowLayoutPanel
$topAutoBar.FlowDirection = [System.Windows.Forms.FlowDirection]::LeftToRight
$topAutoBar.WrapContents = $false
$topAutoBar.AutoSize = $true
$topAutoBar.AutoSizeMode = [System.Windows.Forms.AutoSizeMode]::GrowAndShrink
$topAutoBar.Size = New-Object System.Drawing.Size(0, 0)
$topAutoBar.Location = New-Object System.Drawing.Point(10, 60)

$script:chkAutoAccept = New-Object System.Windows.Forms.CheckBox
$script:chkAutoAccept.Text = "Auto-Accept"
$script:chkAutoAccept.AutoSize = $true
$script:chkAutoAccept.Checked = $false
$script:chkAutoAccept.Margin = New-Object System.Windows.Forms.Padding(0, 3, 14, 0)
$script:chkAutoAccept.Add_CheckedChanged({
    if ($script:chkAutoAccept.Checked -and $null -ne $script:lblAutoRounds) {
        $script:lblAutoRounds.Text = Format-AutoRoundsLabel -Count $script:lastAutoRoundCount -MaxRounds (Get-AutoMaxRounds -Slug (Get-ActiveLimitSlug))
    }
    Save-TraySettings
})

$script:chkAutoReview = New-Object System.Windows.Forms.CheckBox
$script:chkAutoReview.Text = "Auto-Review"
$script:chkAutoReview.AutoSize = $true
$script:chkAutoReview.Checked = $false
$script:chkAutoReview.Margin = New-Object System.Windows.Forms.Padding(0, 3, 14, 0)
$script:chkAutoReview.Add_CheckedChanged({
    if ($script:chkAutoReview.Checked) {
        if ($null -ne $script:lblAutoRounds) {
            $script:lblAutoRounds.Text = Format-AutoRoundsLabel -Count $script:lastAutoRoundCount -MaxRounds (Get-AutoMaxRounds -Slug (Get-ActiveLimitSlug))
        }
        if (-not $script:loadingSettings -and -not (Is-FollowIdeLockMode) -and -not (Get-LockedReviewSlug)) {
            Append-LogLine -Timestamp "" -Level "WARN" -RepoName "AUTO" -Message "[AUTO] Select a Lock project for Auto-Review to avoid cross-session sends."
        }
    }
    Save-TraySettings
})

$lblLock = New-Object System.Windows.Forms.Label
$lblLock.Text = "Lock:"
$lblLock.AutoSize = $true
$lblLock.Margin = New-Object System.Windows.Forms.Padding(0, 4, 4, 0)

$script:cmbLockProject = New-Object System.Windows.Forms.ComboBox
$script:cmbLockProject.DropDownStyle = [System.Windows.Forms.ComboBoxStyle]::DropDownList
$script:cmbLockProject.Width = 190
$script:cmbLockProject.Margin = New-Object System.Windows.Forms.Padding(0, 0, 14, 0)
[void]$script:cmbLockProject.Items.Add("Auto (Follow IDE)")
$script:lockComboSlugs.Add($script:AUTO_IDE_LOCK_SENTINEL)
[void]$script:cmbLockProject.Items.Add("(None)")
$script:lockComboSlugs.Add("")
$script:cmbLockProject.SelectedIndex = 0
$script:cmbLockProject.Add_SelectedIndexChanged({
    if ($script:updatingLockOptions -or $script:loadingSettings) { return }
    $rawLockedSlug = Get-RawLockedSlug
    $script:savedLockSlug = $rawLockedSlug
    $effectiveSlug = Get-LockedReviewSlug
    if ($effectiveSlug) {
        [void](Select-ListViewRowBySlug -Slug $effectiveSlug)
        Update-ActionButtonsState
    }
    Sync-LimitControlsForSlug -Slug (Get-ActiveLimitSlug)
    Save-TraySettings
})

$lblLimit = New-Object System.Windows.Forms.Label
$lblLimit.Text = "Limit:"
$lblLimit.AutoSize = $true
$lblLimit.Margin = New-Object System.Windows.Forms.Padding(0, 4, 4, 0)

$script:cmbAutoLimit = New-Object System.Windows.Forms.ComboBox
$script:cmbAutoLimit.DropDownStyle = [System.Windows.Forms.ComboBoxStyle]::DropDownList
$script:cmbAutoLimit.Width = 85
$script:cmbAutoLimit.Margin = New-Object System.Windows.Forms.Padding(0, 0, 14, 0)
[void]$script:cmbAutoLimit.Items.AddRange(@("3", "6", "10", "Unlimited"))
$script:cmbAutoLimit.SelectedIndex = 0
$script:cmbAutoLimit.Add_SelectedIndexChanged({
    if ($script:updatingLimitControl -or $script:loadingSettings) { return }
    $selectedLimit = Normalize-LimitString -Raw ([string]$script:cmbAutoLimit.SelectedItem)
    $activeSlug = Get-ActiveLimitSlug
    if ($activeSlug) {
        $script:perProjectLimits[$activeSlug] = $selectedLimit
    } else {
        $script:defaultLimit = $selectedLimit
    }
    if ($null -ne $script:lblAutoRounds) {
        $script:lblAutoRounds.Text = Format-AutoRoundsLabel -Count $script:lastAutoRoundCount -MaxRounds (Get-AutoMaxRounds -Slug $activeSlug)
    }
    Save-TraySettings
})

$script:lblAutoRounds = New-Object System.Windows.Forms.Label
$script:lblAutoRounds.Text = "Auto: 0/3"
$script:lblAutoRounds.AutoSize = $true
$script:lblAutoRounds.ForeColor = [System.Drawing.Color]::DimGray
$script:lblAutoRounds.Margin = New-Object System.Windows.Forms.Padding(0, 4, 0, 0)

$topAutoBar.Controls.AddRange(@($script:chkAutoAccept, $script:chkAutoReview, $lblLock, $script:cmbLockProject, $lblLimit, $script:cmbAutoLimit, $script:lblAutoRounds))
$topPanel.Controls.Add($topAutoBar)
$topAutoBar.BringToFront()

# SplitContainer for Project List (top) and Event Log (bottom)
$split = New-Object System.Windows.Forms.SplitContainer
$split.Dock = [System.Windows.Forms.DockStyle]::Fill
$split.Orientation = [System.Windows.Forms.Orientation]::Horizontal
$split.SplitterDistance = 300

# Upper panel: ListView + Action buttons
$upperActionBar = New-Object System.Windows.Forms.FlowLayoutPanel
$upperActionBar.Dock = [System.Windows.Forms.DockStyle]::Bottom
$upperActionBar.Height = 38
$upperActionBar.Padding = New-Object System.Windows.Forms.Padding(8, 5, 8, 4)

$script:btnAccept = New-Object System.Windows.Forms.Button
$script:btnAccept.Text = "Accept Task"
$script:btnAccept.Width = 105
$script:btnAccept.Add_Click({ Invoke-DispatchAction -Action "accept" -Manual })

$script:defaultBtnFont = $script:btnAccept.Font
$script:primaryBtnFont = New-Object System.Drawing.Font($script:defaultBtnFont, [System.Drawing.FontStyle]::Bold)

$script:btnReview = New-Object System.Windows.Forms.Button
$script:btnReview.Text = "Review Report"
$script:btnReview.Width = 115
$script:btnReview.Add_Click({ Invoke-DispatchAction -Action "review" -Manual })

$script:btnOpenReport = New-Object System.Windows.Forms.Button
$script:btnOpenReport.Text = "Open Report"
$script:btnOpenReport.Width = 100
$script:btnOpenReport.Add_Click({
    $proj = Get-SelectedProject
    if ($null -ne $proj -and $proj.report_path -and (Test-Path -LiteralPath ([string]$proj.report_path))) {
        Start-Process -FilePath ([string]$proj.report_path)
    }
})

$script:btnOpenFolder = New-Object System.Windows.Forms.Button
$script:btnOpenFolder.Text = "Open Folder"
$script:btnOpenFolder.Width = 100
$script:btnOpenFolder.Add_Click({
    $proj = Get-SelectedProject
    if ($null -ne $proj -and $proj.repo_path -and (Test-Path -LiteralPath ([string]$proj.repo_path))) {
        Start-Process -FilePath "explorer.exe" -ArgumentList "`"$([string]$proj.repo_path)`""
    }
})

$script:btnToggleOffline = New-Object System.Windows.Forms.Button
$script:btnToggleOffline.Text = "Toggle Offline"
$script:btnToggleOffline.Width = 110
$script:btnToggleOffline.Add_Click({ Toggle-SelectedOffline })

$upperActionBar.Controls.AddRange(@($script:btnAccept, $script:btnReview, $script:btnOpenReport, $script:btnOpenFolder, $script:btnToggleOffline))

$script:listView = New-Object System.Windows.Forms.ListView
$script:listView.Dock = [System.Windows.Forms.DockStyle]::Fill
$script:listView.View = [System.Windows.Forms.View]::Details
$script:listView.GridLines = $true
$script:listView.FullRowSelect = $true
$script:listView.MultiSelect = $false
$script:listView.HideSelection = $false
$script:listView.Add_SelectedIndexChanged({
    Update-ActionButtonsState
    Sync-LimitControlsForSlug -Slug (Get-ActiveLimitSlug)
})
$script:listView.Add_DoubleClick({
    $proj = Get-SelectedProject
    if ($null -eq $proj) { return }
    $state = [string]$proj.bridge_state
    if ($state -eq "TASK_READY" -or $state -eq "NEEDS_REVISION") {
        Invoke-DispatchAction -Action "accept" -Manual
    } elseif ($state -eq "READY_FOR_REVIEW") {
        Invoke-DispatchAction -Action "review" -Manual
    }
})

[void]$script:listView.Columns.Add("Presence", 80)
[void]$script:listView.Columns.Add("Project", 180)
[void]$script:listView.Columns.Add("Bridge State", 170)
[void]$script:listView.Columns.Add("Mode", 65)
[void]$script:listView.Columns.Add("Task ID", 200)
[void]$script:listView.Columns.Add("Last Active", 95)
[void]$script:listView.Columns.Add("IDE Window", 90)

$split.Panel1.Controls.Add($script:listView)
$split.Panel1.Controls.Add($upperActionBar)

# Lower panel: Live Event Log + Clear/Copy buttons
$logActionBar = New-Object System.Windows.Forms.FlowLayoutPanel
$logActionBar.Dock = [System.Windows.Forms.DockStyle]::Bottom
$logActionBar.Height = 36
$logActionBar.Padding = New-Object System.Windows.Forms.Padding(8, 4, 8, 4)

$btnClearLog = New-Object System.Windows.Forms.Button
$btnClearLog.Text = "Clear Log"
$btnClearLog.Width = 90
$btnClearLog.Add_Click({ $script:logBox.Clear() })

$btnCopyLog = New-Object System.Windows.Forms.Button
$btnCopyLog.Text = "Copy Log"
$btnCopyLog.Width = 90
$btnCopyLog.Add_Click({
    if ($script:logBox.Text) {
        [System.Windows.Forms.Clipboard]::SetText($script:logBox.Text)
    }
})

$logActionBar.Controls.AddRange(@($btnClearLog, $btnCopyLog))

$script:logBox = New-Object System.Windows.Forms.RichTextBox
$script:logBox.Dock = [System.Windows.Forms.DockStyle]::Fill
$script:logBox.ReadOnly = $true
$script:logBox.Font = New-Object System.Drawing.Font("Consolas", 9)
$script:logBox.BackColor = [System.Drawing.Color]::White
$script:logBox.DetectUrls = $false
$script:logBox.WordWrap = $true

$split.Panel2.Controls.Add($script:logBox)
$split.Panel2.Controls.Add($logActionBar)

$script:form.Controls.Add($split)
$script:form.Controls.Add($topPanel)
Load-TraySettings
Update-ActionButtonsState

function Toggle-MonitorWindow {
    if ($script:form.Visible) {
        $script:form.Hide()
    } else {
        $script:form.Show()
        $script:form.WindowState = [System.Windows.Forms.FormWindowState]::Normal
        $script:form.Activate()
    }
}

function Stop-EngineAndExit {
    $script:isExiting = $true
    if ($null -ne $script:pollTimer) {
        $script:pollTimer.Stop()
        $script:pollTimer.Dispose()
    }
    if ($null -ne $script:engineProc) {
        try {
            if (-not $script:engineProc.HasExited) {
                $script:engineProc.Kill()
                $script:engineProc.WaitForExit(3000) | Out-Null
            }
        } catch {}
        try { $script:engineProc.Dispose() } catch {}
    }
    if ($null -ne $script:notifyIcon) {
        $script:notifyIcon.Visible = $false
        $script:notifyIcon.Dispose()
    }
    if ($null -ne $script:dynamicMenuItems) {
        foreach ($oldItem in $script:dynamicMenuItems) {
            try { $oldItem.Dispose() } catch {}
        }
        $script:dynamicMenuItems.Clear()
    }
    if ($null -ne $script:primaryBtnFont) {
        try { $script:primaryBtnFont.Dispose() } catch {}
    }
    Dispose-StatusIcon $script:iconGreen
    Dispose-StatusIcon $script:iconBlue
    Dispose-StatusIcon $script:iconOrange
    $script:form.Close()
    [System.Windows.Forms.Application]::Exit()
}

$script:form.Add_FormClosing({
    param($sender, $e)
    if (-not $script:isExiting) {
        $e.Cancel = $true
        $script:form.Hide()
    }
})

# Build System Tray ContextMenuStrip & NotifyIcon
$script:trayMenu = New-Object System.Windows.Forms.ContextMenuStrip

$miOpen = $script:trayMenu.Items.Add("Open Monitor")
$miOpen.Add_Click({
    $script:form.Show()
    $script:form.WindowState = [System.Windows.Forms.FormWindowState]::Normal
    $script:form.Activate()
})

$miBridge = $script:trayMenu.Items.Add("Open Bridge Folder")
$miBridge.Add_Click({
    if (-not (Test-Path -LiteralPath $script:bridgeDir)) {
        [void](New-Item -ItemType Directory -Path $script:bridgeDir -Force)
    }
    Start-Process -FilePath "explorer.exe" -ArgumentList "`"$($script:bridgeDir)`""
})

$miPauseAuto = $script:trayMenu.Items.Add("Pause Auto")
$miPauseAuto.Add_Click({
    Pause-AutoDispatch -Reason "Auto-dispatch paused from tray menu."
})

[void]$script:trayMenu.Items.Add("-")

$miReg = $script:trayMenu.Items.Add("Register dak:// Protocol")
$miReg.Add_Click({ Invoke-ProtocolScript })

$miUnreg = $script:trayMenu.Items.Add("Unregister dak:// Protocol")
$miUnreg.Add_Click({ Invoke-ProtocolScript -Unregister })

$miStartup = New-Object System.Windows.Forms.ToolStripMenuItem("Run at Windows Startup")
$miStartup.CheckOnClick = $false
$miStartup.Checked = Test-WindowsStartupEnabled
$miStartup.Add_Click({
    param($sender, $e)
    Toggle-WindowsStartup -MenuItem $sender
})
[void]$script:trayMenu.Items.Add($miStartup)

[void]$script:trayMenu.Items.Add("-")

$miExit = $script:trayMenu.Items.Add("Exit")
$miExit.Add_Click({ Stop-EngineAndExit })

$script:notifyIcon = New-Object System.Windows.Forms.NotifyIcon
$script:notifyIcon.Icon = $script:iconGreen.Icon
$script:notifyIcon.Text = "dev-architect-kit | Starting..."
$script:notifyIcon.ContextMenuStrip = $script:trayMenu
$script:notifyIcon.Visible = $true
$script:notifyIcon.Add_DoubleClick({ Toggle-MonitorWindow })

# Start tray_state engine with redirected UTF-8 stdout/stderr (polled on UI thread via ReadLineAsync)
$intervalSafe = [Math]::Max(0.5, $Interval)
if ($script:hasEngineExe) {
    $engineFile = $script:engineExePath
    if ($script:engineIsPython) {
        $engineArgs = "-u -m dev_architect_kit.tray_exe_entry --run-tray-state --stream --interval $intervalSafe"
    } else {
        $engineArgs = "--run-tray-state --stream --interval $intervalSafe"
    }
} else {
    $engineFile = $script:venvPython
    $engineArgs = "-u -m dev_architect_kit.tray_state --stream --interval $intervalSafe"
}
if ($BridgeDir -and $BridgeDir.Trim()) {
    $engineArgs += " --bridge-dir `"$($script:bridgeDir)`""
}
if ($NoPopup) {
    $engineArgs += " --no-popup"
}

$psi = New-Object System.Diagnostics.ProcessStartInfo
$psi.FileName = $engineFile
$psi.Arguments = $engineArgs
$psi.WorkingDirectory = $script:engineWorkDir
$psi.UseShellExecute = $false
$psi.RedirectStandardOutput = $true
$psi.RedirectStandardError = $true
$psi.CreateNoWindow = $true
$psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
$psi.StandardErrorEncoding = [System.Text.Encoding]::UTF8
$psi.EnvironmentVariables["PYTHONUTF8"] = "1"
$psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8"

try {
    $script:engineProc = [System.Diagnostics.Process]::Start($psi)
    $script:stdoutTask = $script:engineProc.StandardOutput.ReadLineAsync()
    $script:stderrTask = $script:engineProc.StandardError.ReadLineAsync()
    Append-LogLine -Timestamp "" -Level "CHECK-IN" -RepoName "tray" -Message "Tray engine started (PID=$($script:engineProc.Id))"
} catch {
    Append-LogLine -Timestamp "" -Level "ERROR" -RepoName "tray" -Message "Failed to start tray engine: $($_.Exception.Message)"
}

$script:pollTimer = New-Object System.Windows.Forms.Timer
$script:pollTimer.Interval = 200
$script:pollTimer.Add_Tick({
    if ($script:isExiting -or $null -eq $script:engineProc) { return }

    while ($null -ne $script:stdoutTask -and $script:stdoutTask.IsCompleted) {
        $line = $null
        try {
            $line = $script:stdoutTask.Result
        } catch {
            $script:stdoutTask = $null
            break
        }
        if ($null -eq $line) {
            $script:stdoutTask = $null
            break
        }
        if ($line.Trim()) {
            Update-TraySnapshot -JsonLine $line
        }
        try {
            $script:stdoutTask = $script:engineProc.StandardOutput.ReadLineAsync()
        } catch {
            $script:stdoutTask = $null
            break
        }
    }

    while ($null -ne $script:stderrTask -and $script:stderrTask.IsCompleted) {
        $errLine = $null
        try {
            $errLine = $script:stderrTask.Result
        } catch {
            $script:stderrTask = $null
            break
        }
        if ($null -eq $errLine) {
            $script:stderrTask = $null
            break
        }
        if ($errLine.Trim()) {
            Append-LogLine -Timestamp "" -Level "ERROR" -RepoName "engine" -Message $errLine.Trim()
        }
        try {
            $script:stderrTask = $script:engineProc.StandardError.ReadLineAsync()
        } catch {
            $script:stderrTask = $null
            break
        }
    }

    if ($script:engineProc.HasExited -and -not $script:engineExitLogged) {
        $script:engineExitLogged = $true
        Append-LogLine -Timestamp "" -Level "ERROR" -RepoName "engine" -Message "Tray engine exited unexpectedly (code=$($script:engineProc.ExitCode))."
        $script:notifyIcon.Icon = $script:iconOrange.Icon
        $script:notifyIcon.Text = "dev-architect-kit | Engine Stopped"
    }

    Process-AutoDispatchQueue
    Check-PendingAutoAcceptRetries
})
$script:pollTimer.Start()

$script:notifyIcon.ShowBalloonTip(
    3000,
    "dev-architect-kit",
    "Bridge Tray running. Double-click this icon to open the monitor.",
    [System.Windows.Forms.ToolTipIcon]::Info
)

try {
    [void][System.Windows.Forms.Application]::Run()
} finally {
    if ($script:createdNew -and $null -ne $script:mutex) {
        try { $script:mutex.ReleaseMutex() } catch {}
        try { $script:mutex.Dispose() } catch {}
    }
}
