# dev-architect-kit

Zero-API-key, deterministic, local-only MCP server and Windows System Tray client for zero-copy-paste, closed-loop collaboration between **Gemini Desktop** (Architect / Reviewer) and **Antigravity** (Local Coder / Tester).

- **0 LLM calls, 0 API keys, 0 cloud SDKs** — runtime depends only on `mcp>=1.2.0` and `pydantic>=2.0.0` (compatible with both `mcp 2.x` `MCPServer` and `mcp 1.x` `FastMCP`).
- **Per-repository isolated File Bridge** (`bridge/<repo_slug>/`) with automatic active-project registration and UTF-8 enforcement on Windows.
- **Standalone Windows System Tray App (`DevArchitectBridgeTray.exe`)** — single-file executable, zero console window flash (native Win32 `EnumWindows` + `CREATE_NO_WINDOW`), optional Windows Startup toggle, and optional unattended autopilot with 4 safety rails.

---

## Workflow Architecture

```mermaid
flowchart LR
    GD["Gemini Desktop<br/>(Architect / Reviewer)"] -->|"writes inbox/current_task.md<br/>+ status.json = TASK_READY"| FB["Local File Bridge<br/>bridge/&lt;repo_slug&gt;/"]
    FB -->|"Silent Tray Engine polls status.json"| TRAY["DevArchitectBridgeTray.exe<br/>(System Tray + Monitor UI)"]
    TRAY -->|"One-Click or Auto-Accept<br/>dak://accept?slug=&lt;repo_slug&gt;"| DC["dispatch_click<br/>(HKCU dak:// handler)"]
    DC -->|"Copies /arch-loop 接单<br/>+ foreground window verification"| AG["Antigravity Agent<br/>(/arch-loop)"]
    AG -->|"pull_bridge_task /<br/>run_verified_check / check_guardrails"| REPO["Target Repo<br/>(within ALLOWED_WORKSPACE_ROOTS)"]
    AG -->|"push_bridge_report<br/>(slimmed, redacted diff)"| FB
    FB -->|"READY_FOR_REVIEW<br/>One-Click or Auto-Review"| GD
```

---

## Quick Start (Windows)

### Step 1: Set Up the MCP Server & Local Workspace

Clone or download this repository, then run the setup script to create `.venv`, install dependencies, and run the test suite:

```powershell
cd C:\path\to\dev-architect-kit
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1
```

Edit `.env` in the repository root to whitelist your local workspace root(s) (never commit `.env`):

```ini
ALLOWED_WORKSPACE_ROOTS=C:\path\to\your-workspace
MAX_REVIEW_ROUNDS=3
MAX_DIFF_CHARS=50000
DEV_ARCHITECT_REVIEW_MODE=strict
```

### Step 2: Register MCP Server & `/arch-loop` Skill in Antigravity

Merge `templates/antigravity_mcp_snippet.json` into your global Antigravity `mcp_config.json` (typically `%USERPROFILE%\.gemini\config\mcp_config.json`), replacing the placeholder paths with your real paths:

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
        "DEV_ARCHITECT_REVIEW_MODE": "strict",
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8"
      }
    }
  }
}
```

> **Windows UTF-8 Note**: Keep `PYTHONUTF8=1` and `PYTHONIOENCODING=utf-8` so Chinese characters in logs, diffs, and `pytest` output never fail with `CP936` / `GBK` `UnicodeEncodeError`.

Install the global `/arch-loop` Skill (UTF-8 without BOM):

```powershell
$skillDir = "$env:USERPROFILE\.gemini\config\skills\arch-loop"
New-Item -ItemType Directory -Force $skillDir | Out-Null
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$raw = [System.IO.File]::ReadAllText("C:\path\to\dev-architect-kit\templates\arch-loop.md", [System.Text.Encoding]::UTF8)
$content = $raw -replace '^---(\r?\n)', "---`$1name: arch-loop`$1"
[System.IO.File]::WriteAllText((Join-Path $skillDir "SKILL.md"), $content, $utf8NoBom)
```

Initialize `.architect/` guardrails in any target repository you want to manage:

```powershell
powershell -ExecutionPolicy Bypass -File C:\path\to\dev-architect-kit\scripts\init_repo_architect.ps1 -RepoPath C:\path\to\your-project
```

### Step 3: Launch the Windows System Tray Client

Choose either the **Standalone `.exe`** (recommended) or the **Source Script**:

#### Option A: Standalone `DevArchitectBridgeTray.exe` (Recommended)

1. Download `DevArchitectBridgeTray.exe` from this repository's **GitHub Releases** page, **or** build it locally from source:
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\scripts\build_tray_exe.ps1
   ```
   The single-file executable is generated at `dist\DevArchitectBridgeTray.exe`.
2. Place `DevArchitectBridgeTray.exe` inside your `dev-architect-kit` folder (or its `dist\` subfolder), or pass `--bridge-dir C:\path\to\dev-architect-kit\bridge` / set the `DEV_ARCHITECT_BRIDGE_DIR` environment variable.
3. **Double-click `DevArchitectBridgeTray.exe`** — it starts silently in the Windows System Tray with zero console windows.
4. *(Optional)* Right-click the tray icon and check **`Run at Windows Startup`** to auto-launch on login (writes `HKCU:\Software\Microsoft\Windows\CurrentVersion\Run\DevArchitectBridgeTray`, no admin rights required).
5. *(Optional)* Register the `dak://` protocol handler for Toast click actions (no admin rights required):
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\scripts\register_dak_protocol.ps1
   ```

#### Option B: Run Directly from Source

Double-click `scripts\Start-BridgeTray.bat` (uses `.venv\Scripts\python.exe` + `scripts\BridgeTrayApp.ps1`).

---

## Daily Operation Guide (How to Use)

Once the Tray Monitor is running, double-click the colored tray icon to open the **Bridge Monitor** window (clicking `X` hides it back to the tray; right-click tray icon -> `Exit` stops it completely).

### Mode 1: Manual One-Click Workflow (Default, Safest)

1. **Dispatch from Gemini Desktop**: Finalize your task plan in Gemini Desktop and say `"派单"` / `"下单"`. Gemini writes `bridge/<repo_slug>/inbox/current_task.md` and sets `status.json` to `TASK_READY`.
2. **Accept in Antigravity**: The Tray Monitor highlights the project as `TASK_READY` and shows a Windows Toast notification. Click **「一键接单」** on the Toast, double-click the row, or click **`Accept Task`** in the Monitor.
   - `dispatch_click` copies `/arch-loop 接单 <repo_path>` to your clipboard, brings the unique matching Antigravity IDE window to the foreground, verifies `GetForegroundWindow()`, and sends `Ctrl+V` + `Enter`.
3. **Implement & Submit**: Antigravity runs `pull_bridge_task`, edits code, runs whitelisted tests (`run_verified_check`), verifies `check_guardrails`, and calls `push_bridge_report` (state becomes `READY_FOR_REVIEW`).
4. **Review in Gemini Desktop**: Click **「一键审交卷」** on the Toast, double-click the row, or click **`Review Report`**.
   - `dispatch_click` copies `审核 <repo_name>`, activates the Gemini Desktop window, focuses the chat input, pastes, and sends it.
5. **Approve or Revise**: Gemini audits `outbox/latest_report.md` and sets `status.json` to either:
   - `APPROVED` (task complete — you review and run `git commit` / `git push` manually), or
   - `NEEDS_REVISION` (writes blocking fixes to `inbox/current_task.md` for the next round).

### Mode 2: Unattended Autopilot Workflow (Hands-Free Loops)

All autopilot toggles are **OFF by default**. To let a single locked project run through `TASK_READY -> READY_FOR_REVIEW -> NEEDS_REVISION -> APPROVED` automatically:

1. Open the **Bridge Monitor** window.
2. Select your target project in the **`Lock:`** dropdown (e.g. `dev-architect-kit`).
3. Choose the round limit in the **`Limit:`** dropdown: **`3`** (default), **`6`**, **`10`**, or **`Unlimited`**.
4. Check **`Auto-Accept`** (auto-dispatches `TASK_READY` and `NEEDS_REVISION` to Antigravity) and/or **`Auto-Review`** (auto-dispatches `READY_FOR_REVIEW` to Gemini Desktop).
5. Step back from keyboard/mouse — after **5 seconds of idle time**, the monitor automatically dispatches each state transition.

**Built-in 4 Safety Rails**:
- **5-second Idle Gate**: Checks Win32 `GetLastInputInfo`; never steals focus while you are typing or moving the mouse.
- **Single-Project Lock**: `Auto-Review` only fires for the single project chosen in `Lock:`.
- **Configurable Round Limit & Auto-Reset**: Tracks automatic rounds per `(repo_slug, task_id)` (`Auto: X/Y`, or `Auto: X/inf` when `Unlimited`). Reaching a finite limit automatically disables auto-dispatch, resets the counter to `0` (`Auto: 0/N (PAUSED)`), and alerts you. **Manual clicks** (`Accept Task`, `Review Report`, row double-click, or tray quick actions) are **never blocked** by the round limit and immediately reset the counter to `0` so you can resume a fresh batch of automatic rounds.
- **Fingerprint Deduplication**: Tracks `(slug|task_id|state|updated_at)` so each transition dispatches at most once and historical backlog states are never replayed when you toggle auto-dispatch on.
- **Emergency Brake**: Right-click the tray icon -> **`Pause Auto`** to immediately disable both `Auto-Accept` and `Auto-Review`.

### Offline Issue Reporting (`/arch-loop 上报问题`)

If Antigravity encounters an environment blocker, ambiguous requirement, or MCP outage, run `/arch-loop 上报问题` in Antigravity:
- Writes a structured report to `bridge/<repo_slug>/issues/latest_issue.md` (with optional timestamped history).
- Never overwrites `outbox/latest_report.md` or corrupts an existing `APPROVED` `status.json`.
- Falls back to direct local file write if the `dev-architect-kit` MCP server is unavailable.

---

## Tray Monitor Controls Reference

| Control | Location | Function |
| :-- | :-- | :-- |
| **Safe Review (Copy Only)** | Row 2 | Copies `审核 <repo_name>` to clipboard without auto-pressing `Enter` (useful when multiple Gemini chats are open). Also controllable via `DAK_REVIEW_COPY_ONLY=1`. |
| **Show Offline** | Row 2 | Toggles visibility of `OFFLINE` projects in the table. |
| **Pause Refresh** | Row 2 | Temporarily pauses UI table updates without stopping the background engine. |
| **Auto-Accept / Auto-Review** | Row 3 | Enables unattended dispatch for `TASK_READY`/`NEEDS_REVISION` and `READY_FOR_REVIEW`. Default OFF. |
| **Lock:** | Row 3 | Locks `Auto-Review` to one specific project. |
| **Limit:** | Row 3 | Sets auto-dispatch round cap: `3`, `6`, `10`, or `Unlimited`. |
| **Accept Task / Review Report** | Action Bar | Manual one-click dispatch for the selected row (bypasses auto limit and resets counter to `0`). |
| **Open Report / Open Folder** | Action Bar | Opens `outbox/latest_report.md` or the repository folder in Windows Explorer. |
| **Toggle Offline** | Action Bar | Manually marks a project offline or brings it back online (persisted in gitignored `bridge/.tray_overrides.json`). |
| **Run at Windows Startup** | Tray Menu | Adds/removes `DevArchitectBridgeTray` under `HKCU:\...\Run` (no admin required, default OFF). |
| **Pause Auto** | Tray Menu | Emergency brake that immediately turns off `Auto-Accept` and `Auto-Review`. |

### Lifecycle & Auto Check-In Rules

- **Auto Check-In**: Native Win32 `EnumWindows` detects open Antigravity windows matching known bridge repos or depth 1–2 folders under `ALLOWED_WORKSPACE_ROOTS`, registering them as `ONLINE` with zero subprocess popups.
- **Stale Detection**: `IN_PROGRESS` tasks with no update for `>= 15` minutes are flagged stale with a deduplicated `WARN` log.
- **Idle / Offline TTL**: `IDLE` / `APPROVED` projects transition to `IDLE` after `30` minutes; inactive projects move to `OFFLINE` after `15` minutes with a closed IDE window or `2` hours of total inactivity, and auto-revive when the IDE reopens or a new task arrives.

---

## Review Modes (`review_mode`)

Resolution priority: **explicit `review_mode` argument > existing `status.json["review_mode"]` > `DEV_ARCHITECT_REVIEW_MODE` > `"strict"`**.

| Mode | Behavior on `push_bridge_report` |
| :-- | :-- |
| `strict` (default) | Standard manual review. Sets state to `READY_FOR_REVIEW`. |
| `quick` | Fast-track review tag. Sets state to `READY_FOR_REVIEW` and writes ``- **Review Mode**: `quick` `` to the report. |
| `auto` | Sets state to `APPROVED` **only when** `check_guardrails` passes with `0` violations **and** `test_summary` is non-empty; otherwise falls back to `READY_FOR_REVIEW` with an explanation note. |

---

## 9 MCP Tools Reference

| Tool | Purpose |
| :-- | :-- |
| `collect_project_brief` | Collect tech stack, Git branch/recent commits, 2-level directory tree, and `.architect/guardrails.md`; refreshes `active_project.json`. |
| `collect_clean_diff` | Collect slimmed, secret-redacted `git status`, `git diff`, and untracked code previews (skips binaries, lockfiles, generated/oversized files). |
| `check_guardrails` | Deterministic pre-check: SHA-256 locks, forbidden path patterns, schema/keyword assertions, and added-line secret scanning; refreshes `active_project.json`. |
| `loop_track_round` | Per-repo isolated `plan` / `code` / `review` state machine enforcing the `MAX_REVIEW_ROUNDS` (default `3`) hard circuit breaker. |
| `run_verified_check` | Run strictly whitelisted presets (`git_status`, `pytest`, `dotnet_test`, `dotnet_build`, `mvn_test`, `npm_test`, `npm_build`) with `shell=False` and UTF-8 env. |
| `export_packet_to_clipboard` | Assemble a redacted `plan` or `review` Markdown packet, persist `.architect/outbox/latest_packet.md`, and copy to clipboard. |
| `ingest_plan_from_clipboard` | Read an architect plan from clipboard, redact secrets, and write `.architect/inbox/current_task.md` plus timestamped history. |
| `pull_bridge_task` | Read `bridge/<repo_slug>/inbox/current_task.md` and `status.json`; marks `IN_PROGRESS` and refreshes `active_project.json`. |
| `push_bridge_report` | Run `collect_clean_diff` + `check_guardrails`, redact report/summary/tests, write `outbox/latest_report.md` + history archive, and update state by `review_mode`. |

---

## Advanced CLI & Environment Variables

### Headless CLI & Standalone Watcher

```powershell
# Single JSON snapshot from tray engine (no popup)
.\.venv\Scripts\python.exe -m dev_architect_kit.tray_state --once --no-popup

# Streaming NDJSON mode used by BridgeTrayApp.ps1
.\.venv\Scripts\python.exe -m dev_architect_kit.tray_state --stream --interval 2

# Lightweight Toast-only watcher (without Tray Monitor UI)
powershell -ExecutionPolicy Bypass -File .\scripts\watch_bridge.ps1 -Interval 2 -Background

# Unregister dak:// protocol handler
powershell -ExecutionPolicy Bypass -File .\scripts\register_dak_protocol.ps1 -Unregister
```

### Optional Dispatch Environment Variables

- `DEV_ARCHITECT_BRIDGE_DIR`: Explicit path to the `bridge/` directory (useful when running `DevArchitectBridgeTray.exe` from any folder).
- `DAK_IDE_WINDOW_KEYWORD`: Antigravity IDE window title keyword (default: `Antigravity`).
- `DAK_REVIEW_WINDOW_KEYWORD`: Gemini Desktop window title keyword (default: `Gemini`).
- `DAK_REVIEW_CLICK_X_RATIO` / `DAK_REVIEW_CLICK_OFFSET_Y`: Chat input click coordinates inside Gemini Desktop (defaults: `0.58` / `145`).
- `DAK_REVIEW_FOCUS_KEYS`: Optional `SendKeys` sequence to focus the Gemini chat input instead of clicking.
- `DAK_AUTO_SEND=0`: Disable automatic `Ctrl+V` + `Enter` while keeping clipboard copy and window activation.
- `DAK_REVIEW_COPY_ONLY=1`: Keep `dak://review` in copy-only mode without affecting `dak://accept`.

---

## Troubleshooting

- **Dispatch copies to clipboard instead of auto-sending**: `dispatch_click` requires a **single unique** matching window and verifies `GetForegroundWindow()`. Close duplicate IDE windows for the same repo or minimize conflicting windows, then retry.
- **Chinese characters garbled or `UnicodeEncodeError` in tests**: Confirm `"PYTHONUTF8": "1"` and `"PYTHONIOENCODING": "utf-8"` are set in your `mcp_config.json` and restart Antigravity.
- **Autopilot stopped at `Auto: 0/3 (PAUSED)`**: The round-limit circuit breaker triggered as designed. Click `Accept Task` / `Review Report` manually or raise `Limit:` (`6` / `10` / `Unlimited`) and re-check `Auto-Accept` / `Auto-Review`.
- **Standalone `.exe` cannot find `bridge/`**: Move `DevArchitectBridgeTray.exe` into your `dev-architect-kit` folder (or `dist\`), or launch with `DevArchitectBridgeTray.exe --bridge-dir C:\path\to\dev-architect-kit\bridge`.

---

## Security & Privacy Guarantees

- **Strict workspace allowlist**: Every repo path is resolved and confined to `ALLOWED_WORKSPACE_ROOTS`; traversal outside root raises `WorkspaceSecurityError` surfaced via `ToolError`.
- **No arbitrary shell execution**: `run_verified_check` allows only fixed presets with `shell=False`; PowerShell popups and window activators pass all text via environment variables and Base64 `-EncodedCommand`.
- **Secret redaction**: Diffs, summaries, test outputs, clipboard packets, and bridge reports automatically redact common API keys, tokens, RTMP URLs, and key-value secrets.
- **No automatic commits/pushes**: `dev-architect-kit` never runs `git commit`, `git push`, or destructive git commands.
- **Clean repository hygiene**: `.env`, `bridge/`, `state/`, `dist/`, `build/`, `*.spec`, `.architect/inbox/`, and `.architect/outbox/` are excluded via `.gitignore`.

## License

[MIT](./LICENSE)
