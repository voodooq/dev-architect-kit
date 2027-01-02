"""Workspace path security, stack detection, diff slimming, secret redaction, and clipboard I/O."""

from __future__ import annotations

import hashlib
import os
import platform
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from dev_architect_kit.config import Settings

MAX_SINGLE_FILE_DIFF_LINES = 400
MAX_UNTRACKED_PREVIEW_LINES = 60
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

IGNORED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        "node_modules",
        "bin",
        "obj",
        "target",
        "dist",
        "build",
        ".pytest_cache",
        ".mypy_cache",
        ".idea",
        ".vs",
        ".godot",
        ".gradle",
        "coverage",
    }
)

IGNORED_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".dll",
        ".exe",
        ".pdb",
        ".so",
        ".dylib",
        ".pck",
        ".ogg",
        ".wav",
        ".mp3",
        ".mp4",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".bmp",
        ".tga",
        ".gltf",
        ".glb",
        ".fbx",
        ".blend",
        ".zip",
        ".tar",
        ".gz",
        ".7z",
        ".rar",
        ".pdf",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".sqlite",
        ".db",
        ".pyc",
        ".pyo",
        ".class",
        ".jar",
    }
)

IGNORED_FILENAMES: frozenset[str] = frozenset(
    {
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "poetry.lock",
        "uv.lock",
        "cargo.lock",
        "composer.lock",
        "packages.lock.json",
        "gemfile.lock",
        "pipfile.lock",
    }
)

SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b")),
    ("openai_or_sk_key", re.compile(r"\bsk-(?:proj-)?[0-9A-Za-z\-_]{16,}\b")),
    ("nvidia_api_key", re.compile(r"\bnvapi-[0-9A-Za-z\-_]{16,}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[0-9A-Za-z]{20,}\b")),
    ("rtmp_stream_url", re.compile(r"rtmps?://[^\s\"'<>]+", re.IGNORECASE)),
    (
        "generic_kv_secret",
        re.compile(
            r"(?i)(\b(?:[A-Z0-9_]*?(?:API_KEY|APIKEY|SECRET|TOKEN|PASSWORD|PASSWD|ACCESS_KEY|PRIVATE_KEY))\s*[:=]\s*)(['\"]?)([^\s'\"`,;]{6,})(\2)"
        ),
    ),
]

WHITELISTED_PRESETS: dict[str, list[str]] = {
    "git_status": ["git", "status", "-s"],
    "dotnet_test": ["dotnet", "test", "--nologo"],
    "dotnet_build": ["dotnet", "build", "--nologo"],
    "pytest": [sys.executable, "-m", "pytest", "-q"],
    "mvn_test": ["mvn", "test", "-B"],
    "npm_test": ["npm", "test"],
    "npm_build": ["npm", "run", "build"],
}


class WorkspaceSecurityError(ValueError):
    """Raised when a path escapes allowed workspace roots or violates safety checks."""


def _is_relative_to(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        if os.name == "nt":
            try:
                Path(str(child).lower()).relative_to(Path(str(parent).lower()))
                return True
            except ValueError:
                return False
        return False


def validate_repo_path(repo_path: str | Path, settings: Settings) -> Path:
    """Resolve repo_path and ensure it lies within ALLOWED_WORKSPACE_ROOTS."""
    if not str(repo_path).strip():
        raise WorkspaceSecurityError("repo_path must not be empty.")
    resolved = Path(repo_path).expanduser().resolve()
    if not settings.allowed_workspace_roots:
        raise WorkspaceSecurityError("ALLOWED_WORKSPACE_ROOTS is empty; access denied.")
    if not any(_is_relative_to(resolved, root) for root in settings.allowed_workspace_roots):
        roots_display = ", ".join(str(r) for r in settings.allowed_workspace_roots)
        raise WorkspaceSecurityError(
            f"Path '{resolved}' is outside ALLOWED_WORKSPACE_ROOTS ({roots_display})."
        )
    if not resolved.exists() or not resolved.is_dir():
        raise FileNotFoundError(f"Repository directory does not exist: {resolved}")
    return resolved


def validate_subpath(repo_root: Path, relative_or_abs_path: str | Path) -> Path:
    """Ensure a file path stays strictly inside repo_root."""
    candidate = Path(relative_or_abs_path)
    if not candidate.is_absolute():
        candidate = repo_root / candidate
    resolved = candidate.resolve()
    if not _is_relative_to(resolved, repo_root):
        raise WorkspaceSecurityError(
            f"Target path '{relative_or_abs_path}' escapes repository root '{repo_root}'."
        )
    return resolved


def repo_slug(repo_root: Path) -> str:
    """Generate a stable, isolated directory slug for a repository."""
    norm = str(repo_root.resolve()).replace("\\", "/").lower()
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:8]
    safe_name = re.sub(r"[^a-zA-Z0-9._-]+", "-", repo_root.name).strip("-") or "repo"
    return f"{safe_name.lower()}-{digest}"


def _run_cmd(
    args: list[str],
    cwd: Path,
    timeout: int = 30,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        shell=False,
        creationflags=_CREATE_NO_WINDOW,
    )


def detect_tech_stack(repo_root: Path) -> list[str]:
    """Detect primary technology stacks present in repo_root."""
    stacks: list[str] = []

    def has_any(patterns: list[str], max_depth: int = 1) -> bool:
        for pat in patterns:
            if any(repo_root.glob(pat)):
                return True
            if max_depth >= 1:
                for child in repo_root.iterdir():
                    if child.is_dir() and child.name not in IGNORED_DIRS:
                        if any(child.glob(pat)):
                            return True
        return False

    if has_any(["project.godot", "*.csproj", "*.sln", "*.fsproj"]):
        if has_any(["project.godot"]):
            stacks.append(".NET/Godot")
        else:
            stacks.append(".NET")
    if has_any(["pyproject.toml", "requirements.txt", "setup.py", "Pipfile"]):
        stacks.append("Python")
    if has_any(["pom.xml", "build.gradle", "build.gradle.kts"]):
        stacks.append("Java")
    if has_any(["package.json", "tsconfig.json"]):
        stacks.append("Node/TS")
    if has_any(["go.mod"]):
        stacks.append("Go")
    if has_any(["Cargo.toml"]):
        stacks.append("Rust")

    return stacks or ["Unknown"]


def build_directory_tree(
    repo_root: Path,
    max_depth: int = 2,
    max_entries: int = 120,
) -> list[str]:
    """Build a compact directory tree up to max_depth levels."""
    lines: list[str] = []

    def _walk(current: Path, depth: int, prefix: str) -> None:
        if depth > max_depth or len(lines) >= max_entries:
            return
        try:
            entries = sorted(
                current.iterdir(),
                key=lambda p: (not p.is_dir(), p.name.lower()),
            )
        except OSError:
            return
        for entry in entries:
            if len(lines) >= max_entries:
                lines.append(f"{prefix}... (truncated)")
                return
            if entry.is_dir() and entry.name in IGNORED_DIRS:
                continue
            label = f"{entry.name}/" if entry.is_dir() else entry.name
            lines.append(f"{prefix}{label}")
            if entry.is_dir() and depth < max_depth:
                _walk(entry, depth + 1, prefix + "  ")

    _walk(repo_root, 1, "")
    return lines


def discover_guardrails_doc(
    repo_root: Path,
    constraint_file: str = "",
) -> dict[str, Any]:
    """Locate and read .architect/guardrails.md or fallback architecture docs."""
    candidates: list[Path] = []
    if constraint_file.strip():
        candidates.append(validate_subpath(repo_root, constraint_file.strip()))
    else:
        candidates.extend(
            [
                repo_root / ".architect" / "guardrails.md",
                repo_root / "ARCHITECTURE.md",
                repo_root / "AGENTS.md",
            ]
        )

    for path in candidates:
        if path.is_file():
            content = path.read_text(encoding="utf-8-sig", errors="replace")
            redacted, _ = redact_secrets(content)
            return {
                "found": True,
                "path": str(path.relative_to(repo_root)).replace("\\", "/"),
                "content": redacted[:12000],
                "truncated": len(redacted) > 12000,
            }

    return {"found": False, "path": None, "content": "", "truncated": False}


def get_git_metadata(repo_root: Path) -> dict[str, Any]:
    """Collect current branch and last 5 commits if repo_root is a git repository."""
    branch = "not-a-git-repo"
    recent_commits: list[str] = []
    try:
        br = _run_cmd(["git", "rev-parse", "--abbrev-ref", "HEAD"], repo_root)
        if br.returncode == 0:
            branch = br.stdout.strip() or "HEAD"
        else:
            return {"is_git_repo": False, "branch": branch, "recent_commits": []}
        log = _run_cmd(["git", "log", "-n", "5", "--oneline"], repo_root)
        if log.returncode == 0:
            recent_commits = [ln.strip() for ln in log.stdout.splitlines() if ln.strip()]
        return {
            "is_git_repo": True,
            "branch": branch,
            "recent_commits": recent_commits,
        }
    except (OSError, subprocess.SubprocessError):
        return {"is_git_repo": False, "branch": branch, "recent_commits": []}


def should_ignore_relpath(rel_path: str) -> tuple[bool, str]:
    """Check whether a relative repository path should be excluded from clean diffs."""
    normalized = rel_path.replace("\\", "/").lstrip("./")
    p = PurePosixPath(normalized)
    parts_lower = [part.lower() for part in p.parts]
    for part in parts_lower[:-1]:
        if part in IGNORED_DIRS:
            return True, f"ignored directory ({part}/)"
    name_lower = p.name.lower()
    if name_lower in IGNORED_FILENAMES:
        return True, f"lockfile ({p.name})"
    if name_lower.endswith(".min.js") or name_lower.endswith(".min.css"):
        return True, "minified asset"
    suffix_lower = p.suffix.lower()
    if suffix_lower in IGNORED_EXTENSIONS:
        return True, f"binary/media extension ({suffix_lower})"
    return False, ""


def redact_secrets(text: str) -> tuple[str, int]:
    """Redact common API keys, tokens, RTMP URLs, and key-value secrets."""
    count = 0
    result = text
    for name, pattern in SECRET_PATTERNS:
        if name == "generic_kv_secret":
            def _repl(match: re.Match[str]) -> str:
                nonlocal count
                val = match.group(3)
                if val == "[REDACTED]":
                    return match.group(0)
                count += 1
                quote = match.group(2)
                return f"{match.group(1)}{quote}[REDACTED]{quote}"

            result = pattern.sub(_repl, result)
        else:
            result, n = pattern.subn("[REDACTED]", result)
            count += n
    return result, count


def find_secret_matches(text: str) -> list[dict[str, Any]]:
    """Scan text for secret patterns and return line-level matches without raw values."""
    matches: list[dict[str, Any]] = []
    for idx, line in enumerate(text.splitlines(), start=1):
        for name, pattern in SECRET_PATTERNS:
            for m in pattern.finditer(line):
                if name == "generic_kv_secret" and m.group(3) == "[REDACTED]":
                    continue
                matches.append(
                    {
                        "line": idx,
                        "pattern": name,
                    }
                )
    return matches


def _split_git_diff_by_file(raw_diff: str) -> list[tuple[str, str]]:
    """Split unified git diff output into (rel_path, chunk_text) pairs."""
    if not raw_diff.strip():
        return []
    chunks = re.split(r"(?m)^(?=diff --git )", raw_diff)
    result: list[tuple[str, str]] = []
    for chunk in chunks:
        if not chunk.strip():
            continue
        first_line = chunk.splitlines()[0]
        match = re.match(r"^diff --git a/(.+?) b/(.+)$", first_line)
        rel_path = match.group(2) if match else "unknown"
        result.append((rel_path, chunk))
    return result


def collect_raw_workspace_diff(repo_root: Path) -> tuple[str, str, list[str]]:
    """Return (git_status, raw_diff, untracked_files) without redaction for internal scanning."""
    status_proc = _run_cmd(["git", "status", "-s"], repo_root)
    status_text = status_proc.stdout.strip() if status_proc.returncode == 0 else ""

    has_head = _run_cmd(["git", "rev-parse", "--verify", "HEAD"], repo_root).returncode == 0
    if has_head:
        diff_proc = _run_cmd(["git", "diff", "HEAD"], repo_root, timeout=60)
        raw_diff = diff_proc.stdout if diff_proc.returncode == 0 else ""
    else:
        staged = _run_cmd(["git", "diff", "--cached"], repo_root, timeout=60).stdout
        unstaged = _run_cmd(["git", "diff"], repo_root, timeout=60).stdout
        raw_diff = "\n".join(part for part in (staged, unstaged) if part)

    untracked_proc = _run_cmd(
        ["git", "ls-files", "--others", "--exclude-standard"],
        repo_root,
    )
    untracked_files = (
        [ln.strip() for ln in untracked_proc.stdout.splitlines() if ln.strip()]
        if untracked_proc.returncode == 0
        else []
    )
    return status_text, raw_diff, untracked_files


def collect_clean_diff(repo_root: Path, max_chars: int = 50000) -> dict[str, Any]:
    """Collect slimmed, secret-redacted git status, diff, and untracked code summaries."""
    status_text, raw_diff, untracked_files = collect_raw_workspace_diff(repo_root)

    kept_chunks: list[str] = []
    skipped_files: list[dict[str, str]] = []

    for rel_path, chunk in _split_git_diff_by_file(raw_diff):
        ignored, reason = should_ignore_relpath(rel_path)
        if ignored:
            skipped_files.append({"path": rel_path, "reason": reason})
            continue
        line_count = len(chunk.splitlines())
        if line_count > MAX_SINGLE_FILE_DIFF_LINES:
            skipped_files.append(
                {
                    "path": rel_path,
                    "reason": f"exceeds {MAX_SINGLE_FILE_DIFF_LINES} lines ({line_count} lines)",
                }
            )
            continue
        kept_chunks.append(chunk.rstrip())

    untracked_sections: list[str] = []
    for rel_path in untracked_files:
        ignored, reason = should_ignore_relpath(rel_path)
        if ignored:
            skipped_files.append({"path": rel_path, "reason": reason})
            continue
        full_path = repo_root / rel_path
        if not full_path.is_file():
            continue
        try:
            raw_bytes = full_path.read_bytes()
            if b"\x00" in raw_bytes[:4096]:
                skipped_files.append({"path": rel_path, "reason": "binary file"})
                continue
            text = raw_bytes.decode("utf-8", errors="replace")
        except OSError:
            continue
        lines = text.splitlines()
        if len(lines) > MAX_SINGLE_FILE_DIFF_LINES:
            skipped_files.append(
                {
                    "path": rel_path,
                    "reason": f"new file exceeds {MAX_SINGLE_FILE_DIFF_LINES} lines ({len(lines)} lines)",
                }
            )
            continue
        preview = "\n".join(lines[:MAX_UNTRACKED_PREVIEW_LINES])
        suffix = (
            f"\n... (+{len(lines) - MAX_UNTRACKED_PREVIEW_LINES} more lines)"
            if len(lines) > MAX_UNTRACKED_PREVIEW_LINES
            else ""
        )
        untracked_sections.append(f"### New File: {rel_path} ({len(lines)} lines)\n{preview}{suffix}")

    combined_parts: list[str] = []
    if kept_chunks:
        combined_parts.append("\n\n".join(kept_chunks))
    if untracked_sections:
        combined_parts.append("\n\n".join(untracked_sections))
    combined = "\n\n".join(combined_parts)

    redacted_diff, redaction_count = redact_secrets(combined)
    redacted_status, status_redactions = redact_secrets(status_text)
    total_redactions = redaction_count + status_redactions

    truncated = False
    if len(redacted_diff) > max_chars:
        truncated = True
        notice = f"\n\n... [TRUNCATED to {max_chars} chars from {len(redacted_diff)} chars]"
        budget = max(0, max_chars - len(notice))
        redacted_diff = redacted_diff[:budget] + notice

    return {
        "repo_path": str(repo_root),
        "git_status": redacted_status,
        "diff": redacted_diff,
        "char_count": len(redacted_diff),
        "truncated": truncated,
        "redaction_count": total_redactions,
        "skipped_files": skipped_files,
    }


def collect_project_brief(
    repo_root: Path,
    user_goal: str,
    constraint_file: str = "",
) -> dict[str, Any]:
    """Assemble a concise project brief for the architecture planning phase."""
    git_meta = get_git_metadata(repo_root)
    guardrails = discover_guardrails_doc(repo_root, constraint_file=constraint_file)
    return {
        "repo_path": str(repo_root),
        "repo_name": repo_root.name,
        "repo_slug": repo_slug(repo_root),
        "user_goal": user_goal,
        "tech_stack": detect_tech_stack(repo_root),
        "git": git_meta,
        "directory_tree": build_directory_tree(repo_root, max_depth=2),
        "guardrails_doc": guardrails,
    }


def run_verified_check(repo_root: Path, preset: str, timeout: int = 180) -> dict[str, Any]:
    """Execute a strictly whitelisted verification command without shell injection."""
    key = preset.strip()
    if key not in WHITELISTED_PRESETS:
        allowed = ", ".join(sorted(WHITELISTED_PRESETS.keys()))
        raise ValueError(f"Unsupported preset '{preset}'. Allowed presets: {allowed}")
    cmd = WHITELISTED_PRESETS[key]
    # NOTE: 强制子进程使用 UTF-8，避免 MCP 在 Windows CP936 环境下读取中文输出触发 UnicodeDecodeError
    sub_env = dict(os.environ)
    sub_env["PYTHONUTF8"] = "1"
    sub_env["PYTHONIOENCODING"] = "utf-8"
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(repo_root),
            env=sub_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=False,
            creationflags=_CREATE_NO_WINDOW,
        )
    except FileNotFoundError as exc:
        return {
            "preset": key,
            "command": " ".join(cmd),
            "exit_code": 127,
            "passed": False,
            "stdout_tail": "",
            "stderr_tail": f"Executable not found: {exc}",
            "summary": f"{key} failed: executable not found.",
        }
    except subprocess.TimeoutExpired:
        return {
            "preset": key,
            "command": " ".join(cmd),
            "exit_code": 124,
            "passed": False,
            "stdout_tail": "",
            "stderr_tail": f"Command timed out after {timeout}s.",
            "summary": f"{key} timed out after {timeout}s.",
        }

    stdout_redacted, _ = redact_secrets(proc.stdout or "")
    stderr_redacted, _ = redact_secrets(proc.stderr or "")
    max_tail = 4000
    stdout_tail = stdout_redacted[-max_tail:]
    stderr_tail = stderr_redacted[-max_tail:]
    passed = proc.returncode == 0
    return {
        "preset": key,
        "command": " ".join(cmd),
        "exit_code": proc.returncode,
        "passed": passed,
        "stdout_tail": stdout_tail,
        "stderr_tail": stderr_tail,
        "summary": f"{key} {'PASSED' if passed else 'FAILED'} (exit_code={proc.returncode})",
    }


_clipboard_writer: Callable[[str], None] | None = None
_clipboard_reader: Callable[[], str] | None = None


def set_clipboard_hooks(
    writer: Callable[[str], None] | None = None,
    reader: Callable[[], str] | None = None,
) -> None:
    """Override clipboard read/write hooks (used in automated tests)."""
    global _clipboard_writer, _clipboard_reader
    _clipboard_writer = writer
    _clipboard_reader = reader


def write_clipboard(text: str) -> None:
    """Write UTF-8 text to the OS clipboard (Windows PowerShell Set-Clipboard native)."""
    if _clipboard_writer is not None:
        _clipboard_writer(text)
        return

    system = platform.system()
    if system == "Windows":
        ps_cmd = [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "[Console]::InputEncoding = [System.Text.Encoding]::UTF8; "
            "$inputText = [Console]::In.ReadToEnd(); "
            "Set-Clipboard -Value $inputText",
        ]
        proc = subprocess.run(
            ps_cmd,
            input=text.encode("utf-8"),
            capture_output=True,
            timeout=15,
            shell=False,
            creationflags=_CREATE_NO_WINDOW,
        )
        if proc.returncode != 0:
            fallback = subprocess.run(
                ["clip.exe"],
                input=text.encode("utf-16le"),
                capture_output=True,
                timeout=15,
                shell=False,
                creationflags=_CREATE_NO_WINDOW,
            )
            if fallback.returncode != 0:
                raise RuntimeError(
                    f"Failed to write Windows clipboard: {proc.stderr.decode('utf-8', 'replace')}"
                )
        return

    if system == "Darwin":
        subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True, timeout=15)
        return

    for cmd in (["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]):
        try:
            subprocess.run(cmd, input=text.encode("utf-8"), check=True, timeout=15)
            return
        except FileNotFoundError:
            continue
    raise RuntimeError("No supported clipboard utility found on this OS.")


def read_clipboard() -> str:
    """Read UTF-8 text from the OS clipboard (Windows PowerShell Get-Clipboard native)."""
    if _clipboard_reader is not None:
        return _clipboard_reader()

    system = platform.system()
    if system == "Windows":
        ps_cmd = [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "Get-Clipboard -Raw",
        ]
        proc = subprocess.run(
            ps_cmd,
            capture_output=True,
            timeout=15,
            shell=False,
            creationflags=_CREATE_NO_WINDOW,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"Failed to read Windows clipboard: {proc.stderr.decode('utf-8', 'replace')}"
            )
        return proc.stdout.decode("utf-8", errors="replace")

    if system == "Darwin":
        proc = subprocess.run(["pbpaste"], capture_output=True, check=True, timeout=15)
        return proc.stdout.decode("utf-8", errors="replace")

    for cmd in (["xclip", "-selection", "clipboard", "-o"], ["xsel", "--clipboard", "--output"]):
        try:
            proc = subprocess.run(cmd, capture_output=True, check=True, timeout=15)
            return proc.stdout.decode("utf-8", errors="replace")
        except FileNotFoundError:
            continue
    raise RuntimeError("No supported clipboard utility found on this OS.")
