from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from mcp_key_rotator.cli import _guided_setup, _serve
from mcp_key_rotator.config import load_config
from mcp_key_rotator.errors import RotatorError
from mcp_key_rotator.registry import KeyRegistry


class CliV2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.config = self.root / "config.yaml"
        self.environment = dict(
            os.environ,
            PYTHONPATH=str(Path(__file__).parents[1] / "src"),
            HOME=str(self.root),
            USERPROFILE=str(self.root),
            XDG_CONFIG_HOME=str(self.root / ".config"),
            OPENROUTER_KEY_1="fake-cli-secret",
            MKR_STATE_PATH=str(self.root / "state.db"),
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def run_cli(
        self, *args: str, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "mcp_key_rotator", "--config", str(self.config), *args],
            env=env or self.environment,
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )

    def setup(self) -> subprocess.CompletedProcess[str]:
        return self.run_cli(
            "setup",
            "--agent",
            "--apply",
            "--json",
            "--provider",
            "openrouter",
            "--client",
            "cursor",
            "--key-env",
            "OPENROUTER_KEY_1",
            "--server-command",
            sys.executable,
            "--server-arg",
            "server.py",
        )

    def test_agent_setup_is_idempotent_secret_free_and_doctor_is_offline(self) -> None:
        first = self.setup()
        self.assertEqual(first.returncode, 0, first.stderr)
        report = json.loads(first.stdout)
        self.assertEqual(report["outcome"], "success")
        self.assertNotIn("fake-cli-secret", first.stdout + first.stderr)
        self.assertFalse(report["clients"][0]["dry_run"])
        client = self.root / ".cursor" / "mcp.json"
        entry = json.loads(client.read_text())["mcpServers"]["rotated-openrouter"]
        self.assertNotIn("env", entry)

        second = self.setup()
        second_report = json.loads(second.stdout)
        self.assertFalse(second_report["config_changed"])
        self.assertTrue(all(not item["changed"] for item in second_report["clients"]))
        detected = json.loads(self.run_cli("clients", "detect", "--json").stdout)
        cursor_status = next(item for item in detected["clients"] if item["client"] == "cursor")
        self.assertTrue(cursor_status["configured"])

        doctor = self.run_cli("doctor", "--json")
        self.assertEqual(doctor.returncode, 0, doctor.stdout + doctor.stderr)
        diagnostic = json.loads(doctor.stdout)
        self.assertFalse(diagnostic["network_checks"])
        self.assertEqual(diagnostic["outcome"], "success")

    def test_agent_missing_input_is_structured_and_non_mutating(self) -> None:
        environment = dict(self.environment)
        environment.pop("OPENROUTER_KEY_1")
        result = self.run_cli("setup", "--agent", "--json", env=environment)
        self.assertEqual(result.returncode, 3)
        self.assertEqual(json.loads(result.stdout)["outcome"], "needs_input")
        self.assertFalse(self.config.exists())

    def test_config_show_redacts_literal_server_environment(self) -> None:
        self.assertEqual(self.setup().returncode, 0)
        document = yaml.safe_load(self.config.read_text())
        document["providers"]["openrouter"]["server"]["env"] = {
            "PUBLIC_REGION": "not-a-secret-but-private"
        }
        document["providers"]["openrouter"]["server"]["args"] = [
            "--api-key",
            "argument-secret",
        ]
        document["providers"]["openrouter"]["server"]["url"] = (
            "https://example.test/mcp?api_key=url-secret"
        )
        self.config.write_text(yaml.safe_dump(document), encoding="utf-8")
        result = self.run_cli("config", "show")
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("not-a-secret-but-private", result.stdout)
        self.assertNotIn("argument-secret", result.stdout)
        self.assertNotIn("url-secret", result.stdout)
        self.assertIn("<redacted>", result.stdout)

    def test_config_show_redacts_legacy_values_and_malformed_env_references(self) -> None:
        self.config.write_text(
            "providers:\n"
            "  legacy:\n"
            "    keys:\n"
            "      - name: literal\n"
            "        value: fake-legacy-credential\n"
            "      - name: malformed\n"
            "        env: fake-malformed-env-credential\n"
            "      - name: reference\n"
            "        env: OPENROUTER_KEY_1\n",
            encoding="utf-8",
        )
        result = self.run_cli("config", "show")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("fake-legacy-credential", result.stdout)
        self.assertNotIn("fake-malformed-env-credential", result.stdout)
        self.assertIn("env: OPENROUTER_KEY_1", result.stdout)
        self.assertEqual(result.stdout.count("value: <redacted>"), 1)
        self.assertEqual(result.stdout.count("env: <redacted>"), 1)

    def test_key_disable_enable_and_generic_client_output(self) -> None:
        self.assertEqual(self.setup().returncode, 0)
        disabled = self.run_cli("keys", "disable", "openrouter", "key-1")
        self.assertEqual(disabled.returncode, 0)
        status = json.loads(self.run_cli("status", "--json").stdout)
        self.assertEqual(status["providers"][0]["keys"][0]["status"], "disabled")
        enabled = self.run_cli("keys", "enable", "openrouter", "key-1")
        self.assertEqual(enabled.returncode, 0)
        generic = self.run_cli("clients", "generic", "openrouter")
        self.assertEqual(generic.returncode, 0)
        entry = json.loads(generic.stdout)["mcpServers"]["rotated-openrouter"]
        self.assertEqual(entry["command"], "mkr")
        self.assertNotIn("fake-cli-secret", generic.stdout)

    def test_http_listener_requires_loopback_authentication(self) -> None:
        self.assertEqual(self.setup().returncode, 0)
        document = yaml.safe_load(self.config.read_text())
        document["providers"]["openrouter"]["server"] = {"url": "https://example.test/mcp"}
        self.config.write_text(yaml.safe_dump(document), encoding="utf-8")
        result = self.run_cli("serve", "openrouter")
        self.assertEqual(result.returncode, 2)
        self.assertIn("MKR_HTTP_TOKEN", result.stderr)

    def test_http_listener_rejects_legacy_upstream_before_creating_app(self) -> None:
        self.assertEqual(self.setup().returncode, 0)
        document = yaml.safe_load(self.config.read_text())
        document["providers"]["openrouter"]["server"] = {
            "transport": "http-sse",
            "url": "https://example.test/sse",
        }
        self.config.write_text(yaml.safe_dump(document), encoding="utf-8")
        registry = KeyRegistry(load_config(self.config, self.environment))
        arguments = argparse.Namespace(
            host="127.0.0.1",
            port=8765,
            auth_env="MKR_HTTP_TOKEN",
            path="/mcp",
        )
        with (
            patch.dict(os.environ, {"MKR_HTTP_TOKEN": "fake-listener-token"}),
            patch("mcp_key_rotator.http_proxy.create_http_proxy_app") as create_app,
            self.assertRaisesRegex(RotatorError, "streamable-http.*mkr run"),
        ):
            _serve("openrouter", registry, arguments)
        create_app.assert_not_called()

    def test_guided_cancellation_does_not_write_staged_vault_secrets(self) -> None:
        choices = {
            "provider": "openrouter",
            "clients": ["cursor"],
            "env_vars": {
                "credential": "OPENROUTER_API_KEY",
                "keys": ["OPENROUTER_KEY_1"],
            },
            "use_keyring": True,
        }
        with (
            patch("mcp_key_rotator.tui.run_setup_wizard", return_value=choices),
            patch("mcp_key_rotator.setup.save_keyring_secret") as save,
            patch("builtins.input", side_effect=[f"{sys.executable} server.py", "n"]),
            patch.dict(os.environ, self.environment, clear=True),
        ):
            self.assertEqual(_guided_setup(self.config), 0)
        save.assert_not_called()
        self.assertFalse(self.config.exists())
        self.assertFalse((self.root / ".cursor" / "mcp.json").exists())

    def test_no_command_in_non_tty_prints_help_instead_of_waiting(self) -> None:
        result = self.run_cli()
        self.assertEqual(result.returncode, 0)
        self.assertIn("guided", result.stdout.lower())


if __name__ == "__main__":
    unittest.main()
