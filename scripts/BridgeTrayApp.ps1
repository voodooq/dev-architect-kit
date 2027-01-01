<#
.SYNOPSIS
    Zero-dependency Windows System Tray client for dev-architect-kit (Phase 1).
    Launches tray_state.py --stream in the background and renders live project status and event logs.
#>
[CmdletBinding()]
param(
    [double]$Interval = 2.0,
    [string]$BridgeDir = "",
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
    param([string]$Action)
    $proj = Get-SelectedProject
    if ($null -eq $proj) { return }
    $slug = [string]$proj.repo_slug
    if (-not $slug) { return }
    $uri = "dak://$Action`?slug=$([System.Uri]::EscapeDataString($slug))"
    $runner = if (Test-Path -LiteralPath $script:venvPythonW) { $script:venvPythonW } else { $script:venvPython }
    try {
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = $runner
        $psi.Arguments = "-m dev_architect_kit.dispatch_click `"$uri`""
        $psi.WorkingDirectory = $script:kitRoot
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        $psi.EnvironmentVariables["PYTHONUTF8"] = "1"
        [void][System.Diagnostics.Process]::Start($psi)
        Append-LogLine -Timestamp "" -Level "EVENT" -RepoName ([string]$proj.repo_name) -Message "Dispatched $uri"
    } catch {
        Append-LogLine -Timestamp "" -Level "ERROR" -RepoName ([string]$proj.repo_name) -Message "Dispatch failed: $($_.Exception.Message)"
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
            }
        }
    } finally {
        $script:listView.EndUpdate()
    }
}

$script:isExiting = $false
$script:scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$script:kitRoot = Split-Path -Parent $script:scriptDir
$script:venvPython = Join-Path $script:kitRoot ".venv\Scripts\python.exe"
$script:venvPythonW = Join-Path $script:kitRoot ".venv\Scripts\pythonw.exe"
$script:bridgeDir = if ($BridgeDir -and $BridgeDir.Trim()) {
    $BridgeDir.Trim()
} else {
    Join-Path $script:kitRoot "bridge"
}
$script:projectsBySlug = @{}
$script:lastSnapshotLine = ""
$script:engineProc = $null
$script:stdoutTask = $null
$script:stderrTask = $null
$script:engineExitLogged = $false

if (-not (Test-Path -LiteralPath $script:venvPython)) {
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

# Top bar
$topPanel = New-Object System.Windows.Forms.Panel
$topPanel.Dock = [System.Windows.Forms.DockStyle]::Top
$topPanel.Height = 40
$topPanel.Padding = New-Object System.Windows.Forms.Padding(10, 8, 10, 4)

$script:lblCounts = New-Object System.Windows.Forms.Label
$script:lblCounts.Text = "Starting tray engine..."
$script:lblCounts.AutoSize = $true
$script:lblCounts.Font = New-Object System.Drawing.Font("Segoe UI", 9.5, [System.Drawing.FontStyle]::Bold)
$script:lblCounts.Location = New-Object System.Drawing.Point(10, 10)
$topPanel.Controls.Add($script:lblCounts)

$script:chkPause = New-Object System.Windows.Forms.CheckBox
$script:chkPause.Text = "Pause Refresh"
$script:chkPause.AutoSize = $true
$script:chkPause.Anchor = [System.Windows.Forms.AnchorStyles]::Top -bor [System.Windows.Forms.AnchorStyles]::Right
$script:chkPause.Location = New-Object System.Drawing.Point(790, 10)
$topPanel.Controls.Add($script:chkPause)

$script:chkShowOffline = New-Object System.Windows.Forms.CheckBox
$script:chkShowOffline.Text = "Show Offline"
$script:chkShowOffline.AutoSize = $true
$script:chkShowOffline.Checked = $true
$script:chkShowOffline.Anchor = [System.Windows.Forms.AnchorStyles]::Top -bor [System.Windows.Forms.AnchorStyles]::Right
$script:chkShowOffline.Location = New-Object System.Drawing.Point(680, 10)
$script:chkShowOffline.Add_CheckedChanged({
    if ($script:lastSnapshotLine) {
        Update-TraySnapshot -JsonLine $script:lastSnapshotLine -SkipEvents
    }
})
$topPanel.Controls.Add($script:chkShowOffline)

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

$btnAccept = New-Object System.Windows.Forms.Button
$btnAccept.Text = "Accept Task"
$btnAccept.Width = 100
$btnAccept.Add_Click({ Invoke-DispatchAction -Action "accept" })

$btnReview = New-Object System.Windows.Forms.Button
$btnReview.Text = "Review Report"
$btnReview.Width = 110
$btnReview.Add_Click({ Invoke-DispatchAction -Action "review" })

$btnOpenReport = New-Object System.Windows.Forms.Button
$btnOpenReport.Text = "Open Report"
$btnOpenReport.Width = 100
$btnOpenReport.Add_Click({
    $proj = Get-SelectedProject
    if ($null -ne $proj -and $proj.report_path -and (Test-Path -LiteralPath ([string]$proj.report_path))) {
        Start-Process -FilePath ([string]$proj.report_path)
    }
})

$btnOpenFolder = New-Object System.Windows.Forms.Button
$btnOpenFolder.Text = "Open Folder"
$btnOpenFolder.Width = 100
$btnOpenFolder.Add_Click({
    $proj = Get-SelectedProject
    if ($null -ne $proj -and $proj.repo_path -and (Test-Path -LiteralPath ([string]$proj.repo_path))) {
        Start-Process -FilePath "explorer.exe" -ArgumentList "`"$([string]$proj.repo_path)`""
    }
})

$btnToggleOffline = New-Object System.Windows.Forms.Button
$btnToggleOffline.Text = "Toggle Offline"
$btnToggleOffline.Width = 110
$btnToggleOffline.Add_Click({ Toggle-SelectedOffline })

$upperActionBar.Controls.AddRange(@($btnAccept, $btnReview, $btnOpenReport, $btnOpenFolder, $btnToggleOffline))

$script:listView = New-Object System.Windows.Forms.ListView
$script:listView.Dock = [System.Windows.Forms.DockStyle]::Fill
$script:listView.View = [System.Windows.Forms.View]::Details
$script:listView.GridLines = $true
$script:listView.FullRowSelect = $true
$script:listView.MultiSelect = $false
$script:listView.HideSelection = $false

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
$menu = New-Object System.Windows.Forms.ContextMenuStrip

$miOpen = $menu.Items.Add("Open Monitor")
$miOpen.Add_Click({
    $script:form.Show()
    $script:form.WindowState = [System.Windows.Forms.FormWindowState]::Normal
    $script:form.Activate()
})

$miBridge = $menu.Items.Add("Open Bridge Folder")
$miBridge.Add_Click({
    if (-not (Test-Path -LiteralPath $script:bridgeDir)) {
        [void](New-Item -ItemType Directory -Path $script:bridgeDir -Force)
    }
    Start-Process -FilePath "explorer.exe" -ArgumentList "`"$($script:bridgeDir)`""
})

[void]$menu.Items.Add("-")

$miReg = $menu.Items.Add("Register dak:// Protocol")
$miReg.Add_Click({ Invoke-ProtocolScript })

$miUnreg = $menu.Items.Add("Unregister dak:// Protocol")
$miUnreg.Add_Click({ Invoke-ProtocolScript -Unregister })

[void]$menu.Items.Add("-")

$miExit = $menu.Items.Add("Exit")
$miExit.Add_Click({ Stop-EngineAndExit })

$script:notifyIcon = New-Object System.Windows.Forms.NotifyIcon
$script:notifyIcon.Icon = $script:iconGreen.Icon
$script:notifyIcon.Text = "dev-architect-kit | Starting..."
$script:notifyIcon.ContextMenuStrip = $menu
$script:notifyIcon.Visible = $true
$script:notifyIcon.Add_DoubleClick({ Toggle-MonitorWindow })

# Start Python tray_state engine with redirected UTF-8 stdout/stderr (polled on UI thread via ReadLineAsync)
$intervalSafe = [Math]::Max(0.5, $Interval)
$engineArgs = "-u -m dev_architect_kit.tray_state --stream --interval $intervalSafe"
if ($BridgeDir -and $BridgeDir.Trim()) {
    $engineArgs += " --bridge-dir `"$($script:bridgeDir)`""
}
if ($NoPopup) {
    $engineArgs += " --no-popup"
}

$psi = New-Object System.Diagnostics.ProcessStartInfo
$psi.FileName = $script:venvPython
$psi.Arguments = $engineArgs
$psi.WorkingDirectory = $script:kitRoot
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
