"""Transparent newline-delimited JSON-RPC stdio proxy with pinned credentials."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from collections.abc import AsyncIterator
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any, BinaryIO

from .adapters import ProviderAdapter, extract_envelope, get_adapter
from .errors import ConfigError, NoEligibleKeysError
from .models import FailureKind, SelectedKey
from .processes import TreeController
from .registry import KeyRegistry
from .security import SecretRedactor, child_environment
from .telemetry import Telemetry


async def _write(stream: BinaryIO, data: bytes) -> None:
    def write_and_flush() -> None:
        stream.write(data)
        stream.flush()

    await asyncio.to_thread(write_and_flush)


async def _stdin_lines(loop: asyncio.AbstractEventLoop) -> AsyncIterator[bytes]:
    """Read stdin on a daemon thread so cancellation cannot deadlock shutdown."""

    queue: asyncio.Queue[bytes] = asyncio.Queue()
    stream = sys.stdin.buffer

    def read() -> None:
        while True:
            line = stream.readline()
            try:
                loop.call_soon_threadsafe(queue.put_nowait, line)
            except RuntimeError:
                return
            if not line:
                return

    threading.Thread(target=read, name="mkr-stdin", daemon=True).start()
    while True:
        line = await queue.get()
        if not line:
            return
        yield line


async def _stream_lines(stream: asyncio.StreamReader) -> AsyncIterator[bytes]:
    """Frame arbitrarily long newline-delimited messages without readline's 64 KiB cap."""

    pending = b""
    while chunk := await stream.read(65536):
        lines = (pending + chunk).split(b"\n")
        pending = lines.pop()
        for line in lines:
            yield line + b"\n"
    if pending:
        yield pending


def _request_key(value: Any) -> str:
    return json.dumps(value, sort_keys=True)


class StdioProxy:
    def __init__(
        self,
        provider_name: str,
        registry: KeyRegistry,
        adapter: ProviderAdapter | None = None,
    ):
        self.provider = registry.provider(provider_name)
        self.registry = registry
        self.adapter = get_adapter(self.provider) if adapter is None else adapter
        self.redactor = SecretRedactor(key.value for key in self.provider.keys)
        self.telemetry = Telemetry.from_environment(tuple(key.value for key in self.provider.keys))
        self._request_methods: dict[str, str] = {}

    def _log(self, message: str) -> None:
        sys.stderr.write(self.redactor.redact(message) + "\n")
        sys.stderr.flush()

    async def run(self) -> int:
        try:
            selected = self.registry.start_session(self.provider.name)
        except NoEligibleKeysError as exc:
            self._log(f"error: {exc}")
            return await self._reject_requests(str(exc))
        if self.provider.server is None:
            raise ConfigError(f"provider '{self.provider.name}' has no server command")
        server = self.provider.server
        environment = child_environment(server, self.provider.credential_env, selected.value)
        self.adapter.inject(environment, self.provider.credential_env, selected.value)
        tree = TreeController(server.cleanup_tree)
        started = time.monotonic()
        process = await asyncio.create_subprocess_exec(
            server.command,
            *server.args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=environment,
            cwd=server.cwd,
            **tree.launch_options(),
        )
        tree.attach(process)
        reason = "upstream_exit"
        self.telemetry.emit(
            "session_start",
            provider=self.provider.name,
            key=selected.name,
            session=selected.session_id,
            transport="stdio",
        )
        self._log(
            f"provider={self.provider.name} session={selected.session_id} "
            f"selected_key={selected.name}"
        )
        loop = asyncio.get_running_loop()
        client_task = asyncio.create_task(self._client_to_server(process, selected, loop))
        output_task = asyncio.create_task(self._server_to_client(process, selected))
        error_task = asyncio.create_task(self._server_errors(process, selected))
        try:
            done, _ = await asyncio.wait(
                {client_task, output_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if client_task in done and client_task.exception() is None:
                reason = "client_eof"
                # Let the child consume EOF and flush final responses, but do not
                # wait forever for a broken child or an inherited stdout pipe.
                if process.stdin is not None:
                    with suppress(BrokenPipeError, ProcessLookupError):
                        process.stdin.close()
                try:
                    await asyncio.wait_for(asyncio.shield(output_task), timeout=2)
                except TimeoutError:
                    reason = "response_drain_timeout"
                    await self._stop_process(process, tree)
            else:
                reason = "upstream_exit" if output_task in done else "client_error"
                if output_task in done:
                    output_task.result()
                else:
                    client_task.result()
                await self._stop_process(process, tree)
            with suppress(TimeoutError):
                await asyncio.wait_for(error_task, timeout=2)
        finally:
            for task in (client_task, output_task, error_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(client_task, output_task, error_task, return_exceptions=True)
            await self._stop_process(process, tree)
            tree.close()
            self.telemetry.emit(
                "session_exit",
                provider=self.provider.name,
                key=selected.name,
                session=selected.session_id,
                transport="stdio",
                returncode=process.returncode,
                duration_ms=round((time.monotonic() - started) * 1000),
                reason=reason,
            )
        return process.returncode or 0

    async def _client_to_server(
        self,
        process: asyncio.subprocess.Process,
        selected: SelectedKey,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        del selected  # The key is pinned in the child environment for the entire process.
        if process.stdin is None:
            raise RuntimeError("child stdin pipe is unavailable")
        async for line in _stdin_lines(loop):
            try:
                message = json.loads(line)
            except (ValueError, UnicodeError):
                message = None
            if isinstance(message, dict) and "method" in message and "id" in message:
                self._request_methods[_request_key(message["id"])] = str(message["method"])
            process.stdin.write(line)
            await process.stdin.drain()

    async def _server_to_client(
        self, process: asyncio.subprocess.Process, selected: SelectedKey
    ) -> None:
        if process.stdout is None:
            raise RuntimeError("child stdout pipe is unavailable")
        async for line in _stream_lines(process.stdout):
            await _write(sys.stdout.buffer, line)
            try:
                message = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(message, dict):
                continue
            method = None
            if "id" in message and "method" not in message:
                method = self._request_methods.pop(_request_key(message["id"]), None)
            envelope = extract_envelope(message)
            if envelope is not None:
                self._observe_message(selected, message)
            elif method == "tools/call" and "result" in message:
                try:
                    self.registry.record_success(selected)
                except Exception:
                    # Health telemetry must not interrupt an otherwise valid MCP stream.
                    self._log("warning: failed to persist a successful tool observation")

    def _observe_message(self, selected: SelectedKey, message: dict[str, Any]) -> None:
        try:
            classification = self.adapter.classify_message(message)
        except Exception:
            # An observability plugin must never interrupt MCP traffic.
            self._log(f"warning: {self.provider.adapter} adapter failed to classify a response")
            return
        if classification is None or classification.kind == FailureKind.UNKNOWN:
            return
        try:
            self.registry.observe(selected, classification)
        except Exception:
            self._log("warning: failed to persist a response observation")
            return
        self.telemetry.emit(
            "classification",
            provider=self.provider.name,
            key=selected.name,
            session=selected.session_id,
            classification=classification.kind.value,
        )
        self._log(
            f"provider={self.provider.name} key={selected.name} "
            f"observed={classification.kind.value}"
        )

    async def _server_errors(
        self, process: asyncio.subprocess.Process, selected: SelectedKey
    ) -> None:
        if process.stderr is None:
            raise RuntimeError("child stderr pipe is unavailable")
        async for line in _stream_lines(process.stderr):
            text = line.decode("utf-8", errors="replace")
            safe = self.redactor.redact(text)
            await _write(sys.stderr.buffer, safe.encode("utf-8"))
            if not self.provider.quota.observe_stderr:
                continue
            try:
                classification = self.adapter.classify_text(text)
            except Exception:
                self._log(f"warning: {self.provider.adapter} adapter failed to classify stderr")
                continue
            if classification:
                try:
                    self.registry.observe(selected, classification)
                except Exception:
                    self._log("warning: failed to persist a stderr observation")

    async def _reject_requests(self, message: str) -> int:
        loop = asyncio.get_running_loop()
        async for line in _stdin_lines(loop):
            try:
                request = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(request, dict) or "id" not in request:
                continue
            response = {
                "jsonrpc": "2.0",
                "id": request["id"],
                "error": {"code": -32000, "message": message},
            }
            encoded = json.dumps(response, separators=(",", ":")).encode() + b"\n"
            await _write(sys.stdout.buffer, encoded)
            return 1
        return 1

    @staticmethod
    async def _stop_process(
        process: asyncio.subprocess.Process, tree: TreeController | None = None
    ) -> None:
        if process.returncode is None:
            if process.stdin is not None:
                with suppress(BrokenPipeError, ProcessLookupError):
                    process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), timeout=2)
            except TimeoutError:
                try:
                    if tree is None:
                        process.terminate()
                    else:
                        tree.terminate(process)
                    await asyncio.wait_for(process.wait(), timeout=2)
                except (ProcessLookupError, TimeoutError):
                    pass
        # A group can outlive its leader, and a descendant can ignore the first
        # SIGTERM. Force-cleanup the owned group/job even after the parent exits.
        if tree is not None and tree.enabled:
            tree.terminate(process, force=True)
        if process.returncode is None:
            if tree is None:
                with suppress(ProcessLookupError):
                    process.kill()
            else:
                tree.terminate(process, force=True)
            await process.wait()


def describe_session(selected: SelectedKey) -> str:
    """Safe session metadata for diagnostics, deliberately excluding the credential."""

    return f"{selected.provider}/{selected.name} at " + datetime.now(UTC).isoformat().replace(
        "+00:00", "Z"
    )
