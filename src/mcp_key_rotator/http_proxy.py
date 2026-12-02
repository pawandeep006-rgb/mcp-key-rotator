"""Pinned-key MCP Streamable HTTP client and loopback ASGI proxy.

The proxy implements the sessionful Streamable HTTP transport from protocol
versions 2025-03-26 and 2025-06-18.  It deliberately does not retry requests,
reconnect streams, or replay messages.  A downstream Last-Event-ID is passed
to the upstream server, which remains responsible for any resumability.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import secrets
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from hmac import compare_digest
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from .adapters import ProviderAdapter, extract_envelope, get_adapter
from .errors import NoEligibleKeysError
from .models import Classification, FailureKind, SelectedKey
from .registry import KeyRegistry

MCP_SESSION_HEADER = "MCP-Session-Id"
MCP_PROTOCOL_HEADER = "MCP-Protocol-Version"
LAST_EVENT_ID_HEADER = "Last-Event-ID"

_JSON_CONTENT_TYPE = "application/json"
_SSE_CONTENT_TYPE = "text/event-stream"
_DEFAULT_MAX_BODY_SIZE = 4 * 1024 * 1024
_DEFAULT_MAX_SSE_EVENT_SIZE = 1024 * 1024
_HEADER_NAME = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_HOP_BY_HOP_HEADERS = {
    "connection",
    "content-encoding",
    "content-length",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
_LOGGER = logging.getLogger(__name__)


def _json_key(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _decode_message(body: bytes) -> dict[str, Any] | None:
    try:
        message = json.loads(body)
    except (UnicodeError, ValueError):
        return None
    return message if isinstance(message, dict) else None


def _content_type(value: str | None) -> str:
    return (value or "").partition(";")[0].strip().lower()


def _valid_session_id(value: str) -> bool:
    return 0 < len(value) <= 1024 and all(0x21 <= ord(char) <= 0x7E for char in value)


def _valid_event_id(value: str) -> bool:
    return len(value) <= 4096 and all(char >= " " and char != "\x7f" for char in value)


def _is_loopback_hostname(hostname: str | None) -> bool:
    if hostname is None:
        return False
    normalized = hostname.rstrip(".").lower()
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def _host_from_authority(authority: str) -> str | None:
    """Parse an HTTP Host/authority without accepting userinfo or malformed ports."""

    value = authority.strip()
    if not value or "@" in value or any(char in value for char in "/\\#?"):
        return None
    if value.startswith("["):
        closing = value.find("]")
        if closing < 0:
            return None
        hostname = value[1:closing]
        remainder = value[closing + 1 :]
        if remainder and (not remainder.startswith(":") or not remainder[1:].isdigit()):
            return None
    else:
        if value.count(":") > 1:
            return None
        hostname, separator, port = value.partition(":")
        if separator and not port.isdigit():
            return None
    try:
        if hostname and ipaddress.ip_address(hostname).is_loopback:
            return hostname.rstrip(".").lower()
    except ValueError:
        pass
    return hostname.rstrip(".").lower() or None


def _json_rpc_error(request_id: Any, code: int, message: str, status: int) -> JSONResponse:
    return JSONResponse(
        {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}},
        status_code=status,
    )


def _http_error(
    message: str, status: int, headers: Mapping[str, str] | None = None
) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status, headers=dict(headers or {}))


def _relay_headers(response: httpx.Response, local_session_id: str) -> dict[str, str]:
    headers: dict[str, str] = {}
    for key, value in response.headers.multi_items():
        lowered = key.lower()
        if lowered in _HOP_BY_HOP_HEADERS or lowered == MCP_SESSION_HEADER.lower():
            continue
        headers[key] = value
    headers[MCP_SESSION_HEADER] = local_session_id
    return headers


class _SSEObserver:
    """Parse event data for health observations without changing forwarded bytes."""

    def __init__(self, max_event_size: int = _DEFAULT_MAX_SSE_EVENT_SIZE):
        self._parser = SSEParser(max_event_size)

    def feed(self, chunk: bytes) -> list[dict[str, Any]]:
        return self._messages(self._parser.feed(chunk))

    def finish(self) -> list[dict[str, Any]]:
        return self._messages(self._parser.finish())

    @staticmethod
    def _messages(events: list[SSEEvent]) -> list[dict[str, Any]]:
        messages = []
        for event in events:
            message = _decode_message(event.data)
            if message is not None:
                messages.append(message)
        return messages


@dataclass(frozen=True, slots=True)
class SSEEvent:
    """One parsed Server-Sent Event, with data left as original UTF-8 bytes."""

    data: bytes
    event: str = "message"
    event_id: str | None = None


class SSEParser:
    """Incrementally frame SSE events without re-encoding or replaying them."""

    def __init__(self, max_event_size: int | None = 64 * 1024 * 1024):
        if max_event_size is not None and max_event_size <= 0:
            raise ValueError("max_event_size must be positive or None")
        self.max_event_size = max_event_size
        self._buffer = b""
        self._data: list[bytes] = []
        self._event_size = 0
        self._event_type = "message"
        self._event_id: str | None = None
        self._last_event_id: str | None = None
        self._discard_line = False
        self._discard_event = False

    def feed(self, chunk: bytes) -> list[SSEEvent]:
        events: list[SSEEvent] = []
        self._buffer += chunk
        while True:
            line = self._pop_line(final=False)
            if line is None:
                if self.max_event_size is not None and len(self._buffer) > self.max_event_size:
                    self._buffer = b""
                    self._discard_line = True
                    self._discard_event = True
                break
            event = self._process_line(line)
            if event is not None:
                events.append(event)
        return events

    def finish(self) -> list[SSEEvent]:
        events: list[SSEEvent] = []
        while self._buffer:
            line = self._pop_line(final=True)
            if line is None:  # Defensive: final framing always consumes a line.
                break
            event = self._process_line(line)
            if event is not None:
                events.append(event)
        self._discard_line = False
        event = self._dispatch()
        if event is not None:
            events.append(event)
        return events

    def _pop_line(self, *, final: bool) -> bytes | None:
        """Pop a CR, LF, or CRLF line, retaining an ambiguous trailing CR."""

        cr = self._buffer.find(b"\r")
        lf = self._buffer.find(b"\n")
        endings = [index for index in (cr, lf) if index >= 0]
        if not endings:
            if not final:
                return None
            line = self._buffer
            self._buffer = b""
            return line
        index = min(endings)
        if self._buffer[index] == 13 and index + 1 == len(self._buffer) and not final:
            return None
        width = 2 if self._buffer[index : index + 2] == b"\r\n" else 1
        line = self._buffer[:index]
        self._buffer = self._buffer[index + width :]
        return line

    def _process_line(self, line: bytes) -> SSEEvent | None:
        if self._discard_line:
            self._discard_line = False
            if not line:
                self._reset_event()
            return None
        return self._line(line)

    def _line(self, line: bytes) -> SSEEvent | None:
        if not line:
            return self._dispatch()
        if line.startswith(b":"):
            return None
        field, separator, value = line.partition(b":")
        if separator and value.startswith(b" "):
            value = value[1:]
        if field == b"event":
            self._event_type = value.decode("utf-8", errors="replace") or "message"
        elif field == b"id" and b"\x00" not in value:
            self._event_id = value.decode("utf-8", errors="replace")
        elif field == b"data" and not self._discard_event:
            self._event_size += len(value) + 1
            if self.max_event_size is not None and self._event_size > self.max_event_size:
                self._data.clear()
                self._discard_event = True
            else:
                self._data.append(value)
        return None

    def _dispatch(self) -> SSEEvent | None:
        if self._event_id is not None:
            self._last_event_id = self._event_id
        data = self._data
        discarded = self._discard_event
        event_type = self._event_type
        event_id = self._last_event_id
        self._reset_event()
        if discarded or not data:
            return None
        return SSEEvent(b"\n".join(data), event_type, event_id)

    def _reset_event(self) -> None:
        self._data = []
        self._event_size = 0
        self._event_type = "message"
        self._event_id = None
        self._discard_event = False


class StreamableHTTPConnector:
    """One upstream MCP HTTP session with a credential pinned for its lifetime.

    ``send()`` performs exactly one HTTP request and returns a streaming httpx
    response.  The caller must close that response.  JSON and SSE responses can
    be passed to ``observe_response()`` and ``observe_message()`` respectively;
    HTTPProxy does this automatically.  An injected AsyncClient is never closed
    by this connector, which makes it suitable for local ASGI test transports.
    """

    def __init__(
        self,
        provider_name: str,
        registry: KeyRegistry,
        upstream_url: str,
        *,
        adapter: ProviderAdapter | None = None,
        client: httpx.AsyncClient | None = None,
        headers: Mapping[str, str] | None = None,
        credential_header: str = "Authorization",
        credential_scheme: str = "Bearer",
        request_timeout: float = 30.0,
    ):
        parsed = urlsplit(upstream_url)
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
        ):
            raise ValueError("upstream_url must be an HTTP(S) URL without userinfo or a fragment")
        if not _HEADER_NAME.fullmatch(credential_header):
            raise ValueError("credential_header is not a valid HTTP header name")
        if any(char in credential_scheme for char in "\r\n"):
            raise ValueError("credential_scheme contains invalid characters")
        if request_timeout <= 0:
            raise ValueError("request_timeout must be positive")

        self.provider = registry.provider(provider_name)
        self.registry = registry
        self.adapter = get_adapter(self.provider) if adapter is None else adapter
        self.upstream_url = upstream_url
        self.credential_header = credential_header
        self.credential_scheme = credential_scheme.strip()
        self.request_timeout = request_timeout
        self._client = client
        self._owns_client = client is None
        self._selected: SelectedKey | None = None
        self._closed = False
        self._start_lock = asyncio.Lock()
        self.upstream_session_id: str | None = None
        self._request_methods: dict[str, str] = {}
        self._static_headers: dict[str, str] = {}
        forbidden = {
            "host",
            "content-length",
            MCP_SESSION_HEADER.lower(),
            LAST_EVENT_ID_HEADER.lower(),
            credential_header.lower(),
        }
        for name, value in (headers or {}).items():
            if not _HEADER_NAME.fullmatch(name) or name.lower() in forbidden:
                raise ValueError(f"upstream header is not allowed: {name}")
            if any(char in value for char in "\r\n"):
                raise ValueError(f"upstream header value is invalid: {name}")
            self._static_headers[name] = value

    @property
    def selected(self) -> SelectedKey:
        if self._selected is None:
            raise RuntimeError("connector has not started")
        return self._selected

    async def start(self) -> SelectedKey:
        """Select once; all later requests use this exact credential."""

        if self._closed:
            raise RuntimeError("connector is closed")
        if self._selected is not None:
            return self._selected
        async with self._start_lock:
            if self._selected is not None:
                return self._selected
            if self._closed:
                raise RuntimeError("connector is closed")
            if self._client is None:
                # An SSE stream can legitimately stay idle indefinitely.  Connect,
                # write and pool timeouts remain bounded; read timeout is disabled.
                self._client = httpx.AsyncClient(
                    timeout=httpx.Timeout(self.request_timeout, read=None),
                    follow_redirects=False,
                )
            try:
                self._selected = self.registry.start_session(self.provider.name)
            except Exception:
                if self._owns_client and self._client is not None:
                    await self._client.aclose()
                    self._client = None
                raise
            return self._selected

    async def send(
        self,
        method: str,
        *,
        content: bytes | None = None,
        protocol_version: str | None = None,
        last_event_id: str | None = None,
    ) -> httpx.Response:
        """Send once without redirects, retries, reconnects, or replay."""

        return await self._send_to_url(
            self.upstream_url,
            method,
            content=content,
            protocol_version=protocol_version,
            last_event_id=last_event_id,
        )

    async def _send_to_url(
        self,
        url: str,
        method: str,
        *,
        content: bytes | None = None,
        protocol_version: str | None = None,
        last_event_id: str | None = None,
    ) -> httpx.Response:
        if self._closed:
            raise RuntimeError("connector is closed")
        method = method.upper()
        if method not in {"POST", "GET", "DELETE"}:
            raise ValueError("MCP HTTP method must be POST, GET, or DELETE")
        await self.start()
        if self._client is None:  # Defensive: start() always initializes it.
            raise RuntimeError("HTTP client is unavailable")

        headers = dict(self._static_headers)
        headers[self.credential_header] = (
            f"{self.credential_scheme} {self.selected.value}"
            if self.credential_scheme
            else self.selected.value
        )
        if method == "POST":
            headers["Accept"] = f"{_JSON_CONTENT_TYPE}, {_SSE_CONTENT_TYPE}"
            headers["Content-Type"] = _JSON_CONTENT_TYPE
        elif method == "GET":
            headers["Accept"] = _SSE_CONTENT_TYPE
        if protocol_version:
            headers[MCP_PROTOCOL_HEADER] = protocol_version
        if self.upstream_session_id:
            headers[MCP_SESSION_HEADER] = self.upstream_session_id
        if last_event_id is not None:
            if not _valid_event_id(last_event_id):
                raise ValueError("invalid Last-Event-ID")
            headers[LAST_EVENT_ID_HEADER] = last_event_id

        message = _decode_message(content) if method == "POST" and content else None
        is_initialize = bool(message and message.get("method") == "initialize")
        if message and "method" in message and "id" in message:
            try:
                key = _json_key(message["id"])
            except (TypeError, ValueError):
                pass
            else:
                self._request_methods[key] = str(message["method"])
                if len(self._request_methods) > 4096:
                    self._request_methods.pop(next(iter(self._request_methods)))

        request = self._client.build_request(method, url, content=content, headers=headers)
        try:
            response = await self._client.send(request, stream=True, follow_redirects=False)
            upstream_session_id = response.headers.get(MCP_SESSION_HEADER)
            if is_initialize and upstream_session_id is not None:
                if not _valid_session_id(upstream_session_id):
                    await response.aclose()
                    raise ValueError("upstream returned an invalid MCP session identifier")
                self.upstream_session_id = upstream_session_id
            return response
        except Exception:
            # A failed send has no safe replay semantics.  In particular, do not
            # try another key: the upstream may already have executed a tool call.
            raise

    def observe_response(
        self,
        status: int,
        headers: Mapping[str, str],
        body: bytes = b"",
        message: dict[str, Any] | None = None,
    ) -> None:
        """Classify one buffered response and record successful tool calls."""

        if self._selected is None:
            return
        parsed = message if message is not None else _decode_message(body)
        if status >= 400:
            classification = None
            body_value: Any = parsed
            if body_value is None and body:
                body_value = body.decode("utf-8", errors="replace")
            try:
                classification = self.adapter.classify_http(status, headers, body_value)
            except Exception:
                _LOGGER.warning("provider adapter failed to classify an HTTP response")
            if classification is not None:
                self._record_classification(classification)
                return
        if parsed is not None:
            self.observe_message(parsed, status=status)

    def observe_message(self, message: Mapping[str, Any], *, status: int = 200) -> None:
        """Observe a JSON-RPC response received in JSON or an SSE data field."""

        if self._selected is None:
            return
        method = None
        if "id" in message and "method" not in message:
            try:
                method = self._request_methods.pop(_json_key(message["id"]), None)
            except (TypeError, ValueError):
                method = None
        envelope = extract_envelope(message)
        if envelope is not None:
            try:
                classification = self.adapter.classify_message(message)
            except Exception:
                _LOGGER.warning("provider adapter failed to classify a JSON-RPC response")
                return
            if classification is not None and classification.kind != FailureKind.UNKNOWN:
                self._record_classification(classification)
            return
        if 200 <= status < 300 and method == "tools/call" and "result" in message:
            try:
                self.registry.record_success(self.selected)
            except Exception:
                _LOGGER.warning("failed to persist a successful HTTP tool observation")

    def _record_classification(self, classification: Classification | None) -> None:
        if classification is None or classification.kind == FailureKind.UNKNOWN:
            return
        try:
            self.registry.observe(self.selected, classification)
        except Exception:
            _LOGGER.warning("failed to persist an HTTP response observation")

    def expire_session(self) -> None:
        """Clear expired session state without selecting a key or replaying requests."""

        self.upstream_session_id = None
        self._request_methods.clear()

    async def aclose(self) -> None:
        """Close local resources; does not issue an implicit upstream DELETE."""

        self._closed = True
        if self._owns_client and self._client is not None:
            client = self._client
            self._client = None
            await client.aclose()

    async def __aenter__(self) -> StreamableHTTPConnector:
        await self.start()
        return self

    async def __aexit__(self, *_exception: object) -> None:
        await self.aclose()


class LegacyHTTPError(Exception):
    """Safe legacy HTTP+SSE negotiation or protocol failure."""


class LegacyHTTPSSEConnector:
    """Explicit MCP 2024-11-05 HTTP+SSE transport, separate from Streamable HTTP.

    Negotiation opens one authenticated GET and waits for its ``endpoint``
    event.  The resolved POST endpoint must retain the exact upstream origin;
    redirects and cross-origin credential forwarding are never attempted.
    """

    def __init__(
        self,
        provider_name: str,
        registry: KeyRegistry,
        upstream_url: str,
        *,
        adapter: ProviderAdapter | None = None,
        client: httpx.AsyncClient | None = None,
        headers: Mapping[str, str] | None = None,
        credential_header: str = "Authorization",
        credential_scheme: str = "Bearer",
        request_timeout: float = 30.0,
        max_event_size: int | None = 64 * 1024 * 1024,
    ):
        self._http = StreamableHTTPConnector(
            provider_name,
            registry,
            upstream_url,
            adapter=adapter,
            client=client,
            headers=headers,
            credential_header=credential_header,
            credential_scheme=credential_scheme,
            request_timeout=request_timeout,
        )
        self.upstream_url = upstream_url
        self.request_timeout = request_timeout
        self.max_event_size = max_event_size
        self.endpoint_url: str | None = None
        self._response: httpx.Response | None = None
        self._chunks: AsyncIterator[bytes] | None = None
        self._parser = SSEParser(max_event_size)
        self._pending: list[SSEEvent] = []
        self._start_lock = asyncio.Lock()
        self._closed = False

    @property
    def selected(self) -> SelectedKey:
        return self._http.selected

    @property
    def adapter(self) -> ProviderAdapter:
        return self._http.adapter

    async def start(self) -> SelectedKey:
        if self._closed:
            raise RuntimeError("connector is closed")
        if self.endpoint_url is not None:
            return self.selected
        async with self._start_lock:
            if self.endpoint_url is not None:
                return self.selected
            selected = await self._http.start()
            try:
                response = await self._http.send("GET")
                self._response = response
                if response.status_code != 200:
                    body = await asyncio.wait_for(response.aread(), self.request_timeout)
                    self._http.observe_response(response.status_code, response.headers, body)
                    raise LegacyHTTPError("legacy SSE negotiation returned an HTTP error")
                if _content_type(response.headers.get("content-type")) != _SSE_CONTENT_TYPE:
                    raise LegacyHTTPError("legacy SSE negotiation did not return an SSE stream")
                self._chunks = response.aiter_bytes().__aiter__()
                await self._negotiate_endpoint()
                return selected
            except (httpx.HTTPError, TimeoutError) as exc:
                await self.aclose()
                raise LegacyHTTPError("legacy SSE negotiation failed") from exc
            except Exception:
                await self.aclose()
                raise

    async def _negotiate_endpoint(self) -> None:
        if self._chunks is None:
            raise LegacyHTTPError("legacy SSE stream is unavailable")
        while True:
            try:
                chunk = await asyncio.wait_for(anext(self._chunks), self.request_timeout)
            except StopAsyncIteration as exc:
                raise LegacyHTTPError("legacy SSE stream ended before its endpoint event") from exc
            events = self._parser.feed(chunk)
            for index, event in enumerate(events):
                if event.event != "endpoint":
                    if event.data:
                        raise LegacyHTTPError("legacy SSE endpoint event was not first")
                    continue
                self._resolve_endpoint(event.data)
                self._pending.extend(events[index + 1 :])
                return

    def _resolve_endpoint(self, data: bytes) -> None:
        try:
            target = data.decode("utf-8").strip()
        except UnicodeError as exc:
            raise LegacyHTTPError("legacy SSE endpoint is not valid UTF-8") from exc
        if not target or any(char in target for char in "\r\n"):
            raise LegacyHTTPError("legacy SSE endpoint is empty or invalid")
        resolved = urljoin(self.upstream_url, target)
        try:
            base = urlsplit(self.upstream_url)
            parsed = urlsplit(resolved)
            base_origin = (
                base.scheme.lower(),
                base.hostname,
                base.port or (443 if base.scheme == "https" else 80),
            )
            target_origin = (
                parsed.scheme.lower(),
                parsed.hostname,
                parsed.port or (443 if parsed.scheme == "https" else 80),
            )
        except ValueError as exc:
            raise LegacyHTTPError("legacy SSE endpoint is invalid") from exc
        if (
            base_origin != target_origin
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
            or parsed.scheme.lower() not in {"http", "https"}
        ):
            raise LegacyHTTPError("legacy SSE endpoint must remain on the upstream origin")
        self.endpoint_url = resolved

    async def post(self, content: bytes) -> httpx.Response:
        """POST exactly once to the negotiated same-origin message endpoint."""

        if self.endpoint_url is None:
            await self.start()
        if self.endpoint_url is None:
            raise LegacyHTTPError("legacy SSE endpoint has not been negotiated")
        return await self._http._send_to_url(self.endpoint_url, "POST", content=content)

    async def events(self) -> AsyncIterator[SSEEvent]:
        """Yield the negotiated stream once; EOF is never followed by reconnect."""

        if self.endpoint_url is None:
            await self.start()
        if self._chunks is None:
            raise LegacyHTTPError("legacy SSE stream is unavailable")
        pending, self._pending = self._pending, []
        for event in pending:
            yield event
        while True:
            try:
                chunk = await self._chunks.__anext__()
            except StopAsyncIteration:
                for event in self._parser.finish():
                    yield event
                return
            for event in self._parser.feed(chunk):
                yield event

    def observe_response(
        self,
        status: int,
        headers: Mapping[str, str],
        body: bytes = b"",
        message: dict[str, Any] | None = None,
    ) -> None:
        self._http.observe_response(status, headers, body, message)

    def observe_message(self, message: Mapping[str, Any], *, status: int = 200) -> None:
        self._http.observe_message(message, status=status)

    async def aclose(self) -> None:
        self._closed = True
        response = self._response
        self._response = None
        self._chunks = None
        if response is not None:
            with suppress(httpx.HTTPError):
                await response.aclose()
        await self._http.aclose()


class _LocalSession:
    def __init__(self, connector: StreamableHTTPConnector):
        self.connector = connector
        self.lock = asyncio.Lock()
        self.closed = False


class HTTPProxy:
    """ASGI downstream proxy with isolated pinned-key local MCP sessions."""

    def __init__(
        self,
        provider_name: str,
        registry: KeyRegistry,
        upstream_url: str,
        *,
        adapter: ProviderAdapter | None = None,
        upstream_client: httpx.AsyncClient | None = None,
        connector_factory: Callable[[], StreamableHTTPConnector] | None = None,
        upstream_headers: Mapping[str, str] | None = None,
        credential_header: str = "Authorization",
        credential_scheme: str = "Bearer",
        request_timeout: float = 30.0,
        path: str = "/mcp",
        auth_token: str | None = None,
        allowed_hosts: set[str] | None = None,
        allowed_origins: set[str] | None = None,
        max_body_size: int = _DEFAULT_MAX_BODY_SIZE,
    ):
        if not path.startswith("/") or "{" in path:
            raise ValueError("path must be a fixed absolute URL path")
        if auth_token is not None and not auth_token:
            raise ValueError("auth_token must not be empty")
        if max_body_size <= 0:
            raise ValueError("max_body_size must be positive")
        self.provider_name = provider_name
        self.registry = registry
        self.upstream_url = upstream_url
        self.adapter = adapter
        self.upstream_client = upstream_client
        self.connector_factory = connector_factory
        self.upstream_headers = dict(upstream_headers or {})
        self.credential_header = credential_header
        self.credential_scheme = credential_scheme
        self.request_timeout = request_timeout
        self.auth_token = auth_token
        self.allowed_hosts = (
            {_host_from_authority(host) or "" for host in allowed_hosts}
            if allowed_hosts is not None
            else None
        )
        self.allowed_origins = (
            {origin.rstrip("/") for origin in allowed_origins}
            if allowed_origins is not None
            else None
        )
        self.max_body_size = max_body_size
        self._sessions: dict[str, _LocalSession] = {}
        self._sessions_lock = asyncio.Lock()
        self._closed = False

        @asynccontextmanager
        async def lifespan(_app: Starlette) -> AsyncIterator[None]:
            try:
                yield
            finally:
                await self.aclose()

        self.app = Starlette(
            routes=[Route(path, self._endpoint, methods=["GET", "POST", "DELETE"])],
            lifespan=lifespan,
        )
        self.app.state.mcp_http_proxy = self

    @property
    def session_count(self) -> int:
        return len(self._sessions)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        await self.app(scope, receive, send)

    def _new_connector(self) -> StreamableHTTPConnector:
        if self.connector_factory is not None:
            return self.connector_factory()
        return StreamableHTTPConnector(
            self.provider_name,
            self.registry,
            self.upstream_url,
            adapter=self.adapter,
            client=self.upstream_client,
            headers=self.upstream_headers,
            credential_header=self.credential_header,
            credential_scheme=self.credential_scheme,
            request_timeout=self.request_timeout,
        )

    def _security_error(self, request: Request) -> Response | None:
        client = request.scope.get("client")
        if not client or not _is_loopback_hostname(client[0]):
            return _http_error("loopback clients only", 403)
        host = _host_from_authority(request.headers.get("host", ""))
        if host is None:
            return _http_error("invalid Host header", 403)
        if self.allowed_hosts is None:
            if not _is_loopback_hostname(host):
                return _http_error("Host header is not allowed", 403)
        elif host not in self.allowed_hosts:
            return _http_error("Host header is not allowed", 403)

        origin = request.headers.get("origin")
        if origin is not None:
            if self.allowed_origins is not None:
                origin_allowed = origin.rstrip("/") in self.allowed_origins
            else:
                try:
                    parsed = urlsplit(origin)
                    origin_allowed = (
                        parsed.scheme.lower() in {"http", "https"}
                        and parsed.username is None
                        and parsed.password is None
                        and parsed.path in {"", "/"}
                        and not parsed.query
                        and not parsed.fragment
                        and _is_loopback_hostname(parsed.hostname)
                    )
                    # Accessing port rejects malformed values such as :bad.
                    _ = parsed.port
                except ValueError:
                    origin_allowed = False
            if not origin_allowed:
                return _http_error("Origin header is not allowed", 403)

        if self.auth_token is not None:
            authorization = request.headers.get("authorization", "")
            scheme, separator, credential = authorization.partition(" ")
            expected = f"Bearer {self.auth_token}"
            if (
                not separator
                or scheme.lower() != "bearer"
                or not compare_digest(authorization, expected)
                or not credential
            ):
                return _http_error("authentication required", 401, {"WWW-Authenticate": "Bearer"})
        return None

    async def _endpoint(self, request: Request) -> Response:
        security_error = self._security_error(request)
        if security_error is not None:
            return security_error
        if self._closed:
            return _json_rpc_error(None, -32000, "proxy is shutting down", 503)
        if request.method == "POST":
            return await self._post(request)
        if request.method == "GET":
            return await self._get(request)
        if request.method == "DELETE":
            return await self._delete(request)
        return _http_error("method not allowed", 405, {"Allow": "POST, GET, DELETE"})

    async def _read_post(self, request: Request) -> bytes | JSONResponse:
        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                if int(content_length) > self.max_body_size:
                    return _json_rpc_error(None, -32600, "request body too large", 413)
            except ValueError:
                return _json_rpc_error(None, -32600, "invalid Content-Length", 400)
        if _content_type(request.headers.get("content-type")) != _JSON_CONTENT_TYPE:
            return _json_rpc_error(None, -32600, "Content-Type must be application/json", 415)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > self.max_body_size:
                return _json_rpc_error(None, -32600, "request body too large", 413)
            body.extend(chunk)
        return bytes(body)

    def _local_session_id(self, request: Request) -> str | None | JSONResponse:
        values = request.headers.getlist(MCP_SESSION_HEADER)
        if not values:
            return None
        if len(values) != 1 or not _valid_session_id(values[0]):
            return _json_rpc_error(None, -32600, "invalid MCP-Session-Id", 400)
        return values[0]

    async def _get_local(self, local_id: str) -> _LocalSession | None:
        async with self._sessions_lock:
            return self._sessions.get(local_id)

    async def _post(self, request: Request) -> Response:
        body = await self._read_post(request)
        if isinstance(body, Response):
            return body
        try:
            message = json.loads(body)
        except (UnicodeError, ValueError):
            return _json_rpc_error(None, -32700, "parse error", 400)
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _json_rpc_error(None, -32600, "invalid JSON-RPC message", 400)
        request_id = message.get("id")
        local_id = self._local_session_id(request)
        if isinstance(local_id, Response):
            return local_id
        is_initialize = message.get("method") == "initialize" and "id" in message

        if local_id is None:
            if not is_initialize:
                return _json_rpc_error(request_id, -32600, "initialization required", 400)
            connector = self._new_connector()
            try:
                await connector.start()
            except NoEligibleKeysError:
                await connector.aclose()
                return _json_rpc_error(request_id, -32000, "no eligible API keys available", 503)
            local_id = secrets.token_urlsafe(32)
            local = _LocalSession(connector)
            async with self._sessions_lock:
                if self._closed:
                    await connector.aclose()
                    return _json_rpc_error(request_id, -32000, "proxy is shutting down", 503)
                self._sessions[local_id] = local
            is_new = True
        else:
            local = await self._get_local(local_id)
            if local is None:
                return _json_rpc_error(request_id, -32000, "session not found", 404)
            if is_initialize:
                return _json_rpc_error(request_id, -32600, "session is already initialized", 400)
            connector = local.connector
            is_new = False

        try:
            if is_new:
                response = await connector.send(
                    "POST",
                    content=body,
                    protocol_version=request.headers.get(MCP_PROTOCOL_HEADER),
                )
            else:
                async with local.lock:
                    if local.closed:
                        return _json_rpc_error(request_id, -32000, "session is closed", 404)
                    response = await connector.send(
                        "POST",
                        content=body,
                        protocol_version=request.headers.get(MCP_PROTOCOL_HEADER),
                    )
        except NoEligibleKeysError:
            if is_new:
                await self._discard(local_id, local)
            return _json_rpc_error(request_id, -32000, "no eligible API keys available", 503)
        except httpx.TimeoutException:
            if is_new:
                await self._discard(local_id, local)
            return _json_rpc_error(request_id, -32000, "upstream request timed out", 504)
        except (httpx.HTTPError, UnicodeError, ValueError):
            if is_new:
                await self._discard(local_id, local)
            return _json_rpc_error(request_id, -32000, "upstream HTTP request failed", 502)
        return await self._relay(response, local_id, local, is_new=is_new, request_id=request_id)

    async def _get(self, request: Request) -> Response:
        local_id = self._local_session_id(request)
        if isinstance(local_id, Response):
            return local_id
        if local_id is None:
            return _json_rpc_error(None, -32600, "MCP-Session-Id is required", 400)
        local = await self._get_local(local_id)
        if local is None:
            return _json_rpc_error(None, -32000, "session not found", 404)
        last_event_id = request.headers.get(LAST_EVENT_ID_HEADER)
        if last_event_id is not None and not _valid_event_id(last_event_id):
            return _json_rpc_error(None, -32600, "invalid Last-Event-ID", 400)
        try:
            async with local.lock:
                if local.closed:
                    return _json_rpc_error(None, -32000, "session is closed", 404)
                response = await local.connector.send(
                    "GET",
                    protocol_version=request.headers.get(MCP_PROTOCOL_HEADER),
                    last_event_id=last_event_id,
                )
        except httpx.TimeoutException:
            return _json_rpc_error(None, -32000, "upstream request timed out", 504)
        except (httpx.HTTPError, UnicodeError, ValueError):
            return _json_rpc_error(None, -32000, "upstream HTTP request failed", 502)
        return await self._relay(response, local_id, local, is_new=False, request_id=None)

    async def _delete(self, request: Request) -> Response:
        local_id = self._local_session_id(request)
        if isinstance(local_id, Response):
            return local_id
        if local_id is None:
            return _json_rpc_error(None, -32600, "MCP-Session-Id is required", 400)
        local = await self._get_local(local_id)
        if local is None:
            return _json_rpc_error(None, -32000, "session not found", 404)

        async with local.lock:
            async with self._sessions_lock:
                if self._sessions.get(local_id) is local:
                    del self._sessions[local_id]
            local.closed = True
            connector = local.connector
            if connector.upstream_session_id is None:
                await connector.aclose()
                return Response(status_code=204, headers={MCP_SESSION_HEADER: local_id})
            try:
                response = await connector.send(
                    "DELETE", protocol_version=request.headers.get(MCP_PROTOCOL_HEADER)
                )
            except httpx.TimeoutException:
                await connector.aclose()
                return _json_rpc_error(None, -32000, "upstream request timed out", 504)
            except (httpx.HTTPError, UnicodeError, ValueError):
                await connector.aclose()
                return _json_rpc_error(None, -32000, "upstream HTTP request failed", 502)
            try:
                body = await response.aread()
                headers = _relay_headers(response, local_id)
                connector.observe_response(response.status_code, response.headers, body)
                return Response(
                    content=body,
                    status_code=response.status_code,
                    headers=headers,
                )
            except httpx.HTTPError:
                return _json_rpc_error(None, -32000, "upstream response failed", 502)
            finally:
                await response.aclose()
                await connector.aclose()

    async def _relay(
        self,
        response: httpx.Response,
        local_id: str,
        local: _LocalSession,
        *,
        is_new: bool,
        request_id: Any,
    ) -> Response:
        is_sse = (
            response.status_code < 400
            and _content_type(response.headers.get("content-type")) == _SSE_CONTENT_TYPE
        )
        if is_sse:
            return StreamingResponse(
                self._stream_sse(response, local_id, local, is_new=is_new),
                status_code=response.status_code,
                headers=_relay_headers(response, local_id),
            )

        try:
            body = await response.aread()
        except httpx.HTTPError:
            await response.aclose()
            if is_new:
                await self._discard(local_id, local)
            return _json_rpc_error(request_id, -32000, "upstream response failed", 502)
        await response.aclose()
        message = _decode_message(body)
        local.connector.observe_response(response.status_code, response.headers, body, message)
        failed_initialization = is_new and (
            response.status_code >= 400 or (message is not None and "error" in message)
        )
        if failed_initialization:
            await self._discard(local_id, local)
        elif response.status_code == 404:
            # MCP defines 404 on a session request as session expiration.  The
            # downstream must initialize again; no request is replayed.
            await self._discard(local_id, local)
        headers = _relay_headers(response, local_id)
        if failed_initialization:
            headers.pop(MCP_SESSION_HEADER, None)
        return Response(
            content=body,
            status_code=response.status_code,
            headers=headers,
        )

    async def _stream_sse(
        self,
        response: httpx.Response,
        local_id: str,
        local: _LocalSession,
        *,
        is_new: bool,
    ) -> AsyncIterator[bytes]:
        observer = _SSEObserver()
        failed_initialization = False
        try:
            async for chunk in response.aiter_bytes():
                for message in observer.feed(chunk):
                    local.connector.observe_message(message, status=response.status_code)
                    if is_new and "error" in message:
                        failed_initialization = True
                yield chunk
            for message in observer.finish():
                local.connector.observe_message(message, status=response.status_code)
                if is_new and "error" in message:
                    failed_initialization = True
        except httpx.HTTPError:
            # Headers may already be on the wire, so an upstream streaming
            # failure cannot be replaced with a new HTTP response or replayed.
            _LOGGER.warning("upstream SSE stream ended with an HTTP transport error")
        finally:
            with suppress(httpx.HTTPError):
                await response.aclose()
            if failed_initialization:
                await self._discard(local_id, local)

    async def _discard(self, local_id: str, local: _LocalSession) -> None:
        async with self._sessions_lock:
            if self._sessions.get(local_id) is not local:
                return
            del self._sessions[local_id]
        local.closed = True
        await local.connector.aclose()

    async def aclose(self) -> None:
        """Drop all local sessions without sending network requests on shutdown."""

        self._closed = True
        async with self._sessions_lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for local in sessions:
            local.closed = True
        if sessions:
            await asyncio.gather(
                *(local.connector.aclose() for local in sessions), return_exceptions=True
            )


def create_http_proxy_app(
    provider_name: str,
    registry: KeyRegistry,
    upstream_url: str,
    **options: Any,
) -> Starlette:
    """Create a Starlette app; options are forwarded to HTTPProxy.

    The owning HTTPProxy is available as ``app.state.mcp_http_proxy`` for
    explicit shutdown in embedding applications and tests.
    """

    return HTTPProxy(provider_name, registry, upstream_url, **options).app


__all__ = [
    "LAST_EVENT_ID_HEADER",
    "MCP_PROTOCOL_HEADER",
    "MCP_SESSION_HEADER",
    "HTTPProxy",
    "LegacyHTTPError",
    "LegacyHTTPSSEConnector",
    "SSEEvent",
    "SSEParser",
    "StreamableHTTPConnector",
    "create_http_proxy_app",
]
