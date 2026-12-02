from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from mcp_key_rotator.config import load_config
from mcp_key_rotator.errors import ConfigError
from mcp_key_rotator.models import ServerConfig
from mcp_key_rotator.security import SecretRedactor, child_environment


class ConfigTests(unittest.TestCase):
    def write(self, directory: str, data: dict) -> Path:
        path = Path(directory) / "config.yaml"
        path.write_text(yaml.safe_dump(data), encoding="utf-8")
        return path

    def valid(self) -> dict:
        return {
            "version": 2,
            "providers": {
                "demo": {
                    "credential_env": "DEMO_API_KEY",
                    "keys": [{"name": "one", "env": "DEMO_KEY_1"}],
                    "server": {"command": "python", "args": ["server.py"]},
                }
            },
        }

    def environment(self, directory: str) -> dict[str, str]:
        return {"DEMO_KEY_1": "secret", "MKR_STATE_PATH": str(Path(directory) / "state.db")}

    def test_environment_key_and_state_override(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self.write(directory, self.valid())
            config = load_config(path, self.environment(directory))
            self.assertEqual(config.providers["demo"].keys[0].value, "secret")
            self.assertEqual(config.settings.state_path, (Path(directory) / "state.db").resolve())

    def test_string_key_and_generated_name(self) -> None:
        data = self.valid()
        data["providers"]["demo"]["keys"] = ["DEMO_KEY_1"]
        with tempfile.TemporaryDirectory() as directory:
            config = load_config(self.write(directory, data), self.environment(directory))
            key = config.providers["demo"].keys[0]
            self.assertEqual(key.name, "key-1")
            self.assertEqual(key.env_name, "DEMO_KEY_1")

    def test_keyring_reference(self) -> None:
        data = self.valid()
        data["providers"]["demo"]["keys"] = [{"keyring": "demo/main"}]
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("keyring.get_password", return_value="vault-secret"),
        ):
            config = load_config(self.write(directory, data), self.environment(directory))
            key = config.providers["demo"].keys[0]
            self.assertEqual(key.value, "vault-secret")
            self.assertEqual(key.source, "keyring")

    def test_legacy_value_reference_is_rejected(self) -> None:
        data = self.valid()
        data["providers"]["demo"]["keys"] = [{"name": "one", "value": "${DEMO_KEY_1}"}]
        with (
            tempfile.TemporaryDirectory() as directory,
            self.assertRaisesRegex(ConfigError, "unknown"),
        ):
            load_config(self.write(directory, data), self.environment(directory))

    def test_literal_secret_is_rejected_without_echoing_it(self) -> None:
        data = self.valid()
        data["providers"]["demo"]["keys"] = [{"name": "one", "value": "do-not-leak"}]
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ConfigError) as raised:
                load_config(self.write(directory, data), {})
            self.assertNotIn("do-not-leak", str(raised.exception))

    def test_missing_environment_is_clear(self) -> None:
        with (
            tempfile.TemporaryDirectory() as directory,
            self.assertRaisesRegex(ConfigError, "DEMO_KEY_1"),
        ):
            load_config(self.write(directory, self.valid()), {})

    def test_legacy_configuration_has_actionable_error(self) -> None:
        data = self.valid()
        del data["version"]
        with (
            tempfile.TemporaryDirectory() as directory,
            self.assertRaisesRegex(ConfigError, "mkr setup"),
        ):
            load_config(self.write(directory, data), self.environment(directory))

    def test_invalid_regex_is_rejected(self) -> None:
        data = self.valid()
        data["providers"]["demo"]["quota"] = {"patterns": {"rate_limited": ["["]}}
        with tempfile.TemporaryDirectory() as directory, self.assertRaises(ConfigError):
            load_config(self.write(directory, data), self.environment(directory))

    def test_builtin_adapter_and_credential_are_inferred(self) -> None:
        data = {
            "version": 2,
            "providers": {"github": {"keys": ["DEMO_KEY_1"], "server": {"command": "github"}}},
        }
        with tempfile.TemporaryDirectory() as directory:
            config = load_config(self.write(directory, data), self.environment(directory))
            provider = config.providers["github"]
            self.assertEqual(provider.adapter, "github")
            self.assertEqual(provider.credential_env, "GITHUB_PERSONAL_ACCESS_TOKEN")

    def test_http_server_validation(self) -> None:
        data = self.valid()
        data["providers"]["demo"]["server"] = {"url": "https://example.test/mcp"}
        with tempfile.TemporaryDirectory() as directory:
            config = load_config(self.write(directory, data), self.environment(directory))
            server = config.providers["demo"].server
            self.assertEqual(server.transport, "streamable-http")
            self.assertEqual(server.url, "https://example.test/mcp")

    def test_redactor_and_minimal_child_environment(self) -> None:
        server = ServerConfig(command="child", env={"PUBLIC": "yes"})
        environment = child_environment(
            server,
            "SELECTED",
            "selected-secret",
            {"PATH": "/bin", "OTHER_KEY": "other-secret"},
        )
        self.assertEqual(environment["SELECTED"], "selected-secret")
        self.assertNotIn("OTHER_KEY", environment)
        redactor = SecretRedactor(["selected-secret", "other-secret"])
        self.assertEqual(
            redactor.redact("selected-secret and other-secret"),
            "[REDACTED] and [REDACTED]",
        )
        self.assertNotIn("secret-token", redactor.redact("Authorization: Bearer secret-token"))


if __name__ == "__main__":
    unittest.main()
