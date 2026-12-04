from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from mcp_key_rotator.agent_discovery import scan_agent
from mcp_key_rotator.client_catalog import catalog_paths, load_client_catalog


class ClientCatalogTests(unittest.TestCase):
    def test_catalog_has_fifteen_cross_platform_clients(self) -> None:
        catalog = load_client_catalog()
        self.assertEqual(len(catalog), 15)
        for client in catalog.values():
            with self.subTest(client=client.id):
                self.assertTrue(client.source.startswith("https://"))
                self.assertEqual(set(client.paths), {"windows", "macos", "linux"})
                self.assertTrue(all(client.paths.values()))

    def test_paths_expand_per_platform_without_host_environment(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            windows = catalog_paths("vscode", root=root, platform="win32", environ={})
            macos = catalog_paths("vscode", root=root, platform="darwin", environ={})
            linux = catalog_paths("vscode", root=root, platform="linux", environ={})
            self.assertEqual(
                windows[0],
                root / "AppData" / "Roaming" / "Code" / "User" / "mcp.json",
            )
            self.assertEqual(
                macos[0],
                root / "Library" / "Application Support" / "Code" / "User" / "mcp.json",
            )
            self.assertEqual(linux[0], root / ".config" / "Code" / "User" / "mcp.json")


class AgentDiscoveryTests(unittest.TestCase):
    def test_discovers_arbitrary_servers_without_copying_secret_values(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / ".kimi-code" / "mcp.json"
            path.parent.mkdir(parents=True)
            path.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "unheard-of-search": {
                                "command": "npx",
                                "args": ["-y", "unheard-of-search-mcp"],
                                "env": {"UNHEARD_OF_API_KEY": "literal-discovery-secret"},
                            },
                            "keyless": {"command": "node", "args": ["server.js"]},
                            "disabled": {
                                "disabled": True,
                                "command": "node",
                                "env": {"DISABLED_TOKEN": "not-returned"},
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            scan = scan_agent("kimi", root=root, platform="linux", environ={}, which=lambda _: None)
            self.assertTrue(scan.installed)
            self.assertEqual(len(scan.servers), 1)
            server = scan.servers[0]
            self.assertEqual(server.provider, "unheard-of-search")
            command = server.manual_command(root / "rotator.yaml")
            self.assertIsNotNone(command)
            assert command is not None
            self.assertIn("UNHEARD_OF_API_KEY_1", command)
            self.assertIn("unheard-of-search-mcp", command)
            self.assertNotIn("literal-discovery-secret", command)
            self.assertNotIn("not-returned", repr(scan))

    def test_inline_credentials_are_never_echoed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mcp.json"
            path.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "custom": {
                                "command": "node",
                                "args": ["--api-key=inline-secret"],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            scan = scan_agent("copilot", path=path, which=lambda _: "/usr/bin/copilot")
            self.assertIsNone(scan.servers[0].manual_command(Path("config.yaml")))
            self.assertNotIn("inline-secret", repr(scan))

    def test_remote_header_generates_safe_header_configuration(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mcp.json"
            path.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "remote": {
                                "type": "http",
                                "url": "https://example.test/mcp",
                                "headers": {"X-API-Key": "remote-secret"},
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            scan = scan_agent("copilot", path=path, which=lambda _: "/usr/bin/copilot")
            command = scan.servers[0].manual_command(Path("config.yaml"))
            self.assertIsNotNone(command)
            assert command is not None
            self.assertIn("--credential-header", command)
            self.assertIn("X-API-Key", command)
            self.assertNotIn("remote-secret", command)


if __name__ == "__main__":
    unittest.main()
