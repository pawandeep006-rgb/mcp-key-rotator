from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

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
            "settings": {"state_path": "state.db", "timezone": "Asia/Kolkata"},
            "providers": {
                "demo": {
                    "injection": {"env": "DEMO_API_KEY"},
                    "keys": [{"name": "one", "env": "DEMO_KEY_1"}],
                    "server": {"command": "python", "args": ["server.py"]},
                }
            },
        }

    def test_environment_key_and_relative_paths(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self.write(directory, self.valid())
            config = load_config(path, {"DEMO_KEY_1": "secret"})
            self.assertEqual(config.providers["demo"].keys[0].value, "secret")
            self.assertEqual(config.settings.state_path, (Path(directory) / "state.db").resolve())

    def test_value_environment_reference(self) -> None:
        data = self.valid()
        data["providers"]["demo"]["keys"] = [{"name": "one", "value": "${DEMO_KEY_1}"}]
        with tempfile.TemporaryDirectory() as directory:
            config = load_config(self.write(directory, data), {"DEMO_KEY_1": "secret"})
            self.assertEqual(config.providers["demo"].keys[0].env_name, "DEMO_KEY_1")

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

    def test_invalid_regex_is_rejected(self) -> None:
        data = self.valid()
        data["providers"]["demo"]["quota"] = {"patterns": {"rate_limited": ["["]}}
        with tempfile.TemporaryDirectory() as directory, self.assertRaises(ConfigError):
            load_config(self.write(directory, data), {"DEMO_KEY_1": "secret"})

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
