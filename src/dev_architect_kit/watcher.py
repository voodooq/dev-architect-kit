"""Zero-dependency File Bridge status watcher with native Windows desktop popups."""

from __future__ import annotations

import argparse
import base64
import json
import os
import platform
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from dev_architect_kit.config import Settings
from dev_architect_kit.workspace import repo_slug

DEFAULT_NOTIFY_STATES: frozenset[str] = frozenset(
    {
        "TASK_READY",
        "NEEDS_REVISION",
        "READY_FOR_REVIEW",
        "APPROVED",
    }
)

_WINDOWS_POPUP_SCRIPT = r"""
$title = $env:DAK_POPUP_TITLE
$message = $env:DAK_POPUP_MESSAGE
$launch = $env:DAK_POPUP_LAUNCH
$actionLabel = $env:DAK_POPUP_ACTION_LABEL
if (-not $title) { $title = 'dev-architect-kit' }
if (-not $message) { $message = '' }

try {
    [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
    [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
    $escTitle = [System.Security.SecurityElement]::Escape($title)
    $escMessage = [System.Security.SecurityElement]::Escape($message)
    $launchAttrs = ''
    $actionsXml = ''
    if ($launch) {
        $escLaunch = [System.Security.SecurityElement]::Escape($launch)
        $launchAttrs = " launch='$escLaunch' activationType='protocol'"
        $label = if ($actionLabel) { $actionLabel } else { 'Open' }
        $escLabel = [System.Security.SecurityElement]::Escape($label)
        $actionsXml = "<actions><action content='$escLabel' arguments='$escLaunch' activationType='protocol' /></actions>"
    }
    $xmlText = "<toast$launchAttrs><visual><binding template='ToastGeneric'><text>$escTitle</text><text>$escMessage</text></binding></visual>$actionsXml</toast>"
    $doc = New-Object Windows.Data.Xml.Dom.XmlDocument
    $doc.LoadXml($xmlText)
    $toast = New-Object Windows.UI.Notifications.ToastNotification $doc
    $appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
    [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)
    exit 0
} catch {
    try {
        Add-Type -AssemblyName System.Windows.Forms | Out-Null
        Add-Type -AssemblyName System.Drawing | Out-Null
        $icon = New-Object System.Windows.Forms.NotifyIcon
        $icon.Icon = [System.Drawing.SystemIcons]::Information
        $icon.BalloonTipTitle = $title
        $icon.BalloonTipText = $message
        $icon.Visible = $true
        $icon.ShowBalloonTip(5000)
        Start-Sleep -Milliseconds 5500
        $icon.Dispose()
        exit 0
    } catch {
        [Console]::Error.WriteLine($_.Exception.Message)
        exit 1
    }
}
"""


@dataclass(frozen=True)
class BridgeEvent:
    """Represents a state transition detected in bridge/<repo_slug>/status.json."""

    repo_slug: str
    repo_name: str
    task_id: str
    previous_state: str
    new_state: str
    review_mode: str
    last_actor: str
    summary: str
    updated_at: str
    status_path: str


def _truncate_text(text: str, max_chars: int = 120) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[: max_chars - 3].rstrip() + "..."


def format_notification(event: BridgeEvent) -> tuple[str, str]:
    """Format a concise notification (title, message) with the next-step workflow hint."""
    title = f"[dev-architect-kit] {event.repo_name} -> {event.new_state}"
    if event.new_state in {"TASK_READY", "NEEDS_REVISION"}:
        hint = "请在 Antigravity 中执行 /arch-loop 接单"
    elif event.new_state == "READY_FOR_REVIEW":
        hint = "请切回 Gemini 桌面端说“审交卷”"
    elif event.new_state == "APPROVED":
        hint = "任务已通过验收"
    else:
        hint = f"当前状态：{event.new_state}"

    parts = [f"mode={event.review_mode}", f"task={event.task_id or '(none)'}"]
    summary_short = _truncate_text(event.summary, max_chars=120)
    if summary_short:
        parts.append(summary_short)
    parts.append(hint)
    return title, " | ".join(parts)


def send_windows_popup(
    title: str,
    message: str,
    launch_uri: str = "",
    action_label: str = "",
) -> bool:
    """Send a native Windows Toast (with optional dak:// action and NotifyIcon fallback)."""
    if platform.system() != "Windows":
        print(f"[NOTIFICATION] {title} | {message}", flush=True)
        return False

    # NOTE: 通过环境变量传递正文并用 Base64 EncodedCommand 启动脚本，避免引号与命令注入
    encoded_script = base64.b64encode(_WINDOWS_POPUP_SCRIPT.encode("utf-16le")).decode("ascii")
    env = dict(os.environ)
    env["DAK_POPUP_TITLE"] = title
    env["DAK_POPUP_MESSAGE"] = message
    env["DAK_POPUP_LAUNCH"] = launch_uri
    env["DAK_POPUP_ACTION_LABEL"] = action_label

    try:
        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-WindowStyle",
                "Hidden",
                "-EncodedCommand",
                encoded_script,
            ],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode == 0:
            return True
    except (OSError, subprocess.SubprocessError):
        pass

    print(f"[NOTIFICATION] {title} | {message}", flush=True)
    return False


class BridgeWatcher:
    """Polls bridge/*/status.json and emits deduplicated events on state transitions."""

    def __init__(
        self,
        bridge_dir: Path,
        notify_states: frozenset[str] | None = None,
        notifier: Callable[[BridgeEvent], None] | None = None,
        repo_slugs: frozenset[str] | None = None,
    ) -> None:
        self.bridge_dir = Path(bridge_dir)
        self.notify_states = (
            frozenset(s.strip().upper() for s in notify_states)
            if notify_states is not None
            else DEFAULT_NOTIFY_STATES
        )
        self.repo_slugs = (
            frozenset(s.strip().lower() for s in repo_slugs if s.strip())
            if repo_slugs
            else None
        )
        self.notifier = notifier
        self._last_seen: dict[str, tuple[str, str, str]] = {}
        self._last_state: dict[str, str] = {}

    def scan_once(self, emit: bool = True) -> list[BridgeEvent]:
        """Scan matching repository status files once and emit events on state changes."""
        if not self.bridge_dir.is_dir():
            return []

        events: list[BridgeEvent] = []
        for child in sorted(self.bridge_dir.iterdir(), key=lambda p: p.name.lower()):
            if not child.is_dir():
                continue
            status_file = child / "status.json"
            if not status_file.is_file():
                continue
            raw = self._read_status(status_file)
            if raw is None:
                continue

            slug = str(raw.get("repo_slug") or child.name).strip() or child.name
            if self.repo_slugs is not None and slug.lower() not in self.repo_slugs:
                continue
            new_state = str(raw.get("state") or "").strip().upper()
            updated_at = str(raw.get("updated_at") or "").strip()
            task_id = str(raw.get("task_id") or "").strip()
            fingerprint = (new_state, updated_at, task_id)

            if self._last_seen.get(slug) == fingerprint:
                continue

            previous_state = self._last_state.get(slug, "")
            self._last_seen[slug] = fingerprint
            self._last_state[slug] = new_state

            if not emit or new_state not in self.notify_states:
                continue

            repo_path_str = str(raw.get("repo_path") or "").strip()
            repo_name = Path(repo_path_str).name if repo_path_str else slug
            review_mode = str(raw.get("review_mode") or "strict").strip().lower() or "strict"
            event = BridgeEvent(
                repo_slug=slug,
                repo_name=repo_name,
                task_id=task_id,
                previous_state=previous_state,
                new_state=new_state,
                review_mode=review_mode,
                last_actor=str(raw.get("last_actor") or "").strip(),
                summary=str(raw.get("summary") or "").strip(),
                updated_at=updated_at,
                status_path=str(status_file),
            )
            events.append(event)
            if self.notifier is not None:
                self.notifier(event)

        return events

    def run_forever(self, interval_seconds: float = 2.0, notify_on_start: bool = False) -> None:
        """Baseline current states and poll continuously until KeyboardInterrupt."""
        interval = max(0.5, float(interval_seconds))
        self.scan_once(emit=notify_on_start)
        try:
            while True:
                time.sleep(interval)
                self.scan_once(emit=True)
        except KeyboardInterrupt:
            return

    @staticmethod
    def _read_status(status_file: Path) -> dict[str, Any] | None:
        try:
            parsed = json.loads(status_file.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            return None
        return parsed if isinstance(parsed, dict) else None


def _build_default_notifier(
    no_popup: bool,
    popup_sender: Callable[..., bool] | None = None,
) -> Callable[[BridgeEvent], None]:
    sender = popup_sender or send_windows_popup

    def _notify(event: BridgeEvent) -> None:
        title, message = format_notification(event)
        launch_uri = ""
        action_label = ""
        if event.new_state in {"TASK_READY", "NEEDS_REVISION"}:
            launch_uri = f"dak://accept?slug={quote(event.repo_slug, safe='')}"
            action_label = "一键接单"
        elif event.new_state == "READY_FOR_REVIEW":
            launch_uri = f"dak://review?slug={quote(event.repo_slug, safe='')}"
            action_label = "一键审交卷"
        if no_popup:
            suffix = f" | launch={launch_uri}" if launch_uri else ""
            print(f"{title} | {message}{suffix}", flush=True)
            return
        sender(title, message, launch_uri=launch_uri, action_label=action_label)
        print(f"{title} | {message}", flush=True)

    return _notify


def _resolve_repo_slugs(
    raw_slugs: list[str],
    raw_paths: list[str],
) -> frozenset[str] | None:
    selected: set[str] = set()
    for item in raw_slugs:
        for chunk in item.split(","):
            cleaned = chunk.strip().lower()
            if cleaned:
                selected.add(cleaned)
    for raw_path in raw_paths:
        cleaned_path = raw_path.strip()
        if cleaned_path:
            selected.add(repo_slug(Path(cleaned_path).expanduser().resolve()).lower())
    return frozenset(selected) if selected else None


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for dev-architect-watcher."""
    parser = argparse.ArgumentParser(
        description="Watch dev-architect-kit File Bridge status transitions and trigger desktop popups."
    )
    parser.add_argument(
        "--bridge-dir",
        default="",
        help="Bridge root directory (defaults to Settings.load().bridge_dir).",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=2.0,
        help="Polling interval in seconds (default: 2.0, minimum: 0.5).",
    )
    parser.add_argument(
        "--repo-slug",
        action="append",
        default=[],
        help="Limit watching to specific repo slug(s); repeatable or comma-separated.",
    )
    parser.add_argument(
        "--repo-path",
        action="append",
        default=[],
        help="Limit watching to specific repo path(s); repeatable.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single scan and exit.",
    )
    parser.add_argument(
        "--notify-on-start",
        action="store_true",
        help="Emit notifications for matching states during the initial scan.",
    )
    parser.add_argument(
        "--no-popup",
        action="store_true",
        help="Print formatted notifications to stdout instead of showing desktop popups.",
    )
    args = parser.parse_args(argv)

    if args.interval < 0.5:
        parser.error("--interval must be at least 0.5 seconds.")

    bridge_dir = (
        Path(args.bridge_dir).expanduser().resolve()
        if args.bridge_dir.strip()
        else Settings.load().bridge_dir
    )
    repo_slugs = _resolve_repo_slugs(args.repo_slug, args.repo_path)
    watcher = BridgeWatcher(
        bridge_dir=bridge_dir,
        notifier=_build_default_notifier(no_popup=args.no_popup),
        repo_slugs=repo_slugs,
    )

    if args.once:
        watcher.scan_once(emit=args.notify_on_start)
        return 0

    watcher.run_forever(interval_seconds=args.interval, notify_on_start=args.notify_on_start)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
