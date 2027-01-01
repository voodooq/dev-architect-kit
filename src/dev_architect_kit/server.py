"""Main MCP Server (dev-architect-kit): 0 LLM calls, 0 API keys, stdio & --http support."""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Callable
from datetime import datetime
from typing import Any

from dev_architect_kit.bridge import (
    pull_bridge_task as _pull_bridge_task_impl,
    push_bridge_report as _push_bridge_report_impl,
    record_active_project,
)
from dev_architect_kit.config import Settings
from dev_architect_kit.guardrails import check_guardrails as _check_guardrails_impl
from dev_architect_kit.loop_state import loop_track_round as _loop_track_round_impl
from dev_architect_kit.workspace import (
    WorkspaceSecurityError,
    collect_clean_diff as _collect_clean_diff_impl,
    collect_project_brief as _collect_project_brief_impl,
    read_clipboard,
    redact_secrets,
    run_verified_check as _run_verified_check_impl,
    validate_repo_path,
    write_clipboard,
)

SERVER_NAME = "dev-architect-kit"
TOOL_NAMES: tuple[str, ...] = (
    "collect_project_brief",
    "collect_clean_diff",
    "check_guardrails",
    "loop_track_round",
    "run_verified_check",
    "export_packet_to_clipboard",
    "ingest_plan_from_clipboard",
    "pull_bridge_task",
    "push_bridge_report",
)


def _get_settings(settings: Settings | None = None) -> Settings:
    return settings if settings is not None else Settings.load()


def collect_project_brief(
    repo_path: str,
    user_goal: str,
    constraint_file: str = "",
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Collect a compact structured project brief (stack, git log, 2-level tree, guardrails)."""
    cfg = _get_settings(settings)
    repo_root = validate_repo_path(repo_path, cfg)
    result = _collect_project_brief_impl(
        repo_root=repo_root,
        user_goal=user_goal,
        constraint_file=constraint_file,
    )
    record_active_project(repo_root, cfg, last_action="collect_project_brief")
    return result


def collect_clean_diff(
    repo_path: str,
    max_chars: int = 50000,
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Collect a slimmed, secret-redacted git status and diff across tech stacks."""
    cfg = _get_settings(settings)
    repo_root = validate_repo_path(repo_path, cfg)
    effective_max = min(max_chars, cfg.max_diff_chars) if max_chars > 0 else cfg.max_diff_chars
    return _collect_clean_diff_impl(repo_root=repo_root, max_chars=effective_max)


def check_guardrails(
    repo_path: str,
    rules_json: str = "",
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Run deterministic local guardrail checks (SHA-256 locks, forbidden paths, schema, secrets)."""
    cfg = _get_settings(settings)
    repo_root = validate_repo_path(repo_path, cfg)
    result = _check_guardrails_impl(repo_root=repo_root, rules_json=rules_json)
    record_active_project(repo_root, cfg, last_action="check_guardrails")
    return result


def loop_track_round(
    repo_path: str,
    task_id: str,
    stage: str,
    verdict: str = "",
    notes: str = "",
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Track plan/code/review rounds per repository and trigger the 3-round hard circuit breaker."""
    cfg = _get_settings(settings)
    repo_root = validate_repo_path(repo_path, cfg)
    return _loop_track_round_impl(
        repo_root=repo_root,
        task_id=task_id,
        stage=stage,
        settings=cfg,
        verdict=verdict,
        notes=notes,
    )


def run_verified_check(
    repo_path: str,
    preset: str,
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Run a strictly whitelisted verification command (no arbitrary shell injection)."""
    cfg = _get_settings(settings)
    repo_root = validate_repo_path(repo_path, cfg)
    return _run_verified_check_impl(repo_root=repo_root, preset=preset)


def export_packet_to_clipboard(
    repo_path: str,
    packet_type: str = "review",
    user_goal: str = "",
    test_summary: str = "",
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Assemble a clean, redacted Markdown context packet for Gemini Web/Desktop and copy to clipboard."""
    cfg = _get_settings(settings)
    repo_root = validate_repo_path(repo_path, cfg)
    ptype = packet_type.strip().lower()
    if ptype not in {"plan", "review"}:
        raise ValueError("packet_type must be either 'plan' or 'review'.")

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    sections: list[str] = []

    if ptype == "plan":
        brief = _collect_project_brief_impl(repo_root=repo_root, user_goal=user_goal)
        sections.append(f"# Architecture Plan Request — {brief['repo_name']}")
        sections.append(f"- **Generated At**: {now_str}")
        sections.append(f"- **Tech Stack**: {', '.join(brief['tech_stack'])}")
        sections.append(f"- **Branch**: `{brief['git']['branch']}`")
        if user_goal.strip():
            sections.append(f"\n## User Goal\n{user_goal.strip()}")
        if brief["git"]["recent_commits"]:
            commits = "\n".join(f"- {c}" for c in brief["git"]["recent_commits"])
            sections.append(f"\n## Recent Commits\n{commits}")
        tree = "\n".join(brief["directory_tree"])
        sections.append(f"\n## Directory Tree (2 Levels)\n```text\n{tree}\n```")
        if brief["guardrails_doc"]["found"]:
            sections.append(
                f"\n## Guardrails ({brief['guardrails_doc']['path']})\n"
                f"{brief['guardrails_doc']['content']}"
            )
    else:
        diff_res = _collect_clean_diff_impl(repo_root=repo_root, max_chars=cfg.max_diff_chars)
        guard_res = _check_guardrails_impl(repo_root=repo_root)
        sections.append(f"# Architecture Diff Review Packet — {repo_root.name}")
        sections.append(f"- **Generated At**: {now_str}")
        sections.append(f"- **Redactions Applied**: {diff_res['redaction_count']}")
        sections.append(
            f"- **Guardrails Pre-Check**: {'PASSED' if guard_res['passed'] else 'FAILED'} "
            f"({guard_res['violation_count']} violations)"
        )
        if user_goal.strip():
            sections.append(f"\n## Task Goal\n{user_goal.strip()}")
        if test_summary.strip():
            redacted_test, _ = redact_secrets(test_summary.strip())
            sections.append(f"\n## Test Summary\n```text\n{redacted_test}\n```")
        if guard_res["violations"]:
            v_lines = "\n".join(
                f"- [{v['rule']}] `{v['path']}`: {v['detail']}"
                for v in guard_res["violations"]
            )
            sections.append(f"\n## Guardrail Violations\n{v_lines}")
        if diff_res["git_status"]:
            sections.append(f"\n## Git Status\n```text\n{diff_res['git_status']}\n```")
        if diff_res["skipped_files"]:
            skipped_str = "\n".join(
                f"- `{s['path']}` ({s['reason']})" for s in diff_res["skipped_files"]
            )
            sections.append(f"\n## Skipped Files (Slimmed)\n{skipped_str}")
        sections.append(
            f"\n## Clean Redacted Diff\n```diff\n{diff_res['diff'] or '(no diff)'}\n```"
        )

    packet_md = "\n".join(sections).strip() + "\n"
    packet_md, extra_redactions = redact_secrets(packet_md)

    outbox_dir = repo_root / ".architect" / "outbox"
    outbox_dir.mkdir(parents=True, exist_ok=True)
    outbox_file = outbox_dir / "latest_packet.md"
    outbox_file.write_text(packet_md, encoding="utf-8")

    write_clipboard(packet_md)

    return {
        "packet_type": ptype,
        "outbox_path": str(outbox_file),
        "char_count": len(packet_md),
        "extra_redactions": extra_redactions,
        "copied_to_clipboard": True,
        "preview": packet_md[:500],
    }


def ingest_plan_from_clipboard(
    repo_path: str,
    title: str = "architect-plan",
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Read an architect plan from Windows clipboard, redact secrets, and persist to .architect/inbox/."""
    cfg = _get_settings(settings)
    repo_root = validate_repo_path(repo_path, cfg)

    raw_text = read_clipboard()
    if not raw_text or not raw_text.strip():
        raise ValueError("Clipboard is empty; copy the architect plan before invoking ingest.")

    clean_text, redaction_count = redact_secrets(raw_text.strip())
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    safe_title = re.sub(r"[^a-zA-Z0-9._-]+", "-", title.strip()).strip("-") or "architect-plan"

    header = (
        f"<!-- ingested_at: {stamp} | title: {safe_title} | redactions: {redaction_count} -->\n\n"
    )
    payload = header + clean_text + "\n"

    inbox_dir = repo_root / ".architect" / "inbox"
    history_dir = inbox_dir / "history"
    history_dir.mkdir(parents=True, exist_ok=True)

    current_file = inbox_dir / "current_task.md"
    archive_file = history_dir / f"{stamp}_{safe_title}.md"

    current_file.write_text(payload, encoding="utf-8")
    archive_file.write_text(payload, encoding="utf-8")

    return {
        "title": safe_title,
        "current_task_path": str(current_file),
        "archive_path": str(archive_file),
        "char_count": len(payload),
        "redaction_count": redaction_count,
        "content": payload,
    }


def pull_bridge_task(
    repo_path: str,
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Read a pending task from bridge/<repo_slug>/inbox/current_task.md and mark IN_PROGRESS."""
    cfg = _get_settings(settings)
    repo_root = validate_repo_path(repo_path, cfg)
    result = _pull_bridge_task_impl(repo_root=repo_root, settings=cfg)
    record_active_project(
        repo_root,
        cfg,
        last_action="pull_bridge_task",
        state=str(result["status"]["state"]),
    )
    return result


def push_bridge_report(
    repo_path: str,
    summary: str,
    test_summary: str = "",
    task_id: str = "",
    review_mode: str = "",
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Assemble a redacted acceptance report into bridge/<repo_slug>/outbox/ and update state."""
    cfg = _get_settings(settings)
    repo_root = validate_repo_path(repo_path, cfg)
    result = _push_bridge_report_impl(
        repo_root=repo_root,
        summary=summary,
        settings=cfg,
        test_summary=test_summary,
        task_id=task_id,
        review_mode=review_mode,
    )
    record_active_project(
        repo_root,
        cfg,
        last_action="push_bridge_report",
        state=str(result["state"]),
    )
    return result


def _load_mcp_server_and_tool_error() -> tuple[type[Any], type[Exception]]:
    # NOTE: mcp 2.x 将 FastMCP 重命名为 MCPServer，异常模块路径也随之迁至 mcpserver.exceptions
    try:
        from mcp.server.mcpserver import MCPServer
        from mcp.server.mcpserver.exceptions import ToolError

        return MCPServer, ToolError
    except ImportError:
        from mcp.server.fastmcp import FastMCP
        from mcp.server.fastmcp.exceptions import ToolError

        return FastMCP, ToolError


def create_mcp_server(settings: Settings | None = None) -> Any:
    """Create and configure the MCP server instance (MCPServer on v2 / FastMCP on v1) with 9 tools."""
    server_cls, tool_error_cls = _load_mcp_server_and_tool_error()

    cfg = _get_settings(settings)
    mcp = server_cls(SERVER_NAME)

    def _run_tool_json(action: Callable[[], dict[str, Any]]) -> str:
        # NOTE: mcp 2.x 默认屏蔽非 ToolError 异常消息，统一转为 ToolError 以便客户端看到可读原因
        try:
            return json.dumps(action(), ensure_ascii=False, indent=2)
        except (WorkspaceSecurityError, ValueError, FileNotFoundError) as exc:
            raise tool_error_cls(str(exc)) from exc

    @mcp.tool(name="collect_project_brief")
    def _tool_collect_project_brief(
        repo_path: str,
        user_goal: str,
        constraint_file: str = "",
    ) -> str:
        """Collect structured project brief (stack, git log, 2-level tree, guardrails)."""
        return _run_tool_json(
            lambda: collect_project_brief(
                repo_path=repo_path,
                user_goal=user_goal,
                constraint_file=constraint_file,
                settings=cfg,
            )
        )

    @mcp.tool(name="collect_clean_diff")
    def _tool_collect_clean_diff(repo_path: str, max_chars: int = 50000) -> str:
        """Collect slimmed, secret-redacted git status and diff across tech stacks."""
        return _run_tool_json(
            lambda: collect_clean_diff(repo_path=repo_path, max_chars=max_chars, settings=cfg)
        )

    @mcp.tool(name="check_guardrails")
    def _tool_check_guardrails(repo_path: str, rules_json: str = "") -> str:
        """Run deterministic guardrail checks (SHA-256 locks, forbidden paths, schema, secrets)."""
        return _run_tool_json(
            lambda: check_guardrails(repo_path=repo_path, rules_json=rules_json, settings=cfg)
        )

    @mcp.tool(name="loop_track_round")
    def _tool_loop_track_round(
        repo_path: str,
        task_id: str,
        stage: str,
        verdict: str = "",
        notes: str = "",
    ) -> str:
        """Record loop stage (plan/code/review) and enforce the 3-round hard circuit breaker."""
        return _run_tool_json(
            lambda: loop_track_round(
                repo_path=repo_path,
                task_id=task_id,
                stage=stage,
                verdict=verdict,
                notes=notes,
                settings=cfg,
            )
        )

    @mcp.tool(name="run_verified_check")
    def _tool_run_verified_check(repo_path: str, preset: str) -> str:
        """Run a strictly whitelisted check preset (git_status, dotnet_test, pytest, etc.)."""
        return _run_tool_json(
            lambda: run_verified_check(repo_path=repo_path, preset=preset, settings=cfg)
        )

    @mcp.tool(name="export_packet_to_clipboard")
    def _tool_export_packet_to_clipboard(
        repo_path: str,
        packet_type: str = "review",
        user_goal: str = "",
        test_summary: str = "",
    ) -> str:
        """Assemble a redacted plan or review Markdown packet and copy it to the OS clipboard."""
        return _run_tool_json(
            lambda: export_packet_to_clipboard(
                repo_path=repo_path,
                packet_type=packet_type,
                user_goal=user_goal,
                test_summary=test_summary,
                settings=cfg,
            )
        )

    @mcp.tool(name="ingest_plan_from_clipboard")
    def _tool_ingest_plan_from_clipboard(
        repo_path: str,
        title: str = "architect-plan",
    ) -> str:
        """Read an architect plan from OS clipboard, redact secrets, and write to .architect/inbox/."""
        return _run_tool_json(
            lambda: ingest_plan_from_clipboard(repo_path=repo_path, title=title, settings=cfg)
        )

    @mcp.tool(name="pull_bridge_task")
    def _tool_pull_bridge_task(repo_path: str) -> str:
        """Read pending task from bridge/<repo_slug>/inbox/current_task.md and mark IN_PROGRESS."""
        return _run_tool_json(
            lambda: pull_bridge_task(repo_path=repo_path, settings=cfg)
        )

    @mcp.tool(name="push_bridge_report")
    def _tool_push_bridge_report(
        repo_path: str,
        summary: str,
        test_summary: str = "",
        task_id: str = "",
        review_mode: str = "",
    ) -> str:
        """Write a redacted acceptance report to bridge/<repo_slug>/outbox/ and update state."""
        return _run_tool_json(
            lambda: push_bridge_report(
                repo_path=repo_path,
                summary=summary,
                test_summary=test_summary,
                task_id=task_id,
                review_mode=review_mode,
                settings=cfg,
            )
        )

    return mcp


def main() -> None:
    parser = argparse.ArgumentParser(description="dev-architect-kit zero-API-key MCP server")
    parser.add_argument(
        "--http",
        action="store_true",
        help="Run with streamable-http transport instead of default stdio.",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Host to bind when running with --http (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="Port to bind when running with --http (default: 8765).",
    )
    args = parser.parse_args()

    mcp = create_mcp_server()
    if args.http:
        # NOTE: mcp 1.x 通过 mcp.settings 配置 host/port，mcp 2.x 改为直接传入 run()
        if hasattr(mcp.settings, "host") and hasattr(mcp.settings, "port"):
            mcp.settings.host = args.host
            mcp.settings.port = args.port
            mcp.run(transport="streamable-http")
        else:
            mcp.run(transport="streamable-http", host=args.host, port=args.port)
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
