"""Deterministic local guardrail pre-checker (SHA-256 locks, forbidden paths, schema, secrets)."""

from __future__ import annotations

import fnmatch
import hashlib
import json
from pathlib import Path
from typing import Any

from dev_architect_kit.workspace import (
    collect_raw_workspace_diff,
    find_secret_matches,
    validate_subpath,
)


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def compute_sha256_for_target(
    file_path: Path,
    start_marker: str = "",
    end_marker: str = "",
    normalize_newlines: bool = True,
) -> str:
    """Compute SHA-256 for an entire file or a delimited text block."""
    if not start_marker and not end_marker and not normalize_newlines:
        return hashlib.sha256(file_path.read_bytes()).hexdigest()

    text = file_path.read_text(encoding="utf-8-sig", errors="replace")
    if normalize_newlines:
        text = _normalize_newlines(text)

    if start_marker:
        start_idx = text.find(start_marker)
        if start_idx == -1:
            raise ValueError(f"start_marker '{start_marker}' not found in {file_path.name}")
        if end_marker:
            end_idx = text.find(end_marker, start_idx + len(start_marker))
            if end_idx == -1:
                raise ValueError(f"end_marker '{end_marker}' not found in {file_path.name}")
            segment = text[start_idx : end_idx + len(end_marker)]
        else:
            segment = text[start_idx:]
        return hashlib.sha256(segment.encode("utf-8")).hexdigest()

    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _load_rules(repo_root: Path, rules_json: str = "") -> tuple[dict[str, Any], str]:
    """Load guardrail rules from inline JSON string, explicit file path, or .architect/rules.json."""
    raw = rules_json.strip()
    if raw:
        if raw.startswith("{"):
            return json.loads(raw), "inline_json"
        path = validate_subpath(repo_root, raw)
        if not path.is_file():
            raise FileNotFoundError(f"Rules file not found: {path}")
        return json.loads(path.read_text(encoding="utf-8-sig")), str(
            path.relative_to(repo_root)
        ).replace("\\", "/")

    default_path = repo_root / ".architect" / "rules.json"
    if default_path.is_file():
        return json.loads(default_path.read_text(encoding="utf-8-sig")), ".architect/rules.json"

    return {"secret_scan": True}, "default(secret_scan_only)"


def _extract_changed_paths(status_text: str, untracked_files: list[str]) -> list[str]:
    changed: set[str] = set()
    for line in status_text.splitlines():
        if len(line) < 4:
            continue
        path_part = line[3:].strip()
        if " -> " in path_part:
            path_part = path_part.split(" -> ", 1)[1].strip()
        path_part = path_part.strip('"').replace("\\", "/")
        if path_part:
            changed.add(path_part)
    for rel in untracked_files:
        changed.add(rel.replace("\\", "/"))
    return sorted(changed)


def check_guardrails(repo_root: Path, rules_json: str = "") -> dict[str, Any]:
    """Execute deterministic zero-LLM guardrail checks against repo_root."""
    rules, rules_source = _load_rules(repo_root, rules_json=rules_json)
    violations: list[dict[str, Any]] = []

    status_text, raw_diff, untracked_files = collect_raw_workspace_diff(repo_root)
    changed_paths = _extract_changed_paths(status_text, untracked_files)

    sha256_locks = rules.get("sha256_locks", [])
    for lock in sha256_locks:
        rel_path = str(lock.get("path", "")).strip()
        expected = str(lock.get("sha256", "")).strip().lower()
        start_marker = str(lock.get("start_marker", ""))
        end_marker = str(lock.get("end_marker", ""))
        normalize = bool(lock.get("normalize_newlines", True))
        desc = str(lock.get("description", ""))

        if not rel_path or not expected:
            continue
        try:
            target = validate_subpath(repo_root, rel_path)
            if not target.is_file():
                violations.append(
                    {
                        "rule": "sha256_lock",
                        "path": rel_path,
                        "detail": f"Locked file is missing. {desc}".strip(),
                    }
                )
                continue
            actual = compute_sha256_for_target(
                target,
                start_marker=start_marker,
                end_marker=end_marker,
                normalize_newlines=normalize,
            ).lower()
            if actual != expected:
                violations.append(
                    {
                        "rule": "sha256_lock",
                        "path": rel_path,
                        "detail": (
                            f"SHA-256 mismatch (expected {expected[:12]}..., got {actual[:12]}...). "
                            f"{desc}"
                        ).strip(),
                    }
                )
        except Exception as exc:
            violations.append(
                {
                    "rule": "sha256_lock",
                    "path": rel_path,
                    "detail": f"SHA-256 verification error: {exc}",
                }
            )

    forbidden_patterns = [str(p).replace("\\", "/") for p in rules.get("forbidden_paths", [])]
    for changed in changed_paths:
        for pattern in forbidden_patterns:
            normalized_pat = pattern.rstrip("/")
            matched = (
                fnmatch.fnmatch(changed, pattern)
                or changed == normalized_pat
                or changed.startswith(normalized_pat + "/")
            )
            if matched:
                violations.append(
                    {
                        "rule": "forbidden_path",
                        "path": changed,
                        "detail": f"Modified path matches forbidden pattern '{pattern}'.",
                    }
                )
                break

    schema_checks = rules.get("schema_checks", [])
    for check in schema_checks:
        rel_path = str(check.get("path", "")).strip()
        if not rel_path:
            continue
        required_kw = [str(k) for k in check.get("required_keywords", [])]
        forbidden_kw = [str(k) for k in check.get("forbidden_keywords", [])]
        try:
            target = validate_subpath(repo_root, rel_path)
            if not target.is_file():
                violations.append(
                    {
                        "rule": "schema_check",
                        "path": rel_path,
                        "detail": "Target file for schema/keyword check does not exist.",
                    }
                )
                continue
            content = target.read_text(encoding="utf-8-sig", errors="replace")
            for kw in required_kw:
                if kw not in content:
                    violations.append(
                        {
                            "rule": "schema_check",
                            "path": rel_path,
                            "detail": f"Missing required schema/keyword: '{kw}'.",
                        }
                    )
            for kw in forbidden_kw:
                if kw in content:
                    violations.append(
                        {
                            "rule": "schema_check",
                            "path": rel_path,
                            "detail": f"Found forbidden schema/keyword: '{kw}'.",
                        }
                    )
        except Exception as exc:
            violations.append(
                {
                    "rule": "schema_check",
                    "path": rel_path,
                    "detail": f"Schema check error: {exc}",
                }
            )

    secret_scan_enabled = bool(rules.get("secret_scan", True))
    if secret_scan_enabled and raw_diff:
        added_lines = "\n".join(
            ln[1:]
            for ln in raw_diff.splitlines()
            if ln.startswith("+") and not ln.startswith("+++")
        )
        secret_hits = find_secret_matches(added_lines)
        for hit in secret_hits:
            violations.append(
                {
                    "rule": "secret_scan",
                    "path": "<workspace_diff>",
                    "detail": (
                        f"Potential secret detected in added diff lines "
                        f"(pattern={hit['pattern']}, added_line={hit['line']})."
                    ),
                }
            )

    passed = len(violations) == 0
    return {
        "passed": passed,
        "rules_source": rules_source,
        "violation_count": len(violations),
        "violations": violations,
        "checked_summary": {
            "sha256_locks": len(sha256_locks),
            "forbidden_paths": len(forbidden_patterns),
            "schema_checks": len(schema_checks),
            "secret_scan": secret_scan_enabled,
            "changed_files_count": len(changed_paths),
        },
    }
