"""Dual-mode PyInstaller entrypoint for standalone DevArchitectBridgeTray.exe."""

from __future__ import annotations

import argparse
import ctypes
import os
import platform
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from dev_architect_kit.dispatch_click import main as dispatch_click_main
from dev_architect_kit.tray_state import main as tray_state_main

SUBCOMMAND_TRAY_STATE = "--run-tray-state"
SUBCOMMAND_DISPATCH_CLICK = "--run-dispatch-click"


def resolve_runtime_root() -> Path:
    """Resolve the resource root directory (PyInstaller _MEIPASS when frozen, repo root otherwise)."""
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            return Path(meipass).resolve()
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def resolve_bundled_script(relative_path: str = "scripts/BridgeTrayApp.ps1") -> Path:
    """Locate a bundled PowerShell script relative to the runtime resource root."""
    return resolve_runtime_root() / relative_path


def resolve_bridge_dir(
    explicit_bridge_dir: str = "",
    *,
    env: Mapping[str, str] | None = None,
    executable_path: Path | None = None,
    is_frozen: bool | None = None,
) -> Path:
    """Resolve the default bridge directory using the 5-level standalone priority order."""
    if explicit_bridge_dir.strip():
        return Path(explicit_bridge_dir.strip()).expanduser().resolve()

    active_env = os.environ if env is None else env
    env_bridge = str(active_env.get("DEV_ARCHITECT_BRIDGE_DIR", "")).strip()
    if env_bridge:
        return Path(env_bridge).expanduser().resolve()

    frozen = bool(getattr(sys, "frozen", False)) if is_frozen is None else is_frozen
    if executable_path is not None:
        exe_dir = Path(executable_path).expanduser().resolve().parent
    elif frozen:
        exe_dir = Path(sys.executable).resolve().parent
    else:
        exe_dir = resolve_runtime_root()

    local_bridge = exe_dir / "bridge"
    if local_bridge.is_dir():
        return local_bridge.resolve()

    parent_bridge = exe_dir.parent / "bridge"
    if parent_bridge.is_dir():
        return parent_bridge.resolve()

    return local_bridge.resolve()


def build_launcher_command(
    ps1_path: Path,
    bridge_dir: Path,
    *,
    interval: float | None = None,
    no_popup: bool = False,
    executable_path: Path | None = None,
) -> list[str]:
    """Construct the PowerShell command used to run BridgeTrayApp.ps1 in standalone mode."""
    engine_exe = (
        Path(executable_path).expanduser().resolve()
        if executable_path is not None
        else Path(sys.executable).resolve()
    )
    cmd = [
        "powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-WindowStyle",
        "Hidden",
        "-File",
        str(ps1_path),
        "-EngineExe",
        str(engine_exe),
        "-BridgeDir",
        str(bridge_dir),
    ]
    if interval is not None:
        cmd.extend(["-Interval", str(interval)])
    if no_popup:
        cmd.append("-NoPopup")
    return cmd


def _show_error_dialog(message: str) -> None:
    if platform.system() == "Windows":
        try:
            ctypes.windll.user32.MessageBoxW(0, message, "dev-architect-kit", 0x10)
            return
        except OSError:
            pass
    if sys.stderr is not None:
        print(f"[ERROR] {message}", file=sys.stderr, flush=True)


def _launch_gui(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Launch the standalone dev-architect-kit Windows System Tray client."
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=None,
        help="Optional polling interval in seconds passed to BridgeTrayApp.ps1.",
    )
    parser.add_argument(
        "--bridge-dir",
        default="",
        help="Optional override for bridge root directory.",
    )
    parser.add_argument(
        "--no-popup",
        action="store_true",
        help="Disable Windows Toast popups in the tray engine.",
    )
    args = parser.parse_args(list(argv))

    ps1_path = resolve_bundled_script("scripts/BridgeTrayApp.ps1")
    if not ps1_path.is_file():
        _show_error_dialog(f"Bundled script not found: {ps1_path}")
        return 1

    bridge_dir = resolve_bridge_dir(args.bridge_dir)
    cmd = build_launcher_command(
        ps1_path,
        bridge_dir,
        interval=args.interval,
        no_popup=args.no_popup,
    )
    sub_env = dict(os.environ)
    sub_env["PYTHONUTF8"] = "1"
    sub_env["PYTHONIOENCODING"] = "utf-8"
    sub_env["DEV_ARCHITECT_BRIDGE_DIR"] = str(bridge_dir)
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    # NOTE: 阻塞等待 PowerShell UI 进程退出，避免 PyInstaller 提前清理 _MEIPASS 临时目录
    try:
        proc = subprocess.run(
            cmd,
            env=sub_env,
            creationflags=creationflags,
            shell=False,
        )
        return int(proc.returncode)
    except OSError as exc:
        _show_error_dialog(f"Failed to launch BridgeTrayApp.ps1: {exc}")
        return 1


def main(argv: Sequence[str] | None = None) -> int:
    """Dispatch to tray_state, dispatch_click, or the bundled WinForms tray launcher."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in {SUBCOMMAND_TRAY_STATE, SUBCOMMAND_DISPATCH_CLICK}:
        sub_args = args[1:]
        has_bridge_arg = any(
            tok == "--bridge-dir" or tok.startswith("--bridge-dir=")
            for tok in sub_args
        )
        # NOTE: 冻结态若未显式传入 --bridge-dir 或环境变量，提前注入解析后的真实 bridge 目录，避免回退至 _MEIPASS
        if not has_bridge_arg and not os.environ.get("DEV_ARCHITECT_BRIDGE_DIR", "").strip():
            os.environ["DEV_ARCHITECT_BRIDGE_DIR"] = str(resolve_bridge_dir())
        if args[0] == SUBCOMMAND_TRAY_STATE:
            return int(tray_state_main(sub_args))
        return int(dispatch_click_main(sub_args))
    return _launch_gui(args)


if __name__ == "__main__":
    raise SystemExit(main())
