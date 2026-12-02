from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from mcp_key_rotator.adapters import ProviderAdapter
from mcp_key_rotator.http_proxy import (
    HTTPProxy,
    SSEParser,
    StreamableHTTPConnector,
    _SSEObserver,
)
from mcp_key_rotator.models import FailureKind, KeyStatus
from mcp_key_rotator.registry import KeyRegistry

from .helpers import make_config, make_provider


def initialize(mode: str = "ok") -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": "init",
        "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "mode": mode},
    }


def tool_call(request_id: int = 1, mode: str = "ok") -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {"name": "fake", "arguments": {"mode": mode}},
    }


class FakeUpstream:
    def __init__(self):
        self.records: list[dict[str, Any]] = []
        self.sse_chunks = False

    @property
    def app(self) -> Starlette:
        return Starlette(
            routes=[
                Route(
                    "/mcp",
                    self.endpoint,
                    methods=["GET", "POST", "DELETE"],
                )
            ]
        )

    @staticmethod
    def key_name(request: Request) -> str:
        authorization = request.headers.get("authorization", "")
        return {
            "Bearer test-secret-1": "key_1",
            "Bearer test-secret-2": "key_2",
            "Bearer test-secret-3": "key_3",
        }.get(authorization, "unknown")

    async def record(self, request: Request, body: dict[str, Any] | None = None) -> None:
        self.records.append(
            {
                "http_method": request.method,
                "method": body.get("method") if body else None,
                "mode": self._mode(body),
                "key": self.key_name(request),
                "authorization": request.headers.get("authorization"),
                "x_api_key": request.headers.get("x-api-key"),
                "x_client": request.headers.get("x-client"),
                "session": request.headers.get("mcp-session-id"),
                "last_event_id": request.headers.get("last-event-id"),
                "protocol": request.headers.get("mcp-protocol-version"),
                "accept": request.headers.get("accept"),
            }
        )

    @staticmethod
    def _mode(body: dict[str, Any] | None) -> str | None:
        if not body:
            return None
        params = body.get("params")
        if not isinstance(params, dict):
            return None
        if body.get("method") == "initialize":
            return params.get("mode")
        arguments = params.get("arguments")
        return arguments.get("mode") if isinstance(arguments, dict) else None

    async def endpoint(self, request: Request) -> Response:
        if request.method == "GET":
            await self.record(request)
            session = request.headers.get("mcp-session-id", "stateless")
            message = {
                "jsonrpc": "2.0",
                "method": "notifications/message",
                "params": {"session": session},
            }
            payload = f"id: event-1\nevent: message\ndata: {json.dumps(message)}\n\n".encode()
            return StreamingResponse([payload], media_type="text/event-stream")
        if request.method == "DELETE":
            await self.record(request)
            return Response(status_code=204)

        body = await request.json()
        await self.record(request, body)
        key = self.key_name(request)
        mode = self._mode(body)
        method = body.get("method")
        if method == "initialize":
            if mode == "error":
                return JSONResponse(
                    {
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "error": {"code": -32000, "message": "initialization rejected"},
                    },
                    headers={"MCP-Session-Id": f"upstream-{key}"},
                )
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"protocolVersion": "2025-06-18", "keyName": key},
                },
                headers={"MCP-Session-Id": f"upstream-{key}"},
            )
        if "id" not in body:
            return Response(status_code=202)
        if mode == "rate":
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "error": {"code": 429, "message": "rate limit reached"},
                },
                status_code=429,
                headers={"Retry-After": "2"},
            )
        if mode == "invalid":
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "error": {"code": 401, "message": "invalid API key"},
                },
                status_code=401,
            )
        if mode == "sse":
            message = {
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {"content": [{"type": "text", "text": key}]},
            }
            encoded = f"id: call-9\nevent: message\ndata: {json.dumps(message)}\n\n".encode()
            chunks = [encoded[:17], encoded[17:]] if self.sse_chunks else [encoded]
            return StreamingResponse(chunks, media_type="text/event-stream")
        if mode == "sse_error":
            message = {
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": "monthly quota exceeded"}],
                },
            }
            payload = f"event: message\ndata: {json.dumps(message)}\n\n".encode()
            return StreamingResponse([payload], media_type="text/event-stream")
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {"content": [{"type": "text", "text": key}]},
            }
        )


class SSEFramingTests(unittest.TestCase):
    def test_all_sse_line_endings_across_single_byte_chunks(self) -> None:
        message = b'{"jsonrpc":"2.0","id":1,"result":{}}'
        for ending in (b"\r", b"\n", b"\r\n"):
            with self.subTest(ending=ending):
                payload = b"event: message" + ending + b"data: " + message + ending * 2
                parser = SSEParser()
                events = []
                for byte in payload:
                    events.extend(parser.feed(bytes([byte])))
                events.extend(parser.finish())
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0].data, message)

    def test_finish_and_observer_accept_final_cr_only_event(self) -> None:
        payload = b'event: message\rdata: {"jsonrpc":"2.0","id":2,"result":{}}\r\r'
        parser = SSEParser()
        self.assertEqual(parser.feed(payload), [])
        self.assertEqual(len(parser.finish()), 1)
        observer = _SSEObserver()
        self.assertEqual(observer.feed(payload), [])
        self.assertEqual(observer.finish()[0]["id"], 2)


class HTTPProxyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        provider = make_provider()
        self.registry = KeyRegistry(make_config(Path(self.temp.name) / "state.db", provider))
        self.upstream = FakeUpstream()
        self.upstream_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.upstream.app),
            base_url="http://upstream.test",
        )
        self.proxy = HTTPProxy(
            "test",
            self.registry,
            "http://upstream.test/mcp",
            upstream_client=self.upstream_client,
        )
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.proxy.app, client=("127.0.0.1", 12345)),
            base_url="http://localhost:8765",
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        await self.proxy.aclose()
        await self.upstream_client.aclose()
        self.temp.cleanup()

    async def initialize(self, client: httpx.AsyncClient | None = None) -> httpx.Response:
        return await (client or self.client).post(
            "/mcp",
            json=initialize(),
            headers={"Accept": "application/json, text/event-stream"},
        )

    async def call(self, local_id: str, mode: str = "ok", request_id: int = 1) -> httpx.Response:
        return await self.client.post(
            "/mcp",
            json=tool_call(request_id, mode),
            headers={
                "MCP-Session-Id": local_id,
                "MCP-Protocol-Version": "2025-06-18",
            },
        )

    async def test_streamable_http_json_sse_resume_and_delete(self) -> None:
        initialized = await self.initialize()
        self.assertEqual(initialized.status_code, 200)
        local_id = initialized.headers["MCP-Session-Id"]
        self.assertNotEqual(local_id, "upstream-key_1")
        self.assertEqual(initialized.json()["result"]["keyName"], "key_1")
        self.assertIsNone(self.upstream.records[0]["session"])
        self.assertEqual(self.upstream.records[0]["authorization"], "Bearer test-secret-1")

        notification = await self.client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers={
                "MCP-Session-Id": local_id,
                "MCP-Protocol-Version": "2025-06-18",
            },
        )
        self.assertEqual(notification.status_code, 202)
        self.assertEqual(self.upstream.records[-1]["session"], "upstream-key_1")

        called = await self.call(local_id)
        self.assertEqual(called.status_code, 200)
        self.assertEqual(called.json()["result"]["content"][0]["text"], "key_1")
        self.assertEqual(self.upstream.records[-1]["protocol"], "2025-06-18")
        self.assertIn("text/event-stream", self.upstream.records[-1]["accept"])
        self.assertEqual(self.registry.views("test")[0].success_count, 1)

        listening = await self.client.get(
            "/mcp",
            headers={"MCP-Session-Id": local_id, "Last-Event-ID": "event-0"},
        )
        self.assertEqual(listening.status_code, 200)
        self.assertIn(b"id: event-1", listening.content)
        self.assertIn(b"upstream-key_1", listening.content)
        self.assertEqual(self.upstream.records[-1]["last_event_id"], "event-0")
        self.assertEqual(self.upstream.records[-1]["session"], "upstream-key_1")

        deleted = await self.client.delete("/mcp", headers={"MCP-Session-Id": local_id})
        self.assertEqual(deleted.status_code, 204)
        self.assertEqual(self.upstream.records[-1]["http_method"], "DELETE")
        self.assertEqual(self.upstream.records[-1]["session"], "upstream-key_1")
        self.assertEqual(self.proxy.session_count, 0)
        expired = await self.client.get("/mcp", headers={"MCP-Session-Id": local_id})
        self.assertEqual(expired.status_code, 404)

    async def test_concurrent_sessions_pin_different_keys_without_cross_talk(self) -> None:
        first, second = await asyncio.gather(self.initialize(), self.initialize())
        first_id = first.headers["MCP-Session-Id"]
        second_id = second.headers["MCP-Session-Id"]
        self.assertNotEqual(first_id, second_id)
        self.assertNotEqual(first.json()["result"]["keyName"], second.json()["result"]["keyName"])

        first_call, second_call, first_get, second_get = await asyncio.gather(
            self.call(first_id, request_id=11),
            self.call(second_id, request_id=22),
            self.client.get("/mcp", headers={"MCP-Session-Id": first_id}),
            self.client.get("/mcp", headers={"MCP-Session-Id": second_id}),
        )
        self.assertEqual(
            first_call.json()["result"]["content"][0]["text"],
            first.json()["result"]["keyName"],
        )
        self.assertEqual(
            second_call.json()["result"]["content"][0]["text"],
            second.json()["result"]["keyName"],
        )
        self.assertIn(f"upstream-{first.json()['result']['keyName']}".encode(), first_get.content)
        self.assertIn(f"upstream-{second.json()['result']['keyName']}".encode(), second_get.content)
        self.assertNotEqual(first_get.content, second_get.content)

    async def test_post_sse_is_byte_forwarded_and_observed_across_chunks(self) -> None:
        self.upstream.sse_chunks = True
        initialized = await self.initialize()
        local_id = initialized.headers["MCP-Session-Id"]
        called = await self.call(local_id, "sse")
        self.assertEqual(called.status_code, 200)
        self.assertEqual(called.headers["MCP-Session-Id"], local_id)
        self.assertTrue(called.content.startswith(b"id: call-9\n"))
        self.assertEqual(
            json.loads(called.content.split(b"data: ", 1)[1].split(b"\n", 1)[0])["id"],
            1,
        )
        self.assertEqual(self.registry.views("test")[0].success_count, 1)

        failed = await self.call(local_id, "sse_error", request_id=2)
        self.assertEqual(failed.status_code, 200)
        view = self.registry.views("test")[0]
        self.assertEqual(view.status, KeyStatus.EXHAUSTED)
        self.assertEqual(view.reason, FailureKind.QUOTA_EXHAUSTED.value)

    async def test_http_failure_is_classified_without_retry_or_key_rotation(self) -> None:
        initialized = await self.initialize()
        local_id = initialized.headers["MCP-Session-Id"]
        response = await self.call(local_id, "rate")
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers["Retry-After"], "2")
        rate_records = [record for record in self.upstream.records if record["mode"] == "rate"]
        self.assertEqual(len(rate_records), 1)
        view = self.registry.views("test")[0]
        self.assertEqual(view.status, KeyStatus.ACTIVE)
        self.assertFalse(view.eligible)
        self.assertEqual(view.reason, FailureKind.RATE_LIMITED.value)

    async def test_invalid_credential_classification_marks_only_pinned_key(self) -> None:
        initialized = await self.initialize()
        response = await self.call(initialized.headers["MCP-Session-Id"], "invalid")
        self.assertEqual(response.status_code, 401)
        views = self.registry.views("test")
        self.assertEqual(views[0].status, KeyStatus.INVALID)
        self.assertEqual(views[1].status, KeyStatus.ACTIVE)
        self.assertEqual(
            len([record for record in self.upstream.records if record["mode"] == "invalid"]),
            1,
        )

    async def test_loopback_host_origin_and_bearer_auth_protections(self) -> None:
        self.proxy.auth_token = "local-proxy-token"
        unauthorized = await self.client.post("/mcp", json=initialize())
        self.assertEqual(unauthorized.status_code, 401)

        bad_origin = await self.client.post(
            "/mcp",
            json=initialize(),
            headers={
                "Authorization": "Bearer local-proxy-token",
                "Origin": "https://evil.example",
            },
        )
        self.assertEqual(bad_origin.status_code, 403)
        bad_host = await self.client.post(
            "/mcp",
            json=initialize(),
            headers={
                "Authorization": "Bearer local-proxy-token",
                "Host": "evil.example",
            },
        )
        self.assertEqual(bad_host.status_code, 403)

        remote_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.proxy.app, client=("192.0.2.10", 12345)),
            base_url="http://localhost:8765",
        )
        try:
            remote = await remote_client.post(
                "/mcp",
                json=initialize(),
                headers={"Authorization": "Bearer local-proxy-token"},
            )
            self.assertEqual(remote.status_code, 403)
        finally:
            await remote_client.aclose()
        self.assertEqual(self.upstream.records, [])

        allowed = await self.client.post(
            "/mcp",
            json=initialize(),
            headers={
                "Authorization": "Bearer local-proxy-token",
                "Origin": "http://localhost:8765",
            },
        )
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(self.upstream.records[0]["authorization"], "Bearer test-secret-1")
        self.assertNotIn("local-proxy-token", allowed.text)
        self.assertNotIn("test-secret-1", allowed.text)

    async def test_invalid_messages_unknown_sessions_and_body_limit(self) -> None:
        missing = await self.client.post("/mcp", json=tool_call())
        self.assertEqual(missing.status_code, 400)
        malformed = await self.client.post(
            "/mcp", content=b"{", headers={"Content-Type": "application/json"}
        )
        self.assertEqual(malformed.status_code, 400)
        batch = await self.client.post("/mcp", json=[initialize()])
        self.assertEqual(batch.status_code, 400)
        invalid_id = await self.client.post(
            "/mcp", json=tool_call(), headers={"MCP-Session-Id": "bad id"}
        )
        self.assertEqual(invalid_id.status_code, 400)
        unknown = await self.client.post(
            "/mcp", json=tool_call(), headers={"MCP-Session-Id": "unknown"}
        )
        self.assertEqual(unknown.status_code, 404)
        self.assertEqual(self.upstream.records, [])

        self.proxy.max_body_size = 8
        too_large = await self.client.post("/mcp", json=initialize())
        self.assertEqual(too_large.status_code, 413)

    async def test_failed_initialization_and_upstream_404_drop_local_session(self) -> None:
        failed = await self.client.post("/mcp", json=initialize("error"))
        self.assertEqual(failed.status_code, 200)
        self.assertIn("error", failed.json())
        self.assertNotIn("MCP-Session-Id", failed.headers)
        self.assertEqual(self.proxy.session_count, 0)

        initialized = await self.initialize()
        local_id = initialized.headers["MCP-Session-Id"]

        async def expire(request: Request) -> Response:
            del request
            return JSONResponse({"error": "gone"}, status_code=404)

        expiring_app = Starlette(routes=[Route("/mcp", expire, methods=["POST"])])
        old_transport = self.upstream_client._transport
        self.upstream_client._transport = httpx.ASGITransport(app=expiring_app)
        try:
            expired = await self.call(local_id)
            self.assertEqual(expired.status_code, 404)
            self.assertEqual(self.proxy.session_count, 0)
        finally:
            self.upstream_client._transport = old_transport

    async def test_no_eligible_keys_returns_safe_error_without_upstream_call(self) -> None:
        for view in self.registry.views("test"):
            self.registry.mark("test", view.name, KeyStatus.EXHAUSTED)
        response = await self.initialize()
        self.assertEqual(response.status_code, 503)
        self.assertIn("no eligible", response.json()["error"]["message"])
        self.assertNotIn("test-secret", response.text)
        self.assertEqual(self.upstream.records, [])

    async def test_adapter_errors_do_not_interrupt_or_log_credentials(self) -> None:
        class BrokenAdapter(ProviderAdapter):
            def classify_http(self, status, headers, body=None):
                raise RuntimeError("test-secret-1 must not appear in this log")

            def classify_message(self, message):
                raise RuntimeError("test-secret-1 must not appear in this log")

        self.proxy.adapter = BrokenAdapter()
        initialized = await self.initialize()
        with self.assertLogs("mcp_key_rotator.http_proxy", level="WARNING") as captured:
            response = await self.call(initialized.headers["MCP-Session-Id"], "invalid")
        self.assertEqual(response.status_code, 401)
        self.assertNotIn("test-secret-1", "\n".join(captured.output))

    async def test_direct_connector_supports_custom_credential_header(self) -> None:
        connector = StreamableHTTPConnector(
            "test",
            self.registry,
            "http://upstream.test/mcp",
            client=self.upstream_client,
            credential_header="X-API-Key",
            credential_scheme="",
            headers={"X-Client": "local-test"},
        )
        selected = await connector.start()
        self.assertIs(selected, await connector.start())
        response = await connector.send("POST", content=json.dumps(initialize()).encode())
        try:
            body = await response.aread()
            connector.observe_response(response.status_code, response.headers, body)
        finally:
            await response.aclose()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.upstream.records[-1]["key"], "unknown")
        self.assertIsNone(self.upstream.records[-1]["authorization"])
        self.assertEqual(self.upstream.records[-1]["x_api_key"], "test-secret-1")
        self.assertEqual(self.upstream.records[-1]["x_client"], "local-test")
        await connector.aclose()
        self.assertFalse(self.upstream_client.is_closed)


if __name__ == "__main__":
    unittest.main()
