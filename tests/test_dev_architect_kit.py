"""Comprehensive local test suite for dev-architect-kit (pytest & unittest compatible)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from dev_architect_kit.config import Settings
from dev_architect_kit.guardrails import check_guardrails, compute_sha256_for_target
from dev_architect_kit.loop_state import loop_track_round
from dev_architect_kit.server import (
    SERVER_NAME,
    TOOL_NAMES,
    check_guardrails as server_check_guardrails,
    collect_clean_diff,
    collect_project_brief,
    create_mcp_server,
    export_packet_to_clipboard,
    ingest_plan_from_clipboard,
    pull_bridge_task,
    push_bridge_report,
    run_verified_check,
)
from dev_architect_kit.workspace import (
    WorkspaceSecurityError,
    detect_tech_stack,
    set_clipboard_hooks,
    validate_repo_path,
    validate_subpath,
)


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


class TestDevArchitectKit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.ws_a = self.root / "work_a"
        self.ws_b = self.root / "work_b"
        self.outside = self.root / "outside_secret"
        self.ws_a.mkdir()
        self.ws_b.mkdir()
        self.outside.mkdir()
        self.state_dir = self.root / "state"
        self.bridge_dir = self.root / "bridge"
        self.settings = Settings(
            allowed_workspace_roots=[self.ws_a, self.ws_b],
            max_review_rounds=3,
            max_diff_chars=50000,
            state_dir=self.state_dir,
            bridge_dir=self.bridge_dir,
        )

    def tearDown(self) -> None:
        set_clipboard_hooks(None, None)
        self._tmp.cleanup()

    def test_multi_root_whitelist_and_traversal_blocked(self) -> None:
        repo_a = self.ws_a / "proj_a"
        repo_b = self.ws_b / "proj_b"
        repo_a.mkdir()
        repo_b.mkdir()

        self.assertEqual(validate_repo_path(repo_a, self.settings), repo_a.resolve())
        self.assertEqual(validate_repo_path(repo_b, self.settings), repo_b.resolve())

        with self.assertRaises(WorkspaceSecurityError):
            validate_repo_path(self.outside, self.settings)

        traversal = self.ws_a / "proj_a" / ".." / ".." / "outside_secret"
        with self.assertRaises(WorkspaceSecurityError):
            validate_repo_path(traversal, self.settings)

        with self.assertRaises(WorkspaceSecurityError):
            validate_subpath(repo_a, "../../outside_secret/leak.txt")

    def test_multi_stack_detection_and_architect_discovery(self) -> None:
        repo = self.ws_a / "polyglot_repo"
        _init_git_repo(repo)
        (repo / "project.godot").write_text("[gd_resource]\n", encoding="utf-8")
        (repo / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
        (repo / "pom.xml").write_text("<project/>\n", encoding="utf-8")
        (repo / "package.json").write_text("{}\n", encoding="utf-8")
        (repo / "go.mod").write_text("module x\n", encoding="utf-8")
        (repo / "Cargo.toml").write_text("[package]\nname='x'\n", encoding="utf-8")

        arch_dir = repo / ".architect"
        arch_dir.mkdir()
        (arch_dir / "guardrails.md").write_text("# Strict Guardrails\nNo secrets.\n", encoding="utf-8")

        stacks = detect_tech_stack(repo)
        for expected in (".NET/Godot", "Python", "Java", "Node/TS", "Go", "Rust"):
            self.assertIn(expected, stacks)

        brief = collect_project_brief(str(repo), "Add feature X", settings=self.settings)
        self.assertTrue(brief["guardrails_doc"]["found"])
        self.assertEqual(brief["guardrails_doc"]["path"], ".architect/guardrails.md")
        self.assertIn("Strict Guardrails", brief["guardrails_doc"]["content"])
        self.assertTrue(brief["git"]["is_git_repo"])
        self.assertGreaterEqual(len(brief["git"]["recent_commits"]), 1)

        repo2 = self.ws_b / "fallback_repo"
        _init_git_repo(repo2)
        (repo2 / "ARCHITECTURE.md").write_text("# Arch Fallback\n", encoding="utf-8")
        brief2 = collect_project_brief(str(repo2), "Refactor", settings=self.settings)
        self.assertTrue(brief2["guardrails_doc"]["found"])
        self.assertEqual(brief2["guardrails_doc"]["path"], "ARCHITECTURE.md")

    def test_diff_filtering_truncation_and_redaction(self) -> None:
        repo = self.ws_a / "diff_repo"
        _init_git_repo(repo)

        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("print('hello')\n", encoding="utf-8")
        (repo / "node_modules" / "pkg").mkdir(parents=True)
        (repo / "node_modules" / "pkg" / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")
        (repo / "bin").mkdir()
        (repo / "bin" / "out.dll").write_bytes(b"MZ\x00\x01binary")
        (repo / "package-lock.json").write_text('{"lockfileVersion": 3}\n', encoding="utf-8")
        (repo / "bundle.min.js").write_text("var a=1;var b=2;\n", encoding="utf-8")
        (repo / "generated.py").write_text(
            "\n".join(f"x_{i} = {i}" for i in range(450)) + "\n",
            encoding="utf-8",
        )
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "feat: add files")

        rtmp_sample = "rtmp:" + "//stream.internal/app/secret_stream_key"
        (repo / "src" / "app.py").write_text(
            "\n".join(
                [
                    "print('updated')",
                    # NOTE: 拆分为运行时拼接，避免提交 diff 触发自身 secret_scan 与 GitHub Secret Scanning 误报
                    "GOOGLE_KEY = '" + "AIza" + "SyD1234567890abcdefghijk12345'",
                    "OPENAI_KEY = '" + "sk-" + "1234567890abcdefghij'",
                    "NV_KEY = '" + "nvapi-" + "1234567890abcdefghij'",
                    "GH_" + "TOKEN" + " = '" + "ghp_" + "1234567890abcdefghij1234567890'",
                    f"STREAM = '{rtmp_sample}'",
                    "DB_" + "PASSWORD" + "=super_secret_pw_999",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        (repo / "node_modules" / "pkg" / "index.js").write_text("module.exports = 2;\n", encoding="utf-8")
        (repo / "package-lock.json").write_text('{"lockfileVersion": 4}\n', encoding="utf-8")
        (repo / "bundle.min.js").write_text("var a=3;\n", encoding="utf-8")
        (repo / "generated.py").write_text(
            "\n".join(f"x_{i} = {i + 1}" for i in range(450)) + "\n",
            encoding="utf-8",
        )

        res = collect_clean_diff(str(repo), max_chars=50000, settings=self.settings)
        diff_text = res["diff"]
        self.assertIn("src/app.py", diff_text)
        self.assertNotIn("AIzaSyD1234567890", diff_text)
        self.assertNotIn("sk-1234567890", diff_text)
        self.assertNotIn("nvapi-1234567890", diff_text)
        self.assertNotIn("ghp_1234567890", diff_text)
        self.assertNotIn("secret_stream_key", diff_text)
        self.assertNotIn("super_secret_pw_999", diff_text)
        self.assertGreaterEqual(res["redaction_count"], 6)

        skipped_paths = {s["path"] for s in res["skipped_files"]}
        self.assertIn("node_modules/pkg/index.js", skipped_paths)
        self.assertIn("package-lock.json", skipped_paths)
        self.assertIn("bundle.min.js", skipped_paths)
        self.assertIn("generated.py", skipped_paths)

        short_res = collect_clean_diff(str(repo), max_chars=180, settings=self.settings)
        self.assertTrue(short_res["truncated"])
        self.assertLessEqual(short_res["char_count"], 180)

    def test_guardrails_sha256_forbidden_schema_and_secrets(self) -> None:
        repo = self.ws_a / "guard_repo"
        _init_git_repo(repo)

        locked_file = repo / "core_contract.txt"
        locked_file.write_text(
            "header\n# LOCK_START\nstable_rule = 42\n# LOCK_END\nfooter\n",
            encoding="utf-8",
        )
        schema_file = repo / "schema.csv"
        schema_file.write_text("id,name,score\n1,alice,99\n", encoding="utf-8")
        (repo / "deploy").mkdir()
        (repo / "deploy" / "prod.yml").write_text("replicas: 2\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "feat: baseline")

        block_sha = compute_sha256_for_target(
            locked_file,
            start_marker="# LOCK_START",
            end_marker="# LOCK_END",
        )
        rules = {
            "secret_scan": True,
            "sha256_locks": [
                {
                    "path": "core_contract.txt",
                    "sha256": block_sha,
                    "start_marker": "# LOCK_START",
                    "end_marker": "# LOCK_END",
                    "description": "Core contract block",
                }
            ],
            "forbidden_paths": ["deploy/*"],
            "schema_checks": [
                {
                    "path": "schema.csv",
                    "required_keywords": ["id,name,score"],
                    "forbidden_keywords": ["DROP TABLE"],
                }
            ],
        }
        (repo / ".architect").mkdir()
        (repo / ".architect" / "rules.json").write_text(
            json.dumps(rules, indent=2),
            encoding="utf-8",
        )

        ok = check_guardrails(repo)
        self.assertTrue(ok["passed"], ok)

        locked_file.write_text(
            "header\n# LOCK_START\nstable_rule = 999\n# LOCK_END\nfooter\n",
            encoding="utf-8",
        )
        (repo / "deploy" / "prod.yml").write_text("replicas: 99\n", encoding="utf-8")
        schema_file.write_text("id,wrong_col\n1,alice\n", encoding="utf-8")
        (repo / "README.md").write_text("leak=" + "sk-" + "abcdef1234567890abcd\n", encoding="utf-8")

        failed = check_guardrails(repo)
        self.assertFalse(failed["passed"])
        rule_types = {v["rule"] for v in failed["violations"]}
        self.assertEqual(
            rule_types,
            {"sha256_lock", "forbidden_path", "schema_check", "secret_scan"},
        )

    def test_loop_state_circuit_breaker_and_repo_isolation(self) -> None:
        repo1 = self.ws_a / "repo_one"
        repo2 = self.ws_b / "repo_two"
        repo1.mkdir()
        repo2.mkdir()

        r0 = loop_track_round(repo1, "task-1", "plan", self.settings, notes="initial plan")
        self.assertEqual(r0["review_round"], 0)
        self.assertFalse(r0["circuit_breaker_triggered"])

        r1 = loop_track_round(repo1, "task-1", "review", self.settings, verdict="fail", notes="bug 1")
        self.assertEqual(r1["review_round"], 1)
        self.assertFalse(r1["circuit_breaker_triggered"])

        r2 = loop_track_round(repo1, "task-1", "review", self.settings, verdict="fail", notes="bug 2")
        self.assertEqual(r2["review_round"], 2)
        self.assertFalse(r2["circuit_breaker_triggered"])

        r3 = loop_track_round(repo1, "task-1", "review", self.settings, verdict="fail", notes="bug 3")
        self.assertEqual(r3["review_round"], 3)
        self.assertTrue(r3["circuit_breaker_triggered"])
        self.assertEqual(r3["recommended_action"], "HALT_CIRCUIT_BREAKER_ESCALATE_TO_HUMAN")

        other = loop_track_round(repo2, "task-1", "review", self.settings, verdict="fail", notes="first")
        self.assertEqual(other["review_round"], 1)
        self.assertFalse(other["circuit_breaker_triggered"])
        self.assertNotEqual(other["repo_slug"], r3["repo_slug"])
        self.assertNotEqual(other["state_file"], r3["state_file"])

    def test_whitelisted_command_and_rejection(self) -> None:
        repo = self.ws_a / "cmd_repo"
        _init_git_repo(repo)

        res = run_verified_check(str(repo), "git_status", settings=self.settings)
        self.assertTrue(res["passed"])
        self.assertEqual(res["exit_code"], 0)

        for illegal in ("rm -rf /", "git_status && whoami", "powershell", "bash"):
            with self.assertRaises(ValueError):
                run_verified_check(str(repo), illegal, settings=self.settings)

        captured_env: dict[str, str] = {}

        def _fake_run(_cmd, **kwargs):
            captured_env.update(kwargs.get("env") or {})
            return types.SimpleNamespace(returncode=0, stdout="ok", stderr="")

        with mock.patch("dev_architect_kit.workspace.subprocess.run", side_effect=_fake_run):
            with mock.patch.dict("os.environ", {"DAK_TEST_KEEP": "yes"}, clear=False):
                utf8_res = run_verified_check(str(repo), "git_status", settings=self.settings)
        self.assertTrue(utf8_res["passed"])
        self.assertEqual(captured_env.get("PYTHONUTF8"), "1")
        self.assertEqual(captured_env.get("PYTHONIOENCODING"), "utf-8")
        self.assertEqual(captured_env.get("DAK_TEST_KEEP"), "yes")

    def test_clipboard_export_ingest_and_mcp_registration(self) -> None:
        repo = self.ws_a / "clip_repo"
        _init_git_repo(repo)
        (repo / ".architect").mkdir()
        (repo / ".architect" / "guardrails.md").write_text("# Guard\nKeep clean.\n", encoding="utf-8")

        clipboard_box = {"text": ""}
        set_clipboard_hooks(
            writer=lambda txt: clipboard_box.__setitem__("text", txt),
            reader=lambda: clipboard_box["text"],
        )

        plan_res = export_packet_to_clipboard(
            str(repo),
            packet_type="plan",
            user_goal="设计双栖 MCP 架构",
            settings=self.settings,
        )
        self.assertTrue(plan_res["copied_to_clipboard"])
        self.assertIn("设计双栖 MCP 架构", clipboard_box["text"])
        self.assertTrue(Path(plan_res["outbox_path"]).is_file())

        (repo / "README.md").write_text("# Demo Repo\nnew line\n", encoding="utf-8")
        rev_res = export_packet_to_clipboard(
            str(repo),
            packet_type="review",
            user_goal="验收改动",
            test_summary="pytest: 7 passed",
            settings=self.settings,
        )
        self.assertTrue(rev_res["copied_to_clipboard"])
        self.assertIn("pytest: 7 passed", clipboard_box["text"])
        self.assertIn("new line", clipboard_box["text"])

        clipboard_box["text"] = (
            "# 架构执行单\n1. 修复模块 A\n"
            + "TOKEN"
            + "="
            + "ghp_"
            + "1234567890abcdefghij1234567890"
        )
        ing_res = ingest_plan_from_clipboard(
            str(repo),
            title="sprint-plan",
            settings=self.settings,
        )
        self.assertTrue(Path(ing_res["current_task_path"]).is_file())
        self.assertTrue(Path(ing_res["archive_path"]).is_file())
        self.assertEqual(ing_res["redaction_count"], 1)
        self.assertNotIn("ghp_1234567890", ing_res["content"])
        self.assertIn("[REDACTED]", ing_res["content"])

        if importlib.util.find_spec("mcp") is not None:
            # 只要环境安装了 mcp，就必须验证真实 MCP 服务实例，禁止静默回退到 mock 造成假全绿
            server = create_mcp_server(settings=self.settings)
            self.assertEqual(server.name, SERVER_NAME)
            tool_manager = getattr(server, "_tool_manager", None)
            self.assertIsNotNone(tool_manager)
            self.assertTrue(hasattr(tool_manager, "_tools"))
            registered = set(tool_manager._tools.keys())
            self.assertEqual(len(TOOL_NAMES), 9)
            self.assertEqual(registered, set(TOOL_NAMES))

            try:
                from mcp.server.mcpserver.exceptions import ToolError
            except ImportError:
                from mcp.server.fastmcp.exceptions import ToolError

            brief_fn = tool_manager._tools["collect_project_brief"].fn
            with self.assertRaises(ToolError) as ctx:
                brief_fn(repo_path=str(self.outside), user_goal="out-of-bounds")
            self.assertIn("ALLOWED_WORKSPACE_ROOTS", str(ctx.exception))
        else:
            registered_tools: dict[str, object] = {}

            class _FakeToolError(Exception):
                pass

            class _FakeMCPServer:
                def __init__(self, name: str) -> None:
                    self.name = name

                def tool(self, name: str):
                    def _decorator(fn):
                        registered_tools[name] = fn
                        return fn

                    return _decorator

            fake_mcpserver_mod = types.ModuleType("mcp.server.mcpserver")
            fake_mcpserver_mod.MCPServer = _FakeMCPServer
            fake_exc_mod = types.ModuleType("mcp.server.mcpserver.exceptions")
            fake_exc_mod.ToolError = _FakeToolError
            fake_server_mod = types.ModuleType("mcp.server")
            fake_mcp_mod = types.ModuleType("mcp")
            with mock.patch.dict(
                sys.modules,
                {
                    "mcp": fake_mcp_mod,
                    "mcp.server": fake_server_mod,
                    "mcp.server.mcpserver": fake_mcpserver_mod,
                    "mcp.server.mcpserver.exceptions": fake_exc_mod,
                },
            ):
                server = create_mcp_server(settings=self.settings)
                self.assertEqual(server.name, SERVER_NAME)
                self.assertEqual(set(registered_tools.keys()), set(TOOL_NAMES))

    def test_bridge_pull_and_push_lifecycle(self) -> None:
        repo = self.ws_a / "bridge_repo"
        _init_git_repo(repo)
        (repo / ".architect").mkdir()
        (repo / ".architect" / "rules.json").write_text(
            json.dumps({"secret_scan": True, "forbidden_paths": ["deploy/*"]}),
            encoding="utf-8",
        )
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "chore: add rules")

        # 1. 空信箱：正常返回 found=False 且不抛错
        empty_res = pull_bridge_task(str(repo), settings=self.settings)
        self.assertFalse(empty_res["found"])
        self.assertEqual(empty_res["status"]["state"], "IDLE")
        inbox_path = Path(empty_res["inbox_path"])
        self.assertFalse(inbox_path.exists())

        # 2. 模拟 Gemini 桌面端写入任务单与 TASK_READY 状态
        status_path = inbox_path.parent.parent / "status.json"
        inbox_path.parent.mkdir(parents=True, exist_ok=True)
        inbox_path.write_text("# Task 001\nImplement health check endpoint.\n", encoding="utf-8")
        status_path.write_text(
            json.dumps(
                {
                    "repo_slug": empty_res["status"]["repo_slug"],
                    "repo_path": str(repo),
                    "state": "TASK_READY",
                    "task_id": "task-bridge-001",
                    "updated_at": "2027-01-01T00:00:00+00:00",
                    "last_actor": "gemini_desktop",
                    "summary": "health check",
                }
            ),
            encoding="utf-8",
        )

        pulled = pull_bridge_task(str(repo), settings=self.settings)
        self.assertTrue(pulled["found"])
        self.assertIn("Implement health check endpoint", pulled["task_content"])
        self.assertEqual(pulled["status"]["state"], "IN_PROGRESS")
        self.assertEqual(pulled["status"]["last_actor"], "antigravity")
        self.assertEqual(pulled["status"]["task_id"], "task-bridge-001")

        # 3. 制造含密钥与禁改路径的工作区改动，交卷验证自动脱敏、红线汇总与历史归档
        (repo / "README.md").write_text(
            "# Demo Repo\n" + "API_KEY" + "='" + "sk-" + "1234567890abcdefghij'\n",
            encoding="utf-8",
        )
        (repo / "deploy").mkdir()
        (repo / "deploy" / "prod.yml").write_text("replicas: 1\n", encoding="utf-8")

        pushed = push_bridge_report(
            str(repo),
            summary="完成改动 " + "TOKEN" + "=" + "ghp_" + "1234567890abcdefghij1234567890",
            test_summary="pytest: 8 passed, key=" + "nvapi-" + "1234567890abcdefghij",
            settings=self.settings,
        )
        self.assertEqual(pushed["state"], "READY_FOR_REVIEW")
        self.assertEqual(pushed["task_id"], "task-bridge-001")
        self.assertFalse(pushed["guardrails_passed"])
        self.assertGreaterEqual(pushed["violation_count"], 2)
        self.assertGreaterEqual(pushed["redaction_count"], 3)

        report_path = Path(pushed["report_path"])
        archive_path = Path(pushed["archive_path"])
        self.assertTrue(report_path.is_file())
        self.assertTrue(archive_path.is_file())
        self.assertEqual(report_path.read_text(encoding="utf-8"), archive_path.read_text(encoding="utf-8"))

        report_text = report_path.read_text(encoding="utf-8")
        self.assertIn("## Change Summary", report_text)
        self.assertIn("## Test Summary", report_text)
        self.assertIn("## Guardrail Violations", report_text)
        self.assertIn("## Clean Redacted Diff", report_text)
        self.assertNotIn("sk-1234567890", report_text)
        self.assertNotIn("ghp_1234567890", report_text)
        self.assertNotIn("nvapi-1234567890", report_text)
        self.assertIn("[REDACTED]", report_text)

        saved_status = json.loads(status_path.read_text(encoding="utf-8"))
        self.assertEqual(saved_status["state"], "READY_FOR_REVIEW")
        self.assertEqual(saved_status["last_actor"], "antigravity")
        self.assertNotIn("ghp_1234567890", saved_status["summary"])

        # 同秒二次交卷应生成独立归档文件，不覆盖前一版历史
        pushed2 = push_bridge_report(
            str(repo),
            summary="补充说明",
            task_id="task-bridge-002",
            settings=self.settings,
        )
        self.assertNotEqual(pushed["archive_path"], pushed2["archive_path"])
        self.assertEqual(pushed2["task_id"], "task-bridge-002")
        self.assertTrue(Path(pushed2["archive_path"]).is_file())

        # 验证白名单越界拦截
        with self.assertRaises(WorkspaceSecurityError):
            pull_bridge_task(str(self.outside), settings=self.settings)
        with self.assertRaises(WorkspaceSecurityError):
            push_bridge_report(str(self.outside), summary="bad", settings=self.settings)

    def test_active_project_auto_registration_and_ordering(self) -> None:
        repo_a = self.ws_a / "alpha_py"
        repo_b = self.ws_b / "beta_node"
        _init_git_repo(repo_a)
        _init_git_repo(repo_b)
        (repo_a / "pyproject.toml").write_text("[project]\nname='alpha'\n", encoding="utf-8")
        (repo_b / "package.json").write_text("{}\n", encoding="utf-8")

        active_file = self.bridge_dir / "active_project.json"
        projects_file = self.bridge_dir / "projects.json"

        # 1. 先对 repo_a 调 collect_project_brief
        brief_a = collect_project_brief(str(repo_a), "register-active-project", settings=self.settings)
        active = json.loads(active_file.read_text(encoding="utf-8"))
        self.assertEqual(active["repo_slug"], brief_a["repo_slug"])
        self.assertEqual(active["repo_name"], "alpha_py")
        self.assertEqual(active["repo_path"], str(repo_a.resolve()))
        self.assertIn("Python", active["tech_stack"])
        self.assertTrue(active["branch"])
        self.assertEqual(active["state"], "IDLE")
        self.assertEqual(active["last_action"], "collect_project_brief")
        self.assertTrue(active["updated_at"])

        # 2. 再对 repo_b 调 check_guardrails，应切换活跃项目并排在 projects.json 首位
        server_check_guardrails(str(repo_b), settings=self.settings)
        active = json.loads(active_file.read_text(encoding="utf-8"))
        projects = json.loads(projects_file.read_text(encoding="utf-8"))
        self.assertEqual(active["repo_name"], "beta_node")
        self.assertIn("Node/TS", active["tech_stack"])
        self.assertEqual(active["last_action"], "check_guardrails")
        self.assertEqual([p["repo_name"] for p in projects], ["beta_node", "alpha_py"])

        # 3. 越界调用失败不应污染 active_project.json
        with self.assertRaises(WorkspaceSecurityError):
            collect_project_brief(str(self.outside), "bad", settings=self.settings)
        active_after_err = json.loads(active_file.read_text(encoding="utf-8"))
        self.assertEqual(active_after_err["repo_name"], "beta_node")

        # 4. 回到 repo_a 调用 pull_bridge_task 与 push_bridge_report，应去重并置顶且更新 state
        pull_bridge_task(str(repo_a), settings=self.settings)
        push_bridge_report(str(repo_a), summary="done", settings=self.settings)
        active = json.loads(active_file.read_text(encoding="utf-8"))
        projects = json.loads(projects_file.read_text(encoding="utf-8"))
        self.assertEqual(active["repo_name"], "alpha_py")
        self.assertEqual(active["state"], "READY_FOR_REVIEW")
        self.assertEqual(active["last_action"], "push_bridge_report")
        self.assertEqual(len(projects), 2)
        self.assertEqual([p["repo_name"] for p in projects], ["alpha_py", "beta_node"])
        self.assertEqual(projects[0]["state"], "READY_FOR_REVIEW")
        self.assertGreaterEqual(projects[0]["updated_at"], projects[1]["updated_at"])


if __name__ == "__main__":
    unittest.main()
