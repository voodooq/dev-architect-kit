"""Per-repository isolated File Bridge (inbox/outbox/status.json) for Gemini Desktop handoff."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dev_architect_kit.config import Settings, VALID_REVIEW_MODES
from dev_architect_kit.guardrails import check_guardrails
from dev_architect_kit.workspace import (
    collect_clean_diff,
    detect_tech_stack,
    get_git_metadata,
    redact_secrets,
    repo_slug,
)

VALID_BRIDGE_STATES: frozenset[str] = frozenset(
    {
        "IDLE",
        "TASK_READY",
        "IN_PROGRESS",
        "READY_FOR_REVIEW",
        "APPROVED",
        "NEEDS_REVISION",
    }
)


def normalize_review_mode(mode: str, default: str = "strict") -> str:
    """Normalize and validate review_mode against VALID_REVIEW_MODES."""
    default_norm = str(default).strip().lower()
    if default_norm not in VALID_REVIEW_MODES:
        allowed = ", ".join(sorted(VALID_REVIEW_MODES))
        raise ValueError(f"Invalid default review_mode '{default}'. Allowed values: {allowed}")
    cleaned = str(mode).strip().lower() if mode is not None else ""
    if not cleaned:
        return default_norm
    if cleaned not in VALID_REVIEW_MODES:
        allowed = ", ".join(sorted(VALID_REVIEW_MODES))
        raise ValueError(f"Invalid review_mode '{mode}'. Allowed values: {allowed}")
    return cleaned


@dataclass(frozen=True)
class BridgePaths:
    """Resolved filesystem locations for a single repository's bridge mailbox."""

    slug: str
    root: Path
    inbox_file: Path
    outbox_file: Path
    history_dir: Path
    status_file: Path


def _bridge_paths(repo_root: Path, settings: Settings) -> BridgePaths:
    slug = repo_slug(repo_root)
    root = settings.bridge_dir / slug
    return BridgePaths(
        slug=slug,
        root=root,
        inbox_file=root / "inbox" / "current_task.md",
        outbox_file=root / "outbox" / "latest_report.md",
        history_dir=root / "outbox" / "history",
        status_file=root / "status.json",
    )


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _read_raw_status(status_file: Path) -> dict[str, Any]:
    if not status_file.is_file():
        return {}
    try:
        loaded = json.loads(status_file.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _load_status(repo_root: Path, paths: BridgePaths) -> dict[str, Any]:
    default_status: dict[str, Any] = {
        "repo_slug": paths.slug,
        "repo_path": str(repo_root),
        "state": "IDLE",
        "task_id": "",
        "updated_at": "",
        "last_actor": "",
        "summary": "",
        "review_mode": "strict",
    }
    loaded = _read_raw_status(paths.status_file)
    if not loaded:
        return default_status
    merged = {**default_status, **loaded}
    merged["repo_slug"] = paths.slug
    merged["repo_path"] = str(repo_root)
    raw_mode = str(merged.get("review_mode") or "").strip()
    merged["review_mode"] = normalize_review_mode(raw_mode, default="strict") if raw_mode else "strict"
    return merged


def _write_status(status_file: Path, status: dict[str, Any]) -> None:
    status_file.parent.mkdir(parents=True, exist_ok=True)
    status_file.write_text(
        json.dumps(status, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _load_projects_registry(projects_file: Path) -> list[dict[str, Any]]:
    if not projects_file.is_file():
        return []
    try:
        loaded = json.loads(projects_file.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(loaded, list):
        return []
    return [item for item in loaded if isinstance(item, dict)]


def record_active_project(
    repo_root: Path,
    settings: Settings,
    last_action: str = "",
    state: str = "",
) -> dict[str, Any]:
    """Update active_project.json and deduplicated projects.json under bridge_dir."""
    paths = _bridge_paths(repo_root, settings)
    current_status = _load_status(repo_root, paths)
    git_meta = get_git_metadata(repo_root)
    effective_state = state.strip() or str(current_status.get("state", "IDLE")).strip() or "IDLE"

    entry: dict[str, Any] = {
        "repo_slug": paths.slug,
        "repo_name": repo_root.name,
        "repo_path": str(repo_root),
        "tech_stack": detect_tech_stack(repo_root),
        "branch": git_meta["branch"],
        "state": effective_state,
        "review_mode": current_status["review_mode"],
        "last_action": last_action.strip(),
        "updated_at": _now_iso(),
    }

    settings.bridge_dir.mkdir(parents=True, exist_ok=True)
    active_file = settings.bridge_dir / "active_project.json"
    projects_file = settings.bridge_dir / "projects.json"

    active_file.write_text(
        json.dumps(entry, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    existing = [
        item
        for item in _load_projects_registry(projects_file)
        if item.get("repo_slug") != paths.slug
    ]
    # NOTE: 先将最新记录置于队首再做稳定倒序排序，避免 Windows 同一时钟粒度下顺序翻转
    projects = [entry, *existing]
    projects.sort(key=lambda item: str(item.get("updated_at", "")), reverse=True)
    projects_file.write_text(
        json.dumps(projects, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return entry


def _allocate_archive_path(history_dir: Path) -> Path:
    """Allocate a timestamped archive path without overwriting same-second reports."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    candidate = history_dir / f"{stamp}.md"
    counter = 1
    while candidate.exists():
        candidate = history_dir / f"{stamp}-{counter}.md"
        counter += 1
    return candidate


def pull_bridge_task(repo_root: Path, settings: Settings) -> dict[str, Any]:
    """Read the pending task from the repository bridge inbox and mark status IN_PROGRESS."""
    paths = _bridge_paths(repo_root, settings)
    status = _load_status(repo_root, paths)

    if not paths.inbox_file.is_file():
        return {
            "found": False,
            "inbox_path": str(paths.inbox_file),
            "status": status,
        }

    task_content = paths.inbox_file.read_text(encoding="utf-8-sig", errors="replace")
    updated_status: dict[str, Any] = {
        **status,
        "repo_slug": paths.slug,
        "repo_path": str(repo_root),
        "state": "IN_PROGRESS",
        "updated_at": _now_iso(),
        "last_actor": "antigravity",
    }
    _write_status(paths.status_file, updated_status)

    return {
        "found": True,
        "task_content": task_content,
        "status": updated_status,
        "inbox_path": str(paths.inbox_file),
        "outbox_path": str(paths.outbox_file),
    }


def push_bridge_report(
    repo_root: Path,
    summary: str,
    settings: Settings,
    test_summary: str = "",
    task_id: str = "",
    review_mode: str = "",
) -> dict[str, Any]:
    """Assemble a redacted acceptance report, archive it, and update bridge state by review_mode."""
    cleaned_summary = summary.strip()
    if not cleaned_summary:
        raise ValueError("summary must not be empty.")

    paths = _bridge_paths(repo_root, settings)
    raw_status = _read_raw_status(paths.status_file)
    status = _load_status(repo_root, paths)
    effective_task_id = task_id.strip() or str(status.get("task_id", "")).strip()

    # NOTE: 显式区分 status.json 原生是否携带 review_mode，避免默认值遮蔽 DEV_ARCHITECT_REVIEW_MODE
    existing_raw_mode = str(raw_status.get("review_mode") or "").strip()
    fallback_mode = existing_raw_mode or settings.default_review_mode
    effective_review_mode = normalize_review_mode(review_mode, default=fallback_mode)

    diff_res = collect_clean_diff(repo_root=repo_root, max_chars=settings.max_diff_chars)
    guard_res = check_guardrails(repo_root=repo_root)

    redacted_summary, summary_redactions = redact_secrets(cleaned_summary)
    redacted_test, test_redactions = (
        redact_secrets(test_summary.strip()) if test_summary.strip() else ("", 0)
    )

    auto_approved = False
    auto_skip_reason = ""
    if effective_review_mode == "auto":
        if guard_res["passed"] and bool(redacted_test):
            final_state = "APPROVED"
            auto_approved = True
        else:
            final_state = "READY_FOR_REVIEW"
            reasons: list[str] = []
            if not guard_res["passed"]:
                reasons.append(f"guardrails failed ({guard_res['violation_count']} violations)")
            if not redacted_test:
                reasons.append("test_summary is empty")
            auto_skip_reason = "; ".join(reasons)
    else:
        final_state = "READY_FOR_REVIEW"

    now_display = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    total_redactions = diff_res["redaction_count"] + summary_redactions + test_redactions

    sections: list[str] = [
        f"# Acceptance Report — {repo_root.name}",
        f"- **Generated At**: {now_display}",
        f"- **Repo Slug**: `{paths.slug}`",
        f"- **Task ID**: `{effective_task_id or '(unspecified)'}`",
        f"- **Bridge State**: `{final_state}`",
        f"- **Review Mode**: `{effective_review_mode}`",
    ]
    if effective_review_mode == "auto":
        sections.append(f"- **Auto Approved**: `{str(auto_approved).lower()}`")
        if auto_skip_reason:
            sections.append(f"- **Auto-Approval Note**: Skipped auto-approval because {auto_skip_reason}.")
    sections.extend(
        [
            (
                f"- **Guardrails Pre-Check**: {'PASSED' if guard_res['passed'] else 'FAILED'} "
                f"({guard_res['violation_count']} violations)"
            ),
            f"- **Redactions Applied**: {total_redactions}",
            f"\n## Change Summary\n{redacted_summary}",
        ]
    )

    if redacted_test:
        sections.append(f"\n## Test Summary\n```text\n{redacted_test}\n```")

    if guard_res["violations"]:
        violation_lines = "\n".join(
            f"- [{v['rule']}] `{v['path']}`: {v['detail']}"
            for v in guard_res["violations"]
        )
        sections.append(f"\n## Guardrail Violations\n{violation_lines}")

    if diff_res["git_status"]:
        sections.append(f"\n## Git Status\n```text\n{diff_res['git_status']}\n```")

    if diff_res["skipped_files"]:
        skipped_lines = "\n".join(
            f"- `{item['path']}` ({item['reason']})"
            for item in diff_res["skipped_files"]
        )
        sections.append(f"\n## Skipped Files (Slimmed)\n{skipped_lines}")

    sections.append(
        f"\n## Clean Redacted Diff\n```diff\n{diff_res['diff'] or '(no diff)'}\n```"
    )

    report_md = "\n".join(sections).strip() + "\n"
    # NOTE: 二次兜底脱敏，防止摘要或拼接后的边界文本出现遗漏密钥
    report_md, extra_redactions = redact_secrets(report_md)
    total_redactions += extra_redactions

    paths.history_dir.mkdir(parents=True, exist_ok=True)
    archive_file = _allocate_archive_path(paths.history_dir)
    paths.outbox_file.write_text(report_md, encoding="utf-8")
    archive_file.write_text(report_md, encoding="utf-8")

    updated_status: dict[str, Any] = {
        **status,
        "repo_slug": paths.slug,
        "repo_path": str(repo_root),
        "state": final_state,
        "task_id": effective_task_id,
        "review_mode": effective_review_mode,
        "updated_at": _now_iso(),
        "last_actor": "antigravity",
        "summary": redacted_summary,
    }
    _write_status(paths.status_file, updated_status)

    return {
        "repo_slug": paths.slug,
        "task_id": effective_task_id,
        "state": final_state,
        "review_mode": effective_review_mode,
        "auto_approved": auto_approved,
        "report_path": str(paths.outbox_file),
        "archive_path": str(archive_file),
        "status_path": str(paths.status_file),
        "guardrails_passed": guard_res["passed"],
        "violation_count": guard_res["violation_count"],
        "redaction_count": total_redactions,
        "char_count": len(report_md),
        "truncated": diff_res["truncated"],
        "status": updated_status,
    }
