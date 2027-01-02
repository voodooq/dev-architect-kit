"""Safe handler for dak://accept and dak://review Toast activation."""

from __future__ import annotations

import argparse
import base64
import json
import os
import platform
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from dev_architect_kit.config import Settings
from dev_architect_kit.watcher import send_windows_popup
from dev_architect_kit.workspace import write_clipboard

SAFE_SLUG_RE = re.compile(r"^[a-zA-Z0-9._-]+$")
VALID_DAK_ACTIONS: frozenset[str] = frozenset({"accept", "review"})
PENDING_STATES: frozenset[str] = frozenset({"TASK_READY", "NEEDS_REVISION"})
REVIEW_READY_STATES: frozenset[str] = frozenset({"READY_FOR_REVIEW"})
ACCEPT_PROMPT = "/arch-loop 接单"
REVIEW_PROMPT_PREFIX = "审核"

_DAK_WIN32_CS = r"""
Add-Type @"
using System;
using System.Runtime.InteropServices;
using System.Text;
public static class DakWin32 {
    public delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);
    [StructLayout(LayoutKind.Sequential)] public struct RECT { public int Left, Top, Right, Bottom; }
    [StructLayout(LayoutKind.Sequential)] public struct POINT { public int X, Y; }
    [DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc enumProc, IntPtr lParam);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hWnd);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetWindowText(IntPtr hWnd, StringBuilder lpString, int nMaxCount);
    [DllImport("user32.dll")] public static extern int GetWindowTextLength(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool BringWindowToTop(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hWnd, out RECT lpRect);
    [DllImport("user32.dll")] public static extern bool SetCursorPos(int X, int Y);
    [DllImport("user32.dll")] public static extern void mouse_event(uint dwFlags, uint dx, uint dy, uint dwData, UIntPtr dwExtraInfo);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);
    [DllImport("kernel32.dll")] public static extern uint GetCurrentThreadId();
    [DllImport("user32.dll")] public static extern bool AttachThreadInput(uint idAttach, uint idAttachTo, bool fAttach);
    [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")] public static extern IntPtr WindowFromPoint(POINT Point);
    [DllImport("user32.dll")] public static extern IntPtr GetAncestor(IntPtr hWnd, uint gaFlags);
    [DllImport("user32.dll")] public static extern void keybd_event(byte bVk, byte bScan, uint dwFlags, UIntPtr dwExtraInfo);
}
"@
"""

_DAK_ACTIVATION_HELPERS_PS = r"""
[void][DakWin32]::SetProcessDPIAware()
function Invoke-DakActivate([IntPtr]$hwnd) {
    if ([DakWin32]::IsIconic($hwnd)) { [void][DakWin32]::ShowWindow($hwnd, 9) }
    $cur = [DakWin32]::GetCurrentThreadId()
    $tp = [uint32]0
    $tt = [DakWin32]::GetWindowThreadProcessId($hwnd, [ref]$tp)
    for ($i = 1; $i -le 3; $i++) {
        $fg = [DakWin32]::GetForegroundWindow()
        $fp = [uint32]0
        $ft = if ($fg -ne [IntPtr]::Zero) { [DakWin32]::GetWindowThreadProcessId($fg, [ref]$fp) } else { [uint32]0 }
        $af = $false; $at = $false
        if ($ft -ne 0 -and $ft -ne $cur) { $af = [DakWin32]::AttachThreadInput($cur, $ft, $true) }
        if ($tt -ne 0 -and $tt -ne $cur -and $tt -ne $ft) { $at = [DakWin32]::AttachThreadInput($cur, $tt, $true) }
        try {
            if ($i -ge 2) {
                [DakWin32]::keybd_event(0x12, 0, 0, [UIntPtr]::Zero)
                [DakWin32]::keybd_event(0x12, 0, 2, [UIntPtr]::Zero)
            }
            [void][DakWin32]::BringWindowToTop($hwnd)
            [void][DakWin32]::SetForegroundWindow($hwnd)
        } finally {
            if ($at) { [void][DakWin32]::AttachThreadInput($cur, $tt, $false) }
            if ($af) { [void][DakWin32]::AttachThreadInput($cur, $ft, $false) }
        }
        Start-Sleep -Milliseconds 150
        if ([DakWin32]::GetForegroundWindow() -eq $hwnd) { return $true }
    }
    return ([DakWin32]::GetForegroundWindow() -eq $hwnd)
}
function Find-DakUnoccludedPoint([IntPtr]$hwnd, $candidates) {
    $lastRoot = [IntPtr]::Zero
    for ($pass = 1; $pass -le 2; $pass++) {
        foreach ($cand in $candidates) {
            $pt = New-Object DakWin32+POINT; $pt.X = [int]$cand.x; $pt.Y = [int]$cand.y
            $hit = [DakWin32]::WindowFromPoint($pt)
            $root = if ($hit -ne [IntPtr]::Zero) { [DakWin32]::GetAncestor($hit, 2) } else { [IntPtr]::Zero }
            if ($root -eq $hwnd) {
                $m = if ($cand.PSObject.Properties['method']) { [string]$cand.method } else { '' }
                return @{ x = [int]$cand.x; y = [int]$cand.y; occluder = ''; method = $m }
            }
            if ($root -ne [IntPtr]::Zero) { $lastRoot = $root }
        }
        if ($pass -eq 1) {
            Start-Sleep -Milliseconds 300
            [void][DakWin32]::BringWindowToTop($hwnd)
            [void][DakWin32]::SetForegroundWindow($hwnd)
            Start-Sleep -Milliseconds 100
        }
    }
    $occluder = ''
    if ($lastRoot -ne [IntPtr]::Zero) {
        $len = [DakWin32]::GetWindowTextLength($lastRoot)
        if ($len -gt 0) {
            $sb = New-Object System.Text.StringBuilder ($len + 1)
            [void][DakWin32]::GetWindowText($lastRoot, $sb, $sb.Capacity)
            $occluder = $sb.ToString()
        } else {
            $occluder = "hwnd_$lastRoot"
        }
    }
    return @{ x = -1; y = -1; occluder = $occluder; method = '' }
}
function Find-DakUiaInput([IntPtr]$hwnd, $rect) {
    try {
        Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes -ErrorAction Stop | Out-Null
        $rootEl = [System.Windows.Automation.AutomationElement]::FromHandle($hwnd)
        if ($null -eq $rootEl) { return $null }
        $cond = New-Object System.Windows.Automation.OrCondition(
            (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Edit)),
            (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Document))
        )
        $els = $rootEl.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
        $winH = [Math]::Max(1, $rect.Bottom - $rect.Top)
        $minBottom = $rect.Top + [int]($winH * 0.45)
        $minTop = $rect.Top + [int]($winH * 0.40)
        # Reject full-window/panel Document containers so Electron apps fall back to safe coords.
        $maxInputH = [int]($winH * 0.35)
        $best = $null; $bestB = -1.0; $bestW = -1.0; $bestX = 0; $bestY = 0; $bestL = 0
        foreach ($el in $els) {
            try {
                if ($el.Current.IsOffscreen -or -not $el.Current.IsEnabled -or -not $el.Current.IsKeyboardFocusable) { continue }
                $br = $el.Current.BoundingRectangle
                if ([double]::IsNaN($br.Width) -or [double]::IsInfinity($br.Width) -or [double]::IsNaN($br.Height) -or [double]::IsInfinity($br.Height)) { continue }
                if ($br.Width -lt 80 -or $br.Height -lt 16 -or $br.Height -gt $maxInputH -or $br.Bottom -le $minBottom -or $br.Top -lt $minTop) { continue }
                $cx = [int]($br.Left + ($br.Width / 2.0))
                $cy = [int]($br.Top + ($br.Height / 2.0))
                if ($cx -lt $rect.Left -or $cx -gt $rect.Right -or $cy -lt $rect.Top -or $cy -gt $rect.Bottom) { continue }
                if ($br.Bottom -gt ($bestB + 4) -or ([Math]::Abs($br.Bottom - $bestB) -le 4 -and $br.Width -gt $bestW)) {
                    $best = $el; $bestB = $br.Bottom; $bestW = $br.Width; $bestX = $cx; $bestY = $cy; $bestL = [int]$br.Left
                }
            } catch {}
        }
        if ($null -ne $best) { return [pscustomobject]@{ element = $best; x = $bestX; y = $bestY; left = $bestL; width = [int]$bestW } }
    } catch {}
    return $null
}
"""

_ACTIVATE_AND_SEND_SCRIPT = (
    r"""
$repoName = $env:DAK_TARGET_REPO
$parentName = $env:DAK_TARGET_PARENT
$ideKeyword = $env:DAK_IDE_KEYWORD
$autoSend = ($env:DAK_AUTO_SEND -eq '1')
$focusKeys = $env:DAK_IDE_CHAT_FOCUS_KEYS
$clickOffsetX = if ($env:DAK_CHAT_CLICK_OFFSET_X) { [int]$env:DAK_CHAT_CLICK_OFFSET_X } else { 120 }
$clickOffsetY = if ($env:DAK_CHAT_CLICK_OFFSET_Y) { [int]$env:DAK_CHAT_CLICK_OFFSET_Y } else { 95 }

if (-not $repoName -or -not $ideKeyword) {
    @{ activated = $false; sent = $false; reason = 'missing_target'; match_count = 0; focus_method = 'none' } | ConvertTo-Json -Compress
    exit 0
}
"""
    + _DAK_WIN32_CS
    + _DAK_ACTIVATION_HELPERS_PS
    + r"""
$repoMatches = New-Object System.Collections.Generic.List[object]
$parentMatches = New-Object System.Collections.Generic.List[object]
$repoLower = $repoName.ToLowerInvariant()
$parentLower = if ($parentName) { $parentName.ToLowerInvariant() } else { '' }
$ideLower = $ideKeyword.ToLowerInvariant()

$callback = [DakWin32+EnumWindowsProc]{
    param([IntPtr]$hwnd, [IntPtr]$lparam)
    if (-not [DakWin32]::IsWindowVisible($hwnd)) { return $true }
    $len = [DakWin32]::GetWindowTextLength($hwnd)
    if ($len -le 0) { return $true }
    $sb = New-Object System.Text.StringBuilder ($len + 1)
    [void][DakWin32]::GetWindowText($hwnd, $sb, $sb.Capacity)
    $title = $sb.ToString()
    $lower = $title.ToLowerInvariant()
    if ($lower.Contains($ideLower)) {
        if ($lower.Contains($repoLower)) {
            $repoMatches.Add([pscustomobject]@{ hwnd = $hwnd; title = $title })
        } elseif ($parentLower -and $lower.Contains($parentLower)) {
            $parentMatches.Add([pscustomobject]@{ hwnd = $hwnd; title = $title })
        }
    }
    return $true
}

[void][DakWin32]::EnumWindows($callback, [IntPtr]::Zero)

$matchesList = if ($repoMatches.Count -gt 0) { $repoMatches } else { $parentMatches }

if ($matchesList.Count -eq 0) {
    @{ activated = $false; sent = $false; reason = 'window_not_found'; match_count = 0; focus_method = 'none' } | ConvertTo-Json -Compress
    exit 0
}
if ($matchesList.Count -gt 1) {
    @{ activated = $false; sent = $false; reason = 'window_ambiguous'; match_count = $matchesList.Count; focus_method = 'none' } | ConvertTo-Json -Compress
    exit 0
}

$target = $matchesList[0]
$targetHwnd = [IntPtr]$target.hwnd
if (-not (Invoke-DakActivate $targetHwnd)) {
    @{ activated = $false; sent = $false; reason = 'foreground_verify_failed'; match_count = 1; title = $target.title; focus_method = 'none' } | ConvertTo-Json -Compress
    exit 0
}

if (-not $autoSend) {
    @{ activated = $true; sent = $false; reason = 'activated_copy_only'; match_count = 1; title = $target.title; focus_method = 'none' } | ConvertTo-Json -Compress
    exit 0
}

Start-Sleep -Milliseconds 250
if ([DakWin32]::GetForegroundWindow() -ne $targetHwnd) {
    @{ activated = $false; sent = $false; reason = 'foreground_lost_before_send'; match_count = 1; title = $target.title; focus_method = 'none' } | ConvertTo-Json -Compress
    exit 0
}

Add-Type -AssemblyName System.Windows.Forms | Out-Null
$focusMethod = 'coords'

if ($focusKeys) {
    $focusMethod = 'focus_keys'
    [System.Windows.Forms.SendKeys]::SendWait($focusKeys)
    Start-Sleep -Milliseconds 200
} else {
    $rect = New-Object DakWin32+RECT
    if ([DakWin32]::GetWindowRect($targetHwnd, [ref]$rect)) {
        $uiaHit = Find-DakUiaInput $targetHwnd $rect
        $candidates = New-Object System.Collections.Generic.List[object]
        $clampX = { param($v) [Math]::Max($rect.Left + 20, [Math]::Min($rect.Right - 20, [int]$v)) }
        $clampY = { param($v) [Math]::Max($rect.Top + 20, [Math]::Min($rect.Bottom - 20, [int]$v)) }
        if ($null -ne $uiaHit) {
            $focusMethod = 'uia'
            $candidates.Add([pscustomobject]@{ x = (& $clampX $uiaHit.x); y = (& $clampY $uiaHit.y); method = 'uia' })
            $candidates.Add([pscustomobject]@{ x = (& $clampX ($uiaHit.left + [int]($uiaHit.width * 0.25))); y = (& $clampY $uiaHit.y); method = 'uia' })
            $candidates.Add([pscustomobject]@{ x = (& $clampX ($uiaHit.left + [int]($uiaHit.width * 0.75))); y = (& $clampY $uiaHit.y); method = 'uia' })
        }
        $candidates.Add([pscustomobject]@{ x = (& $clampX ($rect.Right - $clickOffsetX)); y = (& $clampY ($rect.Bottom - $clickOffsetY)); method = 'coords' })
        $candidates.Add([pscustomobject]@{ x = (& $clampX ($rect.Right - ($clickOffsetX + 100))); y = (& $clampY ($rect.Bottom - $clickOffsetY)); method = 'coords' })
        $candidates.Add([pscustomobject]@{ x = (& $clampX ($rect.Right - ($clickOffsetX + 180))); y = (& $clampY ($rect.Bottom - $clickOffsetY)); method = 'coords' })
        $candidates.Add([pscustomobject]@{ x = (& $clampX ($rect.Right - $clickOffsetX)); y = (& $clampY ($rect.Bottom - ($clickOffsetY + 60))); method = 'coords' })
        $candidates.Add([pscustomobject]@{ x = (& $clampX ($rect.Right - ($clickOffsetX + 100))); y = (& $clampY ($rect.Bottom - ($clickOffsetY + 60))); method = 'coords' })
        $probe = Find-DakUnoccludedPoint $targetHwnd $candidates
        if ($probe.x -lt 0) {
            @{ activated = $false; sent = $false; reason = 'click_point_occluded'; occluded_by = $probe.occluder; match_count = 1; title = $target.title; focus_method = $focusMethod } | ConvertTo-Json -Compress
            exit 0
        }
        $clickX = [int]$probe.x
        $clickY = [int]$probe.y
        if ($probe.method) { $focusMethod = [string]$probe.method }
        if ([DakWin32]::GetForegroundWindow() -ne $targetHwnd) {
            @{ activated = $false; sent = $false; reason = 'foreground_lost_before_send'; match_count = 1; title = $target.title; focus_method = $focusMethod } | ConvertTo-Json -Compress
            exit 0
        }
        [void][DakWin32]::SetCursorPos($clickX, $clickY)
        Start-Sleep -Milliseconds 60
        [DakWin32]::mouse_event(0x0002, 0, 0, 0, [UIntPtr]::Zero)
        [DakWin32]::mouse_event(0x0004, 0, 0, 0, [UIntPtr]::Zero)
        if ($focusMethod -eq 'uia' -and $null -ne $uiaHit) {
            try { [void]$uiaHit.element.SetFocus() } catch {}
        }
        Start-Sleep -Milliseconds 200
    }
}

if ([DakWin32]::GetForegroundWindow() -ne $targetHwnd) {
    @{ activated = $false; sent = $false; reason = 'foreground_lost_before_send'; match_count = 1; title = $target.title; focus_method = $focusMethod } | ConvertTo-Json -Compress
    exit 0
}
[System.Windows.Forms.SendKeys]::SendWait('^v')
Start-Sleep -Milliseconds 200
[System.Windows.Forms.SendKeys]::SendWait('{ENTER}')

@{ activated = $true; sent = $true; reason = 'sent'; match_count = 1; title = $target.title; focus_method = $focusMethod } | ConvertTo-Json -Compress
exit 0
"""
)

_ACTIVATE_AND_SEND_REVIEW_SCRIPT = (
    r"""
$reviewKeyword = $env:DAK_REVIEW_KEYWORD
$excludeKeyword = $env:DAK_EXCLUDE_KEYWORD
$autoSend = ($env:DAK_AUTO_SEND -eq '1')
$focusKeys = $env:DAK_REVIEW_FOCUS_KEYS
$xRatio = 0.58
if ($env:DAK_REVIEW_CLICK_X_RATIO) {
    $parsedRatio = 0.0
    if ([double]::TryParse($env:DAK_REVIEW_CLICK_X_RATIO, [System.Globalization.NumberStyles]::Float, [System.Globalization.CultureInfo]::InvariantCulture, [ref]$parsedRatio)) {
        $xRatio = [Math]::Max(0.05, [Math]::Min(0.95, $parsedRatio))
    }
}
$offsetY = 145
if ($env:DAK_REVIEW_CLICK_OFFSET_Y) {
    $parsedOffset = 0
    if ([int]::TryParse($env:DAK_REVIEW_CLICK_OFFSET_Y, [ref]$parsedOffset) -and $parsedOffset -gt 0) {
        $offsetY = $parsedOffset
    }
}

if (-not $reviewKeyword) {
    @{ activated = $false; sent = $false; reason = 'missing_target'; match_count = 0; focus_method = 'none' } | ConvertTo-Json -Compress
    exit 0
}
"""
    + _DAK_WIN32_CS
    + _DAK_ACTIVATION_HELPERS_PS
    + r"""
$matchesList = New-Object System.Collections.Generic.List[object]
$reviewLower = $reviewKeyword.ToLowerInvariant()
$excludeLower = if ($excludeKeyword) { $excludeKeyword.ToLowerInvariant() } else { '' }

$callback = [DakWin32+EnumWindowsProc]{
    param([IntPtr]$hwnd, [IntPtr]$lparam)
    if (-not [DakWin32]::IsWindowVisible($hwnd)) { return $true }
    $len = [DakWin32]::GetWindowTextLength($hwnd)
    if ($len -le 0) { return $true }
    $wRect = New-Object DakWin32+RECT
    if ([DakWin32]::GetWindowRect($hwnd, [ref]$wRect)) {
        if (($wRect.Right - $wRect.Left) -lt 200 -or ($wRect.Bottom - $wRect.Top) -lt 150) { return $true }
    }
    $sb = New-Object System.Text.StringBuilder ($len + 1)
    [void][DakWin32]::GetWindowText($hwnd, $sb, $sb.Capacity)
    $title = $sb.ToString()
    $lower = $title.ToLowerInvariant()
    if ($lower.Contains($reviewLower) -and (-not $excludeLower -or -not $lower.Contains($excludeLower))) {
        $matchesList.Add([pscustomobject]@{ hwnd = $hwnd; title = $title })
    }
    return $true
}

[void][DakWin32]::EnumWindows($callback, [IntPtr]::Zero)

if ($matchesList.Count -eq 0) {
    @{ activated = $false; sent = $false; reason = 'window_not_found'; match_count = 0; focus_method = 'none' } | ConvertTo-Json -Compress
    exit 0
}
if ($matchesList.Count -gt 1) {
    @{ activated = $false; sent = $false; reason = 'window_ambiguous'; match_count = $matchesList.Count; focus_method = 'none' } | ConvertTo-Json -Compress
    exit 0
}

$target = $matchesList[0]
$targetHwnd = [IntPtr]$target.hwnd
if (-not (Invoke-DakActivate $targetHwnd)) {
    @{ activated = $false; sent = $false; reason = 'foreground_verify_failed'; match_count = 1; title = $target.title; focus_method = 'none' } | ConvertTo-Json -Compress
    exit 0
}

if (-not $autoSend) {
    @{ activated = $true; sent = $false; reason = 'activated_copy_only'; match_count = 1; title = $target.title; focus_method = 'none' } | ConvertTo-Json -Compress
    exit 0
}

Start-Sleep -Milliseconds 250
if ([DakWin32]::GetForegroundWindow() -ne $targetHwnd) {
    @{ activated = $false; sent = $false; reason = 'foreground_lost_before_send'; match_count = 1; title = $target.title; focus_method = 'none' } | ConvertTo-Json -Compress
    exit 0
}

Add-Type -AssemblyName System.Windows.Forms | Out-Null
$focusMethod = 'coords'

if ($focusKeys) {
    $focusMethod = 'focus_keys'
    [System.Windows.Forms.SendKeys]::SendWait($focusKeys)
    Start-Sleep -Milliseconds 200
} else {
    $rect = New-Object DakWin32+RECT
    if ([DakWin32]::GetWindowRect($targetHwnd, [ref]$rect)) {
        $uiaHit = Find-DakUiaInput $targetHwnd $rect
        $candidates = New-Object System.Collections.Generic.List[object]
        $winW = $rect.Right - $rect.Left
        $clampX = { param($v) [Math]::Max($rect.Left + 20, [Math]::Min($rect.Right - 20, [int]$v)) }
        $clampY = { param($v) [Math]::Max($rect.Top + 20, [Math]::Min($rect.Bottom - 20, [int]$v)) }
        if ($null -ne $uiaHit) {
            $focusMethod = 'uia'
            $candidates.Add([pscustomobject]@{ x = (& $clampX $uiaHit.x); y = (& $clampY $uiaHit.y); method = 'uia' })
            $candidates.Add([pscustomobject]@{ x = (& $clampX ($uiaHit.left + [int]($uiaHit.width * 0.25))); y = (& $clampY $uiaHit.y); method = 'uia' })
            $candidates.Add([pscustomobject]@{ x = (& $clampX ($uiaHit.left + [int]($uiaHit.width * 0.75))); y = (& $clampY $uiaHit.y); method = 'uia' })
        }
        foreach ($dx in @(0.0, -0.12, 0.12)) {
            $r = [Math]::Max(0.05, [Math]::Min(0.95, $xRatio + $dx))
            $candidates.Add([pscustomobject]@{ x = (& $clampX ($rect.Left + [int]($winW * $r))); y = (& $clampY ($rect.Bottom - $offsetY)); method = 'coords' })
        }
        $candidates.Add([pscustomobject]@{ x = (& $clampX ($rect.Left + [int]($winW * $xRatio))); y = (& $clampY ($rect.Bottom - ($offsetY + 45))); method = 'coords' })
        $probe = Find-DakUnoccludedPoint $targetHwnd $candidates
        if ($probe.x -lt 0) {
            @{ activated = $false; sent = $false; reason = 'click_point_occluded'; occluded_by = $probe.occluder; match_count = 1; title = $target.title; focus_method = $focusMethod } | ConvertTo-Json -Compress
            exit 0
        }
        $clickX = [int]$probe.x
        $clickY = [int]$probe.y
        if ($probe.method) { $focusMethod = [string]$probe.method }
        if ([DakWin32]::GetForegroundWindow() -ne $targetHwnd) {
            @{ activated = $false; sent = $false; reason = 'foreground_lost_before_send'; match_count = 1; title = $target.title; focus_method = $focusMethod } | ConvertTo-Json -Compress
            exit 0
        }
        [void][DakWin32]::SetCursorPos($clickX, $clickY)
        Start-Sleep -Milliseconds 60
        [DakWin32]::mouse_event(0x0002, 0, 0, 0, [UIntPtr]::Zero)
        [DakWin32]::mouse_event(0x0004, 0, 0, 0, [UIntPtr]::Zero)
        if ($focusMethod -eq 'uia' -and $null -ne $uiaHit) {
            try { [void]$uiaHit.element.SetFocus() } catch {}
        }
        Start-Sleep -Milliseconds 200
    }
}

if ([DakWin32]::GetForegroundWindow() -ne $targetHwnd) {
    @{ activated = $false; sent = $false; reason = 'foreground_lost_before_send'; match_count = 1; title = $target.title; focus_method = $focusMethod } | ConvertTo-Json -Compress
    exit 0
}
[System.Windows.Forms.SendKeys]::SendWait('^v')
Start-Sleep -Milliseconds 200
[System.Windows.Forms.SendKeys]::SendWait('{ENTER}')

@{ activated = $true; sent = $true; reason = 'sent'; match_count = 1; title = $target.title; focus_method = $focusMethod } | ConvertTo-Json -Compress
exit 0
"""
)


def _validate_slug(slug: str) -> str:
    cleaned = slug.strip()
    if not cleaned or cleaned in {".", ".."} or not SAFE_SLUG_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid repo slug '{slug}'.")
    return cleaned


def parse_dak_uri(uri: str) -> tuple[str, str]:
    """Parse and strictly validate a dak://accept or dak://review protocol URI."""
    parsed = urlsplit(uri.strip())
    if parsed.scheme.lower() != "dak":
        raise ValueError(f"Unsupported URI scheme '{parsed.scheme}'. Expected 'dak'.")
    action = parsed.netloc.lower()
    if action not in VALID_DAK_ACTIONS or parsed.path not in {"", "/"}:
        raise ValueError(
            f"Unsupported dak action '{parsed.netloc}{parsed.path}'. Expected one of {sorted(VALID_DAK_ACTIONS)}."
        )
    query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=False)
    extra_keys = set(query.keys()) - {"slug"}
    if extra_keys:
        raise ValueError(f"Unexpected query parameters: {', '.join(sorted(extra_keys))}.")
    slug_values = query.get("slug", [])
    if len(slug_values) != 1:
        raise ValueError("URI must contain exactly one 'slug' query parameter.")
    return action, _validate_slug(slug_values[0])


def select_target_window(
    windows: list[tuple[int, str]],
    repo_name: str,
    ide_keyword: str = "Antigravity",
    parent_name: str = "",
) -> tuple[int, str] | None:
    """Return the matching window only when uniquely matched by repo_name (or parent_name fallback) and ide_keyword."""
    repo_needle = repo_name.strip().lower()
    parent_needle = parent_name.strip().lower()
    ide_needle = ide_keyword.strip().lower()
    if not repo_needle or not ide_needle:
        return None
    repo_matches = [
        (hwnd, title)
        for hwnd, title in windows
        if repo_needle in title.lower() and ide_needle in title.lower()
    ]
    if repo_matches:
        return repo_matches[0] if len(repo_matches) == 1 else None
    if parent_needle:
        parent_matches = [
            (hwnd, title)
            for hwnd, title in windows
            if parent_needle in title.lower() and ide_needle in title.lower()
        ]
        if len(parent_matches) == 1:
            return parent_matches[0]
    return None


def select_review_window(
    windows: list[tuple[int, str]],
    review_keyword: str = "Gemini",
    exclude_keyword: str = "Antigravity",
) -> tuple[int, str] | None:
    """Return the matching review window only when uniquely matched and excluding the IDE window."""
    review_needle = review_keyword.strip().lower()
    exclude_needle = exclude_keyword.strip().lower()
    if not review_needle:
        return None
    matches = [
        (hwnd, title)
        for hwnd, title in windows
        if review_needle in title.lower()
        and (not exclude_needle or exclude_needle not in title.lower())
    ]
    return matches[0] if len(matches) == 1 else None


def _run_powershell_activator(script: str, env: dict[str, str]) -> dict[str, Any]:
    if platform.system() != "Windows":
        return {"activated": False, "sent": False, "reason": "unsupported_os"}

    # Pass decoded script via stdin Invoke-Expression to avoid CreateProcess's 32767-char
    # command-line limit while keeping zero temp .ps1 files on disk.
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    bootstrap = (
        "Invoke-Expression ([System.Text.Encoding]::Unicode.GetString("
        f"[Convert]::FromBase64String('{encoded}')))\n"
    )
    proc = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-WindowStyle",
            "Hidden",
            "-Command",
            "-",
        ],
        input=bootstrap,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        shell=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0:
        return {
            "activated": False,
            "sent": False,
            "reason": "powershell_error",
            "detail": proc.stderr.strip(),
        }
    output = proc.stdout.strip().splitlines()
    if not output:
        return {"activated": False, "sent": False, "reason": "empty_response"}
    parsed = json.loads(output[-1])
    return parsed if isinstance(parsed, dict) else {"activated": False, "sent": False, "reason": "bad_response"}


def _default_activate_and_send(
    repo_name: str,
    ide_keyword: str,
    auto_send: bool,
    parent_name: str = "",
) -> dict[str, Any]:
    env = dict(os.environ)
    env["DAK_TARGET_REPO"] = repo_name
    env["DAK_TARGET_PARENT"] = parent_name
    env["DAK_IDE_KEYWORD"] = ide_keyword
    env["DAK_AUTO_SEND"] = "1" if auto_send else "0"
    return _run_powershell_activator(_ACTIVATE_AND_SEND_SCRIPT, env)


def _default_activate_and_send_review(
    review_keyword: str,
    exclude_keyword: str,
    auto_send: bool,
) -> dict[str, Any]:
    env = dict(os.environ)
    env["DAK_REVIEW_KEYWORD"] = review_keyword
    env["DAK_EXCLUDE_KEYWORD"] = exclude_keyword
    env["DAK_AUTO_SEND"] = "1" if auto_send else "0"
    return _run_powershell_activator(_ACTIVATE_AND_SEND_REVIEW_SCRIPT, env)


def _load_bridge_status(slug: str, settings: Settings) -> tuple[str, dict[str, Any] | None]:
    safe_slug = _validate_slug(slug)
    bridge_root = settings.bridge_dir.resolve()
    repo_dir = (bridge_root / safe_slug).resolve()
    try:
        repo_dir.relative_to(bridge_root)
    except ValueError as exc:
        raise ValueError(f"Slug '{slug}' escapes bridge directory.") from exc

    status_file = repo_dir / "status.json"
    if not status_file.is_file():
        return safe_slug, None

    try:
        status = json.loads(status_file.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return safe_slug, {}
    return safe_slug, status if isinstance(status, dict) else {}


def dispatch_accept(
    slug: str,
    settings: Settings,
    *,
    auto_send: bool = True,
    ide_keyword: str = "Antigravity",
    activator: Callable[[str, str, bool], dict[str, Any]] | None = None,
    clipboard_writer: Callable[[str], None] | None = None,
    popup_sender: Callable[..., bool] | None = None,
) -> dict[str, Any]:
    """Validate pending status for slug, copy /arch-loop 接单, and safely activate/send."""
    safe_slug, status = _load_bridge_status(slug, settings)
    state = str((status or {}).get("state") or "").strip().upper()
    if status is None or state not in PENDING_STATES:
        return {
            "ok": False,
            "reason": "not_pending",
            "slug": safe_slug,
            "state": state,
            "copied": False,
            "activated": False,
            "sent": False,
        }

    repo_path = str(status.get("repo_path") or "").strip()
    repo_path_obj = Path(repo_path) if repo_path else None
    repo_name = repo_path_obj.name if repo_path_obj and repo_path_obj.name else safe_slug
    parent_name = repo_path_obj.parent.name if repo_path_obj and repo_path_obj.parent.name else ""

    prompt_text = f"{ACCEPT_PROMPT} {repo_path}" if repo_path else ACCEPT_PROMPT
    clip_fn = clipboard_writer or write_clipboard
    clip_fn(prompt_text)

    # NOTE: 即使调用方传入 auto_send=True，环境变量 DAK_AUTO_SEND=0 仍可全局禁用自动按键
    effective_auto_send = auto_send and os.environ.get("DAK_AUTO_SEND", "1") != "0"
    notify_fn = popup_sender or send_windows_popup

    try:
        if activator is not None:
            act_res = activator(repo_name, ide_keyword, effective_auto_send)
        else:
            act_res = _default_activate_and_send(
                repo_name,
                ide_keyword,
                effective_auto_send,
                parent_name=parent_name,
            )
    except Exception as exc:  # noqa: BLE001
        act_res = {"activated": False, "sent": False, "reason": f"activator_error: {exc}"}

    activated = bool(act_res.get("activated", False))
    sent = bool(act_res.get("sent", False))
    reason = str(act_res.get("reason") or ("sent" if sent else "window_not_found"))

    if not activated:
        occluded_by = str(act_res.get("occluded_by") or "").strip()
        occ_suffix = f"，遮挡窗口：{occluded_by}" if occluded_by else ""
        notify_fn(
            "[dev-architect-kit] 未自动发送",
            f"未自动发送（{reason}{occ_suffix}），已复制 /arch-loop 接单 到剪贴板（目标：{repo_name}）",
        )
        payload: dict[str, Any] = {
            "ok": False,
            "reason": reason,
            "slug": safe_slug,
            "repo_name": repo_name,
            "state": state,
            "copied": True,
            "activated": False,
            "sent": False,
        }
        if occluded_by:
            payload["occluded_by"] = occluded_by
        return payload

    return {
        "ok": True,
        "reason": reason,
        "slug": safe_slug,
        "repo_name": repo_name,
        "state": state,
        "copied": True,
        "activated": True,
        "sent": sent,
    }


def dispatch_review(
    slug: str,
    settings: Settings,
    *,
    auto_send: bool = True,
    review_keyword: str = "Gemini",
    exclude_keyword: str = "Antigravity",
    activator: Callable[[str, str, bool], dict[str, Any]] | None = None,
    clipboard_writer: Callable[[str], None] | None = None,
    popup_sender: Callable[..., bool] | None = None,
) -> dict[str, Any]:
    """Validate READY_FOR_REVIEW status for slug, copy 审核 <repo_name>, and safely activate/send to Gemini Desktop."""
    safe_slug, status = _load_bridge_status(slug, settings)
    state = str((status or {}).get("state") or "").strip().upper()
    if status is None or state not in REVIEW_READY_STATES:
        return {
            "ok": False,
            "reason": "not_ready_for_review",
            "slug": safe_slug,
            "state": state,
            "copied": False,
            "activated": False,
            "sent": False,
        }

    repo_path = str(status.get("repo_path") or "").strip()
    repo_path_obj = Path(repo_path) if repo_path else None
    repo_name = repo_path_obj.name if repo_path_obj and repo_path_obj.name else safe_slug

    prompt_text = f"{REVIEW_PROMPT_PREFIX} {repo_name}"
    clip_fn = clipboard_writer or write_clipboard
    clip_fn(prompt_text)

    # NOTE: DAK_REVIEW_COPY_ONLY=1 仅将审卷降级为激活窗口+复制，不影响 dispatch_accept 的自动发送
    effective_auto_send = (
        auto_send
        and os.environ.get("DAK_AUTO_SEND", "1") != "0"
        and os.environ.get("DAK_REVIEW_COPY_ONLY", "0") != "1"
    )
    notify_fn = popup_sender or send_windows_popup

    try:
        if activator is not None:
            act_res = activator(review_keyword, exclude_keyword, effective_auto_send)
        else:
            act_res = _default_activate_and_send_review(
                review_keyword,
                exclude_keyword,
                effective_auto_send,
            )
    except Exception as exc:  # noqa: BLE001
        act_res = {"activated": False, "sent": False, "reason": f"activator_error: {exc}"}

    activated = bool(act_res.get("activated", False))
    sent = bool(act_res.get("sent", False))
    reason = str(act_res.get("reason") or ("sent" if sent else "window_not_found"))

    if not activated:
        occluded_by = str(act_res.get("occluded_by") or "").strip()
        occ_suffix = f"，遮挡窗口：{occluded_by}" if occluded_by else ""
        notify_fn(
            "[dev-architect-kit] 未自动发送",
            f"未自动发送（{reason}{occ_suffix}），已复制 {prompt_text} 到剪贴板",
        )
        payload: dict[str, Any] = {
            "ok": False,
            "reason": reason,
            "slug": safe_slug,
            "repo_name": repo_name,
            "state": state,
            "copied": True,
            "activated": False,
            "sent": False,
        }
        if occluded_by:
            payload["occluded_by"] = occluded_by
        return payload

    return {
        "ok": True,
        "reason": reason,
        "slug": safe_slug,
        "repo_name": repo_name,
        "state": state,
        "copied": True,
        "activated": True,
        "sent": sent,
    }


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for dev-architect-dispatch."""
    parser = argparse.ArgumentParser(
        description="Handle dak://accept and dak://review notifications safely."
    )
    parser.add_argument(
        "uri",
        help="Protocol URI (e.g. dak://accept?slug=demo-12345678 or dak://review?slug=demo-12345678).",
    )
    parser.add_argument(
        "--bridge-dir",
        default="",
        help="Optional override for bridge root directory.",
    )
    parser.add_argument(
        "--copy-only",
        action="store_true",
        help="Copy prompt and activate the target window without sending keystrokes.",
    )
    args = parser.parse_args(argv)

    try:
        action, slug = parse_dak_uri(args.uri)
    except ValueError as exc:
        print(f"[ERROR] {exc}", flush=True)
        return 2

    if args.bridge_dir.strip():
        settings = Settings(bridge_dir=Path(args.bridge_dir).expanduser().resolve())
    else:
        settings = Settings.load()

    ide_keyword = os.environ.get("DAK_IDE_WINDOW_KEYWORD", "Antigravity").strip() or "Antigravity"
    if action == "review":
        review_keyword = os.environ.get("DAK_REVIEW_WINDOW_KEYWORD", "Gemini").strip() or "Gemini"
        result = dispatch_review(
            slug,
            settings,
            auto_send=not args.copy_only,
            review_keyword=review_keyword,
            exclude_keyword=ide_keyword,
        )
    else:
        result = dispatch_accept(
            slug,
            settings,
            auto_send=not args.copy_only,
            ide_keyword=ide_keyword,
        )
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
