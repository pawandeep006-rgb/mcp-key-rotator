from __future__ import annotations

import json
import os
import re
import stat
import tempfile
import tomllib
import unittest
from pathlib import Path

import yaml

from mcp_key_rotator.clients import (
    CLIENT_NAMES,
    ClientPlan,
    apply_client,
    config_path,
    detect_client,
    detect_clients,
    generic_config,
    plan_client,
    plan_removal,
    remove_client,
)
from mcp_key_rotator.errors import ConfigError


class ClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.home = Path(self.temporary.name).resolve()

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def write_json(self, path: Path, value: dict) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    def read_json(self, path: Path) -> dict:
        return json.loads(path.read_text(encoding="utf-8"))

    def test_generic_json_output(self) -> None:
        value = generic_config(
            "rotated-demo",
            command="mkr",
            args=["--config", "demo.yaml", "run", "demo"],
            env={"PUBLIC_SETTING": "yes"},
        )
        self.assertEqual(
            value,
            {
                "mcpServers": {
                    "rotated-demo": {
                        "command": "mkr",
                        "args": ["--config", "demo.yaml", "run", "demo"],
                        "env": {"PUBLIC_SETTING": "yes"},
                    }
                }
            },
        )
        self.assertFalse(any(self.home.iterdir()))

    def test_json_clients_create_expected_shapes_and_preserve_settings(self) -> None:
        expected = {
            "claude-code": (".claude.json", "stdio"),
            "claude-desktop": (".config/Claude/claude_desktop_config.json", None),
            "copilot": (".copilot/mcp-config.json", None),
            "cursor": (".cursor/mcp.json", "stdio"),
            "gemini": (".gemini/settings.json", None),
            "kimi": (".kimi-code/mcp.json", None),
        }
        for client, (relative, server_type) in expected.items():
            with self.subTest(client=client), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                path = root / relative
                self.write_json(
                    path,
                    {
                        "unrelated": {"keep": True},
                        "mcpServers": {"other": {"command": "other"}},
                    },
                )
                plan = plan_client(
                    client,
                    "rotated",
                    command="mkr",
                    args=["run", "demo"],
                    root=root,
                    platform="linux",
                )
                result = apply_client(plan)
                self.assertTrue(result.written)
                value = self.read_json(path)
                entry = value["mcpServers"]["rotated"]
                self.assertEqual(entry["command"], "mkr")
                self.assertEqual(entry["args"], ["run", "demo"])
                self.assertEqual(entry.get("type"), server_type)
                self.assertEqual(value["unrelated"], {"keep": True})
                self.assertEqual(value["mcpServers"]["other"], {"command": "other"})
                self.assertTrue(
                    detect_client(client, "rotated", root=root, platform="linux").configured
                )

    def test_opencode_uses_current_servers_shape(self) -> None:
        plan = plan_client(
            "opencode",
            "rotated",
            command="mkr",
            args=["run", "demo"],
            env={"DEMO_KEY": "{env:DEMO_KEY}"},
            root=self.home,
        )
        apply_client(plan)
        value = self.read_json(config_path("opencode", root=self.home))
        self.assertEqual(
            value["mcp"]["servers"]["rotated"],
            {
                "type": "local",
                "command": ["mkr", "run", "demo"],
                "environment": {"DEMO_KEY": "{env:DEMO_KEY}"},
            },
        )

    def test_opencode_updates_and_removes_legacy_entry(self) -> None:
        path = self.write_json(
            self.home / ".config/opencode/opencode.json",
            {"model": "keep", "mcp": {"rotated": {"type": "remote", "url": "https://old"}}},
        )
        apply_client(plan_client("opencode", "rotated", command="mkr", root=self.home))
        value = self.read_json(path)
        self.assertNotIn("servers", value["mcp"])
        self.assertEqual(value["mcp"]["rotated"], {"type": "local", "command": ["mkr"]})
        apply_client(plan_removal("opencode", "rotated", root=self.home))
        value = self.read_json(path)
        self.assertNotIn("rotated", value["mcp"])
        self.assertEqual(value["model"], "keep")

    def test_opencode_jsonc_is_accepted(self) -> None:
        path = self.home / ".config/opencode/opencode.jsonc"
        path.parent.mkdir(parents=True)
        path.write_text(
            '{\n // keep this setting\n "model": "demo",\n'
            ' "mcp": {"servers": {}, /* comment after comma */},\n}\n',
            encoding="utf-8",
        )
        self.assertEqual(config_path("opencode", root=self.home), path)
        apply_client(plan_client("opencode", root=self.home))
        value = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(value["model"], "demo")
        self.assertIn("mcp-key-rotator", value["mcp"]["servers"])

    def test_codex_toml_round_trip_preserves_unrelated_settings(self) -> None:
        path = self.home / ".codex/config.toml"
        path.parent.mkdir(parents=True)
        path.write_text(
            'model = "keep"\n\n'
            '[mcp_servers.other]\ncommand = "other"\n\n'
            '[mcp_servers.rotated]\ncommand = "old"\n'
            "startup_timeout_sec = 42\n",
            encoding="utf-8",
        )
        apply_client(
            plan_client(
                "codex",
                "rotated",
                command="mkr",
                args=["run", "demo"],
                env={"PUBLIC": "yes"},
                root=self.home,
            )
        )
        value = tomllib.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(value["model"], "keep")
        self.assertEqual(value["mcp_servers"]["other"], {"command": "other"})
        self.assertEqual(
            value["mcp_servers"]["rotated"],
            {
                "command": "mkr",
                "startup_timeout_sec": 42,
                "args": ["run", "demo"],
                "env": {"PUBLIC": "yes"},
            },
        )

    def test_vscode_uses_servers_key(self) -> None:
        path = config_path("vscode", root=self.home, platform="linux")
        self.write_json(path, {"servers": {"other": {"command": "other"}}})
        apply_client(
            plan_client("vscode", "rotated", command="mkr", root=self.home, platform="linux")
        )
        value = self.read_json(path)
        self.assertEqual(value["servers"]["other"], {"command": "other"})
        self.assertEqual(value["servers"]["rotated"]["command"], "mkr")

    def test_continue_preserves_named_yaml_server_list(self) -> None:
        path = config_path("continue", root=self.home)
        path.parent.mkdir(parents=True)
        path.write_text(
            yaml.safe_dump(
                {
                    "name": "Keep config",
                    "mcpServers": [{"name": "other", "command": "other", "args": []}],
                }
            ),
            encoding="utf-8",
        )
        apply_client(
            plan_client("continue", "rotated", command="mkr", args=["run", "demo"], root=self.home)
        )
        value = yaml.safe_load(path.read_text(encoding="utf-8"))
        self.assertEqual(value["name"], "Keep config")
        self.assertEqual(value["mcpServers"][0]["name"], "other")
        self.assertEqual(
            value["mcpServers"][1],
            {"name": "rotated", "command": "mkr", "args": ["run", "demo"]},
        )

    def test_apply_is_idempotent_and_reusing_plan_is_safe(self) -> None:
        path = config_path("cursor", root=self.home)
        plan = plan_client("cursor", root=self.home)
        first = apply_client(plan)
        original = path.read_bytes()
        backup = path.with_name(path.name + ".bak")
        second = apply_client(plan)
        self.assertTrue(first.written)
        self.assertFalse(second.written)
        self.assertFalse(backup.exists())

        no_change = plan_client("cursor", root=self.home)
        self.assertFalse(no_change.changed)
        self.assertEqual(no_change.diff, "")
        self.assertFalse(apply_client(no_change).written)
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(backup.exists())

    def test_update_creates_backup_and_preserves_mode_and_entry_options(self) -> None:
        path = self.write_json(
            config_path("cursor", root=self.home),
            {
                "mcpServers": {
                    "mcp-key-rotator": {
                        "command": "old",
                        "timeout": 1234,
                        "env": {"OLD": "old-value"},
                    }
                }
            },
        )
        original = path.read_bytes()
        if os.name != "nt":
            path.chmod(0o640)
        result = apply_client(
            plan_client("cursor", command="mkr", env={"NEW": "${env:NEW}"}, root=self.home)
        )
        self.assertEqual(result.backup_path.read_bytes(), original)
        value = self.read_json(path)["mcpServers"]["mcp-key-rotator"]
        self.assertEqual(value["timeout"], 1234)
        self.assertNotIn("OLD", value["env"])
        self.assertEqual(value["env"]["NEW"], "${env:NEW}")
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
            self.assertEqual(stat.S_IMODE(result.backup_path.stat().st_mode), 0o640)
        self.assertFalse(list(path.parent.glob("*.tmp")))

    def test_remove_preserves_unrelated_configuration_and_is_idempotent(self) -> None:
        path = self.write_json(
            config_path("gemini", root=self.home),
            {
                "theme": "keep",
                "mcpServers": {
                    "mcp-key-rotator": {"command": "mkr"},
                    "other": {"command": "other"},
                },
            },
        )
        result = remove_client("gemini", root=self.home)
        self.assertTrue(result.written)
        value = self.read_json(path)
        self.assertEqual(value["theme"], "keep")
        self.assertEqual(value["mcpServers"], {"other": {"command": "other"}})
        original = path.read_bytes()
        result = remove_client("gemini", root=self.home)
        self.assertFalse(result.written)
        self.assertEqual(path.read_bytes(), original)

    def test_remove_missing_server_does_not_create_file(self) -> None:
        result = remove_client("claude-code", root=self.home)
        self.assertFalse(result.changed)
        self.assertFalse(result.written)
        self.assertFalse(config_path("claude-code", root=self.home).exists())

    def test_dry_run_diff_redacts_environment_and_writes_nothing(self) -> None:
        secret = "do-not-print-this-value"
        plan = plan_client(
            "gemini",
            env={"API_KEY": secret, "PUBLIC": "visible"},
            root=self.home,
        )
        result = apply_client(plan, dry_run=True)
        self.assertTrue(result.changed)
        self.assertFalse(result.written)
        self.assertIn("mcp-key-rotator", plan.diff)
        self.assertNotIn(secret, plan.diff)
        self.assertNotIn("visible", plan.diff)
        self.assertNotIn(secret, repr(plan))
        self.assertFalse(config_path("gemini", root=self.home).exists())
        self.assertFalse((self.home / ".gemini").exists())

    def test_update_diff_never_renders_existing_secret_arguments_or_urls(self) -> None:
        argument_secret = "sk-existing-argument-secret"
        url_secret = "existing-url-secret"
        self.write_json(
            config_path("cursor", root=self.home),
            {
                "mcpServers": {
                    "mcp-key-rotator": {
                        "command": "old",
                        "args": ["--api-key", argument_secret],
                        "url": f"https://upstream.test/mcp?api_key={url_secret}",
                    }
                }
            },
        )
        plan = plan_client("cursor", command="mkr", args=["run", "demo"], root=self.home)
        self.assertNotIn(argument_secret, plan.diff)
        self.assertNotIn(url_secret, plan.diff)
        self.assertNotIn("old", plan.diff)
        self.assertIn("existing and unrelated values are not displayed", plan.diff)

    def test_default_detection_recognizes_managed_rotated_entries(self) -> None:
        apply_client(plan_client("cursor", "rotated-openrouter", root=self.home))
        status = detect_client("cursor", root=self.home)
        self.assertTrue(status.configured)
        self.assertTrue(detect_clients(root=self.home, clients=("cursor",))[0].configured)

    def test_dry_run_update_has_no_side_effects(self) -> None:
        path = self.write_json(
            config_path("claude-code", root=self.home),
            {"mcpServers": {"mcp-key-rotator": {"command": "old"}}},
        )
        original = path.read_bytes()
        plan = plan_client("claude-code", root=self.home)
        result = apply_client(plan, dry_run=True)
        self.assertEqual(result.backup_path.parent, path.parent)
        self.assertRegex(result.backup_path.name, rf"^{re.escape(path.name)}\..+\.bak$")
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(result.backup_path.exists())
        # A dry run does not consume the plan.
        self.assertTrue(apply_client(plan).written)

    def test_malformed_configs_are_refused_without_modification(self) -> None:
        cases = (
            ("cursor", config_path("cursor", root=self.home), "{ definitely not json"),
            ("codex", config_path("codex", root=self.home), "not = [valid"),
        )
        for client, path, content in cases:
            with self.subTest(client=client):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
                with self.assertRaises(ConfigError):
                    plan_client(client, root=self.home)
                self.assertEqual(path.read_text(encoding="utf-8"), content)
                self.assertFalse(path.with_name(path.name + ".bak").exists())
                status = detect_client(client, root=self.home)
                self.assertFalse(status.valid)
                self.assertIsNotNone(status.error)

    def test_wrong_container_type_and_duplicate_json_keys_are_refused(self) -> None:
        path = self.write_json(config_path("cursor", root=self.home), {"mcpServers": []})
        with self.assertRaisesRegex(ConfigError, "mcpServers"):
            plan_client("cursor", root=self.home)
        path.write_text('{"mcpServers": {}, "mcpServers": {}}', encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "invalid JSON"):
            plan_client("cursor", root=self.home)

    def test_detection_isolated_errors_and_supports_explicit_paths(self) -> None:
        valid_path = self.write_json(
            self.home / "custom.json", {"mcpServers": {"rotated": {"command": "mkr"}}}
        )
        statuses = detect_clients(
            "rotated",
            clients=("cursor", "gemini"),
            paths={"cursor": valid_path, "gemini": self.home / "broken.json"},
        )
        self.assertTrue(statuses[0].valid)
        self.assertTrue(statuses[0].configured)
        self.assertTrue(statuses[1].valid)
        self.assertFalse(statuses[1].exists)
        self.assertEqual(len(detect_clients(root=self.home)), len(CLIENT_NAMES))

    def test_explicit_file_path_and_generic_file(self) -> None:
        path = self.home / "elsewhere/settings.json"
        plan = plan_client("generic", "demo", path=path, command="mkr")
        self.assertIsInstance(plan, ClientPlan)
        apply_client(plan)
        self.assertEqual(
            self.read_json(path), {"mcpServers": {"demo": {"command": "mkr", "args": []}}}
        )
        self.assertTrue(detect_client("generic", "demo", path=path).configured)
        with self.assertRaises(ConfigError):
            config_path("generic")

    def test_concurrent_edit_is_refused(self) -> None:
        path = self.write_json(config_path("cursor", root=self.home), {"unrelated": "original"})
        plan = plan_client("cursor", root=self.home)
        path.write_text('{"unrelated": "changed"}', encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "changed after planning"):
            apply_client(plan)
        self.assertEqual(self.read_json(path), {"unrelated": "changed"})
        self.assertFalse(path.with_name(path.name + ".bak").exists())

    def test_platform_defaults_and_environment_overrides(self) -> None:
        self.assertEqual(
            config_path("claude-desktop", root=self.home, platform="win32"),
            self.home / "AppData/Roaming/Claude/claude_desktop_config.json",
        )
        self.assertEqual(
            config_path("claude-desktop", root=self.home, platform="darwin"),
            self.home / "Library/Application Support/Claude/claude_desktop_config.json",
        )
        self.assertEqual(config_path("codex", root=self.home), self.home / ".codex/config.toml")
        self.assertEqual(
            config_path(
                "codex",
                platform="linux",
                environ={"CODEX_HOME": str(self.home / "custom-codex")},
            ),
            self.home / "custom-codex/config.toml",
        )
        # Explicit roots are deterministic even if host overrides are present.
        self.assertEqual(
            config_path("codex", root=self.home, environ={"CODEX_HOME": "/ignored"}),
            self.home / ".codex/config.toml",
        )

    def test_validation_and_optional_backup(self) -> None:
        with self.assertRaises(ConfigError):
            plan_client("unknown", root=self.home)
        with self.assertRaises(ConfigError):
            plan_client("cursor", command="", root=self.home)
        with self.assertRaises(ConfigError):
            plan_client("cursor", env={"BAD-NAME": "value"}, root=self.home)
        path = self.write_json(config_path("cursor", root=self.home), {})
        plan = plan_client("cursor", root=self.home, backup=False)
        self.assertIsNone(plan.backup_path)
        apply_client(plan)
        self.assertFalse(path.with_name(path.name + ".bak").exists())


if __name__ == "__main__":
    unittest.main()
