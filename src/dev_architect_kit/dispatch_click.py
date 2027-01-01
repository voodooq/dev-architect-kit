"""Safe handler for dak://accept?slug=<repo_slug> Toast activation."""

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
PENDING_STATES: frozenset[str] = frozenset({"TASK_READY", "NEEDS_REVISION"})
ACCEPT_PROMPT = "/arch-loop 接单"

_ACTIVATE_AND_SEND_SCRIPT = r"""
$repoName = $env:DAK_TARGET_REPO
$parentName = $env:DAK_TARGET_PARENT
$ideKeyword = $env:DAK_IDE_KEYWORD
$autoSend = ($env:DAK_AUTO_SEND -eq '1')
$focusKeys = $env:DAK_IDE_CHAT_FOCUS_KEYS
$clickOffsetX = if ($env:DAK_CHAT_CLICK_OFFSET_X) { [int]$env:DAK_CHAT_CLICK_OFFSET_X } else { 120 }
$clickOffsetY = if ($env:DAK_CHAT_CLICK_OFFSET_Y) { [int]$env:DAK_CHAT_CLICK_OFFSET_Y } else { 95 }

if (-not $repoName -or -not $ideKeyword) {
    @{ activated = $false; sent = $false; reason = 'missing_target'; match_count = 0 } | ConvertTo-Json -Compress
    exit 0
}

Add-Type @"
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;

public static class DakWin32 {
    public delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

    [StructLayout(LayoutKind.Sequential)]
    public struct RECT {
        public int Left;
        public int Top;
        public int Right;
        public int Bottom;
    }

    [DllImport("user32.dll")]
    public static extern bool EnumWindows(EnumWindowsProc enumProc, IntPtr lParam);

    [DllImport("user32.dll")]
    public static extern bool IsWindowVisible(IntPtr hWnd);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    public static extern int GetWindowText(IntPtr hWnd, StringBuilder lpString, int nMaxCount);

    [DllImport("user32.dll")]
    public static extern int GetWindowTextLength(IntPtr hWnd);

    [DllImport("user32.dll")]
    public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);

    [DllImport("user32.dll")]
    public static extern bool SetForegroundWindow(IntPtr hWnd);

    [DllImport("user32.dll")]
    public static extern bool BringWindowToTop(IntPtr hWnd);

    [DllImport("user32.dll")]
    public static extern IntPtr GetForegroundWindow();

    [DllImport("user32.dll")]
    public static extern bool IsIconic(IntPtr hWnd);

    [DllImport("user32.dll")]
    public static extern bool GetWindowRect(IntPtr hWnd, out RECT lpRect);

    [DllImport("user32.dll")]
    public static extern bool SetCursorPos(int X, int Y);

    [DllImport("user32.dll")]
    public static extern void mouse_event(uint dwFlags, uint dx, uint dy, uint dwData, UIntPtr dwExtraInfo);

    [DllImport("user32.dll")]
    public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);

    [DllImport("kernel32.dll")]
    public static extern uint GetCurrentThreadId();

    [DllImport("user32.dll")]
    public static extern bool AttachThreadInput(uint idAttach, uint idAttachTo, bool fAttach);
}
"@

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
    @{ activated = $false; sent = $false; reason = 'window_not_found'; match_count = 0 } | ConvertTo-Json -Compress
    exit 0
}
if ($matchesList.Count -gt 1) {
    @{ activated = $false; sent = $false; reason = 'window_ambiguous'; match_count = $matchesList.Count } | ConvertTo-Json -Compress
    exit 0
}

$target = $matchesList[0]
$targetHwnd = [IntPtr]$target.hwnd
if ([DakWin32]::IsIconic($targetHwnd)) {
    [void][DakWin32]::ShowWindow($targetHwnd, 9)
}

$fgHwnd = [DakWin32]::GetForegroundWindow()
$dummyPid = [uint32]0
$fgThread = if ($fgHwnd -ne [IntPtr]::Zero) { [DakWin32]::GetWindowThreadProcessId($fgHwnd, [ref]$dummyPid) } else { [uint32]0 }
$curThread = [DakWin32]::GetCurrentThreadId()
$attached = $false
if ($fgThread -ne 0 -and $fgThread -ne $curThread) {
    $attached = [DakWin32]::AttachThreadInput($curThread, $fgThread, $true)
}
try {
    [void][DakWin32]::BringWindowToTop($targetHwnd)
    [void][DakWin32]::SetForegroundWindow($targetHwnd)
} finally {
    if ($attached) {
        [void][DakWin32]::AttachThreadInput($curThread, $fgThread, $false)
    }
}
Start-Sleep -Milliseconds 150

if ([DakWin32]::GetForegroundWindow() -ne $targetHwnd) {
    @{ activated = $false; sent = $false; reason = 'foreground_verify_failed'; match_count = 1; title = $target.title } | ConvertTo-Json -Compress
    exit 0
}

if (-not $autoSend) {
    @{ activated = $true; sent = $false; reason = 'activated_copy_only'; match_count = 1; title = $target.title } | ConvertTo-Json -Compress
    exit 0
}

Start-Sleep -Milliseconds 250
if ([DakWin32]::GetForegroundWindow() -ne $targetHwnd) {
    @{ activated = $false; sent = $false; reason = 'foreground_lost_before_send'; match_count = 1; title = $target.title } | ConvertTo-Json -Compress
    exit 0
}

Add-Type -AssemblyName System.Windows.Forms | Out-Null

if ($focusKeys) {
    [System.Windows.Forms.SendKeys]::SendWait($focusKeys)
    Start-Sleep -Milliseconds 200
} else {
    $rect = New-Object DakWin32+RECT
    if ([DakWin32]::GetWindowRect($targetHwnd, [ref]$rect)) {
        $clickX = [Math]::Max($rect.Left + 20, $rect.Right - $clickOffsetX)
        $clickY = [Math]::Max($rect.Top + 20, $rect.Bottom - $clickOffsetY)
        [void][DakWin32]::SetCursorPos($clickX, $clickY)
        Start-Sleep -Milliseconds 60
        [DakWin32]::mouse_event(0x0002, 0, 0, 0, [UIntPtr]::Zero)
        [DakWin32]::mouse_event(0x0004, 0, 0, 0, [UIntPtr]::Zero)
        Start-Sleep -Milliseconds 180
    }
}

[System.Windows.Forms.SendKeys]::SendWait('^v')
Start-Sleep -Milliseconds 150
[System.Windows.Forms.SendKeys]::SendWait('{ENTER}')

@{ activated = $true; sent = $true; reason = 'sent'; match_count = 1; title = $target.title } | ConvertTo-Json -Compress
exit 0
"""


def _validate_slug(slug: str) -> str:
    cleaned = slug.strip()
    if not cleaned or cleaned in {".", ".."} or not SAFE_SLUG_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid repo slug '{slug}'.")
    return cleaned


def parse_dak_uri(uri: str) -> tuple[str, str]:
    """Parse and strictly validate a dak://accept?slug=<repo_slug> protocol URI."""
    parsed = urlsplit(uri.strip())
    if parsed.scheme.lower() != "dak":
        raise ValueError(f"Unsupported URI scheme '{parsed.scheme}'. Expected 'dak'.")
    if parsed.netloc.lower() != "accept" or parsed.path not in {"", "/"}:
        raise ValueError(f"Unsupported dak action '{parsed.netloc}{parsed.path}'. Expected 'accept'.")
    query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=False)
    extra_keys = set(query.keys()) - {"slug"}
    if extra_keys:
        raise ValueError(f"Unexpected query parameters: {', '.join(sorted(extra_keys))}.")
    slug_values = query.get("slug", [])
    if len(slug_values) != 1:
        raise ValueError("URI must contain exactly one 'slug' query parameter.")
    return "accept", _validate_slug(slug_values[0])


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


def _default_activate_and_send(
    repo_name: str,
    ide_keyword: str,
    auto_send: bool,
    parent_name: str = "",
) -> dict[str, Any]:
    if platform.system() != "Windows":
        return {"activated": False, "sent": False, "reason": "unsupported_os"}

    encoded = base64.b64encode(_ACTIVATE_AND_SEND_SCRIPT.encode("utf-16le")).decode("ascii")
    env = dict(os.environ)
    env["DAK_TARGET_REPO"] = repo_name
    env["DAK_TARGET_PARENT"] = parent_name
    env["DAK_IDE_KEYWORD"] = ide_keyword
    env["DAK_AUTO_SEND"] = "1" if auto_send else "0"

    proc = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-WindowStyle",
            "Hidden",
            "-EncodedCommand",
            encoded,
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        shell=False,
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
    safe_slug = _validate_slug(slug)
    bridge_root = settings.bridge_dir.resolve()
    repo_dir = (bridge_root / safe_slug).resolve()
    try:
        repo_dir.relative_to(bridge_root)
    except ValueError as exc:
        raise ValueError(f"Slug '{slug}' escapes bridge directory.") from exc

    status_file = repo_dir / "status.json"
    if not status_file.is_file():
        return {
            "ok": False,
            "reason": "not_pending",
            "slug": safe_slug,
            "state": "",
            "copied": False,
            "activated": False,
            "sent": False,
        }

    try:
        status = json.loads(status_file.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        status = {}
    if not isinstance(status, dict):
        status = {}

    state = str(status.get("state") or "").strip().upper()
    if state not in PENDING_STATES:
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
        notify_fn(
            "[dev-architect-kit] 未自动发送",
            f"未自动发送（{reason}），已复制 /arch-loop 接单 到剪贴板（目标：{repo_name}）",
        )
        return {
            "ok": False,
            "reason": reason,
            "slug": safe_slug,
            "repo_name": repo_name,
            "state": state,
            "copied": True,
            "activated": False,
            "sent": False,
        }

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
        description="Handle dak://accept?slug=<repo_slug> notifications safely."
    )
    parser.add_argument("uri", help="Protocol URI (e.g. dak://accept?slug=demo-12345678).")
    parser.add_argument(
        "--bridge-dir",
        default="",
        help="Optional override for bridge root directory.",
    )
    parser.add_argument(
        "--copy-only",
        action="store_true",
        help="Copy /arch-loop 接单 and activate the window without sending keystrokes.",
    )
    args = parser.parse_args(argv)

    try:
        _action, slug = parse_dak_uri(args.uri)
    except ValueError as exc:
        print(f"[ERROR] {exc}", flush=True)
        return 2

    if args.bridge_dir.strip():
        settings = Settings(bridge_dir=Path(args.bridge_dir).expanduser().resolve())
    else:
        settings = Settings.load()

    ide_keyword = os.environ.get("DAK_IDE_WINDOW_KEYWORD", "Antigravity").strip() or "Antigravity"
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
