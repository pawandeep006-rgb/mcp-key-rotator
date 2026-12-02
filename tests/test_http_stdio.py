from __future__ import annotations

import asyncio
import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx

from mcp_key_rotator.http_stdio import StdioHTTPProxy
from mcp_key_rotator.models import FailureKind, KeyStatus, ServerConfig
from mcp_key_rotator.registry import KeyRegistry

from .helpers import make_config, make_provider


def initialize() -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": "init",
        "method": "initialize",
        "params": {"protocolVersion": "2025-06-18"},
    }


def initialized() -> dict[str, Any]:
    return {"jsonrpc": "2.0", "method": "notifications/initialized"}


def tool_call(request_id: int, mode: str = "ok") -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {"name": "fake", "arguments": {"mode": mode}},
    }


def encode_input(messages: list[dict[str, Any]]) -> bytes:
    return b"".join(json.dumps(message).encode() + b"\n" for message in messages)


def decode_output(output: bytes) -> list[dict[str, Any]]:
    return [json.loads(line) for line in output.splitlines()]


def json_response(
    request: httpx.Request, value: dict[str, Any], status: int = 200
) -> httpx.Response:
    return httpx.Response(
        status,
        request=request,
        headers={"Content-Type": "application/json"},
        content=json.dumps(value).encode(),
    )


def result_message(request_id: Any, text: str = "key_1") -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "result": {"content": [{"type": "text", "text": text}]},
    }


class QueueStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes] | None = None, *, eof: bool = False):
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        for chunk in chunks or []:
            self.queue.put_nowait(chunk)
        if eof:
            self.queue.put_nowait(None)
        self.closed = False

    async def __aiter__(self):
        while True:
            chunk = await self.queue.get()
            if chunk is None:
                return
            yield chunk

    async def aclose(self) -> None:
        self.closed = True
        self.queue.put_nowait(None)

    def event(self, message: dict[str, Any], *, event: str = "message") -> None:
        self.queue.put_nowait(f"event: {event}\ndata: {json.dumps(message)}\n\n".encode())


class StreamableTransport:
    def __init__(self):
        self.records: list[dict[str, Any]] = []
        self.get_stream: QueueStream | None = None
        self.get_messages: list[dict[str, Any]] = []
        self.sse_streams: list[QueueStream] = []
        self.initialize_sse = False

    async def handler(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            self.records.append(self.record(request, None))
            self.get_stream = QueueStream()
            for message in self.get_messages:
                self.get_stream.event(message)
            return httpx.Response(
                200,
                request=request,
                headers={"Content-Type": "text/event-stream"},
                stream=self.get_stream,
            )
        body = await request.aread()
        message = json.loads(body)
        self.records.append(self.record(request, message))
        method = message.get("method")
        if method == "initialize":
            response = {
                "jsonrpc": "2.0",
                "id": message["id"],
                "result": {"protocolVersion": "2025-06-18", "keyName": "key_1"},
            }
            if self.initialize_sse:
                stream = QueueStream()
                stream.event(response)
                stream.queue.put_nowait(None)
                self.sse_streams.append(stream)
                return httpx.Response(
                    200,
                    request=request,
                    headers={
                        "Content-Type": "text/event-stream",
                        "MCP-Session-Id": "upstream-key-1",
                    },
                    stream=stream,
                )
            reply = json_response(request, response)
            reply.headers["MCP-Session-Id"] = "upstream-key-1"
            return reply
        if "id" not in message or method is None:
            return httpx.Response(202, request=request)
        mode = message.get("params", {}).get("arguments", {}).get("mode", "ok")
        if mode == "expire":
            return json_response(request, {"error": "session gone"}, 404)
        if mode == "rate":
            return json_response(
                request,
                {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "error": {"code": 429, "message": "rate limit reached"},
                },
                429,
            )
        if mode in {"sse", "sse_large", "hang"}:
            stream = QueueStream()
            if mode == "sse":
                stream.event(
                    {
                        "jsonrpc": "2.0",
                        "id": "server-1",
                        "method": "sampling/createMessage",
                        "params": {"messages": []},
                    }
                )
                stream.event(result_message(message["id"]))
            elif mode == "sse_large":
                stream.event(result_message(message["id"], "x" * 2_000_000))
            if mode != "hang":
                stream.queue.put_nowait(None)
            self.sse_streams.append(stream)
            return httpx.Response(
                200,
                request=request,
                headers={"Content-Type": "text/event-stream"},
                stream=stream,
            )
        text = "x" * 2_000_000 if mode == "large" else "key_1"
        return json_response(request, result_message(message["id"], text))

    @staticmethod
    def record(request: httpx.Request, message: dict[str, Any] | None) -> dict[str, Any]:
        return {
            "http_method": request.method,
            "method": message.get("method") if message else None,
            "id": message.get("id") if message else None,
            "arguments": message.get("params", {}).get("arguments") if message else None,
            "authorization": request.headers.get("authorization"),
            "session": request.headers.get("mcp-session-id"),
            "protocol": request.headers.get("mcp-protocol-version"),
        }


class LegacyTransport:
    def __init__(self, endpoint: str = "/messages/?session_id=legacy-1", line_ending: str = "\n"):
        self.endpoint = endpoint
        self.line_ending = line_ending
        self.records: list[dict[str, Any]] = []
        self.stream: QueueStream | None = None

    async def handler(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            self.records.append(self.record(request, None))
            self.stream = QueueStream()
            ending = self.line_ending
            payload = f"event: endpoint{ending}data: {self.endpoint}{ending * 2}".encode()
            self.stream.queue.put_nowait(payload[:13])
            self.stream.queue.put_nowait(payload[13:])
            if ending == "\r":
                self.stream.queue.put_nowait(b":\r")
            return httpx.Response(
                200,
                request=request,
                headers={"Content-Type": "text/event-stream"},
                stream=self.stream,
            )
        body = await request.aread()
        message = json.loads(body)
        self.records.append(self.record(request, message))
        if message.get("method") == "initialize":
            assert self.stream is not None
            self.stream.event(
                {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "result": {"protocolVersion": "2024-11-05"},
                }
            )
        elif message.get("method") == "notifications/initialized":
            assert self.stream is not None
            self.stream.event(
                {
                    "jsonrpc": "2.0",
                    "id": "legacy-server",
                    "method": "roots/list",
                    "params": {},
                }
            )
        elif message.get("method") == "tools/call":
            assert self.stream is not None
            self.stream.event(result_message(message["id"], "legacy-key-1"))
        return httpx.Response(202, request=request)

    @staticmethod
    def record(request: httpx.Request, message: dict[str, Any] | None) -> dict[str, Any]:
        return {
            "http_method": request.method,
            "method": message.get("method") if message else None,
            "id": message.get("id") if message else None,
            "path": request.url.path,
            "query": parse_qs(request.url.query.decode()),
            "authorization": request.headers.get("authorization"),
            "session": request.headers.get("mcp-session-id"),
        }


class StdioHTTPProxyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self.temp.cleanup()

    def registry(self, transport: str, url: str) -> KeyRegistry:
        provider = make_provider(server=ServerConfig(transport=transport, url=url))
        return KeyRegistry(make_config(Path(self.temp.name) / f"{transport}.db", provider))

    def test_server_config_controls_credential_header_and_scheme(self) -> None:
        server = ServerConfig(
            transport="streamable-http",
            url="https://upstream.test/mcp",
            credential_header="X-API-Key",
            credential_scheme="",
        )
        provider = make_provider(server=server)
        registry = KeyRegistry(make_config(Path(self.temp.name) / "headers.db", provider))
        proxy = StdioHTTPProxy("test", registry, server)
        self.assertEqual(proxy.connector.credential_header, "X-API-Key")
        self.assertEqual(proxy.connector.credential_scheme, "")

    async def run_proxy(
        self,
        kind: str,
        handler: Any,
        messages: list[dict[str, Any]],
        *,
        registry: KeyRegistry | None = None,
        shutdown_timeout: float = 1.0,
    ) -> tuple[int, bytes, str, KeyRegistry]:
        url = "http://upstream.test/sse" if kind == "http-sse" else "http://upstream.test/mcp"
        registry = registry or self.registry(kind, url)
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        stdout = io.BytesIO()
        stderr = io.StringIO()
        proxy = StdioHTTPProxy(
            "test",
            registry,
            registry.provider("test").server,
            client=client,
            stdin=io.BytesIO(encode_input(messages)),
            stdout=stdout,
            stderr=stderr,
            shutdown_timeout=shutdown_timeout,
        )
        try:
            code = await asyncio.wait_for(proxy.run(), timeout=5)
        finally:
            await client.aclose()
        return code, stdout.getvalue(), stderr.getvalue(), registry

    async def test_streamable_stdio_forwards_session_protocol_and_server_requests(self) -> None:
        upstream = StreamableTransport()
        upstream.get_messages = [
            {
                "jsonrpc": "2.0",
                "id": "get-server",
                "method": "roots/list",
                "params": {},
            }
        ]
        server_response = {
            "jsonrpc": "2.0",
            "id": "server-1",
            "result": {"content": []},
        }
        get_response = {"jsonrpc": "2.0", "id": "get-server", "result": {"roots": []}}
        code, output, errors, registry = await self.run_proxy(
            "streamable-http",
            upstream.handler,
            [
                initialize(),
                initialized(),
                tool_call(1, "sse"),
                server_response,
                get_response,
            ],
        )
        self.assertEqual(code, 0, errors)
        messages = decode_output(output)
        by_id = {message.get("id"): message for message in messages}
        self.assertIn("init", by_id)
        self.assertEqual(by_id["server-1"]["method"], "sampling/createMessage")
        self.assertEqual(by_id["get-server"]["method"], "roots/list")
        self.assertEqual(by_id[1]["result"]["content"][0]["text"], "key_1")
        self.assertEqual(self.registry_success_count(registry), 1)

        posts = [record for record in upstream.records if record["http_method"] == "POST"]
        self.assertIsNone(posts[0]["session"])
        self.assertIsNone(posts[0]["protocol"])
        self.assertTrue(all(record["session"] == "upstream-key-1" for record in posts[1:]))
        self.assertTrue(all(record["protocol"] == "2025-06-18" for record in posts[1:]))
        self.assertTrue(all(record["authorization"] == "Bearer test-secret-1" for record in posts))
        self.assertTrue(any(record["id"] == "server-1" for record in posts))
        self.assertIsNotNone(upstream.get_stream)
        self.assertNotIn("test-secret-1", errors)

    async def test_streamable_initialize_sse_and_large_json_and_sse_messages(self) -> None:
        upstream = StreamableTransport()
        upstream.initialize_sse = True
        code, output, errors, _ = await self.run_proxy(
            "streamable-http",
            upstream.handler,
            [initialize(), initialized(), tool_call(1, "large"), tool_call(2, "sse_large")],
        )
        self.assertEqual(code, 0, errors)
        by_id = {message.get("id"): message for message in decode_output(output)}
        self.assertEqual(by_id["init"]["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(len(by_id[1]["result"]["content"][0]["text"]), 2_000_000)
        self.assertEqual(len(by_id[2]["result"]["content"][0]["text"]), 2_000_000)

    async def test_http_failure_is_not_replayed_or_rotated(self) -> None:
        upstream = StreamableTransport()
        code, output, errors, registry = await self.run_proxy(
            "streamable-http",
            upstream.handler,
            [initialize(), initialized(), tool_call(7, "rate")],
        )
        self.assertEqual(code, 0, errors)
        by_id = {message.get("id"): message for message in decode_output(output)}
        self.assertEqual(by_id[7]["error"]["code"], 429)
        rates = [record for record in upstream.records if record["arguments"] == {"mode": "rate"}]
        self.assertEqual(len(rates), 1)
        view = registry.views("test")[0]
        self.assertEqual(view.reason, FailureKind.RATE_LIMITED.value)
        self.assertEqual(view.status, KeyStatus.ACTIVE)

    async def test_streamable_404_expires_session_without_replay_and_allows_reinitialize(
        self,
    ) -> None:
        upstream = StreamableTransport()
        registry = self.registry("streamable-http", "http://upstream.test/mcp")
        client = httpx.AsyncClient(transport=httpx.MockTransport(upstream.handler))
        stdout = io.BytesIO()
        proxy = StdioHTTPProxy(
            "test",
            registry,
            registry.provider("test").server,
            client=client,
            stdout=stdout,
            stderr=io.StringIO(),
        )
        reinitialize = initialize()
        reinitialize["id"] = "reinit"
        try:
            await proxy.connector.start()
            for message in (
                initialize(),
                initialized(),
                tool_call(7, "expire"),
                reinitialize,
                initialized(),
                tool_call(8),
            ):
                self.assertTrue(proxy._prepare_input(message))
                await proxy._handle_message(message, proxy._generation)
            # A late result from the expired generation must not cross the boundary.
            await proxy._emit(result_message(99, "old-session"), generation=0)
        finally:
            for task in list(proxy._background):
                task.cancel()
            await asyncio.gather(*proxy._background, return_exceptions=True)
            await proxy.connector.aclose()
            await client.aclose()

        messages = decode_output(stdout.getvalue())
        by_id = {message.get("id"): message for message in messages}
        self.assertIn("expired", by_id[7]["error"]["message"])
        self.assertEqual(sum(message.get("id") == 7 for message in messages), 1)
        self.assertEqual(by_id["reinit"]["result"]["protocolVersion"], "2025-06-18")
        self.assertIn("result", by_id[8])
        self.assertNotIn(99, by_id)
        posts = [record for record in upstream.records if record["http_method"] == "POST"]
        initializations = [record for record in posts if record["method"] == "initialize"]
        expirations = [record for record in posts if record["arguments"] == {"mode": "expire"}]
        self.assertEqual(len(initializations), 2)
        self.assertIsNone(initializations[1]["session"])
        self.assertEqual(len(expirations), 1)
        self.assertTrue(all(record["authorization"] == "Bearer test-secret-1" for record in posts))

    async def test_bounded_shutdown_cancels_an_unfinished_sse_request(self) -> None:
        upstream = StreamableTransport()
        started = time.monotonic()
        code, output, _, _ = await self.run_proxy(
            "streamable-http",
            upstream.handler,
            [initialize(), initialized(), tool_call(1, "hang")],
            shutdown_timeout=0.05,
        )
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(code, 1)
        self.assertIn("init", {message.get("id") for message in decode_output(output)})
        self.assertTrue(upstream.sse_streams[-1].closed)

    async def test_no_eligible_keys_returns_stdio_error(self) -> None:
        upstream = StreamableTransport()
        registry = self.registry("streamable-http", "http://upstream.test/mcp")
        for view in registry.views("test"):
            registry.mark("test", view.name, KeyStatus.EXHAUSTED)
        code, output, errors, _ = await self.run_proxy(
            "streamable-http", upstream.handler, [initialize()], registry=registry
        )
        self.assertEqual(code, 1)
        self.assertEqual(decode_output(output)[0]["id"], "init")
        self.assertIn("no eligible", decode_output(output)[0]["error"]["message"])
        self.assertEqual(upstream.records, [])
        self.assertNotIn("test-secret", errors)

    async def test_legacy_negotiates_same_origin_endpoint_and_routes_sse(self) -> None:
        upstream = LegacyTransport()
        response = {"jsonrpc": "2.0", "id": "legacy-server", "result": {"roots": []}}
        code, output, errors, registry = await self.run_proxy(
            "http-sse",
            upstream.handler,
            [initialize(), initialized(), tool_call(4), response],
        )
        self.assertEqual(code, 0, errors)
        by_id = {message.get("id"): message for message in decode_output(output)}
        self.assertEqual(by_id["init"]["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(by_id["legacy-server"]["method"], "roots/list")
        self.assertEqual(by_id[4]["result"]["content"][0]["text"], "legacy-key-1")
        self.assertEqual(self.registry_success_count(registry), 1)

        posts = [record for record in upstream.records if record["http_method"] == "POST"]
        self.assertEqual(len(posts), 4)
        self.assertTrue(all(record["path"] == "/messages/" for record in posts))
        self.assertTrue(all(record["query"] == {"session_id": ["legacy-1"]} for record in posts))
        self.assertTrue(all(record["authorization"] == "Bearer test-secret-1" for record in posts))
        self.assertTrue(all(record["session"] is None for record in posts))
        self.assertTrue(any(record["id"] == "legacy-server" for record in posts))
        self.assertEqual(
            len([record for record in upstream.records if record["http_method"] == "GET"]),
            1,
        )

    async def test_legacy_negotiates_cr_only_endpoint_event(self) -> None:
        upstream = LegacyTransport(line_ending="\r")
        code, output, errors, _ = await self.run_proxy(
            "http-sse", upstream.handler, [initialize(), tool_call(3)]
        )
        self.assertEqual(code, 0, errors)
        by_id = {message.get("id"): message for message in decode_output(output)}
        self.assertEqual(by_id["init"]["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(by_id[3]["result"]["content"][0]["text"], "legacy-key-1")

    async def test_legacy_cross_origin_endpoint_is_rejected_before_post(self) -> None:
        upstream = LegacyTransport("https://evil.example/messages")
        code, output, errors, _ = await self.run_proxy(
            "http-sse", upstream.handler, [initialize(), tool_call(1)]
        )
        self.assertEqual(code, 1)
        messages = decode_output(output)
        self.assertEqual(messages[0]["id"], "init")
        self.assertIn("negotiation failed", messages[0]["error"]["message"])
        self.assertEqual(len(upstream.records), 1)
        self.assertEqual(upstream.records[0]["http_method"], "GET")
        self.assertNotIn("test-secret-1", errors)
        self.assertNotIn("test-secret-1", output.decode())

    @staticmethod
    def registry_success_count(registry: KeyRegistry) -> int:
        return registry.views("test")[0].success_count


if __name__ == "__main__":
    unittest.main()
