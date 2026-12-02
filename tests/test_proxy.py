from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import yaml

from mcp_key_rotator.config import load_config
from mcp_key_rotator.models import FailureKind, KeyStatus
from mcp_key_rotator.proxy import StdioProxy
from mcp_key_rotator.registry import KeyRegistry


class ProxyIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.mock = Path(__file__).with_name("mock_mcp_server.py")
        self.config_path = root / "config.yaml"
        self.db = root / "state.db"
        data = {
            "version": 2,
            "providers": {
                "mock": {
                    "strategy": "round_robin",
                    "credential_env": "TEST_API_KEY",
                    "keys": [
                        {"name": "one", "env": "MOCK_KEY_1"},
                        {"name": "two", "env": "MOCK_KEY_2"},
                    ],
                    "server": {
                        "command": sys.executable,
                        "args": [str(self.mock)],
                    },
                }
            },
        }
        self.config_path.write_text(yaml.safe_dump(data), encoding="utf-8")
        self.environment = dict(
            os.environ,
            MOCK_KEY_1="test-secret-one",
            MOCK_KEY_2="test-secret-two",
            MKR_STATE_PATH=str(self.db),
        )
        source = str(Path(__file__).parents[1] / "src")
        existing_path = self.environment.get("PYTHONPATH", "")
        self.environment["PYTHONPATH"] = source + os.pathsep + existing_path

    def tearDown(self) -> None:
        self.temp.cleanup()

    def set_server_env(self, name: str, value: str) -> None:
        data = yaml.safe_load(self.config_path.read_text(encoding="utf-8"))
        data["providers"]["mock"]["server"].setdefault("env", {})[name] = value
        self.config_path.write_text(yaml.safe_dump(data), encoding="utf-8")

    def run_proxy(self, requests: list[dict]) -> subprocess.CompletedProcess[str]:
        payload = "".join(json.dumps(request) + "\n" for request in requests)
        return subprocess.run(
            [sys.executable, "-m", "mcp_key_rotator", "-c", str(self.config_path), "run", "mock"],
            input=payload,
            text=True,
            capture_output=True,
            env=self.environment,
            timeout=20,
            check=False,
        )

    @staticmethod
    def call(request_id: int, mode: str = "echo") -> dict:
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": "mock", "arguments": {"mode": mode}},
        }

    def test_proxy_pins_key_redacts_stderr_and_marks_quota(self) -> None:
        result = self.run_proxy(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                self.call(2),
                self.call(3),
                self.call(4, "quota"),
            ]
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        messages = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(messages[1]["result"]["content"][0]["text"], "test-secret-one")
        self.assertEqual(messages[2]["result"]["content"][0]["text"], "test-secret-one")
        self.assertTrue(messages[3]["result"]["isError"])
        self.assertNotIn("test-secret-one", result.stderr)
        self.assertIn("[REDACTED]", result.stderr)
        config = load_config(self.config_path, self.environment)
        registry = KeyRegistry(config)
        views = registry.views("mock")
        self.assertEqual(views[0].status, KeyStatus.EXHAUSTED)
        self.assertEqual(views[0].success_count, 2)
        self.assertEqual(registry.start_session("mock").name, "two")

    def test_temporary_rate_limit_does_not_exhaust_key(self) -> None:
        result = self.run_proxy([self.call(1, "rate")])
        self.assertEqual(result.returncode, 0, result.stderr)
        view = KeyRegistry(load_config(self.config_path, self.environment)).views("mock")[0]
        self.assertEqual(view.status, KeyStatus.ACTIVE)
        self.assertFalse(view.eligible)
        self.assertEqual(view.reason, FailureKind.RATE_LIMITED.value)

    def test_large_messages_and_stderr_continue_without_data_loss(self) -> None:
        result = self.run_proxy(
            [
                self.call(1, "large"),
                self.call(2, "stderr"),
                self.call(3),
            ]
        )
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        messages = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(len(messages[0]["result"]["content"][0]["text"]), 2_000_000)
        self.assertEqual(messages[1]["result"]["content"][0]["text"], "after-stderr")
        self.assertEqual(messages[2]["result"]["content"][0]["text"], "test-secret-one")
        self.assertIn("noisy-", result.stderr)
        self.assertNotIn("test-secret-one", result.stderr)

    def test_child_ignoring_eof_is_terminated(self) -> None:
        self.set_server_env("MOCK_IGNORE_EOF", "1")
        started = time.monotonic()
        result = self.run_proxy([])
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 15, "proxy hung after client EOF")
        self.assertNotIn("test-secret-one", result.stderr)

    def test_early_child_exit_does_not_hang(self) -> None:
        self.set_server_env("MOCK_EXIT_EARLY", "1")
        result = self.run_proxy([self.call(1)])
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertNotIn("test-secret-one", result.stderr)

    @staticmethod
    def process_running(pid: int) -> bool:
        if os.name == "nt":
            import ctypes

            kernel = ctypes.windll.kernel32
            kernel.OpenProcess.restype = ctypes.c_void_p
            handle = kernel.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            running = kernel.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT
            kernel.CloseHandle(handle)
            return running
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True

    def test_process_tree_cleans_descendant_after_early_parent_exit(self) -> None:
        pid_file = Path(self.temp.name) / "descendant.pid"
        self.set_server_env("MOCK_DESCENDANT_PID_FILE", str(pid_file))
        self.set_server_env("MOCK_EXIT_EARLY", "1")
        data = yaml.safe_load(self.config_path.read_text(encoding="utf-8"))
        data["providers"]["mock"]["server"]["cleanup_tree"] = True
        self.config_path.write_text(yaml.safe_dump(data), encoding="utf-8")

        result = self.run_proxy([])
        self.assertEqual(result.returncode, 3, result.stderr)
        descendant = int(pid_file.read_text(encoding="utf-8"))
        deadline = time.monotonic() + 5
        while self.process_running(descendant) and time.monotonic() < deadline:
            time.sleep(0.05)
        if self.process_running(descendant):
            if os.name == "nt":
                taskkill = (
                    Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32/taskkill.exe"
                )
                subprocess.run(
                    [str(taskkill), "/PID", str(descendant), "/F"],
                    capture_output=True,
                    check=False,
                )
            else:
                os.kill(descendant, 9)
            self.fail("descendant survived opt-in process-tree cleanup")

    def test_all_exhausted_returns_json_rpc_error(self) -> None:
        config = load_config(self.config_path, self.environment)
        registry = KeyRegistry(config)
        registry.mark("mock", "one", KeyStatus.EXHAUSTED)
        registry.mark("mock", "two", KeyStatus.EXHAUSTED)
        result = self.run_proxy([{"jsonrpc": "2.0", "id": "init", "method": "initialize"}])
        self.assertEqual(result.returncode, 1)
        response = json.loads(result.stdout)
        self.assertEqual(response["id"], "init")
        self.assertIn("no eligible API keys", response["error"]["message"])
        self.assertNotIn("test-secret", result.stderr)


class AdapterFailureTests(unittest.TestCase):
    def test_adapter_failure_does_not_interrupt_proxy_observation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text("providers: {}\n", encoding="utf-8")
            # Construct through the valid integration shape without launching a process.
            from .helpers import make_config, make_provider

            provider = make_provider()
            registry = KeyRegistry(make_config(Path(directory) / "state.db", provider))
            selected = registry.start_session("test")

            class BrokenAdapter:
                def classify_message(self, message):
                    raise RuntimeError("broken")

            proxy = StdioProxy("test", registry, BrokenAdapter())
            proxy._log = lambda message: None
            proxy._observe_message(selected, {"error": {"code": 429, "message": "limited"}})
            self.assertEqual(registry.views("test")[0].failure_count, 0)


if __name__ == "__main__":
    unittest.main()
