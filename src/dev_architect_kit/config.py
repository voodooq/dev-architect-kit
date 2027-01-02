"""Configuration and workspace whitelist settings for dev-architect-kit."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Iterable

from pydantic import BaseModel, Field, field_validator

PACKAGE_ROOT = Path(__file__).resolve().parents[2]
VALID_REVIEW_MODES: frozenset[str] = frozenset({"strict", "quick", "auto"})


def _parse_dotenv(dotenv_path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not dotenv_path.is_file():
        return values
    for raw_line in dotenv_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key:
            values[key] = val
    return values


def _split_roots(raw: str) -> list[Path]:
    parts: list[str] = []
    for chunk in raw.replace(";", ",").split(","):
        cleaned = chunk.strip()
        if cleaned:
            parts.append(cleaned)
    return [Path(p).expanduser().resolve() for p in parts]


class Settings(BaseModel):
    """Runtime settings loaded from environment variables and optional .env file."""

    allowed_workspace_roots: list[Path] = Field(default_factory=list)
    max_review_rounds: int = Field(default=3, ge=1, le=20)
    max_diff_chars: int = Field(default=50000, ge=1000, le=500000)
    state_dir: Path = Field(default_factory=lambda: PACKAGE_ROOT / "state")
    bridge_dir: Path = Field(default_factory=lambda: PACKAGE_ROOT / "bridge")
    default_review_mode: str = Field(default="strict")

    @field_validator("default_review_mode", mode="before")
    @classmethod
    def _validate_default_review_mode(cls, value: object) -> str:
        raw = str(value).strip().lower() if value is not None else ""
        if raw not in VALID_REVIEW_MODES:
            allowed = ", ".join(sorted(VALID_REVIEW_MODES))
            raise ValueError(f"Invalid DEV_ARCHITECT_REVIEW_MODE '{value}'. Allowed values: {allowed}")
        return raw

    @classmethod
    def load(
        cls,
        env_file: Path | None = None,
        override_roots: Iterable[str | Path] | None = None,
    ) -> "Settings":
        if env_file is not None:
            dotenv_path = env_file
        else:
            candidates: list[Path] = []
            env_bridge_raw = os.environ.get("DEV_ARCHITECT_BRIDGE_DIR", "").strip()
            if env_bridge_raw:
                candidates.append(Path(env_bridge_raw).expanduser().resolve().parent / ".env")
            if getattr(sys, "frozen", False):
                exe_dir = Path(sys.executable).resolve().parent
                candidates.append(exe_dir / ".env")
                candidates.append(exe_dir.parent / ".env")
            candidates.append(PACKAGE_ROOT / ".env")
            # NOTE: 冻结态优先从 DEV_ARCHITECT_BRIDGE_DIR 父目录或 exe 目录查找外部 .env，避免回退至 _MEIPASS
            dotenv_path = next((p for p in candidates if p.is_file()), candidates[-1])
        file_env = _parse_dotenv(dotenv_path)

        def get_val(key: str, default: str) -> str:
            return os.environ.get(key, file_env.get(key, default))

        if override_roots is not None:
            roots = [Path(r).expanduser().resolve() for r in override_roots]
        else:
            raw_roots = get_val("ALLOWED_WORKSPACE_ROOTS", "")
            roots = _split_roots(raw_roots)

        max_rounds = int(get_val("MAX_REVIEW_ROUNDS", "3"))
        max_diff_chars = int(get_val("MAX_DIFF_CHARS", "50000"))
        raw_state = get_val("DEV_ARCHITECT_STATE_DIR", "")
        state_dir = (
            Path(raw_state).expanduser().resolve()
            if raw_state
            else (PACKAGE_ROOT / "state").resolve()
        )
        raw_bridge = get_val("DEV_ARCHITECT_BRIDGE_DIR", "")
        bridge_dir = (
            Path(raw_bridge).expanduser().resolve()
            if raw_bridge
            else (PACKAGE_ROOT / "bridge").resolve()
        )
        raw_review_mode = get_val("DEV_ARCHITECT_REVIEW_MODE", "strict")
        default_review_mode = raw_review_mode.strip().lower() if raw_review_mode is not None else "strict"
        return cls(
            allowed_workspace_roots=roots,
            max_review_rounds=max_rounds,
            max_diff_chars=max_diff_chars,
            state_dir=state_dir,
            bridge_dir=bridge_dir,
            default_review_mode=default_review_mode,
        )
