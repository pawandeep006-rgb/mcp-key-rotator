from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from mcp_key_rotator.clients import apply_client, plan_client
from mcp_key_rotator.config import load_config
from mcp_key_rotator.errors import ConfigError
from mcp_key_rotator.setup import (
    SetupError,
    SetupRequest,
    add_key_reference,
    discover_key_variables,
    run_setup,
    split_command,
)


class SetupTests(unittest.TestCase):
    def request(self, root: Path, **changes) -> SetupRequest:
        values = {
            "provider": "openrouter",
            "clients": ("opencode", "cursor"),
            "key_envs": ("OPENROUTER_KEY_1", "OPENROUTER_KEY_2"),
            "server_command": "python",
            "server_args": ("server.py",),
            "config_path": root / "config.yaml",
            "root": root,
            "environ": {
                "OPENROUTER_KEY_1": "first-fake-secret",
                "OPENROUTER_KEY_2": "second-fake-secret",
                "MKR_STATE_PATH": str(root / "state.db"),
            },
        }
        values.update(changes)
        return SetupRequest(**values)

    def test_missing_provider_has_structured_result_and_no_writes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report, plans = run_setup(SetupRequest(config_path=root / "new.yaml", environ={}))
            self.assertEqual(report.outcome, "needs_input")
            self.assertEqual(report.missing[0]["field"], "provider")
            self.assertFalse((root / "new.yaml").exists())
            self.assertEqual(plans, [])

    def test_discovers_only_environment_names(self) -> None:
        environment = {
            "OPENROUTER_API_KEY": "not-returned",
            "OPENROUTER_API_KEY_2": "also-not-returned",
            "UNRELATED": "value",
        }
        self.assertEqual(
            discover_key_variables("openrouter", environment),
            ["OPENROUTER_API_KEY", "OPENROUTER_API_KEY_2"],
        )

    def test_dry_run_generates_v2_and_client_diffs_without_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report, plans = run_setup(self.request(root))
            self.assertEqual(report.outcome, "dry_run")
            self.assertEqual(len(plans), 2)
            self.assertFalse(report.config_path.exists())
            rendered = json.dumps(report.as_dict())
            self.assertNotIn("first-fake-secret", rendered)
            self.assertNotIn("second-fake-secret", rendered)
            self.assertIn("OPENROUTER_KEY_1", rendered)

    def test_apply_is_idempotent_and_preserves_unrelated_settings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cursor = root / ".cursor" / "mcp.json"
            cursor.parent.mkdir(parents=True)
            cursor.write_text(
                json.dumps({"other": True, "mcpServers": {"unrelated": {"command": "other"}}}),
                encoding="utf-8",
            )
            first, _ = run_setup(self.request(root, apply=True))
            self.assertEqual(first.outcome, "success")
            config = load_config(root / "config.yaml", self.request(root).environ)
            self.assertEqual(config.providers["openrouter"].credential_env, "OPENROUTER_API_KEY")
            self.assertEqual(len(config.providers["openrouter"].keys), 2)
            saved = json.loads(cursor.read_text(encoding="utf-8"))
            self.assertTrue(saved["other"])
            self.assertIn("unrelated", saved["mcpServers"])
            self.assertIn("rotated-openrouter", saved["mcpServers"])
            entry = saved["mcpServers"]["rotated-openrouter"]
            self.assertNotIn("env", entry)
            before = {path: path.read_bytes() for path in (root / "config.yaml", cursor)}
            second, _ = run_setup(self.request(root, apply=True))
            self.assertEqual(second.outcome, "success")
            self.assertFalse(second.config_changed)
            after = {path: path.read_bytes() for path in before}
            self.assertEqual(before, after)
            self.assertTrue(all(not item["changed"] for item in second.clients))

    def test_rollback_does_not_restore_noop_client_over_concurrent_edit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_setup(self.request(root, apply=True))
            opencode = root / ".config" / "opencode" / "opencode.json"
            concurrent = b'{"model":"concurrent-edit","mcp":{"servers":{}}}\n'
            real_apply = apply_client

            def edit_noop_then_fail(plan):
                result = real_apply(plan)
                if plan.client == "opencode":
                    opencode.write_bytes(concurrent)
                if plan.client == "cursor":
                    raise ConfigError("simulated later client failure")
                return result

            with (
                patch("mcp_key_rotator.setup.apply_client", side_effect=edit_noop_then_fail),
                self.assertRaisesRegex(ConfigError, "simulated later client failure"),
            ):
                run_setup(self.request(root, apply=True))
            self.assertEqual(opencode.read_bytes(), concurrent)

    def test_legacy_file_is_backed_up(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.yaml"
            config.write_text("providers: {}\n", encoding="utf-8")
            report, _ = run_setup(self.request(root, apply=True, clients=("cursor",)))
            self.assertEqual(report.outcome, "success")
            self.assertTrue(any("Legacy" in warning for warning in report.warnings))
            backups = list(root.glob("config.yaml.*.bak"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_text(encoding="utf-8"), "providers: {}\n")
            self.assertEqual(yaml.safe_load(config.read_text())["version"], 2)

    def test_client_failure_rolls_back_config_and_previous_client(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cursor = root / ".cursor" / "mcp.json"
            cursor.parent.mkdir(parents=True)
            cursor.write_text('{"mcpServers": {}}\n', encoding="utf-8")
            original_cursor = cursor.read_bytes()
            real_apply = apply_client
            calls = 0

            def fail_second(plan):
                nonlocal calls
                calls += 1
                result = real_apply(plan)
                if calls == 2:
                    raise ConfigError("simulated failure")
                return result

            with (
                patch("mcp_key_rotator.setup.apply_client", side_effect=fail_second),
                self.assertRaisesRegex(ConfigError, "simulated"),
            ):
                run_setup(self.request(root, apply=True))
            self.assertFalse((root / "config.yaml").exists())
            self.assertEqual(cursor.read_bytes(), original_cursor)

    def test_concurrent_config_edit_is_refused_before_client_writes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.yaml"

            def concurrent_edit(*args, **kwargs):
                plan = plan_client(*args, **kwargs)
                config.write_text("providers: {}\n", encoding="utf-8")
                return plan

            with (
                patch("mcp_key_rotator.setup.plan_client", side_effect=concurrent_edit),
                self.assertRaisesRegex(SetupError, "changed during setup"),
            ):
                run_setup(self.request(root, apply=True))
            self.assertEqual(config.read_text(encoding="utf-8"), "providers: {}\n")
            self.assertFalse((root / ".config" / "opencode" / "opencode.json").exists())
            self.assertFalse((root / ".cursor" / "mcp.json").exists())

    def test_existing_server_is_discovered_without_copying_environment_values(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / ".cursor" / "mcp.json"
            config.parent.mkdir(parents=True)
            config.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "openrouter": {
                                "command": "node",
                                "args": ["dist/server.js"],
                                "env": {
                                    "OPENROUTER_API_KEY": "never-copy-this",
                                    "PUBLIC_REGION": "us",
                                },
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            request = self.request(
                root,
                clients=("cursor",),
                server_command=None,
                server_args=(),
                apply=True,
            )
            report, _ = run_setup(request)
            self.assertEqual(report.outcome, "success")
            raw = (root / "config.yaml").read_text(encoding="utf-8")
            self.assertNotIn("never-copy-this", raw)
            self.assertNotIn("PUBLIC_REGION: us", raw)
            document = yaml.safe_load(raw)
            server = document["providers"]["openrouter"]["server"]
            self.assertEqual(server["command"], "node")
            self.assertIn("PUBLIC_REGION", server["inherit_env"])

    def test_discovery_rejects_credential_bearing_urls_and_arguments(self) -> None:
        entries = (
            {
                "type": "streamable-http",
                "url": "https://upstream.test/mcp?api_key=discovered-secret",
            },
            {
                "command": "node",
                "args": ["--api-key", "discovered-secret"],
            },
        )
        for entry in entries:
            with self.subTest(entry=entry), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                config = root / ".cursor" / "mcp.json"
                config.parent.mkdir(parents=True)
                config.write_text(
                    json.dumps({"mcpServers": {"openrouter": entry}}), encoding="utf-8"
                )
                request = self.request(
                    root,
                    clients=("cursor",),
                    server_command=None,
                    server_args=(),
                    apply=True,
                )
                with self.assertRaisesRegex(ConfigError, "credential") as caught:
                    run_setup(request)
                self.assertNotIn("discovered-secret", str(caught.exception))
                self.assertFalse((root / "config.yaml").exists())

    def test_staged_vault_values_are_not_written_on_preview_and_roll_back(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            vault = {"openrouter/key-1": "previous-vault-secret"}
            request = self.request(
                root,
                key_envs=(),
                keyring_refs=("openrouter/key-1", "openrouter/key-2"),
                keyring_values={
                    "openrouter/key-1": "replacement-vault-secret",
                    "openrouter/key-2": "new-vault-secret",
                },
            )

            def save(reference, value):
                vault[reference] = value

            def delete(reference, *, suppress_errors=True):
                vault.pop(reference, None)

            real_apply = apply_client
            calls = 0

            def fail_second(plan):
                nonlocal calls
                calls += 1
                result = real_apply(plan)
                if calls == 2:
                    raise ConfigError("simulated client failure")
                return result

            with (
                patch("mcp_key_rotator.setup.optional_keyring_secret", side_effect=vault.get),
                patch("mcp_key_rotator.setup.save_keyring_secret", side_effect=save),
                patch("mcp_key_rotator.setup.delete_keyring_secret", side_effect=delete),
            ):
                report, _ = run_setup(request)
                self.assertEqual(report.outcome, "dry_run")
                self.assertEqual(vault, {"openrouter/key-1": "previous-vault-secret"})
                self.assertNotIn("replacement-vault-secret", json.dumps(report.as_dict()))

                request.apply = True
                with (
                    patch("mcp_key_rotator.setup.apply_client", side_effect=fail_second),
                    self.assertRaisesRegex(ConfigError, "simulated client failure"),
                ):
                    run_setup(request)

            self.assertEqual(vault, {"openrouter/key-1": "previous-vault-secret"})
            self.assertFalse((root / "config.yaml").exists())
            self.assertFalse((root / ".config" / "opencode" / "opencode.json").exists())

    def test_duplicate_key_validation_happens_before_vault_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_setup(self.request(root, apply=True, clients=("cursor",)))
            with (
                patch("mcp_key_rotator.setup.optional_keyring_secret") as read,
                patch("mcp_key_rotator.setup.save_keyring_secret") as save,
                self.assertRaisesRegex(SetupError, "already exists"),
            ):
                add_key_reference(
                    root / "config.yaml",
                    "openrouter",
                    source="keyring",
                    reference="openrouter/key-1",
                    name="key-1",
                    environ=self.request(root).environ,
                    keyring_value="must-not-be-written",
                )
            read.assert_not_called()
            save.assert_not_called()

    def test_generated_vault_reference_rolls_back_after_save(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.yaml"
            request = self.request(root, apply=True, clients=("cursor",))
            run_setup(request)
            original = config.read_bytes()
            vault = {"openrouter/key-3": "previous-vault-secret"}

            def save(reference, value):
                vault[reference] = value

            with (
                patch("mcp_key_rotator.setup.optional_keyring_secret", side_effect=vault.get),
                patch("mcp_key_rotator.setup.save_keyring_secret", side_effect=save),
                patch(
                    "mcp_key_rotator.config.keyring_secret",
                    side_effect=ConfigError("simulated reload failure"),
                ),
                self.assertRaisesRegex(ConfigError, "simulated reload failure"),
            ):
                add_key_reference(
                    config,
                    "openrouter",
                    source="keyring",
                    reference=None,
                    name=None,
                    environ=request.environ,
                    keyring_value="replacement-vault-secret",
                )
            self.assertEqual(config.read_bytes(), original)
            self.assertEqual(vault, {"openrouter/key-3": "previous-vault-secret"})

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_setup_and_rollback_preserve_existing_posix_modes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_setup(self.request(root, apply=True))
            config = root / "config.yaml"
            cursor = root / ".cursor" / "mcp.json"
            for path in (config, cursor):
                path.chmod(0o640)

            run_setup(self.request(root, apply=True, executable="updated-mkr"))
            for path in (config, cursor):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)

            real_apply = apply_client
            calls = 0

            def fail_second(plan):
                nonlocal calls
                calls += 1
                result = real_apply(plan)
                if calls == 2:
                    raise ConfigError("simulated failure")
                return result

            with (
                patch("mcp_key_rotator.setup.apply_client", side_effect=fail_second),
                self.assertRaisesRegex(ConfigError, "simulated failure"),
            ):
                run_setup(self.request(root, apply=True, executable="rolled-back-mkr"))
            for path in (config, cursor):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)

    def test_split_command_does_not_use_a_shell(self) -> None:
        command, args = split_command("python 'my server.py'")
        self.assertEqual(command, "python")
        self.assertEqual(args, ("my server.py",))


if __name__ == "__main__":
    unittest.main()
