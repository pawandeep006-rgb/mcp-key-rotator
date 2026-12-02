"""Newline-delimited stdio adapter for pinned-key upstream MCP HTTP transports."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from collections.abc import AsyncIterator
from contextlib import suppress
from typing import Any, BinaryIO, TextIO, cast

import httpx

from .adapters import ProviderAdapter
from .errors import ConfigError, NoEligibleKeysError
from .http_proxy import (
    LegacyHTTPError,
    LegacyHTTPSSEConnector,
    SSEParser,
    StreamableHTTPConnector,
)
from .models import ServerConfig
from .registry import KeyRegistry
from .security import SecretRedactor

_HTTPConnector = StreamableHTTPConnector | LegacyHTTPSSEConnector


async def _stdin_lines(loop: asyncio.AbstractEventLoop, stream: BinaryIO) -> AsyncIterator[bytes]:
    """Read arbitrarily long JSON lines on a daemon thread."""

    queue: asyncio.Queue[bytes] = asyncio.Queue()

    def read() -> None:
        while True:
            line = stream.readline()
            try:
                loop.call_soon_threadsafe(queue.put_nowait, line)
            except RuntimeError:
                return
            if not line:
                return

    threading.Thread(target=read, name="mkr-http-stdin", daemon=True).start()
    while True:
        line = await queue.get()
        if not line:
            return
        yield line


def _message_key(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _decode_object(data: bytes) -> dict[str, Any] | None:
    try:
        message = json.loads(data)
    except (UnicodeError, ValueError):
        return None
    return message if isinstance(message, dict) else None


def _encode_line(message: dict[str, Any]) -> bytes:
    return json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"


class StdioHTTPProxy:
    """Connect one stdio MCP process to one pinned-key upstream HTTP session.

    ``transport`` may be a ServerConfig, ``"streamable-http"``, or
    ``"http-sse"``.  If omitted, the provider's configured server is used.
    Binary streams and an httpx AsyncClient are injectable for embedding and
    fully local tests.  No request is retried or replayed on another key.
    """

    def __init__(
        self,
        provider_name: str,
        registry: KeyRegistry,
        transport: ServerConfig | str | None = None,
        *,
        upstream_url: str | None = None,
        adapter: ProviderAdapter | None = None,
        client: httpx.AsyncClient | None = None,
        headers: dict[str, str] | None = None,
        credential_header: str = "Authorization",
        credential_scheme: str = "Bearer",
        request_timeout: float = 30.0,
        shutdown_timeout: float = 2.0,
        max_event_size: int | None = 64 * 1024 * 1024,
        stdin: BinaryIO | None = None,
        stdout: BinaryIO | None = None,
        stderr: TextIO | None = None,
    ):
        self.provider = registry.provider(provider_name)
        self.registry = registry
        server = self.provider.server
        if isinstance(transport, ServerConfig):
            kind = transport.transport
            configured_url = transport.url
            credential_header = transport.credential_header
            credential_scheme = transport.credential_scheme
        elif isinstance(transport, str):
            kind = transport
            configured_url = server.url if server is not None else None
        elif transport is None:
            if server is None:
                raise ConfigError(f"provider '{provider_name}' has no HTTP server configuration")
            kind = server.transport
            configured_url = server.url
        else:
            raise TypeError("transport must be a ServerConfig, transport name, or None")
        if kind not in {"streamable-http", "http-sse"}:
            raise ConfigError("HTTP stdio transport must be streamable-http or http-sse")
        url = upstream_url or configured_url
        if not url:
            raise ConfigError(f"provider '{provider_name}' has no upstream HTTP URL")
        if shutdown_timeout <= 0:
            raise ValueError("shutdown_timeout must be positive")

        options = {
            "adapter": adapter,
            "client": client,
            "headers": headers,
            "credential_header": credential_header,
            "credential_scheme": credential_scheme,
            "request_timeout": request_timeout,
        }
        self.connector: _HTTPConnector
        if kind == "http-sse":
            self.connector = LegacyHTTPSSEConnector(
                provider_name,
                registry,
                url,
                max_event_size=max_event_size,
                **options,
            )
        else:
            self.connector = StreamableHTTPConnector(provider_name, registry, url, **options)
        self.transport = kind
        self.shutdown_timeout = shutdown_timeout
        self.max_event_size = max_event_size
        self.stdin = stdin
        self.stdout = stdout
        self.stderr = stderr
        self.redactor = SecretRedactor(key.value for key in self.provider.keys)
        self._write_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task[None]] = set()
        self._background: set[asyncio.Task[None]] = set()
        self._listener_task: asyncio.Task[None] | None = None
        self._listener_started = False
        self._generation = 0
        self._initializing = False
        self._initialized = False
        self._initialization_done = asyncio.Event()
        self._initialization_id: str | None = None
        self._requested_protocol: str | None = None
        self._protocol_version: str | None = None
        self._legacy_pending: set[str] = set()
        self._legacy_drained = asyncio.Event()
        self._legacy_drained.set()
        self._exit_code = 0

    def _log(self, message: str) -> None:
        stream = self.stderr or sys.stderr
        stream.write(self.redactor.redact(message) + "\n")
        stream.flush()

    async def _write(self, data: bytes) -> None:
        stream = self.stdout or sys.stdout.buffer

        def write_and_flush() -> None:
            stream.write(data)
            stream.flush()

        async with self._write_lock:
            await asyncio.to_thread(write_and_flush)

    async def run(self) -> int:
        """Run until stdio EOF, then finish or cancel work within a bound."""

        try:
            await self.connector.start()
        except NoEligibleKeysError:
            self._log("error: no eligible API keys available")
            return await self._reject_requests("no eligible API keys available")
        except (LegacyHTTPError, httpx.HTTPError, TimeoutError, ValueError):
            self._log("error: upstream HTTP negotiation failed")
            await self._close_connector()
            return await self._reject_requests("upstream HTTP negotiation failed")

        selected = self.connector.selected
        self._log(
            f"provider={self.provider.name} session={selected.session_id} "
            f"selected_key={selected.name}"
        )
        if self.transport == "http-sse":
            self._start_background(self._listen_legacy())
        try:
            async for line in _stdin_lines(
                asyncio.get_running_loop(), self.stdin or sys.stdin.buffer
            ):
                if not line.strip():
                    continue
                try:
                    message = json.loads(line)
                except (UnicodeError, ValueError):
                    await self._write_error(None, -32700, "parse error")
                    continue
                if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                    await self._write_error(None, -32600, "invalid JSON-RPC message")
                    continue
                if not self._prepare_input(message):
                    continue
                self._start_task(self._handle_message(message, self._generation))
        finally:
            await self._finish_tasks()
            for task in self._background:
                task.cancel()
            if self._background:
                await asyncio.gather(*self._background, return_exceptions=True)
            await self._close_connector()
        return self._exit_code

    def _prepare_input(self, message: dict[str, Any]) -> bool:
        method = message.get("method")
        is_initialize = method == "initialize" and "id" in message
        if is_initialize:
            if self._initializing or self._initialization_done.is_set():
                # A task writes the error so output remains serialized.
                self._start_task(
                    self._write_error(message.get("id"), -32600, "session is already initialized")
                )
                return False
            self._initializing = True
            self._initialization_id = _message_key(message["id"])
            params = message.get("params")
            if isinstance(params, dict) and isinstance(params.get("protocolVersion"), str):
                self._requested_protocol = params["protocolVersion"]
            return True
        if not self._initializing:
            if method is not None and "id" in message:
                self._start_task(
                    self._write_error(message.get("id"), -32600, "initialization required")
                )
            return False
        return True

    def _start_task(self, coroutine: Any) -> None:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _handle_message(self, message: dict[str, Any], generation: int) -> None:
        method = message.get("method")
        request_id = message.get("id")
        expects_response = method is not None and "id" in message
        is_initialize = method == "initialize" and expects_response
        if generation != self._generation:
            await self._reject_expired_request(request_id, expects_response)
            return
        try:
            if not is_initialize:
                await self._initialization_done.wait()
                if generation != self._generation:
                    await self._reject_expired_request(request_id, expects_response)
                    return
                if not self._initialized:
                    if expects_response:
                        await self._write_error(request_id, -32000, "upstream is not initialized")
                    return
            content = _encode_line(message).rstrip(b"\n")
            protocol = None if is_initialize else self._protocol_version
            if self.transport == "http-sse":
                connector = cast(LegacyHTTPSSEConnector, self.connector)
                if expects_response:
                    self._legacy_pending.add(_message_key(request_id))
                    self._legacy_drained.clear()
                response = await connector.post(content)
            else:
                connector = cast(StreamableHTTPConnector, self.connector)
                response = await connector.send("POST", content=content, protocol_version=protocol)
            try:
                if self.transport == "http-sse":
                    await self._handle_legacy_post(response, message)
                else:
                    await self._handle_streamable_post(response, message, generation)
            finally:
                await response.aclose()
        except (httpx.HTTPError, LegacyHTTPError, TimeoutError, UnicodeError, ValueError):
            if generation != self._generation:
                await self._reject_expired_request(request_id, expects_response)
                return
            if expects_response:
                self._discard_legacy_request(request_id)
                await self._write_error(request_id, -32000, "upstream HTTP request failed")
            if is_initialize:
                self._mark_initialization_failed()

    async def _handle_legacy_post(self, response: httpx.Response, outgoing: dict[str, Any]) -> None:
        connector = cast(LegacyHTTPSSEConnector, self.connector)
        body = await response.aread()
        message = _decode_object(body)
        connector.observe_response(response.status_code, response.headers, body, message)
        if 200 <= response.status_code < 300:
            return
        if outgoing.get("method") is not None and "id" in outgoing:
            if message is not None and "error" in message:
                await self._emit(message, observe=False)
            else:
                await self._write_error(outgoing["id"], -32000, "upstream rejected the message")
        if outgoing.get("method") == "initialize":
            self._mark_initialization_failed()
        if "id" in outgoing:
            self._discard_legacy_request(outgoing["id"])

    async def _handle_streamable_post(
        self, response: httpx.Response, outgoing: dict[str, Any], generation: int
    ) -> None:
        connector = cast(StreamableHTTPConnector, self.connector)
        expects_response = outgoing.get("method") is not None and "id" in outgoing
        content_type = (
            (response.headers.get("content-type") or "").partition(";")[0].strip().lower()
        )
        if response.status_code < 400 and content_type == "text/event-stream":
            received = await self._consume_post_sse(response, outgoing, generation)
            if generation != self._generation:
                await self._reject_expired_request(outgoing.get("id"), expects_response)
                return
            if expects_response and not received and not self._initialization_done.is_set():
                await self._write_error(outgoing["id"], -32000, "upstream SSE stream ended")
                if outgoing.get("method") == "initialize":
                    self._mark_initialization_failed()
            elif expects_response and not received and not self._is_response_completed(outgoing):
                await self._write_error(outgoing["id"], -32000, "upstream SSE stream ended")
            return

        body = await response.aread()
        if generation != self._generation:
            await self._reject_expired_request(outgoing.get("id"), expects_response)
            return
        message = _decode_object(body)
        connector.observe_response(response.status_code, response.headers, body, message)
        if response.status_code == 404 and connector.upstream_session_id is not None:
            await self._expire_streamable_session(generation)
            if expects_response:
                await self._write_error(outgoing["id"], -32000, "upstream MCP session expired")
            return
        if not expects_response:
            if response.status_code >= 400 and outgoing.get("method") == "initialize":
                self._mark_initialization_failed()
            return
        if message is not None:
            await self._emit(message, observe=False, generation=generation)
            return
        if response.status_code == 202:
            await self._write_error(outgoing["id"], -32000, "upstream returned no response")
        elif response.status_code >= 400:
            await self._write_error(outgoing["id"], -32000, "upstream returned an HTTP error")
        else:
            await self._write_error(outgoing["id"], -32603, "invalid upstream JSON response")
        if outgoing.get("method") == "initialize":
            self._mark_initialization_failed()

    async def _reject_expired_request(self, request_id: Any, expects_response: bool) -> None:
        if expects_response:
            await self._write_error(request_id, -32000, "upstream MCP session expired")

    async def _expire_streamable_session(self, generation: int) -> None:
        """End one upstream session without reconnecting or replaying its requests."""

        if generation != self._generation:
            return
        connector = cast(StreamableHTTPConnector, self.connector)
        connector.expire_session()
        self._generation += 1
        previous_initialization = self._initialization_done
        previous_initialization.set()
        self._initialization_done = asyncio.Event()
        self._initializing = False
        self._initialized = False
        self._initialization_id = None
        self._requested_protocol = None
        self._protocol_version = None
        listener = self._listener_task
        self._listener_task = None
        self._listener_started = False
        if listener is not None and listener is not asyncio.current_task():
            listener.cancel()

    async def _consume_post_sse(
        self, response: httpx.Response, outgoing: dict[str, Any], generation: int
    ) -> bool:
        parser = SSEParser(self.max_event_size)
        expected_key = _message_key(outgoing.get("id"))
        expects_response = outgoing.get("method") is not None and "id" in outgoing
        received = False
        async for chunk in response.aiter_bytes():
            for event in parser.feed(chunk):
                if event.event != "message":
                    continue
                message = _decode_object(event.data)
                if message is None:
                    continue
                await self._emit(message, generation=generation)
                if (
                    expects_response
                    and "method" not in message
                    and "id" in message
                    and _message_key(message["id"]) == expected_key
                ):
                    received = True
                    return True
        for event in parser.finish():
            if event.event != "message":
                continue
            message = _decode_object(event.data)
            if message is None:
                continue
            await self._emit(message, generation=generation)
            if (
                expects_response
                and "method" not in message
                and "id" in message
                and _message_key(message["id"]) == expected_key
            ):
                received = True
        return received

    def _is_response_completed(self, outgoing: dict[str, Any]) -> bool:
        if outgoing.get("method") == "initialize":
            return self._initialization_done.is_set()
        return False

    async def _emit(
        self,
        message: dict[str, Any],
        *,
        observe: bool = True,
        generation: int | None = None,
    ) -> None:
        if generation is not None and generation != self._generation:
            return
        if observe:
            self.connector.observe_message(message)
        await self._write(_encode_line(message))
        if "method" not in message and "id" in message:
            self._discard_legacy_request(message["id"])
        if (
            self._initialization_id is not None
            and "method" not in message
            and "id" in message
            and _message_key(message["id"]) == self._initialization_id
            and not self._initialization_done.is_set()
        ):
            result = message.get("result")
            if "error" not in message and isinstance(result, dict):
                protocol = result.get("protocolVersion")
                self._protocol_version = (
                    protocol if isinstance(protocol, str) else self._requested_protocol
                )
                self._initialized = True
                self._initialization_done.set()
                if self.transport == "streamable-http":
                    self._ensure_streamable_listener()
            else:
                self._mark_initialization_failed()

    def _discard_legacy_request(self, request_id: Any) -> None:
        if self.transport != "http-sse":
            return
        self._legacy_pending.discard(_message_key(request_id))
        if not self._legacy_pending:
            self._legacy_drained.set()

    def _mark_initialization_failed(self) -> None:
        self._initialized = False
        self._exit_code = 1
        self._initialization_done.set()

    def _ensure_streamable_listener(self) -> None:
        if self._listener_started:
            return
        self._listener_started = True
        task = asyncio.create_task(self._listen_streamable(self._generation))
        self._listener_task = task
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    def _start_background(self, coroutine: Any) -> None:
        task = asyncio.create_task(coroutine)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _listen_streamable(self, generation: int) -> None:
        connector = cast(StreamableHTTPConnector, self.connector)
        try:
            response = await connector.send("GET", protocol_version=self._protocol_version)
            try:
                if generation != self._generation:
                    return
                content_type = (
                    (response.headers.get("content-type") or "").partition(";")[0].strip().lower()
                )
                if response.status_code == 405:
                    return
                if response.status_code == 404 and connector.upstream_session_id is not None:
                    body = await response.aread()
                    connector.observe_response(response.status_code, response.headers, body)
                    await self._expire_streamable_session(generation)
                    return
                if response.status_code != 200 or content_type != "text/event-stream":
                    body = await response.aread()
                    connector.observe_response(response.status_code, response.headers, body)
                    return
                parser = SSEParser(self.max_event_size)
                async for chunk in response.aiter_bytes():
                    for event in parser.feed(chunk):
                        await self._emit_event(event.data, event.event, generation=generation)
                for event in parser.finish():
                    await self._emit_event(event.data, event.event, generation=generation)
            finally:
                await response.aclose()
        except (httpx.HTTPError, UnicodeError, ValueError):
            self._log("warning: upstream SSE listener stopped")

    async def _listen_legacy(self) -> None:
        connector = cast(LegacyHTTPSSEConnector, self.connector)
        try:
            async for event in connector.events():
                await self._emit_event(event.data, event.event)
        except (httpx.HTTPError, LegacyHTTPError, UnicodeError, ValueError):
            self._log("warning: legacy upstream SSE stream stopped")
            await self._legacy_stream_ended()
        else:
            await self._legacy_stream_ended()

    async def _legacy_stream_ended(self) -> None:
        pending = list(self._legacy_pending)
        self._legacy_pending.clear()
        self._legacy_drained.set()
        for encoded_id in pending:
            await self._write_error(json.loads(encoded_id), -32000, "legacy SSE stream ended")
        if not self._initialization_done.is_set():
            self._mark_initialization_failed()

    async def _emit_event(
        self, data: bytes, event_type: str, *, generation: int | None = None
    ) -> None:
        if event_type != "message":
            return
        message = _decode_object(data)
        if message is not None:
            await self._emit(message, generation=generation)

    async def _write_error(self, request_id: Any, code: int, message: str) -> None:
        await self._write(
            _encode_line(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": code, "message": message},
                }
            )
        )

    async def _reject_requests(self, message: str) -> int:
        async for line in _stdin_lines(asyncio.get_running_loop(), self.stdin or sys.stdin.buffer):
            try:
                request = json.loads(line)
            except (UnicodeError, ValueError):
                continue
            if isinstance(request, dict) and "id" in request and "method" in request:
                await self._write_error(request["id"], -32000, message)
                return 1
        return 1

    async def _finish_tasks(self) -> None:
        tasks = list(self._tasks)

        async def finish() -> None:
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            if self.transport == "http-sse" and self._legacy_pending:
                await self._legacy_drained.wait()

        waiter = asyncio.create_task(finish())
        try:
            await asyncio.wait_for(asyncio.shield(waiter), self.shutdown_timeout)
        except TimeoutError:
            self._exit_code = 1
            waiter.cancel()
            for task in tasks:
                task.cancel()
            await asyncio.gather(waiter, *tasks, return_exceptions=True)

    async def _close_connector(self) -> None:
        with suppress(httpx.HTTPError, RuntimeError, TimeoutError):
            await asyncio.wait_for(self.connector.aclose(), self.shutdown_timeout)


__all__ = ["StdioHTTPProxy"]
