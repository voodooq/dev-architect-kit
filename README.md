# dev-architect-kit

Zero-API-key, deterministic, local-only MCP server for dual-mode architecture review and zero-copy-paste collaboration between **Gemini Desktop** and **Antigravity**.

- **0 LLM calls, 0 API keys, 0 cloud SDKs** (only `mcp>=1.2.0` and `pydantic>=2.0.0` at runtime)
- **Compatible with both `mcp 2.x` (`MCPServer`) and `mcp 1.x` (`FastMCP`)**, with clean `ToolError` message forwarding
- **Per-repository isolated File Bridge** (`bridge/<repo_slug>/`) with active-project auto-registration
- **Zero-dependency Windows desktop popup watcher** with optional `dak://` click-to-accept automation

---

## Workflow Architecture

```mermaid
flowchart LR
    GD["Gemini Desktop<br/>(Architect / Reviewer)"] -->|"writes inbox/current_task.md<br/>+ status.json = TASK_READY"| FB["Local File Bridge<br/>bridge/&lt;repo_slug&gt;/"]
    FB -->|"Watcher polls status.json"| W["BridgeWatcher<br/>(Windows Toast)"]
    W -->|"Click Toast or One-Click Accept<br/>dak://accept?slug=&lt;repo_slug&gt;"| DC["dispatch_click.py<br/>(HKCU protocol handler)"]
    DC -->|"Copies /arch-loop 接单<br/>+ verified foreground send"| AG["Antigravity Agent<br/>(/arch-loop)"]
    AG -->|"pull_bridge_task /<br/>run_verified_check / check_guardrails"| REPO["Target Repo<br/>(within ALLOWED_WORKSPACE_ROOTS)"]
    AG -->|"push_bridge_report<br/>(slimmed, redacted diff)"| FB
    FB -->|"READY_FOR_REVIEW / APPROVED<br/>outbox/latest_report.md"| GD
```

---

## 9 MCP Tools Reference

| Tool | Purpose |
| :-- | :-- |
| `collect_project_brief` | Collect tech stack, Git branch/recent commits, 2-level directory tree, and `.architect/guardrails.md`; refreshes `active_project.json`. |
| `collect_clean_diff` | Collect slimmed, secret-redacted `git status`, `git diff`, and untracked code previews (skips binaries, lockfiles, generated/oversized files). |
| `check_guardrails` | Deterministic pre-check: SHA-256 locks, forbidden path patterns, schema/keyword assertions, and added-line secret scanning; refreshes `active_project.json`. |
| `loop_track_round` | Per-repo isolated `plan` / `code` / `review` state machine enforcing the `MAX_REVIEW_ROUNDS` (default `3`) hard circuit breaker. |
| `run_verified_check` | Run strictly whitelisted presets (`git_status`, `pytest`, `dotnet_test`, `dotnet_build`, `mvn_test`, `npm_test`, `npm_build`) with `shell=False`. |
| `export_packet_to_clipboard` | Assemble a redacted `plan` or `review` Markdown packet, persist `.architect/outbox/latest_packet.md`, and copy to clipboard. |
| `ingest_plan_from_clipboard` | Read an architect plan from clipboard, redact secrets, and write `.architect/inbox/current_task.md` plus timestamped history. |
| `pull_bridge_task` | Read `bridge/<repo_slug>/inbox/current_task.md` and `status.json`; marks `IN_PROGRESS` and refreshes `active_project.json`. |
| `push_bridge_report` | Run `collect_clean_diff` + `check_guardrails`, redact report/summary/tests, write `outbox/latest_report.md` + history archive, and update state by `review_mode`. |

---

## Quick Start (Windows)

### 1. Setup Virtual Environment & Tests

```powershell
cd C:\path\to\dev-architect-kit
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1
```

Edit `.env` to whitelist your local workspace root(s) (never commit `.env`):

```ini
ALLOWED_WORKSPACE_ROOTS=C:\path\to\your-workspace
MAX_REVIEW_ROUNDS=3
MAX_DIFF_CHARS=50000
DEV_ARCHITECT_REVIEW_MODE=strict
```

### 2. Configure Antigravity MCP & `/arch-loop` Skill

Merge `templates/antigravity_mcp_snippet.json` into your global Antigravity `mcp_config.json` (typically `%USERPROFILE%\.gemini\config\mcp_config.json`), replacing `C:\\path\\to\\dev-architect-kit` and `C:\\path\\to\\your-workspace` with your real paths:

```json
{
  "mcpServers": {
    "dev-architect-kit": {
      "command": "C:\\path\\to\\dev-architect-kit\\.venv\\Scripts\\python.exe",
      "args": ["-m", "dev_architect_kit.server"],
      "env": {
        "PYTHONPATH": "C:\\path\\to\\dev-architect-kit\\src",
        "ALLOWED_WORKSPACE_ROOTS": "C:\\path\\to\\your-workspace",
        "MAX_REVIEW_ROUNDS": "3",
        "MAX_DIFF_CHARS": "50000",
        "DEV_ARCHITECT_REVIEW_MODE": "strict"
      }
    }
  }
}
```

Install the global `/arch-loop` Skill (UTF-8 without BOM):

```powershell
$skillDir = "$env:USERPROFILE\.gemini\config\skills\arch-loop"
New-Item -ItemType Directory -Force $skillDir | Out-Null
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$raw = [System.IO.File]::ReadAllText("C:\path\to\dev-architect-kit\templates\arch-loop.md", [System.Text.Encoding]::UTF8)
$content = $raw -replace '^---(\r?\n)', "---`$1name: arch-loop`$1"
[System.IO.File]::WriteAllText((Join-Path $skillDir "SKILL.md"), $content, $utf8NoBom)
```

### 3. Initialize `.architect/` in Any Target Repo

```powershell
powershell -ExecutionPolicy Bypass -File C:\path\to\dev-architect-kit\scripts\init_repo_architect.ps1 -RepoPath C:\path\to\your-project
```

---

## Review Modes (`review_mode`)

Resolution priority: **explicit `review_mode` argument > existing `status.json["review_mode"]` > `DEV_ARCHITECT_REVIEW_MODE` > `"strict"`**.

| Mode | Behavior on `push_bridge_report` |
| :-- | :-- |
| `strict` (default) | Standard manual review. Sets state to `READY_FOR_REVIEW`. |
| `quick` | Fast-track review tag. Sets state to `READY_FOR_REVIEW` and writes ``- **Review Mode**: `quick` `` to the report. |
| `auto` | Sets state to `APPROVED` **only when** `check_guardrails` passes with `0` violations **and** `test_summary` is non-empty; otherwise falls back to `READY_FOR_REVIEW` with an explanation note. |

---

## Windows Desktop Popup Watcher & One-Click `dak://` Accept

Start the zero-dependency watcher (polls `bridge/*/status.json` for `TASK_READY`, `NEEDS_REVISION`, `READY_FOR_REVIEW`, and `APPROVED`):

```powershell
# All projects (foreground)
powershell -ExecutionPolicy Bypass -File .\scripts\watch_bridge.ps1 -Interval 2

# Background hidden window
powershell -ExecutionPolicy Bypass -File .\scripts\watch_bridge.ps1 -Interval 2 -Background

# Lock onto a single project by path or slug
powershell -ExecutionPolicy Bypass -File .\scripts\watch_bridge.ps1 -RepoPath C:\path\to\your-project
powershell -ExecutionPolicy Bypass -File .\scripts\watch_bridge.ps1 -RepoSlug my-repo-12345678

# Headless debug mode (stdout only, no popup)
powershell -ExecutionPolicy Bypass -File .\scripts\watch_bridge.ps1 -NoPopup

# Portable double-click launcher (reads DEV_ARCHITECT_KIT_ROOT or script parent dir)
.\scripts\Start-BridgeWatcher.bat --repo-path C:\path\to\your-project
```

### Enable Full-Auto Click-to-Accept (`dak://`, No Admin Required)

Register the user-scoped `HKCU:\Software\Classes\dak` protocol handler:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\register_dak_protocol.ps1
```

To remove it later:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\register_dak_protocol.ps1 -Unregister
```

When you click a `TASK_READY` / `NEEDS_REVISION` Toast (or its **「一键接单」** button), `dispatch_click.py`:
1. Strictly validates `dak://accept?slug=<repo_slug>` (no arbitrary commands or extra query params);
2. Verifies `bridge/<repo_slug>/status.json` is currently `TASK_READY` or `NEEDS_REVISION`;
3. Copies `/arch-loop 接单 <repo_path>` to the clipboard;
4. Sends `Ctrl+V` + `Enter` **only** if a single unique window matching both `repo_name` (or parent directory name fallback) and `Antigravity` (overridable via `DAK_IDE_WINDOW_KEYWORD`) is verified as the active foreground window (`GetForegroundWindow()`). Otherwise, it leaves the prompt on your clipboard and shows a fallback notification.

When Antigravity finishes a task (`READY_FOR_REVIEW`), clicking the **「一键审交卷」** Toast button triggers `dak://review?slug=<repo_slug>`, which:
1. Strictly validates the URI and verifies `bridge/<repo_slug>/status.json` is currently `READY_FOR_REVIEW`;
2. Copies `审核 <repo_name>` to the clipboard;
3. Matches a single unique window containing `DAK_REVIEW_WINDOW_KEYWORD` (default `Gemini`) while excluding `DAK_IDE_WINDOW_KEYWORD` (default `Antigravity`), double-verifies `GetForegroundWindow()`, clicks the bottom chat input box (or sends `DAK_REVIEW_FOCUS_KEYS` if set), pastes, and presses `Enter`.

Optional review-toast environment variables:
- `DAK_REVIEW_WINDOW_KEYWORD`: Window title keyword for Gemini Desktop (default: `Gemini`).
- `DAK_REVIEW_CLICK_X_RATIO`: Horizontal click ratio inside the Gemini window (default: `0.58`).
- `DAK_REVIEW_CLICK_OFFSET_Y`: Vertical offset in pixels from the bottom edge (default: `145`).
- `DAK_REVIEW_FOCUS_KEYS`: Optional `SendKeys` sequence to focus the chat input instead of clicking.

Set `DAK_AUTO_SEND=0` (or pass `--copy-only`) to disable automatic keystrokes while keeping clipboard + window activation.

---

## Windows System Tray Client (Phase 1)

Double-click `scripts\Start-BridgeTray.bat` to launch the zero-dependency, windowless Windows System Tray client (`scripts\BridgeTrayApp.ps1` + `dev_architect_kit.tray_state`):

- **Auto check-in**: Detects visible Antigravity IDE windows (`EnumWindows`) matching known bridge repos or depth 1–2 folders under `ALLOWED_WORKSPACE_ROOTS`, registering them as `ONLINE` and logging `CHECK-IN`.
- **Lifecycle & TTL rules**:
  - `IN_PROGRESS` with no update for `>= 15` minutes flags the row as **stale** and emits a deduplicated `WARN` log/alert.
  - `IDLE` / `APPROVED` projects transition to `IDLE` after `30` minutes of inactivity.
  - Inactive projects auto-transition to `OFFLINE` after `15` minutes with a closed IDE window or `2` hours of total inactivity, and auto-revive to `ONLINE` when the IDE window re-opens or a new active task arrives.
- **Tray monitor & actions**: Double-click the colored tray icon to toggle the Monitor panel (closing with `X` hides to tray; `Exit` stops the engine cleanly). Includes `Accept Task` (`dak://accept`), `Review Report` (`dak://review`), `Open Report`, `Open Folder`, `Toggle Offline` (persisted in gitignored `bridge\.tray_overrides.json`), `Show Offline`, `Pause Refresh`, and color-coded live event logs (`Clear Log` / `Copy Log`).
- **Headless CLI**:

```powershell
# Single JSON snapshot (no popup)
.\.venv\Scripts\python.exe -m dev_architect_kit.tray_state --once --no-popup

# Streaming NDJSON mode used by BridgeTrayApp.ps1
.\.venv\Scripts\python.exe -m dev_architect_kit.tray_state --stream --interval 2
```

---

## Security & Privacy Guarantees

- **Strict workspace allowlist**: Every repo path is resolved and confined to `ALLOWED_WORKSPACE_ROOTS`; traversal outside root raises `WorkspaceSecurityError` surfaced via `ToolError`.
- **No arbitrary shell execution**: `run_verified_check` allows only fixed presets with `shell=False`; PowerShell popups and window activators pass all text via environment variables and Base64 `-EncodedCommand`.
- **Secret redaction**: Diffs, summaries, test outputs, clipboard packets, and bridge reports automatically redact common API keys, tokens, RTMP URLs, and key-value secrets.
- **No automatic commits/pushes**: `dev-architect-kit` never runs `git commit`, `git push`, or destructive git commands.
- **Clean repository hygiene**: `.env`, `bridge/`, `state/`, `.architect/inbox/`, and `.architect/outbox/` are excluded via `.gitignore`.

## License

[MIT](./LICENSE)
