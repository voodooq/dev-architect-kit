"""Headless state engine for the zero-dependency Windows System Tray client."""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import platform
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from dev_architect_kit.bridge import record_active_project
from dev_architect_kit.config import Settings
from dev_architect_kit.watcher import BridgeEvent, format_notification, send_windows_popup
from dev_architect_kit.workspace import IGNORED_DIRS, repo_slug

ACTIVE_BRIDGE_STATES: frozenset[str] = frozenset(
    {
        "TASK_READY",
        "IN_PROGRESS",
        "READY_FOR_REVIEW",
        "NEEDS_REVISION",
    }
)

POPUP_TRANSITION_STATES: frozenset[str] = frozenset(
    {
        "TASK_READY",
        "NEEDS_REVISION",
        "READY_FOR_REVIEW",
        "APPROVED",
    }
)

MANUAL_OVERRIDES_FILENAME = ".tray_overrides.json"
TRAY_SETTINGS_FILENAME = ".tray_settings.json"

_PRESENCE_ORDER: dict[str, int] = {
    "ONLINE": 0,
    "IDLE": 1,
    "OFFLINE": 2,
}

_BRIDGE_STATE_ORDER: dict[str, int] = {
    "TASK_READY": 0,
    "NEEDS_REVISION": 1,
    "READY_FOR_REVIEW": 2,
    "IN_PROGRESS": 3,
    "APPROVED": 4,
    "IDLE": 5,
}


@dataclass(frozen=True)
class TrayConfig:
    """Lifecycle and TTL thresholds for the tray state machine."""

    stale_in_progress_minutes: float = 15.0
    idle_minutes: float = 30.0
    offline_closed_window_minutes: float = 15.0
    offline_inactive_minutes: float = 120.0
    ide_keyword: str = "Antigravity"


@dataclass(frozen=True)
class TrayLogEvent:
    """Structured event emitted by TrayStateManager for the tray log panel."""

    timestamp: str
    level: str
    repo_slug: str
    repo_name: str
    message: str


@dataclass(frozen=True)
class ProjectSession:
    """Snapshot representation of a tracked repository session."""

    repo_slug: str
    repo_name: str
    repo_path: str
    bridge_state: str
    review_mode: str
    task_id: str
    summary: str
    updated_at: str
    window_open: bool
    window_title: str
    presence: str
    is_stale: bool
    stale_minutes: float
    manually_offline: bool
    report_path: str


def _ensure_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_iso_utc(raw: str) -> datetime | None:
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return _ensure_utc(parsed)


def _fingerprint_str(fingerprint: tuple[str, str, str]) -> str:
    return "|".join(fingerprint)


def list_visible_ide_windows(ide_keyword: str = "Antigravity") -> list[str]:
    """Return Z-order-preserved, deduplicated visible top-level window titles matching ide_keyword."""
    needle = ide_keyword.strip().lower()
    if not needle or platform.system() != "Windows":
        return []

    # NOTE: 使用原生 Win32 ctypes 枚举窗口并保留 Z-order（最顶层/最近活跃窗口优先），避免闪黑框抢焦点
    try:
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        enum_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        user32.EnumWindows.argtypes = [enum_proc_type, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int

        titles: list[str] = []
        seen: set[str] = set()

        def _enum_callback(hwnd: int, _lparam: int) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            copied = user32.GetWindowTextW(hwnd, buf, length + 1)
            if copied <= 0:
                return True
            title = buf.value
            if title and needle in title.lower() and title not in seen:
                seen.add(title)
                titles.append(title)
            return True

        callback = enum_proc_type(_enum_callback)
        user32.EnumWindows(callback, 0)
        return titles
    except (OSError, AttributeError, ValueError):
        return []


def _is_ignored_workspace_dir(path: Path) -> bool:
    name = path.name
    return name.startswith(".") or name in IGNORED_DIRS or name.endswith(".egg-info")


def _discover_workspace_dirs(roots: list[Path]) -> list[Path]:
    """Scan depth 1-2 directories under allowed workspace roots safely."""
    discovered: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        try:
            resolved_root = root.expanduser().resolve()
        except OSError:
            continue
        if not resolved_root.is_dir():
            continue
        try:
            level1 = sorted(resolved_root.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for d1 in level1:
            if not d1.is_dir() or d1.is_symlink() or _is_ignored_workspace_dir(d1):
                continue
            r1 = d1.resolve()
            if r1 not in seen:
                seen.add(r1)
                discovered.append(r1)
            try:
                level2 = sorted(r1.iterdir(), key=lambda p: p.name.lower())
            except OSError:
                continue
            for d2 in level2:
                if not d2.is_dir() or d2.is_symlink() or _is_ignored_workspace_dir(d2):
                    continue
                r2 = d2.resolve()
                if r2 not in seen:
                    seen.add(r2)
                    discovered.append(r2)
    return discovered


class TrayStateManager:
    """Tracks IDE auto check-in, workflow transitions, stale warnings, and TTL auto-offline."""

    def __init__(
        self,
        settings: Settings,
        config: TrayConfig | None = None,
        window_provider: Callable[[], list[str]] | None = None,
        popup_sender: Callable[..., bool] | None = None,
        enable_popups: bool = False,
        manual_offline_file: Path | None = None,
    ) -> None:
        self.settings = settings
        self.config = config or TrayConfig()
        self._window_provider = window_provider or (
            lambda: list_visible_ide_windows(self.config.ide_keyword)
        )
        self._popup_sender = popup_sender or send_windows_popup
        self.enable_popups = enable_popups
        self.manual_offline_file = manual_offline_file or (
            settings.bridge_dir / MANUAL_OVERRIDES_FILENAME
        )

        self._baseline_done = False
        self._last_fingerprints: dict[str, tuple[str, str, str]] = {}
        self._last_presence: dict[str, str] = {}
        self._last_window_open: dict[str, bool] = {}
        self._last_window_seen: dict[str, datetime] = {}
        self._first_seen_at: dict[str, datetime] = {}
        self._stale_alerted: set[tuple[str, str, str]] = set()
        self._error_seen: dict[str, int] = {}
        self._auto_checked_in: dict[str, dict[str, Any]] = {}
        self._manual_overrides: dict[str, dict[str, Any]] = {}
        self._last_overrides_sig: tuple[int, int] | None = None
        self._last_settings_sig: tuple[int, int] | None = None
        self._autopilot_flags: tuple[bool, bool] = (False, False)
        self._last_active_ide_slug = ""

    def _read_tray_autopilot_flags(self) -> tuple[bool, bool]:
        """Read (auto_accept, auto_review) from .tray_settings.json with stat-signature caching."""
        settings_path = self.settings.bridge_dir / TRAY_SETTINGS_FILENAME
        if not settings_path.is_file():
            self._last_settings_sig = None
            self._autopilot_flags = (False, False)
            return self._autopilot_flags
        try:
            st = settings_path.stat()
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            return self._autopilot_flags
        if self._last_settings_sig == sig:
            return self._autopilot_flags
        self._last_settings_sig = sig
        try:
            raw = json.loads(settings_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            self._autopilot_flags = (False, False)
            return self._autopilot_flags
        if not isinstance(raw, dict):
            self._autopilot_flags = (False, False)
            return self._autopilot_flags
        self._autopilot_flags = (
            bool(raw.get("auto_accept", False)),
            bool(raw.get("auto_review", False)),
        )
        return self._autopilot_flags

    def set_manual_offline(self, slug: str, offline: bool) -> None:
        """Persist a manual offline override for a repository slug."""
        cleaned_slug = slug.strip()
        if not cleaned_slug:
            raise ValueError("repo_slug must not be empty.")
        self._sync_overrides_from_disk()
        if offline:
            fp = self._last_fingerprints.get(cleaned_slug)
            self._manual_overrides[cleaned_slug] = {
                "offline": True,
                "fingerprint": _fingerprint_str(fp) if fp is not None else "",
            }
        else:
            self._manual_overrides.pop(cleaned_slug, None)
        self._write_overrides_to_disk()

    def _sync_overrides_from_disk(self) -> None:
        path = self.manual_offline_file
        if not path.is_file():
            self._last_overrides_sig = None
            return
        try:
            st = path.stat()
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            return
        if self._last_overrides_sig == sig:
            return
        self._last_overrides_sig = sig
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(raw, dict):
            return

        updated: dict[str, dict[str, Any]] = {}
        for slug, value in raw.items():
            key = str(slug).strip()
            if not key:
                continue
            if isinstance(value, bool):
                if value:
                    prev = self._manual_overrides.get(key, {})
                    updated[key] = {
                        "offline": True,
                        "fingerprint": str(prev.get("fingerprint", "")),
                    }
            elif isinstance(value, dict) and bool(value.get("offline", False)):
                updated[key] = {
                    "offline": True,
                    "fingerprint": str(value.get("fingerprint", "")),
                }
        self._manual_overrides = updated

    def _write_overrides_to_disk(self) -> None:
        path = self.manual_offline_file
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(self._manual_overrides, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            st = path.stat()
            self._last_overrides_sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            return

    def _read_json_safe(
        self,
        file_path: Path,
        events: list[TrayLogEvent],
        now_iso: str,
        slug_hint: str = "",
    ) -> Any | None:
        try:
            mtime_ns = file_path.stat().st_mtime_ns
            content = file_path.read_text(encoding="utf-8-sig")
            parsed = json.loads(content)
            self._error_seen.pop(str(file_path), None)
            return parsed
        except (OSError, json.JSONDecodeError) as exc:
            key = str(file_path)
            sig = mtime_ns if "mtime_ns" in locals() else -1
            if self._error_seen.get(key) != sig:
                self._error_seen[key] = sig
                events.append(
                    TrayLogEvent(
                        timestamp=now_iso,
                        level="ERROR",
                        repo_slug=slug_hint,
                        repo_name=slug_hint or file_path.name,
                        message=f"Failed to read {file_path.name}: {exc}",
                    )
                )
            return None

    def _collect_known_repos(
        self,
        events: list[TrayLogEvent],
        now_iso: str,
    ) -> dict[str, dict[str, Any]]:
        repos: dict[str, dict[str, Any]] = {}
        bridge_dir = self.settings.bridge_dir

        if bridge_dir.is_dir():
            for child in sorted(bridge_dir.iterdir(), key=lambda p: p.name.lower()):
                if not child.is_dir():
                    continue
                status_file = child / "status.json"
                if not status_file.is_file():
                    continue
                raw = self._read_json_safe(status_file, events, now_iso, slug_hint=child.name)
                if not isinstance(raw, dict):
                    continue
                slug = str(raw.get("repo_slug") or child.name).strip() or child.name
                repo_path_str = str(raw.get("repo_path") or "").strip()
                repo_name = Path(repo_path_str).name if repo_path_str else slug
                report_file = child / "outbox" / "latest_report.md"
                repos[slug] = {
                    "repo_slug": slug,
                    "repo_name": repo_name,
                    "repo_path": repo_path_str,
                    "bridge_state": str(raw.get("state") or "IDLE").strip().upper() or "IDLE",
                    "review_mode": str(raw.get("review_mode") or "strict").strip().lower() or "strict",
                    "task_id": str(raw.get("task_id") or "").strip(),
                    "summary": str(raw.get("summary") or "").strip(),
                    "updated_at": str(raw.get("updated_at") or "").strip(),
                    "last_actor": str(raw.get("last_actor") or "").strip(),
                    "status_path": str(status_file),
                    "report_path": str(report_file) if report_file.is_file() else "",
                }

            projects_file = bridge_dir / "projects.json"
            if projects_file.is_file():
                raw_projects = self._read_json_safe(projects_file, events, now_iso)
                if isinstance(raw_projects, list):
                    for item in raw_projects:
                        if not isinstance(item, dict):
                            continue
                        slug = str(item.get("repo_slug") or "").strip()
                        if not slug or slug in repos:
                            continue
                        repo_path_str = str(item.get("repo_path") or "").strip()
                        repo_name = (
                            str(item.get("repo_name") or "").strip()
                            or (Path(repo_path_str).name if repo_path_str else slug)
                        )
                        report_file = bridge_dir / slug / "outbox" / "latest_report.md"
                        repos[slug] = {
                            "repo_slug": slug,
                            "repo_name": repo_name,
                            "repo_path": repo_path_str,
                            "bridge_state": str(item.get("state") or "IDLE").strip().upper() or "IDLE",
                            "review_mode": str(item.get("review_mode") or "strict").strip().lower() or "strict",
                            "task_id": "",
                            "summary": "",
                            "updated_at": str(item.get("updated_at") or "").strip(),
                            "last_actor": "",
                            "status_path": str(bridge_dir / slug / "status.json"),
                            "report_path": str(report_file) if report_file.is_file() else "",
                        }

        for slug, item in self._auto_checked_in.items():
            if slug not in repos:
                repos[slug] = dict(item)

        return repos

    @staticmethod
    def _match_windows_to_repos(
        repos: dict[str, dict[str, Any]],
        window_titles: list[str],
    ) -> tuple[dict[str, str], set[str]]:
        """Match visible IDE window titles to known repos (repo_name first, parent fallback)."""
        matched: dict[str, str] = {}
        consumed_titles: set[str] = set()

        for slug, info in repos.items():
            repo_needle = str(info["repo_name"]).strip().lower()
            if not repo_needle:
                continue
            for title in window_titles:
                if repo_needle in title.lower():
                    matched[slug] = title
                    consumed_titles.add(title)
                    break

        # NOTE: 仅在标题未被任何具体仓库名命中时，才允许父目录名兜底匹配，避免误标同级子项目
        for slug, info in repos.items():
            if slug in matched:
                continue
            repo_path_str = str(info["repo_path"]).strip()
            if not repo_path_str:
                continue
            parent_name = Path(repo_path_str).parent.name.strip().lower()
            if not parent_name or len(parent_name) < 2:
                continue
            for title in window_titles:
                if title in consumed_titles:
                    continue
                if parent_name in title.lower():
                    matched[slug] = title
                    break

        return matched, consumed_titles

    def _discover_new_checked_in_repos(
        self,
        repos: dict[str, dict[str, Any]],
        window_titles: list[str],
        consumed_titles: set[str],
        now_iso: str,
        events: list[TrayLogEvent],
    ) -> dict[str, str]:
        """Auto-discover newly opened depth 1-2 workspace folders matching IDE window titles."""
        remaining_titles = [t for t in window_titles if t not in consumed_titles]
        if not remaining_titles or not self.settings.allowed_workspace_roots:
            return {}

        newly_matched: dict[str, str] = {}
        candidates = _discover_workspace_dirs(self.settings.allowed_workspace_roots)
        # 更长的目录名更具体，优先匹配以避免短词误命中
        candidates.sort(key=lambda p: len(p.name), reverse=True)

        for candidate in candidates:
            name_lower = candidate.name.strip().lower()
            if len(name_lower) < 2:
                continue
            slug = repo_slug(candidate)
            if slug in repos:
                continue
            hit_title = ""
            for title in remaining_titles:
                if name_lower in title.lower():
                    hit_title = title
                    break
            if not hit_title:
                continue

            entry = {
                "repo_slug": slug,
                "repo_name": candidate.name,
                "repo_path": str(candidate),
                "bridge_state": "IDLE",
                "review_mode": self.settings.default_review_mode,
                "task_id": "",
                "summary": "",
                "updated_at": "",
                "last_actor": "",
                "status_path": str(self.settings.bridge_dir / slug / "status.json"),
                "report_path": "",
            }
            self._auto_checked_in[slug] = entry
            repos[slug] = dict(entry)
            newly_matched[slug] = hit_title
            events.append(
                TrayLogEvent(
                    timestamp=now_iso,
                    level="CHECK-IN",
                    repo_slug=slug,
                    repo_name=candidate.name,
                    message=f"Auto checked-in from IDE window: {hit_title}",
                )
            )

        return newly_matched

    def tick(
        self,
        now: datetime | None = None,
        emit_popups: bool | None = None,
    ) -> dict[str, Any]:
        """Run one scan/evaluation cycle and return a JSON-serializable snapshot."""
        now_utc = _ensure_utc(now)
        now_iso = now_utc.isoformat()
        should_popup = self.enable_popups if emit_popups is None else emit_popups
        events: list[TrayLogEvent] = []

        self._sync_overrides_from_disk()
        repos = self._collect_known_repos(events, now_iso)

        try:
            window_titles = list(self._window_provider())
        except Exception as exc:  # noqa: BLE001
            window_titles = []
            events.append(
                TrayLogEvent(
                    timestamp=now_iso,
                    level="ERROR",
                    repo_slug="",
                    repo_name="tray",
                    message=f"window_provider failed: {exc}",
                )
            )

        matched_windows, consumed_titles = self._match_windows_to_repos(repos, window_titles)
        new_checkins = self._discover_new_checked_in_repos(
            repos, window_titles, consumed_titles, now_iso, events
        )
        matched_windows.update(new_checkins)
        new_checkin_slugs = set(new_checkins.keys())

        exact_title_to_slug: dict[str, str] = {}
        fallback_title_to_slug: dict[str, str] = {}
        for m_slug, m_title in matched_windows.items():
            if m_title in consumed_titles or m_slug in new_checkin_slugs:
                exact_title_to_slug.setdefault(m_title, m_slug)
            else:
                fallback_title_to_slug.setdefault(m_title, m_slug)

        active_ide_slug = ""
        for title in window_titles:
            if title in exact_title_to_slug:
                active_ide_slug = exact_title_to_slug[title]
                break
        if not active_ide_slug:
            for title in window_titles:
                if title in fallback_title_to_slug:
                    active_ide_slug = fallback_title_to_slug[title]
                    break

        if active_ide_slug and active_ide_slug != self._last_active_ide_slug:
            self._last_active_ide_slug = active_ide_slug
            active_info = repos.get(active_ide_slug)
            if active_info is not None:
                active_name = str(active_info["repo_name"])
                active_path_str = str(active_info["repo_path"]).strip()
                if active_path_str:
                    active_path = Path(active_path_str)
                    if active_path.is_dir():
                        try:
                            record_active_project(
                                active_path,
                                self.settings,
                                last_action="tray_auto_checkin",
                            )
                        except OSError:
                            pass
                events.append(
                    TrayLogEvent(
                        timestamp=now_iso,
                        level="CHECK-IN",
                        repo_slug=active_ide_slug,
                        repo_name=active_name,
                        message=f"Active IDE project switched to {active_name} ({active_path_str})",
                    )
                )

        overrides_dirty = False
        sessions: list[ProjectSession] = []

        for slug, info in repos.items():
            repo_name = str(info["repo_name"])
            repo_path_str = str(info["repo_path"])
            bridge_state = str(info["bridge_state"])
            review_mode = str(info["review_mode"])
            task_id = str(info["task_id"])
            summary = str(info["summary"])
            updated_at = str(info["updated_at"])
            updated_dt = _parse_iso_utc(updated_at)

            fingerprint = (bridge_state, updated_at, task_id)
            fp_str = _fingerprint_str(fingerprint)
            prev_fingerprint = self._last_fingerprints.get(slug)
            self._last_fingerprints[slug] = fingerprint

            if slug not in self._first_seen_at:
                self._first_seen_at[slug] = now_utc

            window_title = matched_windows.get(slug, "")
            window_open = bool(window_title)
            was_window_open = self._last_window_open.get(slug)
            self._last_window_open[slug] = window_open

            # NOTE: 仅在窗口从关闭变为打开或新发现且无 updated_at 时刷新 last_window_seen，
            # 防止一直开着不动的老窗口无限续命而无法触发 30m IDLE / 2h OFFLINE。
            if window_open and (was_window_open is False or (was_window_open is None and updated_dt is None)):
                self._last_window_seen[slug] = now_utc

            override = self._manual_overrides.get(slug)
            manually_offline = bool(override and override.get("offline", False))
            if manually_offline and override is not None and not override.get("fingerprint"):
                # 兼容外部 UI 仅写入 {"slug": true} 的简写格式，首次感知时绑定当前指纹
                override["fingerprint"] = fp_str
                overrides_dirty = True

            if bridge_state in ACTIVE_BRIDGE_STATES:
                if manually_offline and override is not None:
                    stored_fp = str(override.get("fingerprint", ""))
                    if stored_fp != fp_str:
                        self._manual_overrides.pop(slug, None)
                        manually_offline = False
                        overrides_dirty = True
                presence = "ONLINE"
            elif manually_offline:
                presence = "OFFLINE"
            else:
                last_win_dt = self._last_window_seen.get(slug)
                if updated_dt is not None and last_win_dt is not None:
                    last_activity = max(updated_dt, last_win_dt)
                elif updated_dt is not None:
                    last_activity = updated_dt
                elif last_win_dt is not None:
                    last_activity = last_win_dt
                else:
                    last_activity = self._first_seen_at[slug]

                elapsed_minutes = max(0.0, (now_utc - last_activity).total_seconds() / 60.0)
                if not window_open and elapsed_minutes >= self.config.offline_closed_window_minutes:
                    presence = "OFFLINE"
                elif elapsed_minutes >= self.config.offline_inactive_minutes:
                    presence = "OFFLINE"
                elif elapsed_minutes >= self.config.idle_minutes:
                    presence = "IDLE"
                else:
                    presence = "ONLINE"

            prev_presence = self._last_presence.get(slug)
            self._last_presence[slug] = presence

            if slug not in new_checkin_slugs:
                if prev_presence is None and window_open and presence == "ONLINE":
                    events.append(
                        TrayLogEvent(
                            timestamp=now_iso,
                            level="CHECK-IN",
                            repo_slug=slug,
                            repo_name=repo_name,
                            message=f"IDE window detected: {window_title}",
                        )
                    )
                elif prev_presence == "OFFLINE" and presence == "ONLINE":
                    reason = "window reopened" if window_open else f"state={bridge_state}"
                    events.append(
                        TrayLogEvent(
                            timestamp=now_iso,
                            level="CHECK-IN",
                            repo_slug=slug,
                            repo_name=repo_name,
                            message=f"Auto-revived to ONLINE ({reason})",
                        )
                    )
                elif prev_presence is not None and prev_presence != "OFFLINE" and presence == "OFFLINE":
                    reason = "manual offline" if manually_offline else (
                        "window closed timeout" if not window_open else "inactivity TTL"
                    )
                    events.append(
                        TrayLogEvent(
                            timestamp=now_iso,
                            level="OFFLINE",
                            repo_slug=slug,
                            repo_name=repo_name,
                            message=f"Marked OFFLINE ({reason})",
                        )
                    )

            is_stale = False
            stale_minutes = 0.0
            if bridge_state == "IN_PROGRESS" and updated_dt is not None:
                in_prog_minutes = max(0.0, (now_utc - updated_dt).total_seconds() / 60.0)
                stale_minutes = round(in_prog_minutes, 1)
                if in_prog_minutes >= self.config.stale_in_progress_minutes:
                    is_stale = True
                    stale_key = (slug, task_id, updated_at)
                    if stale_key not in self._stale_alerted:
                        self._stale_alerted.add(stale_key)
                        msg = (
                            f"IN_PROGRESS stale for {stale_minutes:.1f}m "
                            f"(task={task_id or '(none)'})"
                        )
                        events.append(
                            TrayLogEvent(
                                timestamp=now_iso,
                                level="WARN",
                                repo_slug=slug,
                                repo_name=repo_name,
                                message=msg,
                            )
                        )
                        if should_popup:
                            self._popup_sender(
                                f"[dev-architect-kit] {repo_name} -> STALE",
                                msg,
                                launch_uri="",
                                action_label="",
                            )

            if (
                self._baseline_done
                and prev_fingerprint != fingerprint
                and bridge_state in POPUP_TRANSITION_STATES
            ):
                prev_state = prev_fingerprint[0] if prev_fingerprint else ""
                bridge_event = BridgeEvent(
                    repo_slug=slug,
                    repo_name=repo_name,
                    task_id=task_id,
                    previous_state=prev_state,
                    new_state=bridge_state,
                    review_mode=review_mode,
                    last_actor=str(info["last_actor"]),
                    summary=summary,
                    updated_at=updated_at,
                    status_path=str(info["status_path"]),
                )
                title, message = format_notification(bridge_event)
                events.append(
                    TrayLogEvent(
                        timestamp=now_iso,
                        level="EVENT",
                        repo_slug=slug,
                        repo_name=repo_name,
                        message=f"{bridge_state} (mode={review_mode}, task={task_id or '(none)'})",
                    )
                )
                if should_popup:
                    # NOTE: 自动驾驶开启时跳过对应状态的系统 Toast，防止右下角常驻置顶通知遮挡聊天输入框
                    auto_accept, auto_review = self._read_tray_autopilot_flags()
                    suppress_popup = (
                        (bridge_state in {"TASK_READY", "NEEDS_REVISION"} and auto_accept)
                        or (bridge_state == "READY_FOR_REVIEW" and auto_review)
                    )
                    if not suppress_popup:
                        launch_uri = ""
                        action_label = ""
                        if bridge_state in {"TASK_READY", "NEEDS_REVISION"}:
                            launch_uri = f"dak://accept?slug={quote(slug, safe='')}"
                            action_label = "一键接单"
                        elif bridge_state == "READY_FOR_REVIEW":
                            launch_uri = f"dak://review?slug={quote(slug, safe='')}"
                            action_label = "一键审交卷"
                        self._popup_sender(
                            title,
                            message,
                            launch_uri=launch_uri,
                            action_label=action_label,
                        )

            sessions.append(
                ProjectSession(
                    repo_slug=slug,
                    repo_name=repo_name,
                    repo_path=repo_path_str,
                    bridge_state=bridge_state,
                    review_mode=review_mode,
                    task_id=task_id,
                    summary=summary,
                    updated_at=updated_at,
                    window_open=window_open,
                    window_title=window_title,
                    presence=presence,
                    is_stale=is_stale,
                    stale_minutes=stale_minutes,
                    manually_offline=manually_offline,
                    report_path=str(info["report_path"]),
                )
            )

        if overrides_dirty:
            self._write_overrides_to_disk()

        self._baseline_done = True

        sessions.sort(
            key=lambda s: (
                _PRESENCE_ORDER.get(s.presence, 9),
                _BRIDGE_STATE_ORDER.get(s.bridge_state, 9),
                s.repo_name.lower(),
            )
        )

        counts = {
            "online": sum(1 for s in sessions if s.presence == "ONLINE"),
            "idle": sum(1 for s in sessions if s.presence == "IDLE"),
            "offline": sum(1 for s in sessions if s.presence == "OFFLINE"),
            "task_ready": sum(1 for s in sessions if s.bridge_state == "TASK_READY"),
            "in_progress": sum(1 for s in sessions if s.bridge_state == "IN_PROGRESS"),
            "ready_for_review": sum(1 for s in sessions if s.bridge_state == "READY_FOR_REVIEW"),
            "stale": sum(1 for s in sessions if s.is_stale),
        }

        return {
            "generated_at": now_iso,
            "active_ide_slug": active_ide_slug,
            "counts": counts,
            "projects": [asdict(s) for s in sessions],
            "events": [asdict(e) for e in events],
        }


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for dev-architect-tray-engine."""
    parser = argparse.ArgumentParser(
        description="Run the dev-architect-kit tray state engine (snapshot or JSON stream)."
    )
    parser.add_argument(
        "--bridge-dir",
        default="",
        help="Optional override for bridge root directory.",
    )
    parser.add_argument(
        "--manual-offline-file",
        default="",
        help="Optional override path for .tray_overrides.json.",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=2.0,
        help="Polling interval in seconds (default: 2.0, minimum: 0.5).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single tick, print one JSON snapshot, and exit.",
    )
    parser.add_argument(
        "--stream",
        action="store_true",
        help="Continuously print one compact JSON snapshot line per tick.",
    )
    parser.add_argument(
        "--no-popup",
        action="store_true",
        help="Disable Windows desktop Toast notifications.",
    )
    parser.add_argument(
        "--stale-minutes",
        type=float,
        default=15.0,
        help="Minutes before an IN_PROGRESS task emits a stale WARN alert.",
    )
    parser.add_argument(
        "--idle-minutes",
        type=float,
        default=30.0,
        help="Minutes of inactivity before IDLE/APPROVED transitions to IDLE presence.",
    )
    parser.add_argument(
        "--offline-closed-minutes",
        type=float,
        default=15.0,
        help="Minutes with closed IDE window before transitioning to OFFLINE.",
    )
    parser.add_argument(
        "--offline-inactive-minutes",
        type=float,
        default=120.0,
        help="Total minutes of inactivity before transitioning to OFFLINE.",
    )
    parser.add_argument(
        "--ide-keyword",
        default="",
        help="Override IDE window keyword (defaults to DAK_IDE_WINDOW_KEYWORD or 'Antigravity').",
    )
    args = parser.parse_args(argv)

    if args.interval < 0.5:
        parser.error("--interval must be at least 0.5 seconds.")

    settings = Settings.load()
    if args.bridge_dir.strip():
        settings = settings.model_copy(
            update={"bridge_dir": Path(args.bridge_dir).expanduser().resolve()}
        )

    ide_keyword = (
        args.ide_keyword.strip()
        or os.environ.get("DAK_IDE_WINDOW_KEYWORD", "Antigravity").strip()
        or "Antigravity"
    )
    config = TrayConfig(
        stale_in_progress_minutes=max(0.1, float(args.stale_minutes)),
        idle_minutes=max(0.1, float(args.idle_minutes)),
        offline_closed_window_minutes=max(0.1, float(args.offline_closed_minutes)),
        offline_inactive_minutes=max(0.1, float(args.offline_inactive_minutes)),
        ide_keyword=ide_keyword,
    )
    manual_file = (
        Path(args.manual_offline_file).expanduser().resolve()
        if args.manual_offline_file.strip()
        else None
    )
    manager = TrayStateManager(
        settings=settings,
        config=config,
        enable_popups=not args.no_popup,
        manual_offline_file=manual_file,
    )

    if args.once or not args.stream:
        snapshot = manager.tick()
        print(json.dumps(snapshot, ensure_ascii=False), flush=True)
        return 0

    interval = max(0.5, float(args.interval))
    try:
        while True:
            snapshot = manager.tick()
            print(json.dumps(snapshot, ensure_ascii=False), flush=True)
            time.sleep(interval)
    except (KeyboardInterrupt, BrokenPipeError, OSError):
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
