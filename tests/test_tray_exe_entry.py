"""Unit tests for the standalone PyInstaller tray entrypoint (tray_exe_entry.py)."""

from __future__ import annotations

import subprocess
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from dev_architect_kit.tray_exe_entry import (
    SUBCOMMAND_DISPATCH_CLICK,
    SUBCOMMAND_TRAY_STATE,
    build_launcher_command,
    main,
    resolve_bridge_dir,
)


class TestTrayExeEntry(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_subcommand_routing_to_tray_state_and_dispatch_click(self) -> None:
        with mock.patch("dev_architect_kit.tray_exe_entry.tray_state_main", return_value=7) as m_tray:
            code = main([SUBCOMMAND_TRAY_STATE, "--once", "--no-popup"])
        self.assertEqual(code, 7)
        m_tray.assert_called_once_with(["--once", "--no-popup"])

        with mock.patch(
            "dev_architect_kit.tray_exe_entry.dispatch_click_main",
            return_value=3,
        ) as m_disp:
            code = main([SUBCOMMAND_DISPATCH_CLICK, "dak://accept?slug=demo-1234", "--copy-only"])
        self.assertEqual(code, 3)
        m_disp.assert_called_once_with(["dak://accept?slug=demo-1234", "--copy-only"])

    def test_resolve_bridge_dir_priority_order(self) -> None:
        repo_root = self.root / "repo"
        dist_dir = repo_root / "dist"
        dist_dir.mkdir(parents=True)
        exe_path = dist_dir / "DevArchitectBridgeTray.exe"
        exe_path.write_bytes(b"")

        explicit_dir = self.root / "explicit_bridge"
        env_dir = self.root / "env_bridge"
        local_bridge = dist_dir / "bridge"
        parent_bridge = repo_root / "bridge"

        # 5. Fallback <exe_dir>\bridge when none exist
        self.assertEqual(
            resolve_bridge_dir("", env={}, executable_path=exe_path, is_frozen=True),
            local_bridge.resolve(),
        )

        # 4. <exe_parent>\bridge when only parent exists
        parent_bridge.mkdir()
        self.assertEqual(
            resolve_bridge_dir("", env={}, executable_path=exe_path, is_frozen=True),
            parent_bridge.resolve(),
        )

        # 3. <exe_dir>\bridge takes precedence over <exe_parent>\bridge
        local_bridge.mkdir()
        self.assertEqual(
            resolve_bridge_dir("", env={}, executable_path=exe_path, is_frozen=True),
            local_bridge.resolve(),
        )

        # 2. DEV_ARCHITECT_BRIDGE_DIR overrides filesystem detection
        self.assertEqual(
            resolve_bridge_dir(
                "",
                env={"DEV_ARCHITECT_BRIDGE_DIR": str(env_dir)},
                executable_path=exe_path,
                is_frozen=True,
            ),
            env_dir.resolve(),
        )

        # 1. Explicit CLI arg overrides env var
        self.assertEqual(
            resolve_bridge_dir(
                str(explicit_dir),
                env={"DEV_ARCHITECT_BRIDGE_DIR": str(env_dir)},
                executable_path=exe_path,
                is_frozen=True,
            ),
            explicit_dir.resolve(),
        )

    def test_build_launcher_command_and_default_launch(self) -> None:
        ps1 = self.root / "scripts" / "BridgeTrayApp.ps1"
        ps1.parent.mkdir(parents=True)
        ps1.write_text("# stub\n", encoding="utf-8")
        bridge = self.root / "bridge"
        exe = self.root / "dist" / "DevArchitectBridgeTray.exe"
        py = self.root / ".venv" / "Scripts" / "python.exe"

        frozen_cmd = build_launcher_command(
            ps1,
            bridge,
            interval=3.5,
            no_popup=True,
            executable_path=exe,
        )
        self.assertEqual(frozen_cmd[0], "powershell.exe")
        self.assertIn("-EngineExe", frozen_cmd)
        self.assertEqual(frozen_cmd[frozen_cmd.index("-EngineExe") + 1], str(exe.resolve()))
        self.assertEqual(frozen_cmd[frozen_cmd.index("-BridgeDir") + 1], str(bridge))
        self.assertEqual(frozen_cmd[frozen_cmd.index("-Interval") + 1], "3.5")
        self.assertIn("-NoPopup", frozen_cmd)

        unfrozen_cmd = build_launcher_command(
            ps1,
            bridge,
            executable_path=py,
        )
        self.assertEqual(unfrozen_cmd[unfrozen_cmd.index("-EngineExe") + 1], str(py.resolve()))
        self.assertNotIn("-Interval", unfrozen_cmd)
        self.assertNotIn("-NoPopup", unfrozen_cmd)

        captured: dict[str, object] = {}

        def _fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return types.SimpleNamespace(returncode=0)

        with mock.patch("dev_architect_kit.tray_exe_entry.resolve_bundled_script", return_value=ps1):
            with mock.patch("dev_architect_kit.tray_exe_entry.subprocess.run", side_effect=_fake_run):
                exit_code = main(["--bridge-dir", str(bridge), "--no-popup"])

        self.assertEqual(exit_code, 0)
        kw = captured["kwargs"]
        assert isinstance(kw, dict)
        self.assertFalse(kw["shell"])
        self.assertEqual(kw["env"]["PYTHONUTF8"], "1")
        self.assertEqual(kw["env"]["PYTHONIOENCODING"], "utf-8")
        self.assertEqual(kw["env"]["DEV_ARCHITECT_BRIDGE_DIR"], str(bridge.resolve()))
        expected_flag = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.assertEqual(kw["creationflags"], expected_flag)

    def test_subcommands_inject_default_bridge_dir_when_omitted(self) -> None:
        fallback_bridge = self.root / "resolved_bridge"
        captured_env: dict[str, str] = {}

        def _capture_tray(_args):
            captured_env["tray"] = __import__("os").environ.get("DEV_ARCHITECT_BRIDGE_DIR", "")
            return 0

        def _capture_dispatch(_args):
            captured_env["dispatch"] = __import__("os").environ.get("DEV_ARCHITECT_BRIDGE_DIR", "")
            return 0

        with mock.patch.dict("os.environ", {}, clear=True):
            with mock.patch(
                "dev_architect_kit.tray_exe_entry.resolve_bridge_dir",
                return_value=fallback_bridge,
            ):
                with mock.patch(
                    "dev_architect_kit.tray_exe_entry.tray_state_main",
                    side_effect=_capture_tray,
                ):
                    self.assertEqual(main([SUBCOMMAND_TRAY_STATE, "--once"]), 0)

        with mock.patch.dict("os.environ", {}, clear=True):
            with mock.patch(
                "dev_architect_kit.tray_exe_entry.resolve_bridge_dir",
                return_value=fallback_bridge,
            ):
                with mock.patch(
                    "dev_architect_kit.tray_exe_entry.dispatch_click_main",
                    side_effect=_capture_dispatch,
                ):
                    self.assertEqual(
                        main([SUBCOMMAND_DISPATCH_CLICK, "dak://accept?slug=demo-1234"]),
                        0,
                    )

        self.assertEqual(captured_env["tray"], str(fallback_bridge))
        self.assertEqual(captured_env["dispatch"], str(fallback_bridge))

        # Explicit --bridge-dir must NOT be overwritten by default resolution
        with mock.patch.dict("os.environ", {}, clear=True):
            with mock.patch(
                "dev_architect_kit.tray_exe_entry.resolve_bridge_dir",
                side_effect=AssertionError("Should not resolve default when --bridge-dir is passed"),
            ):
                with mock.patch(
                    "dev_architect_kit.tray_exe_entry.dispatch_click_main",
                    return_value=0,
                ):
                    self.assertEqual(
                        main(
                            [
                                SUBCOMMAND_DISPATCH_CLICK,
                                "dak://accept?slug=demo-1234",
                                "--bridge-dir",
                                str(fallback_bridge),
                            ]
                        ),
                        0,
                    )

    def test_tray_script_has_auto_select_and_lock_sync_logic(self) -> None:
        script_path = Path(__file__).resolve().parents[1] / "scripts" / "BridgeTrayApp.ps1"
        raw = script_path.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        self.assertTrue(all(byte < 128 for byte in raw))
        text = raw.decode("ascii")
        self.assertIn("function Select-ListViewRowBySlug", text)
        self.assertIn("function Select-DefaultListViewRow", text)
        self.assertIn("$script:cmbLockProject.Add_SelectedIndexChanged", text)
        self.assertIn("Select-ListViewRowBySlug -Slug $effectiveSlug", text)
        self.assertIn("([string]$proj.bridge_state).Trim().ToUpperInvariant()", text)
        self.assertIn("$script:listView.SelectedItems.Count -eq 0", text)
        self.assertIn("$target.Focused = $true", text)

    def test_tray_script_has_settings_persistence_and_per_project_limit(self) -> None:
        script_path = Path(__file__).resolve().parents[1] / "scripts" / "BridgeTrayApp.ps1"
        raw = script_path.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        self.assertTrue(all(byte < 128 for byte in raw))
        text = raw.decode("ascii")
        for token in (
            ".tray_settings.json",
            "function Load-TraySettings",
            "function Save-TraySettings",
            "per_project_limits",
            "function Get-ProjectLimitString",
            "function Sync-LimitControlsForSlug",
            "Get-AutoMaxRounds -Slug",
            "function Get-ActiveLimitSlug",
        ):
            self.assertIn(token, text)

    def test_settings_load_discovers_dotenv_via_bridge_dir_parent(self) -> None:
        from dev_architect_kit.config import Settings

        fake_root = self.root / "portable_kit"
        fake_bridge = fake_root / "bridge"
        fake_bridge.mkdir(parents=True)
        ws_dir = self.root / "my_workspace"
        ws_dir.mkdir()
        (fake_root / ".env").write_text(
            f"ALLOWED_WORKSPACE_ROOTS={ws_dir}\nMAX_REVIEW_ROUNDS=5\n",
            encoding="utf-8",
        )

        missing_pkg_root = self.root / "meipass_empty"
        missing_pkg_root.mkdir()
        with mock.patch("dev_architect_kit.config.PACKAGE_ROOT", missing_pkg_root):
            with mock.patch.dict(
                "os.environ",
                {"DEV_ARCHITECT_BRIDGE_DIR": str(fake_bridge)},
                clear=True,
            ):
                loaded = Settings.load()

        self.assertEqual(loaded.allowed_workspace_roots, [ws_dir.resolve()])
        self.assertEqual(loaded.max_review_rounds, 5)
        self.assertEqual(loaded.bridge_dir, fake_bridge.resolve())

    def test_tray_script_has_auto_follow_ide_mode(self) -> None:
        script_path = Path(__file__).resolve().parents[1] / "scripts" / "BridgeTrayApp.ps1"
        raw = script_path.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        self.assertTrue(all(byte < 128 for byte in raw))
        text = raw.decode("ascii")
        for token in (
            "Auto (Follow IDE)",
            "__AUTO_IDE__",
            "active_ide_slug",
            "function Is-FollowIdeLockMode",
            "function Get-RawLockedSlug",
        ):
            self.assertIn(token, text)

    def test_tray_script_has_auto_accept_retry_and_valid_ps51_ast(self) -> None:
        script_path = Path(__file__).resolve().parents[1] / "scripts" / "BridgeTrayApp.ps1"
        raw = script_path.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        self.assertTrue(all(byte < 128 for byte in raw))
        text = raw.decode("ascii")
        for token in (
            "$script:pendingAutoAccepts",
            "$script:AUTO_ACCEPT_RETRY_SECONDS = 25",
            "function Check-PendingAutoAcceptRetries",
            "Auto-Accept unacked after",
            "please click Accept Task manually",
            "$script:pendingAutoAccepts.Clear()",
            "if ($script:pendingAutoAccepts.ContainsKey($Slug))",
        ):
            self.assertIn(token, text)

        ps_check = (
            f"$t=$null;$e=$null;"
            f"[void][System.Management.Automation.Language.Parser]::ParseFile('{script_path}',[ref]$t,[ref]$e);"
            f"if($e.Count -gt 0){{$e|ForEach-Object{{Write-Error $_.Message}};exit 1}}"
        )
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_check],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)


if __name__ == "__main__":
    unittest.main()
