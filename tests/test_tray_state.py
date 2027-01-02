"""Headless unit tests for the Windows System Tray state engine (tray_state.py)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from unittest import mock

from dev_architect_kit.config import Settings
from dev_architect_kit.tray_state import TrayConfig, TrayStateManager, list_visible_ide_windows
from dev_architect_kit.workspace import repo_slug


class TestTrayState(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.ws = self.root / "work"
        self.ws.mkdir()
        self.bridge_dir = self.root / "bridge"
        self.bridge_dir.mkdir()
        self.settings = Settings(
            allowed_workspace_roots=[self.ws],
            state_dir=self.root / "state",
            bridge_dir=self.bridge_dir,
            default_review_mode="strict",
        )
        self.base_now = datetime(2027, 1, 1, 10, 0, 0, tzinfo=timezone.utc)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_status(
        self,
        repo_path: Path,
        state: str,
        updated_at: datetime,
        task_id: str = "task-1",
        summary: str = "demo",
    ) -> str:
        slug = repo_slug(repo_path.resolve())
        status_file = self.bridge_dir / slug / "status.json"
        status_file.parent.mkdir(parents=True, exist_ok=True)
        status_file.write_text(
            json.dumps(
                {
                    "repo_slug": slug,
                    "repo_path": str(repo_path.resolve()),
                    "state": state,
                    "task_id": task_id,
                    "updated_at": updated_at.isoformat(),
                    "last_actor": "gemini",
                    "summary": summary,
                    "review_mode": "strict",
                }
            ),
            encoding="utf-8",
        )
        return slug

    @staticmethod
    def _find_project(snapshot: dict[str, object], slug: str) -> dict[str, object]:
        projects = snapshot["projects"]
        assert isinstance(projects, list)
        for item in projects:
            if item["repo_slug"] == slug:
                return item
        raise AssertionError(f"Project slug not found in snapshot: {slug}")

    def test_auto_checkin_known_and_newly_discovered_workspace_repo(self) -> None:
        known_repo = self.ws / "KnownAlpha"
        known_repo.mkdir()
        known_slug = self._write_status(known_repo, "IDLE", self.base_now)

        # Depth-2 new folder under allowed workspace roots
        new_repo = self.ws / "group" / "FreshBeta"
        new_repo.mkdir(parents=True)
        new_slug = repo_slug(new_repo.resolve())

        # Ignored hidden/venv dir should never auto check-in
        hidden_dir = self.ws / ".venv" / "HiddenPkg"
        hidden_dir.mkdir(parents=True)

        windows = [
            "KnownAlpha - Antigravity",
            "FreshBeta - Antigravity",
            "HiddenPkg - Antigravity",
        ]
        mgr = TrayStateManager(
            settings=self.settings,
            window_provider=lambda: windows,
            enable_popups=False,
        )

        snap = mgr.tick(now=self.base_now)
        known_proj = self._find_project(snap, known_slug)
        new_proj = self._find_project(snap, new_slug)
        self.assertEqual(known_proj["presence"], "ONLINE")
        self.assertTrue(known_proj["window_open"])
        self.assertEqual(new_proj["presence"], "ONLINE")
        self.assertEqual(new_proj["bridge_state"], "IDLE")
        self.assertTrue(new_proj["window_open"])
        self.assertEqual(snap["counts"]["online"], 2)

        all_names = {p["repo_name"] for p in snap["projects"]}
        self.assertNotIn("HiddenPkg", all_names)

        checkin_slugs = {e["repo_slug"] for e in snap["events"] if e["level"] == "CHECK-IN"}
        self.assertEqual(checkin_slugs, {known_slug, new_slug})

        # Second tick should not duplicate CHECK-IN events
        snap2 = mgr.tick(now=self.base_now + timedelta(minutes=1))
        self.assertEqual([e for e in snap2["events"] if e["level"] == "CHECK-IN"], [])

    def test_idle_transition_after_30_minutes(self) -> None:
        repo = self.ws / "IdleRepo"
        repo.mkdir()
        slug = self._write_status(repo, "APPROVED", self.base_now)

        mgr = TrayStateManager(
            settings=self.settings,
            window_provider=lambda: ["IdleRepo - Antigravity"],
        )

        s0 = mgr.tick(now=self.base_now)
        self.assertEqual(self._find_project(s0, slug)["presence"], "ONLINE")

        s29 = mgr.tick(now=self.base_now + timedelta(minutes=29))
        self.assertEqual(self._find_project(s29, slug)["presence"], "ONLINE")

        s30 = mgr.tick(now=self.base_now + timedelta(minutes=30))
        self.assertEqual(self._find_project(s30, slug)["presence"], "IDLE")
        self.assertEqual(s30["counts"]["idle"], 1)

    def test_auto_offline_closed_window_and_2h_inactivity(self) -> None:
        closed_repo = self.ws / "ClosedRepo"
        closed_repo.mkdir()
        closed_slug = self._write_status(closed_repo, "IDLE", self.base_now)

        open_repo = self.ws / "OpenStaleRepo"
        open_repo.mkdir()
        open_slug = self._write_status(open_repo, "APPROVED", self.base_now)

        windows: list[str] = ["OpenStaleRepo - Antigravity"]
        mgr = TrayStateManager(
            settings=self.settings,
            window_provider=lambda: list(windows),
        )

        s0 = mgr.tick(now=self.base_now)
        self.assertEqual(self._find_project(s0, closed_slug)["presence"], "ONLINE")
        self.assertEqual(self._find_project(s0, open_slug)["presence"], "ONLINE")

        # 15m with closed window -> closed_repo becomes OFFLINE, open_repo stays ONLINE
        s15 = mgr.tick(now=self.base_now + timedelta(minutes=15))
        self.assertEqual(self._find_project(s15, closed_slug)["presence"], "OFFLINE")
        self.assertEqual(self._find_project(s15, open_slug)["presence"], "ONLINE")
        offline_events = [e for e in s15["events"] if e["level"] == "OFFLINE"]
        self.assertEqual(len(offline_events), 1)
        self.assertEqual(offline_events[0]["repo_slug"], closed_slug)

        # 120m total inactivity -> open_repo also becomes OFFLINE even with window open
        s120 = mgr.tick(now=self.base_now + timedelta(minutes=120))
        self.assertEqual(self._find_project(s120, open_slug)["presence"], "OFFLINE")
        self.assertEqual(s120["counts"]["offline"], 2)

    def test_auto_revive_on_window_reopen_or_new_task(self) -> None:
        repo_a = self.ws / "ReviveWin"
        repo_b = self.ws / "ReviveTask"
        repo_a.mkdir()
        repo_b.mkdir()
        slug_a = self._write_status(repo_a, "IDLE", self.base_now)
        slug_b = self._write_status(repo_b, "IDLE", self.base_now)

        windows: list[str] = []
        mgr = TrayStateManager(
            settings=self.settings,
            window_provider=lambda: list(windows),
        )

        mgr.tick(now=self.base_now)
        s_off = mgr.tick(now=self.base_now + timedelta(minutes=20))
        self.assertEqual(self._find_project(s_off, slug_a)["presence"], "OFFLINE")
        self.assertEqual(self._find_project(s_off, slug_b)["presence"], "OFFLINE")

        # Re-open window for repo_a and push new TASK_READY for repo_b
        windows.append("ReviveWin - Antigravity")
        self._write_status(repo_b, "TASK_READY", self.base_now + timedelta(minutes=25), task_id="task-2")
        s_rev = mgr.tick(now=self.base_now + timedelta(minutes=25))

        self.assertEqual(self._find_project(s_rev, slug_a)["presence"], "ONLINE")
        self.assertEqual(self._find_project(s_rev, slug_b)["presence"], "ONLINE")
        self.assertEqual(s_rev["counts"]["online"], 2)
        self.assertEqual(s_rev["counts"]["task_ready"], 1)

        revive_slugs = {e["repo_slug"] for e in s_rev["events"] if e["level"] == "CHECK-IN"}
        self.assertEqual(revive_slugs, {slug_a, slug_b})

    def test_stale_in_progress_alert_deduplicates(self) -> None:
        repo = self.ws / "StaleRepo"
        repo.mkdir()
        slug = self._write_status(repo, "IN_PROGRESS", self.base_now, task_id="task-slow")

        popups: list[tuple[str, str]] = []
        mgr = TrayStateManager(
            settings=self.settings,
            config=TrayConfig(stale_in_progress_minutes=15.0),
            window_provider=lambda: ["StaleRepo - Antigravity"],
            popup_sender=lambda t, m, **kw: popups.append((t, m)) or True,
            enable_popups=True,
        )

        s14 = mgr.tick(now=self.base_now + timedelta(minutes=14))
        self.assertFalse(self._find_project(s14, slug)["is_stale"])
        self.assertEqual(s14["counts"]["stale"], 0)
        self.assertEqual(popups, [])

        s15 = mgr.tick(now=self.base_now + timedelta(minutes=15))
        proj15 = self._find_project(s15, slug)
        self.assertTrue(proj15["is_stale"])
        self.assertGreaterEqual(proj15["stale_minutes"], 15.0)
        self.assertEqual(s15["counts"]["stale"], 1)
        warn_events = [e for e in s15["events"] if e["level"] == "WARN"]
        self.assertEqual(len(warn_events), 1)
        self.assertEqual(len(popups), 1)

        # Next tick with identical task_id & updated_at must NOT fire duplicate WARN or popup
        s20 = mgr.tick(now=self.base_now + timedelta(minutes=20))
        self.assertTrue(self._find_project(s20, slug)["is_stale"])
        self.assertEqual([e for e in s20["events"] if e["level"] == "WARN"], [])
        self.assertEqual(len(popups), 1)

    def test_manual_offline_override_and_auto_revive_on_new_task(self) -> None:
        repo = self.ws / "ManualRepo"
        repo.mkdir()
        slug = self._write_status(repo, "IDLE", self.base_now, task_id="t-old")

        overrides_file = self.bridge_dir / ".tray_overrides.json"
        mgr = TrayStateManager(
            settings=self.settings,
            window_provider=lambda: ["ManualRepo - Antigravity"],
            manual_offline_file=overrides_file,
        )

        s0 = mgr.tick(now=self.base_now)
        self.assertEqual(self._find_project(s0, slug)["presence"], "ONLINE")

        mgr.set_manual_offline(slug, True)
        self.assertTrue(overrides_file.is_file())
        s_off = mgr.tick(now=self.base_now + timedelta(minutes=1))
        proj_off = self._find_project(s_off, slug)
        self.assertEqual(proj_off["presence"], "OFFLINE")
        self.assertTrue(proj_off["manually_offline"])

        # New active task clears manual offline override and revives to ONLINE
        self._write_status(repo, "TASK_READY", self.base_now + timedelta(minutes=2), task_id="t-new")
        s_rev = mgr.tick(now=self.base_now + timedelta(minutes=2))
        proj_rev = self._find_project(s_rev, slug)
        self.assertEqual(proj_rev["presence"], "ONLINE")
        self.assertFalse(proj_rev["manually_offline"])
        saved_overrides = json.loads(overrides_file.read_text(encoding="utf-8"))
        self.assertNotIn(slug, saved_overrides)

        # Compatibility with simple bool override format {"slug": true}
        self._write_status(repo, "IDLE", self.base_now + timedelta(minutes=3), task_id="t-idle")
        overrides_file.write_text(json.dumps({slug: True}), encoding="utf-8")
        # Ensure mtime differs on fast filesystems
        s_bool = mgr.tick(now=self.base_now + timedelta(minutes=4))
        self.assertEqual(self._find_project(s_bool, slug)["presence"], "OFFLINE")

    def test_popup_transition_uris_match_watcher(self) -> None:
        repo = self.ws / "PopupRepo"
        repo.mkdir()
        slug = self._write_status(repo, "IDLE", self.base_now, task_id="t-0")

        sent_popups: list[dict[str, str]] = []

        def fake_popup(title: str, message: str, launch_uri: str = "", action_label: str = "") -> bool:
            sent_popups.append(
                {
                    "title": title,
                    "message": message,
                    "launch_uri": launch_uri,
                    "action_label": action_label,
                }
            )
            return True

        mgr = TrayStateManager(
            settings=self.settings,
            window_provider=lambda: [],
            popup_sender=fake_popup,
            enable_popups=True,
        )

        # Baseline tick must not pop existing states
        mgr.tick(now=self.base_now)
        self.assertEqual(sent_popups, [])

        self._write_status(repo, "TASK_READY", self.base_now + timedelta(minutes=1), task_id="t-1")
        mgr.tick(now=self.base_now + timedelta(minutes=1))
        self._write_status(repo, "READY_FOR_REVIEW", self.base_now + timedelta(minutes=2), task_id="t-1")
        mgr.tick(now=self.base_now + timedelta(minutes=2))

        self.assertEqual(sent_popups[0]["launch_uri"], f"dak://accept?slug={slug}")
        self.assertEqual(sent_popups[0]["action_label"], "一键接单")
        self.assertEqual(sent_popups[1]["launch_uri"], f"dak://review?slug={slug}")
        self.assertEqual(sent_popups[1]["action_label"], "一键审交卷")

    def test_cli_once_no_popup_returns_valid_snapshot(self) -> None:
        repo = self.ws / "CliRepo"
        repo.mkdir()
        slug = self._write_status(repo, "TASK_READY", self.base_now, task_id="cli-task")

        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "dev_architect_kit.tray_state",
                "--bridge-dir",
                str(self.bridge_dir),
                "--once",
                "--no-popup",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        payload = json.loads(proc.stdout.strip())
        for key in ("generated_at", "counts", "projects", "events"):
            self.assertIn(key, payload)
        for ckey in (
            "online",
            "idle",
            "offline",
            "task_ready",
            "in_progress",
            "ready_for_review",
            "stale",
        ):
            self.assertIn(ckey, payload["counts"])
        self.assertEqual(self._find_project(payload, slug)["bridge_state"], "TASK_READY")

    def test_list_visible_ide_windows_uses_ctypes_without_subprocess(self) -> None:
        with mock.patch(
            "subprocess.run",
            side_effect=AssertionError("list_visible_ide_windows must not spawn subprocesses"),
        ):
            titles = list_visible_ide_windows("Antigravity")
        self.assertIsInstance(titles, list)
        for item in titles:
            self.assertIsInstance(item, str)
            self.assertIn("antigravity", item.lower())

    def test_active_ide_slug_z_order_and_sync_active_project_json(self) -> None:
        repo_a = self.ws / "AlphaProj"
        repo_b = self.ws / "BetaProj"
        repo_a.mkdir()
        repo_b.mkdir()
        slug_a = self._write_status(repo_a, "READY_FOR_REVIEW", self.base_now, task_id="t-a")
        slug_b = self._write_status(repo_b, "TASK_READY", self.base_now, task_id="t-b")

        status_a_file = self.bridge_dir / slug_a / "status.json"
        status_b_file = self.bridge_dir / slug_b / "status.json"
        before_a = status_a_file.read_text(encoding="utf-8")
        before_b = status_b_file.read_text(encoding="utf-8")

        # Z-order: BetaProj is topmost first
        windows = ["BetaProj - Antigravity", "AlphaProj - Antigravity"]
        mgr = TrayStateManager(
            settings=self.settings,
            window_provider=lambda: list(windows),
            enable_popups=False,
        )

        active_file = self.bridge_dir / "active_project.json"
        projects_file = self.bridge_dir / "projects.json"

        with mock.patch(
            "dev_architect_kit.tray_state.record_active_project",
            wraps=__import__("dev_architect_kit.bridge", fromlist=["record_active_project"]).record_active_project,
        ) as m_rec:
            snap1 = mgr.tick(now=self.base_now)
            self.assertEqual(snap1["active_ide_slug"], slug_b)
            self.assertEqual(m_rec.call_count, 1)
            self.assertTrue(active_file.is_file())
            self.assertTrue(projects_file.is_file())
            active1 = json.loads(active_file.read_text(encoding="utf-8"))
            self.assertEqual(active1["repo_slug"], slug_b)
            self.assertEqual(active1["last_action"], "tray_auto_checkin")

            # Repeated tick with same active_ide_slug must NOT rewrite active_project.json
            snap2 = mgr.tick(now=self.base_now + timedelta(seconds=2))
            self.assertEqual(snap2["active_ide_slug"], slug_b)
            self.assertEqual(m_rec.call_count, 1)

            # Switching topmost IDE window updates active_ide_slug and active_project.json
            windows[:] = ["AlphaProj - Antigravity", "BetaProj - Antigravity"]
            snap3 = mgr.tick(now=self.base_now + timedelta(seconds=4))
            self.assertEqual(snap3["active_ide_slug"], slug_a)
            self.assertEqual(m_rec.call_count, 2)
            active3 = json.loads(active_file.read_text(encoding="utf-8"))
            self.assertEqual(active3["repo_slug"], slug_a)
            projects_list = json.loads(projects_file.read_text(encoding="utf-8"))
            self.assertEqual({p["repo_slug"] for p in projects_list}, {slug_a, slug_b})

        # Existing status.json files must never be overwritten
        self.assertEqual(status_a_file.read_text(encoding="utf-8"), before_a)
        self.assertEqual(status_b_file.read_text(encoding="utf-8"), before_b)

    def test_autopilot_suppresses_self_occluding_toasts(self) -> None:
        repo = self.ws / "AutoToastRepo"
        repo.mkdir()
        slug = self._write_status(repo, "IDLE", self.base_now, task_id="t-0")
        settings_file = self.bridge_dir / ".tray_settings.json"
        popups: list[dict[str, str]] = []

        def fake_popup(title: str, message: str, launch_uri: str = "", action_label: str = "") -> bool:
            popups.append({"title": title, "message": message, "launch_uri": launch_uri, "action_label": action_label})
            return True

        mgr = TrayStateManager(
            settings=self.settings,
            window_provider=lambda: [],
            popup_sender=fake_popup,
            enable_popups=True,
        )

        # 1. Missing settings file -> Toasts pop normally
        mgr.tick(now=self.base_now)
        self._write_status(repo, "TASK_READY", self.base_now + timedelta(seconds=10), task_id="t-1")
        s1 = mgr.tick(now=self.base_now + timedelta(seconds=10))
        self.assertEqual(len(popups), 1)
        self.assertEqual(popups[0]["launch_uri"], f"dak://accept?slug={slug}")
        self.assertTrue(any(e["level"] == "EVENT" for e in s1["events"]))

        # 2. auto_accept=True suppresses TASK_READY and NEEDS_REVISION, while APPROVED still pops
        settings_file.write_text(json.dumps({"auto_accept": True, "auto_review": False}), encoding="utf-8")
        self._write_status(repo, "NEEDS_REVISION", self.base_now + timedelta(seconds=20), task_id="t-2")
        s2 = mgr.tick(now=self.base_now + timedelta(seconds=20))
        self.assertEqual(len(popups), 1)
        self.assertTrue(any(e["level"] == "EVENT" and "NEEDS_REVISION" in e["message"] for e in s2["events"]))

        self._write_status(repo, "TASK_READY", self.base_now + timedelta(seconds=30), task_id="t-3")
        s3 = mgr.tick(now=self.base_now + timedelta(seconds=30))
        self.assertEqual(len(popups), 1)
        self.assertTrue(any(e["level"] == "EVENT" and "TASK_READY" in e["message"] for e in s3["events"]))

        self._write_status(repo, "APPROVED", self.base_now + timedelta(seconds=40), task_id="t-3")
        mgr.tick(now=self.base_now + timedelta(seconds=40))
        self.assertEqual(len(popups), 2)
        self.assertIn("APPROVED", popups[1]["title"])

        # 3. auto_review=True suppresses READY_FOR_REVIEW while leaving EVENT log intact
        settings_file.write_text(json.dumps({"auto_accept": False, "auto_review": True}), encoding="utf-8")
        self._write_status(repo, "READY_FOR_REVIEW", self.base_now + timedelta(seconds=50), task_id="t-4")
        s4 = mgr.tick(now=self.base_now + timedelta(seconds=50))
        self.assertEqual(len(popups), 2)
        self.assertTrue(any(e["level"] == "EVENT" and "READY_FOR_REVIEW" in e["message"] for e in s4["events"]))

        # 4. Both false -> READY_FOR_REVIEW pops normally again
        settings_file.write_text(json.dumps({"auto_accept": False, "auto_review": False}), encoding="utf-8")
        self._write_status(repo, "READY_FOR_REVIEW", self.base_now + timedelta(seconds=60), task_id="t-5")
        mgr.tick(now=self.base_now + timedelta(seconds=60))
        self.assertEqual(len(popups), 3)
        self.assertEqual(popups[2]["launch_uri"], f"dak://review?slug={slug}")


if __name__ == "__main__":
    unittest.main()
