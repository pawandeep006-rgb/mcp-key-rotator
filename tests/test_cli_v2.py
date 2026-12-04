from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import yaml

from mcp_key_rotator.agent_discovery import AgentScan, DiscoveredMcp
from mcp_key_rotator.cli import _guided_setup, _serve, main
from mcp_key_rotator.config import load_config
from mcp_key_rotator.errors import RotatorError
from mcp_key_rotator.installation import detect_package_manager, package_command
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

    def run_main(self, *args: str) -> tuple[int, str, str]:
        stdout = StringIO()
        stderr = StringIO()
        with (
            patch.dict(os.environ, self.environment, clear=True),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = main(["--config", str(self.config), *args])
        return code, stdout.getvalue(), stderr.getvalue()

    def fake_vault(self, initial: dict[str, str] | None = None):
        vault = dict(initial or {})
        return vault, patch.multiple(
            "mcp_key_rotator.setup",
            optional_keyring_secret=unittest.mock.Mock(side_effect=vault.get),
            save_keyring_secret=unittest.mock.Mock(
                side_effect=lambda reference, value: vault.__setitem__(reference, value)
            ),
            delete_keyring_secret=unittest.mock.Mock(
                side_effect=lambda reference, **_: vault.pop(reference, None)
            ),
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

    def test_direct_key_is_stored_in_vault_without_environment_variable(self) -> None:
        self.assertEqual(self.setup().returncode, 0)
        secret = "direct-fake-secret"
        vault, mocked_vault = self.fake_vault()
        with (
            mocked_vault,
            patch("mcp_key_rotator.config.keyring_secret", side_effect=vault.__getitem__),
        ):
            code, stdout, stderr = self.run_main("keys", "add", "openrouter", secret)
            self.assertEqual(code, 0, stderr)
            self.assertNotIn(secret, stdout + stderr)
            self.assertEqual(vault, {"openrouter/key-2": secret})

            raw = self.config.read_text(encoding="utf-8")
            self.assertNotIn(secret, raw)
            added = yaml.safe_load(raw)["providers"]["openrouter"]["keys"][1]
            self.assertEqual(added, {"name": "key-2", "keyring": "openrouter/key-2"})

            environment = dict(self.environment)
            loaded = load_config(self.config, environment)
            key = loaded.providers["openrouter"].keys[1]
            self.assertEqual(key.value, secret)
            self.assertEqual(key.source, "keyring")
            self.assertNotIn("openrouter/key-2", environment)
            self.assertEqual(len(KeyRegistry(loaded).views("openrouter")), 2)

    def test_key_add_supports_hidden_custom_env_and_explicit_vault_sources(self) -> None:
        self.assertEqual(self.setup().returncode, 0)
        vault, mocked_vault = self.fake_vault()
        with (
            mocked_vault,
            patch("mcp_key_rotator.config.keyring_secret", side_effect=vault.__getitem__),
            patch(
                "mcp_key_rotator.cli.getpass.getpass",
                side_effect=["hidden-secret", "vault-secret"],
            ),
        ):
            code, stdout, stderr = self.run_main("keys", "add", "openrouter", "--name", "work")
            self.assertEqual(code, 0, stderr)
            self.assertNotIn("hidden-secret", stdout + stderr)
            self.assertEqual(vault["openrouter/work"], "hidden-secret")

            code, _, stderr = self.run_main(
                "keys", "add", "openrouter", "--env", "OPENROUTER_KEY_1"
            )
            self.assertEqual(code, 0, stderr)
            code, _, stderr = self.run_main(
                "keys", "add", "openrouter", "--keyring", "openrouter/explicit"
            )
            self.assertEqual(code, 0, stderr)
            self.assertEqual(vault["openrouter/explicit"], "vault-secret")

        keys = yaml.safe_load(self.config.read_text(encoding="utf-8"))["providers"][
            "openrouter"
        ]["keys"]
        self.assertEqual(keys[1], {"name": "work", "keyring": "openrouter/work"})
        self.assertEqual(keys[2], {"name": "key-3", "env": "OPENROUTER_KEY_1"})
        self.assertEqual(
            keys[3], {"name": "key-4", "keyring": "openrouter/explicit"}
        )

    def test_key_add_rejects_ambiguous_or_empty_values_without_exposure(self) -> None:
        self.assertEqual(self.setup().returncode, 0)
        original = self.config.read_bytes()
        secret = "ambiguous-fake-secret"
        vault, mocked_vault = self.fake_vault()
        with mocked_vault:
            code, stdout, stderr = self.run_main(
                "keys", "add", "openrouter", secret, "--env", "OPENROUTER_KEY_1"
            )
            self.assertEqual(code, 2)
            self.assertIn("cannot be combined", stderr)
            self.assertNotIn(secret, stdout + stderr)
            code, stdout, stderr = self.run_main("keys", "add", "openrouter", "")
            self.assertEqual(code, 2)
            self.assertIn("non-empty", stderr)
            self.assertNotIn(secret, stdout + stderr)
        self.assertEqual(self.config.read_bytes(), original)
        self.assertEqual(vault, {})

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

    def test_guided_discovery_prints_manual_commands_without_secrets_or_writes(self) -> None:
        server = DiscoveredMcp(
            client="kimi",
            name="custom-search",
            credential_env="CUSTOM_SEARCH_API_KEY",
            path=self.root / "mcp.json",
            command="npx",
            args=("-y", "custom-search-mcp"),
        )
        scan = AgentScan("kimi", True, (self.root / "mcp.json",), (server,))
        stdout = StringIO()
        with (
            patch("mcp_key_rotator.tui.run_setup_wizard", return_value={"clients": ["kimi"]}),
            patch("mcp_key_rotator.cli.scan_agents", return_value=(scan,)),
            patch("mcp_key_rotator.setup.save_keyring_secret") as save,
            redirect_stdout(stdout),
        ):
            self.assertEqual(_guided_setup(self.config), 0)
        output = stdout.getvalue()
        self.assertIn("custom-search", output)
        self.assertIn("CUSTOM_SEARCH_API_KEY_1", output)
        self.assertIn("keeps credential values out", output)
        self.assertNotIn("fake-cli-secret", output)
        save.assert_not_called()
        self.assertFalse(self.config.exists())
        self.assertFalse((self.root / ".cursor" / "mcp.json").exists())

    def test_update_and_upgrade_do_not_require_configuration(self) -> None:
        for command in ("update", "upgrade"):
            with self.subTest(command=command), patch(
                "mcp_key_rotator.cli.run_package_command"
            ) as update:
                code, _, stderr = self.run_main(command)
                self.assertEqual(code, 0, stderr)
                update.assert_called_once_with("update")

    def test_package_commands_match_the_active_installer(self) -> None:
        with patch("mcp_key_rotator.installation.shutil.which", return_value="uv"):
            self.assertEqual(
                package_command("update", "uv"),
                ["uv", "tool", "upgrade", "mcp-key-rotator"],
            )
            self.assertEqual(
                package_command("uninstall", "uv"),
                ["uv", "tool", "uninstall", "mcp-key-rotator"],
            )
        with patch("mcp_key_rotator.installation.shutil.which", return_value="pipx"):
            self.assertEqual(
                package_command("update", "pipx"),
                ["pipx", "upgrade", "mcp-key-rotator"],
            )
            self.assertEqual(
                package_command("uninstall", "pipx"),
                ["pipx", "uninstall", "mcp-key-rotator"],
            )
        self.assertEqual(
            package_command("update", "pip"),
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--upgrade",
                "mcp-key-rotator",
            ],
        )
        self.assertEqual(
            package_command("uninstall", "pip"),
            [sys.executable, "-m", "pip", "uninstall", "--yes", "mcp-key-rotator"],
        )

    def test_package_manager_detection_uses_the_running_environment(self) -> None:
        self.assertEqual(
            detect_package_manager(Path("/home/user/.local/share/uv/tools/mcp-key-rotator")),
            "uv",
        )
        self.assertEqual(
            detect_package_manager(Path("/home/user/.local/pipx/venvs/mcp-key-rotator")),
            "pipx",
        )
        self.assertEqual(detect_package_manager(Path("/opt/project/.venv")), "pip")
        custom_uv = self.root / "custom-tools"
        with patch.dict(os.environ, {"UV_TOOL_DIR": str(custom_uv), "PIPX_HOME": ""}):
            self.assertEqual(
                detect_package_manager(custom_uv / "mcp-key-rotator"),
                "uv",
            )
        custom_pipx = self.root / "custom-pipx"
        with patch.dict(os.environ, {"PIPX_HOME": str(custom_pipx), "UV_TOOL_DIR": ""}):
            self.assertEqual(
                detect_package_manager(custom_pipx / "venvs" / "mcp-key-rotator"),
                "pipx",
            )

    def test_uninstall_requires_confirmation_in_noninteractive_mode(self) -> None:
        with (
            patch("mcp_key_rotator.cli.sys.stdin.isatty", return_value=False),
            patch("mcp_key_rotator.cli.run_package_command") as uninstall,
        ):
            code, _, stderr = self.run_main("uninstall")
        self.assertEqual(code, 2)
        self.assertIn("requires --yes", stderr)
        uninstall.assert_not_called()

    def test_uninstall_can_be_cancelled_at_interactive_confirmation(self) -> None:
        with (
            patch("mcp_key_rotator.cli.sys.stdin.isatty", return_value=True),
            patch("builtins.input", return_value="n"),
            patch("mcp_key_rotator.cli.run_package_command") as uninstall,
        ):
            code, stdout, stderr = self.run_main("uninstall")
        self.assertEqual(code, 0, stderr)
        self.assertIn("cancelled", stdout)
        uninstall.assert_not_called()

    def test_uninstall_removes_requested_data_credentials_and_package(self) -> None:
        self.config.write_text(
            yaml.safe_dump(
                {
                    "version": 2,
                    "providers": {
                        "openrouter": {"keys": [{"keyring": "openrouter/key-1"}]}
                    },
                }
            ),
            encoding="utf-8",
        )
        state = Path(self.environment["MKR_STATE_PATH"])
        for path in (state, Path(f"{state}-wal"), Path(f"{state}-shm")):
            path.write_bytes(b"test")
        with (
            patch("mcp_key_rotator.cli.remove_client") as remove,
            patch("mcp_key_rotator.cli.delete_keyring_secret") as delete,
            patch("mcp_key_rotator.cli.run_package_command") as uninstall,
        ):
            code, _, stderr = self.run_main(
                "uninstall", "--yes", "--data", "--credentials"
            )
        self.assertEqual(code, 0, stderr)
        remove.assert_any_call("opencode", "rotated-openrouter", dry_run=False)
        delete.assert_called_once_with("openrouter/key-1")
        uninstall.assert_called_once_with("uninstall")
        for path in (self.config, state, Path(f"{state}-wal"), Path(f"{state}-shm")):
            self.assertFalse(path.exists())

    def test_uninstall_can_keep_the_package_installed(self) -> None:
        with patch("mcp_key_rotator.cli.run_package_command") as uninstall:
            code, stdout, stderr = self.run_main("uninstall", "--yes", "--keep-package")
        self.assertEqual(code, 0, stderr)
        self.assertIn("package files were kept", stdout)
        uninstall.assert_not_called()

    def test_no_command_in_non_tty_prints_help_instead_of_waiting(self) -> None:
        result = self.run_cli()
        self.assertEqual(result.returncode, 0)
        self.assertIn("guided", result.stdout.lower())


if __name__ == "__main__":
    unittest.main()
