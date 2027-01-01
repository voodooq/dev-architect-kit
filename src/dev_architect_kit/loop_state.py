"""Per-repository isolated review loop state machine with 3-round hard circuit breaker."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dev_architect_kit.config import Settings
from dev_architect_kit.workspace import repo_slug

VALID_STAGES: frozenset[str] = frozenset({"plan", "code", "review"})
PASS_VERDICTS: frozenset[str] = frozenset({"pass", "passed", "approved", "ok"})


def _read_events(log_file: Path) -> list[dict[str, Any]]:
    if not log_file.is_file():
        return []
    events: list[dict[str, Any]] = []
    for line in log_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events


def loop_track_round(
    repo_root: Path,
    task_id: str,
    stage: str,
    settings: Settings,
    verdict: str = "",
    notes: str = "",
) -> dict[str, Any]:
    """Record a loop stage transition and enforce the MAX_REVIEW_ROUNDS hard circuit breaker."""
    cleaned_task = task_id.strip()
    if not cleaned_task:
        raise ValueError("task_id must not be empty.")

    cleaned_stage = stage.strip().lower()
    if cleaned_stage not in VALID_STAGES:
        allowed = ", ".join(sorted(VALID_STAGES))
        raise ValueError(f"Invalid stage '{stage}'. Must be one of: {allowed}")

    cleaned_verdict = verdict.strip().lower()
    slug = repo_slug(repo_root)
    repo_state_dir = settings.state_dir / slug
    repo_state_dir.mkdir(parents=True, exist_ok=True)
    log_file = repo_state_dir / "loops.jsonl"

    existing_events = _read_events(log_file)
    task_events = [e for e in existing_events if e.get("task_id") == cleaned_task]
    prior_review_rounds = sum(1 for e in task_events if e.get("stage") == "review")

    current_review_round = prior_review_rounds + (1 if cleaned_stage == "review" else 0)
    is_pass = cleaned_stage == "review" and cleaned_verdict in PASS_VERDICTS
    circuit_breaker_triggered = (
        cleaned_stage == "review"
        and not is_pass
        and current_review_round >= settings.max_review_rounds
    ) or (
        cleaned_stage != "review"
        and prior_review_rounds >= settings.max_review_rounds
        and not any(
            e.get("stage") == "review" and str(e.get("verdict", "")).lower() in PASS_VERDICTS
            for e in task_events
        )
    )

    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "repo_slug": slug,
        "repo_path": str(repo_root),
        "task_id": cleaned_task,
        "stage": cleaned_stage,
        "verdict": cleaned_verdict,
        "notes": notes,
        "review_round": current_review_round,
        "max_review_rounds": settings.max_review_rounds,
        "circuit_breaker_triggered": circuit_breaker_triggered,
    }

    with log_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    if is_pass:
        action = "STOP_AND_REPORT_SUCCESS"
    elif circuit_breaker_triggered:
        action = "HALT_CIRCUIT_BREAKER_ESCALATE_TO_HUMAN"
    else:
        action = "CONTINUE"

    return {
        "repo_slug": slug,
        "task_id": cleaned_task,
        "stage": cleaned_stage,
        "verdict": cleaned_verdict,
        "review_round": current_review_round,
        "max_review_rounds": settings.max_review_rounds,
        "remaining_review_rounds": max(0, settings.max_review_rounds - current_review_round),
        "circuit_breaker_triggered": circuit_breaker_triggered,
        "recommended_action": action,
        "state_file": str(log_file),
    }
