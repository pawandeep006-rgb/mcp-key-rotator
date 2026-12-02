from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from mcp_key_rotator.processes import TreeController
from mcp_key_rotator.telemetry import Telemetry


class TelemetryTests(unittest.TestCase):
    def test_disabled_by_default_and_counters_remain_local(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            telemetry = Telemetry.from_environment()
        self.assertFalse(telemetry.enabled)
        telemetry.emit("session_start", provider="demo")
        self.assertEqual(telemetry.counters["session_start"], 1)

    def test_allowlist_redaction_and_no_arbitrary_bodies(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            telemetry = Telemetry(path, ("fake-secret",))
            telemetry.emit(
                "classification",
                provider="demo",
                key="key-1",
                classification="rate_limited",
                reason="fake-secret",
                body="must-not-be-written",
                headers={"Authorization": "must-not-be-written"},
            )
            record = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(record["reason"], "[REDACTED]")
            self.assertNotIn("body", record)
            self.assertNotIn("headers", record)
            self.assertNotIn("fake-secret", path.read_text(encoding="utf-8"))

    def test_opt_in_environment_requires_a_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            with patch.dict(
                os.environ,
                {"MKR_TELEMETRY": "true", "MKR_LOG_PATH": str(path)},
                clear=True,
            ):
                telemetry = Telemetry.from_environment()
            self.assertTrue(telemetry.enabled)


class ProcessTreeTests(unittest.TestCase):
    def test_disabled_preserves_direct_process_behavior(self) -> None:
        tree = TreeController(False)
        process = Mock()
        self.assertEqual(tree.launch_options(), {})
        tree.terminate(process)
        process.terminate.assert_called_once_with()
        tree.terminate(process, force=True)
        process.kill.assert_called_once_with()

    def test_posix_uses_a_new_session_and_process_group(self) -> None:
        tree = TreeController(True)
        process = Mock(pid=4321)
        with (
            patch("mcp_key_rotator.processes.os.name", "posix"),
            patch("mcp_key_rotator.processes.os.killpg", create=True) as killpg,
            patch("mcp_key_rotator.processes.signal.SIGKILL", 9, create=True),
        ):
            self.assertEqual(tree.launch_options(), {"start_new_session": True})
            tree.terminate(process)
            tree.terminate(process, force=True)
        self.assertEqual(killpg.call_count, 2)
        self.assertEqual(killpg.call_args_list[0].args[0], 4321)

    def test_windows_fallback_uses_absolute_taskkill_with_tree_flag(self) -> None:
        tree = TreeController(True)
        process = Mock(pid=123)
        with (
            patch("mcp_key_rotator.processes.os.name", "nt"),
            patch.dict(os.environ, {"SYSTEMROOT": r"C:\Windows"}, clear=True),
            patch("mcp_key_rotator.processes.subprocess.run") as run,
        ):
            options = tree.launch_options()
            tree.terminate(process, force=True)
        self.assertIn("creationflags", options)
        command = run.call_args.args[0]
        self.assertEqual(command[0], r"C:\Windows\System32\taskkill.exe")
        self.assertIn("/T", command)
        self.assertIn("/F", command)


if __name__ == "__main__":
    unittest.main()
