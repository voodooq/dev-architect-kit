"""Tests for review_mode support and zero-dependency BridgeWatcher."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dev_architect_kit.bridge import (
    normalize_review_mode,
    pull_bridge_task,
    push_bridge_report,
    record_active_project,
)
from dev_architect_kit.config import Settings
from dev_architect_kit.dispatch_click import (
    ACCEPT_PROMPT,
    REVIEW_PROMPT_PREFIX,
    dispatch_accept,
    dispatch_review,
    parse_dak_uri,
    select_review_window,
    select_target_window,
)
from dev_architect_kit.watcher import (
    BridgeEvent,
    BridgeWatcher,
    _build_default_notifier,
    format_notification,
)
from dev_architect_kit.workspace import repo_slug


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "dev@local.test")
    _git(repo, "config", "user.name", "Dev Architect")
    (repo / "README.md").write_text("# Demo Repo\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "chore: initial commit")


class TestWatcherAndReviewMode(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.ws = self.root / "work"
        self.ws.mkdir()
        self.state_dir = self.root / "state"
        self.bridge_dir = self.root / "bridge"
        self.settings = Settings(
            allowed_workspace_roots=[self.ws],
            max_review_rounds=3,
            max_diff_chars=50000,
            state_dir=self.state_dir,
            bridge_dir=self.bridge_dir,
            default_review_mode="strict",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_legacy_status_without_review_mode_defaults_to_strict(self) -> None:
        repo = self.ws / "legacy_repo"
        _init_git_repo(repo)
        entry = record_active_project(repo, self.settings, last_action="check")
        self.assertEqual(entry["review_mode"], "strict")

        status_file = self.bridge_dir / entry["repo_slug"] / "status.json"
        status_file.parent.mkdir(parents=True, exist_ok=True)
        inbox_file = status_file.parent / "inbox" / "current_task.md"
        inbox_file.parent.mkdir(parents=True, exist_ok=True)
        inbox_file.write_text("# Legacy Task\n", encoding="utf-8")
        # 写入不含 review_mode 的旧版 status.json
        status_file.write_text(
            json.dumps(
                {
                    "repo_slug": entry["repo_slug"],
                    "repo_path": str(repo),
                    "state": "TASK_READY",
                    "task_id": "legacy-1",
                    "updated_at": "2027-01-01T00:00:00+00:00",
                    "last_actor": "gemini_desktop",
                    "summary": "legacy task",
                }
            ),
            encoding="utf-8",
        )

        pulled = pull_bridge_task(repo, self.settings)
        self.assertTrue(pulled["found"])
        self.assertEqual(pulled["status"]["review_mode"], "strict")

        pushed = push_bridge_report(repo, summary="legacy done", settings=self.settings)
        self.assertEqual(pushed["review_mode"], "strict")
        self.assertEqual(pushed["state"], "READY_FOR_REVIEW")
        self.assertFalse(pushed["auto_approved"])

    def test_invalid_review_mode_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            normalize_review_mode("turbo")

        with mock.patch.dict(os.environ, {"DEV_ARCHITECT_REVIEW_MODE": "invalid_mode"}, clear=False):
            with self.assertRaises(ValueError):
                Settings.load(env_file=self.root / "missing.env", override_roots=[self.ws])

        repo = self.ws / "invalid_mode_repo"
        _init_git_repo(repo)
        with self.assertRaises(ValueError):
            push_bridge_report(repo, summary="test", settings=self.settings, review_mode="yolo")

    def test_quick_mode_and_env_default_priority(self) -> None:
        repo = self.ws / "quick_repo"
        _init_git_repo(repo)

        # 未在 status.json 指定 review_mode 时应回退到 settings.default_review_mode
        quick_settings = Settings(
            allowed_workspace_roots=[self.ws],
            state_dir=self.state_dir,
            bridge_dir=self.bridge_dir,
            default_review_mode="quick",
        )
        res = push_bridge_report(repo, summary="quick patch", settings=quick_settings)
        self.assertEqual(res["state"], "READY_FOR_REVIEW")
        self.assertEqual(res["review_mode"], "quick")
        self.assertFalse(res["auto_approved"])

        report_text = Path(res["report_path"]).read_text(encoding="utf-8")
        self.assertIn("- **Review Mode**: `quick`", report_text)
        saved_status = json.loads(Path(res["status_path"]).read_text(encoding="utf-8"))
        self.assertEqual(saved_status["review_mode"], "quick")

    def test_auto_mode_approves_or_falls_back(self) -> None:
        repo = self.ws / "auto_repo"
        _init_git_repo(repo)

        # 1. 红线通过 + 有 test_summary -> 自动 APPROVED
        approved = push_bridge_report(
            repo,
            summary="all checks green",
            test_summary="pytest: 12 passed",
            settings=self.settings,
            review_mode="auto",
        )
        self.assertEqual(approved["state"], "APPROVED")
        self.assertEqual(approved["review_mode"], "auto")
        self.assertTrue(approved["auto_approved"])
        approved_report = Path(approved["report_path"]).read_text(encoding="utf-8")
        self.assertIn("- **Auto Approved**: `true`", approved_report)

        # 2. test_summary 为空 -> 回退 READY_FOR_REVIEW
        no_test = push_bridge_report(
            repo,
            summary="missing tests",
            test_summary="",
            settings=self.settings,
            review_mode="auto",
        )
        self.assertEqual(no_test["state"], "READY_FOR_REVIEW")
        self.assertFalse(no_test["auto_approved"])
        no_test_report = Path(no_test["report_path"]).read_text(encoding="utf-8")
        self.assertIn("- **Auto Approved**: `false`", no_test_report)
        self.assertIn("test_summary is empty", no_test_report)

        # 3. 红线失败 -> 即使有 test_summary 也必须回退 READY_FOR_REVIEW
        (repo / ".architect").mkdir()
        (repo / ".architect" / "rules.json").write_text(
            json.dumps({"secret_scan": True, "forbidden_paths": ["deploy/*"]}),
            encoding="utf-8",
        )
        (repo / "deploy").mkdir()
        (repo / "deploy" / "prod.yml").write_text("replicas: 2\n", encoding="utf-8")
        guard_fail = push_bridge_report(
            repo,
            summary="touched forbidden path",
            test_summary="pytest: 12 passed",
            settings=self.settings,
            review_mode="auto",
        )
        self.assertEqual(guard_fail["state"], "READY_FOR_REVIEW")
        self.assertFalse(guard_fail["auto_approved"])
        guard_fail_report = Path(guard_fail["report_path"]).read_text(encoding="utf-8")
        self.assertIn("guardrails failed", guard_fail_report)

    def test_watcher_scan_transitions_dedupe_and_corrupt_json(self) -> None:
        emitted: list[BridgeEvent] = []
        watcher = BridgeWatcher(bridge_dir=self.bridge_dir, notifier=emitted.append)

        repo_dir = self.bridge_dir / "demo-12345678"
        repo_dir.mkdir(parents=True)
        status_file = repo_dir / "status.json"

        def write_status(state: str, updated_at: str, task_id: str = "t-1") -> None:
            status_file.write_text(
                json.dumps(
                    {
                        "repo_slug": "demo-12345678",
                        "repo_path": r"C:\path\to\demo",
                        "state": state,
                        "task_id": task_id,
                        "updated_at": updated_at,
                        "last_actor": "gemini_desktop",
                        "summary": "demo summary",
                        "review_mode": "quick",
                    }
                ),
                encoding="utf-8",
            )

        # 损坏的 status.json 应被安全忽略不抛错
        corrupt_dir = self.bridge_dir / "corrupt-00000000"
        corrupt_dir.mkdir(parents=True)
        (corrupt_dir / "status.json").write_text("{broken json", encoding="utf-8")

        # 启动基线 emit=False 不发射事件
        write_status("TASK_READY", "2027-01-01T01:00:00+00:00")
        self.assertEqual(watcher.scan_once(emit=False), [])
        self.assertEqual(emitted, [])

        # 未变化重复轮询不发射
        self.assertEqual(watcher.scan_once(emit=True), [])

        # 默认忽略 IN_PROGRESS 与 IDLE
        write_status("IN_PROGRESS", "2027-01-01T01:01:00+00:00")
        self.assertEqual(watcher.scan_once(emit=True), [])
        write_status("IDLE", "2027-01-01T01:02:00+00:00")
        self.assertEqual(watcher.scan_once(emit=True), [])

        # 状态跃迁到 READY_FOR_REVIEW 精确发射一次
        write_status("READY_FOR_REVIEW", "2027-01-01T01:03:00+00:00")
        first = watcher.scan_once(emit=True)
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0].new_state, "READY_FOR_REVIEW")
        self.assertEqual(first[0].previous_state, "IDLE")
        self.assertEqual(first[0].review_mode, "quick")
        self.assertEqual(len(emitted), 1)

        # 重复轮询去重
        self.assertEqual(watcher.scan_once(emit=True), [])
        self.assertEqual(len(emitted), 1)

        # Headless CLI 冒烟测试
        utf8_env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "dev_architect_kit.watcher",
                "--bridge-dir",
                str(self.bridge_dir),
                "--once",
                "--notify-on-start",
                "--no-popup",
            ],
            env=utf8_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        self.assertIn("READY_FOR_REVIEW", proc.stdout)

    def test_format_notification_hints(self) -> None:
        cases = [
            ("TASK_READY", "/arch-loop 接单"),
            ("NEEDS_REVISION", "/arch-loop 接单"),
            ("READY_FOR_REVIEW", "审交卷"),
            ("APPROVED", "已通过验收"),
        ]
        for state, expected_hint in cases:
            event = BridgeEvent(
                repo_slug="demo-12345678",
                repo_name="DemoRepo",
                task_id="task-42",
                previous_state="IDLE",
                new_state=state,
                review_mode="strict",
                last_actor="antigravity",
                summary="Short summary",
                updated_at="2027-01-01T00:00:00+00:00",
                status_path="status.json",
            )
            title, message = format_notification(event)
            self.assertIn("DemoRepo", title)
            self.assertIn(state, title)
            self.assertIn("mode=strict", message)
            self.assertIn("task=task-42", message)
            self.assertIn(expected_hint, message)

    def test_parse_dak_uri_validation(self) -> None:
        self.assertEqual(parse_dak_uri("dak://accept?slug=demo-12345678"), ("accept", "demo-12345678"))
        self.assertEqual(parse_dak_uri("dak://review?slug=demo-12345678"), ("review", "demo-12345678"))
        invalid_uris = [
            "http://accept?slug=demo-12345678",
            "dak://exec?slug=demo-12345678",
            "dak://accept?slug=../secret",
            "dak://review?slug=../secret",
            "dak://accept?slug=demo;whoami",
            "dak://accept?slug=demo&cmd=calc",
            "dak://review?slug=demo&cmd=calc",
            "dak://accept?slug=",
            "dak://accept",
            "dak://review",
        ]
        for bad in invalid_uris:
            with self.assertRaises(ValueError, msg=f"Should reject: {bad}"):
                parse_dak_uri(bad)

    def test_select_target_window_uniqueness(self) -> None:
        windows = [
            (101, "AlphaRepo - Antigravity"),
            (102, "AlphaRepo - Notepad"),
            (103, "BetaRepo - Antigravity"),
            (104, "BetaRepo - Antigravity (2)"),
        ]
        self.assertEqual(select_target_window(windows, "AlphaRepo"), (101, "AlphaRepo - Antigravity"))
        self.assertIsNone(select_target_window(windows, "GammaRepo"))
        # 歧义多窗口必须返回 None，严禁误发按键
        self.assertIsNone(select_target_window(windows, "BetaRepo"))

    def test_select_review_window_uniqueness(self) -> None:
        single_gemini = [
            (201, "Gemini - Architect"),
            (202, "Gemini Notes - Antigravity"),
            (203, "Explorer"),
        ]
        self.assertEqual(select_review_window(single_gemini), (201, "Gemini - Architect"))
        self.assertIsNone(select_review_window([(202, "Gemini Notes - Antigravity")]))
        self.assertIsNone(select_review_window([(203, "Explorer")]))
        # 多个 Gemini 窗口存在歧义时必须返回 None，严禁误发按键
        multi_gemini = [
            (201, "Gemini - Architect"),
            (204, "Google Gemini"),
        ]
        self.assertIsNone(select_review_window(multi_gemini))

    def test_dispatch_accept_lifecycle_and_fallback(self) -> None:
        slug = "demo-12345678"
        status_file = self.bridge_dir / slug / "status.json"
        status_file.parent.mkdir(parents=True, exist_ok=True)

        def write_state(state: str) -> None:
            status_file.write_text(
                json.dumps(
                    {
                        "repo_slug": slug,
                        "repo_path": r"C:\path\to\DemoRepo",
                        "state": state,
                        "task_id": "t-1",
                        "updated_at": "2027-01-01T00:00:00+00:00",
                        "last_actor": "gemini",
                        "summary": "run task",
                        "review_mode": "strict",
                    }
                ),
                encoding="utf-8",
            )

        copied: list[str] = []
        calls: list[tuple[str, str, bool]] = []
        popups: list[tuple[str, str]] = []

        # 1. 非待办状态（APPROVED / IDLE）直接跳过，不复制也不激活
        for non_pending in ("APPROVED", "IDLE"):
            write_state(non_pending)
            res = dispatch_accept(
                slug,
                self.settings,
                activator=lambda r, k, a: calls.append((r, k, a)) or {"activated": True, "sent": True},
                clipboard_writer=copied.append,
                popup_sender=lambda t, m, **kw: popups.append((t, m)) or True,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "not_pending")
        self.assertEqual(copied, [])
        self.assertEqual(calls, [])

        # 2. 待办状态（TASK_READY / NEEDS_REVISION）复制并调用 activator
        for pending in ("TASK_READY", "NEEDS_REVISION"):
            write_state(pending)
            res = dispatch_accept(
                slug,
                self.settings,
                auto_send=True,
                activator=lambda r, k, a: calls.append((r, k, a)) or {"activated": True, "sent": True, "reason": "sent"},
                clipboard_writer=copied.append,
                popup_sender=lambda t, m, **kw: popups.append((t, m)) or True,
            )
            self.assertTrue(res["ok"])
            self.assertTrue(res["copied"])
            self.assertTrue(res["activated"])
            self.assertTrue(res["sent"])
        expected_prompt = f"{ACCEPT_PROMPT} {r'C:\path\to\DemoRepo'}"
        self.assertEqual(copied, [expected_prompt, expected_prompt])
        self.assertEqual(calls, [("DemoRepo", "Antigravity", True), ("DemoRepo", "Antigravity", True)])

        # 3. activator 抛异常时触发回退弹窗且不崩溃
        def _boom(_r: str, _k: str, _a: bool) -> dict[str, object]:
            raise RuntimeError("win32 failed")

        write_state("TASK_READY")
        fallback_res = dispatch_accept(
            slug,
            self.settings,
            activator=_boom,
            clipboard_writer=copied.append,
            popup_sender=lambda t, m, **kw: popups.append((t, m)) or True,
        )
        self.assertFalse(fallback_res["ok"])
        self.assertTrue(fallback_res["copied"])
        self.assertFalse(fallback_res["activated"])
        self.assertFalse(fallback_res["sent"])
        self.assertEqual(len(popups), 1)
        self.assertIn("DemoRepo", popups[0][1])

    def test_dispatch_review_lifecycle_and_fallback(self) -> None:
        slug = "demo-12345678"
        status_file = self.bridge_dir / slug / "status.json"
        status_file.parent.mkdir(parents=True, exist_ok=True)

        def write_state(state: str) -> None:
            status_file.write_text(
                json.dumps(
                    {
                        "repo_slug": slug,
                        "repo_path": r"C:\path\to\DemoRepo",
                        "state": state,
                        "task_id": "t-review",
                        "updated_at": "2027-01-01T00:00:00+00:00",
                        "last_actor": "antigravity",
                        "summary": "ready for review",
                        "review_mode": "strict",
                    }
                ),
                encoding="utf-8",
            )

        copied: list[str] = []
        calls: list[tuple[str, str, bool]] = []
        popups: list[tuple[str, str]] = []

        # 1. 非 READY_FOR_REVIEW 状态必须跳过
        for invalid_state in ("TASK_READY", "APPROVED", "IDLE"):
            write_state(invalid_state)
            res = dispatch_review(
                slug,
                self.settings,
                activator=lambda r, e, a: calls.append((r, e, a)) or {"activated": True, "sent": True},
                clipboard_writer=copied.append,
                popup_sender=lambda t, m, **kw: popups.append((t, m)) or True,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "not_ready_for_review")
        self.assertEqual(copied, [])
        self.assertEqual(calls, [])

        # 2. READY_FOR_REVIEW 状态复制“审核 DemoRepo”并调用 activator
        write_state("READY_FOR_REVIEW")
        ok_res = dispatch_review(
            slug,
            self.settings,
            auto_send=True,
            activator=lambda r, e, a: calls.append((r, e, a)) or {"activated": True, "sent": True, "reason": "sent"},
            clipboard_writer=copied.append,
            popup_sender=lambda t, m, **kw: popups.append((t, m)) or True,
        )
        self.assertTrue(ok_res["ok"])
        self.assertTrue(ok_res["copied"])
        self.assertTrue(ok_res["activated"])
        self.assertTrue(ok_res["sent"])
        expected_prompt = f"{REVIEW_PROMPT_PREFIX} DemoRepo"
        self.assertEqual(copied, [expected_prompt])
        self.assertEqual(calls, [("Gemini", "Antigravity", True)])

        # 3. DAK_AUTO_SEND=0 时必须禁用自动按键
        with mock.patch.dict(os.environ, {"DAK_AUTO_SEND": "0"}, clear=False):
            dispatch_review(
                slug,
                self.settings,
                auto_send=True,
                activator=lambda r, e, a: calls.append((r, e, a)) or {"activated": True, "sent": False, "reason": "activated_copy_only"},
                clipboard_writer=copied.append,
                popup_sender=lambda t, m, **kw: popups.append((t, m)) or True,
            )
        self.assertEqual(calls[-1], ("Gemini", "Antigravity", False))

        # 4. activator 抛异常时触发回退弹窗且不崩溃
        def _boom(_r: str, _e: str, _a: bool) -> dict[str, object]:
            raise RuntimeError("win32 boom")

        fallback_res = dispatch_review(
            slug,
            self.settings,
            activator=_boom,
            clipboard_writer=copied.append,
            popup_sender=lambda t, m, **kw: popups.append((t, m)) or True,
        )
        self.assertFalse(fallback_res["ok"])
        self.assertTrue(fallback_res["copied"])
        self.assertFalse(fallback_res["activated"])
        self.assertFalse(fallback_res["sent"])
        self.assertEqual(len(popups), 1)
        self.assertIn(f"已复制 {expected_prompt} 到剪贴板", popups[0][1])
        self.assertIn("activator_error: win32 boom", popups[0][1])

    def test_review_copy_only_env_only_affects_review(self) -> None:
        slug = "safe-review-12345678"
        status_file = self.bridge_dir / slug / "status.json"
        status_file.parent.mkdir(parents=True, exist_ok=True)

        def write_state(state: str) -> None:
            status_file.write_text(
                json.dumps(
                    {
                        "repo_slug": slug,
                        "repo_path": r"C:\path\to\SafeRepo",
                        "state": state,
                        "task_id": "t-safe",
                        "updated_at": "2027-01-01T00:00:00+00:00",
                        "last_actor": "antigravity",
                        "summary": "safe review check",
                        "review_mode": "strict",
                    }
                ),
                encoding="utf-8",
            )

        review_copied: list[str] = []
        review_calls: list[tuple[str, str, bool]] = []
        accept_calls: list[tuple[str, str, bool]] = []

        with mock.patch.dict(
            os.environ,
            {"DAK_REVIEW_COPY_ONLY": "1", "DAK_AUTO_SEND": "1"},
            clear=False,
        ):
            write_state("READY_FOR_REVIEW")
            rev_res = dispatch_review(
                slug,
                self.settings,
                auto_send=True,
                activator=lambda r, e, a: review_calls.append((r, e, a)) or {
                    "activated": True,
                    "sent": False,
                    "reason": "activated_copy_only",
                },
                clipboard_writer=review_copied.append,
                popup_sender=lambda t, m, **kw: True,
            )
            self.assertTrue(rev_res["ok"])
            self.assertTrue(rev_res["copied"])
            self.assertEqual(review_copied, [f"{REVIEW_PROMPT_PREFIX} SafeRepo"])
            self.assertEqual(review_calls, [("Gemini", "Antigravity", False)])

            write_state("TASK_READY")
            acc_res = dispatch_accept(
                slug,
                self.settings,
                auto_send=True,
                activator=lambda r, k, a: accept_calls.append((r, k, a)) or {
                    "activated": True,
                    "sent": True,
                    "reason": "sent",
                },
                clipboard_writer=lambda _txt: None,
                popup_sender=lambda t, m, **kw: True,
            )
            self.assertTrue(acc_res["ok"])
            self.assertTrue(acc_res["sent"])
            self.assertEqual(accept_calls, [("SafeRepo", "Antigravity", True)])

    def test_watcher_single_project_filter_and_cli(self) -> None:
        repo_a_dir = self.ws / "RepoAlpha"
        repo_b_dir = self.ws / "RepoBeta"
        repo_a_dir.mkdir()
        repo_b_dir.mkdir()
        slug_a = repo_slug(repo_a_dir.resolve())
        slug_b = repo_slug(repo_b_dir.resolve())

        for slug, path in ((slug_a, repo_a_dir), (slug_b, repo_b_dir)):
            d = self.bridge_dir / slug
            d.mkdir(parents=True)
            (d / "status.json").write_text(
                json.dumps(
                    {
                        "repo_slug": slug,
                        "repo_path": str(path),
                        "state": "TASK_READY",
                        "task_id": f"task-{slug}",
                        "updated_at": "2027-01-01T02:00:00+00:00",
                        "last_actor": "gemini",
                        "summary": "ready",
                        "review_mode": "strict",
                    }
                ),
                encoding="utf-8",
            )

        watcher = BridgeWatcher(bridge_dir=self.bridge_dir, repo_slugs=frozenset({slug_a}))
        events = watcher.scan_once(emit=True)
        self.assertEqual([e.repo_slug for e in events], [slug_a])

        utf8_env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        proc_slug = subprocess.run(
            [
                sys.executable,
                "-m",
                "dev_architect_kit.watcher",
                "--bridge-dir",
                str(self.bridge_dir),
                "--repo-slug",
                slug_b,
                "--once",
                "--notify-on-start",
                "--no-popup",
            ],
            env=utf8_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        self.assertIn("RepoBeta", proc_slug.stdout)
        self.assertNotIn("RepoAlpha", proc_slug.stdout)

        proc_path = subprocess.run(
            [
                sys.executable,
                "-m",
                "dev_architect_kit.watcher",
                "--bridge-dir",
                str(self.bridge_dir),
                "--repo-path",
                str(repo_a_dir),
                "--once",
                "--notify-on-start",
                "--no-popup",
            ],
            env=utf8_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        self.assertIn("RepoAlpha", proc_path.stdout)
        self.assertNotIn("RepoBeta", proc_path.stdout)

    def test_notifier_launch_uri_by_state(self) -> None:
        recorded: list[dict[str, str]] = []

        def fake_sender(title: str, message: str, launch_uri: str = "", action_label: str = "") -> bool:
            recorded.append(
                {
                    "title": title,
                    "message": message,
                    "launch_uri": launch_uri,
                    "action_label": action_label,
                }
            )
            return True

        notify = _build_default_notifier(no_popup=False, popup_sender=fake_sender)
        for state in ("TASK_READY", "NEEDS_REVISION", "READY_FOR_REVIEW", "APPROVED"):
            notify(
                BridgeEvent(
                    repo_slug="demo-12345678",
                    repo_name="DemoRepo",
                    task_id="t-9",
                    previous_state="IDLE",
                    new_state=state,
                    review_mode="strict",
                    last_actor="gemini",
                    summary="check uri",
                    updated_at="2027-01-01T00:00:00+00:00",
                    status_path="status.json",
                )
            )

        self.assertEqual(recorded[0]["launch_uri"], "dak://accept?slug=demo-12345678")
        self.assertEqual(recorded[0]["action_label"], "一键接单")
        self.assertEqual(recorded[1]["launch_uri"], "dak://accept?slug=demo-12345678")
        self.assertEqual(recorded[2]["launch_uri"], "dak://review?slug=demo-12345678")
        self.assertEqual(recorded[2]["action_label"], "一键审交卷")
        self.assertEqual(recorded[3]["launch_uri"], "")
        self.assertEqual(recorded[3]["action_label"], "")

    def test_watcher_and_dispatch_pass_create_no_window(self) -> None:
        from dev_architect_kit.dispatch_click import _run_powershell_activator
        from dev_architect_kit.watcher import send_windows_popup

        expected_flag = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        captured_flags: list[int] = []

        def _fake_run(_cmd, **kwargs):
            captured_flags.append(int(kwargs.get("creationflags", -1)))
            return mock.Mock(returncode=0, stdout='{"activated": true, "sent": true}\n', stderr="")

        with mock.patch("platform.system", return_value="Windows"):
            with mock.patch("dev_architect_kit.watcher.subprocess.run", side_effect=_fake_run):
                self.assertTrue(send_windows_popup("title", "msg"))
            with mock.patch("dev_architect_kit.dispatch_click.subprocess.run", side_effect=_fake_run):
                res = _run_powershell_activator("Write-Output '{}'", {})
                self.assertTrue(res["activated"])

        self.assertEqual(captured_flags, [expected_flag, expected_flag])

    def test_dispatch_scripts_include_dpi_occlusion_uia_and_safe_invocation(self) -> None:
        import inspect

        from dev_architect_kit.dispatch_click import (
            _ACTIVATE_AND_SEND_REVIEW_SCRIPT,
            _ACTIVATE_AND_SEND_SCRIPT,
            _DAK_WIN32_CS,
            _run_powershell_activator,
        )

        for token in (
            "struct POINT",
            "SetProcessDPIAware",
            "WindowFromPoint",
            "GetAncestor",
            "keybd_event",
        ):
            self.assertIn(token, _DAK_WIN32_CS)

        for script in (_ACTIVATE_AND_SEND_SCRIPT, _ACTIVATE_AND_SEND_REVIEW_SCRIPT):
            for token in (
                "SetProcessDPIAware",
                "WindowFromPoint",
                "GetAncestor",
                "UIAutomationClient",
                "UIAutomationTypes",
                "click_point_occluded",
                "focus_method",
                "keybd_event(0x12",
                "foreground_lost_before_send",
                "$maxInputH",
                "$minTop",
            ):
                self.assertIn(token, script)

        # Ensure _run_powershell_activator streams via stdin (-Command -) to avoid Win32 32767-char limit.
        runner_src = inspect.getsource(_run_powershell_activator)
        self.assertIn('"-Command"', runner_src)
        self.assertIn("input=bootstrap", runner_src)
        self.assertNotIn("-EncodedCommand", runner_src)

    def test_dispatch_scripts_multipoint_probe_occluder_and_ps51_ast(self) -> None:
        import base64

        from dev_architect_kit.dispatch_click import (
            _ACTIVATE_AND_SEND_REVIEW_SCRIPT,
            _ACTIVATE_AND_SEND_SCRIPT,
        )

        for label, script in (
            ("accept", _ACTIVATE_AND_SEND_SCRIPT),
            ("review", _ACTIVATE_AND_SEND_REVIEW_SCRIPT),
        ):
            self.assertIn("Find-DakUnoccludedPoint", script)
            self.assertIn("occluded_by", script)
            encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
            ps_check = (
                f"$t=$null;$e=$null;"
                f"[void][System.Management.Automation.Language.Parser]::ParseInput("
                f"[System.Text.Encoding]::Unicode.GetString([Convert]::FromBase64String('{encoded}')),"
                f"[ref]$t,[ref]$e);"
                f"if($e.Count -gt 0){{$e|ForEach-Object{{Write-Error $_.Message}};exit 1}}"
            )
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", "-"],
                input=ps_check,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"{label} AST failed: {proc.stderr or proc.stdout}")


if __name__ == "__main__":
    unittest.main()
