from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml


class CliTests(unittest.TestCase):
    def test_status_never_prints_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.yaml"
            config.write_text(
                yaml.safe_dump(
                    {
                        "version": 2,
                        "providers": {
                            "demo": {
                                "credential_env": "DEMO_API_KEY",
                                "keys": [{"name": "one", "env": "DEMO_KEY"}],
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            environment = dict(
                os.environ, DEMO_KEY="very-secret-value", MKR_STATE_PATH=str(root / "state.db")
            )
            environment["PYTHONPATH"] = str(Path(__file__).parents[1] / "src")
            result = subprocess.run(
                [sys.executable, "-m", "mcp_key_rotator", "-c", str(config), "status", "--json"],
                env=environment,
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('"name": "one"', result.stdout)
            self.assertNotIn("very-secret-value", result.stdout + result.stderr)

    def test_validate_rejects_unknown_adapter_without_exposing_keys(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.yaml"
            config.write_text(
                yaml.safe_dump(
                    {
                        "version": 2,
                        "providers": {
                            "demo": {
                                "adapter": "not-installed",
                                "credential_env": "DEMO_API_KEY",
                                "keys": [{"name": "one", "env": "DEMO_KEY"}],
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            environment = dict(
                os.environ, DEMO_KEY="very-secret-value", MKR_STATE_PATH=str(root / "state.db")
            )
            environment["PYTHONPATH"] = str(Path(__file__).parents[1] / "src")
            result = subprocess.run(
                [sys.executable, "-m", "mcp_key_rotator", "-c", str(config), "validate"],
                env=environment,
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn("unknown provider adapter", result.stderr)
            self.assertNotIn("very-secret-value", result.stdout + result.stderr)

    def test_generic_check_reports_unsupported_not_healthy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.yaml"
            config.write_text(
                yaml.safe_dump(
                    {
                        "version": 2,
                        "providers": {
                            "demo": {
                                "credential_env": "DEMO_API_KEY",
                                "keys": [{"name": "one", "env": "DEMO_KEY"}],
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            environment = dict(
                os.environ, DEMO_KEY="very-secret-value", MKR_STATE_PATH=str(root / "state.db")
            )
            environment["PYTHONPATH"] = str(Path(__file__).parents[1] / "src")
            result = subprocess.run(
                [sys.executable, "-m", "mcp_key_rotator", "-c", str(config), "check", "demo"],
                env=environment,
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("unsupported", result.stdout)
            self.assertIn("not checked", result.stdout)
            self.assertNotIn("no exhaustion detected", result.stdout)
            self.assertNotIn("very-secret-value", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
