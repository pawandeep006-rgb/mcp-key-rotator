# Transport compatibility

## Implemented: stdio

The v0.1.0 proxy supports MCP's stdio model: the client starts a child process and exchanges
newline-delimited UTF-8 JSON-RPC messages over stdin/stdout. Stderr is separately forwarded
for logging. MCP Key Rotator adds one supervisor process between those two endpoints.

This works with clients that can register an arbitrary local command and servers that accept
an API key through an environment variable. It does not require an MCP SDK because the proxy
forwards messages rather than implementing tools or capabilities.

Protocol references:

- [MCP 2025-11-25 transports](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)
- [MCP 2025-11-25 lifecycle](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle)
- [MCP authorization](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization):
  stdio servers should obtain credentials from the environment rather than use the HTTP OAuth
  flow.

## Not implemented: direct Streamable HTTP/SSE

Streamable HTTP is a different operational model. A remote server is independently hosted,
can serve multiple clients, uses HTTP POST/GET and optional SSE streams, and may issue an
`MCP-Session-Id` at initialization. Credentials are normally carried in HTTP authorization
headers rather than a child environment.

Simply forwarding TCP/HTTP bytes is not enough to provide correct rotation. A native future
adapter must define:

1. what constitutes a rotation session and where its selected key is stored;
2. how `MCP-Session-Id`, protocol-version, and `Last-Event-ID` headers are preserved;
3. how POST responses, GET streams, resumption, and server-initiated requests are proxied;
4. how OAuth is kept separate from static API-key injection;
5. when retry is safe, especially for paid/non-idempotent tool calls;
6. loopback binding, Origin validation, authentication, and DNS-rebinding defenses for any
   local listener.

The deprecated 2024-11-05 HTTP+SSE transport also has separate endpoint negotiation and
backwards-compatibility behavior. It should not be conflated with SSE streaming inside modern
Streamable HTTP.

## Interim options

If the actual MCP server is stdio but the client only supports HTTP, place a maintained
transport bridge **outside** this wrapper. Two possible topologies are:

```text
HTTP client ─► HTTP-to-stdio bridge ─► mcp-key-rotator ─► stdio MCP server
```

or, when a server already speaks HTTP but cannot rotate its own static bearer key, use a
purpose-built HTTP reverse proxy that pins one key per MCP session. That second topology is
not implemented by this repository.

Prior-art bridges to evaluate include:

- [`sparfenyuk/mcp-proxy`](https://github.com/sparfenyuk/mcp-proxy)
- [`supercorp-ai/supergateway`](https://github.com/supercorp-ai/supergateway)
- [`open-webui/mcpo`](https://github.com/open-webui/mcpo)

They solve transport conversion, not this project's persistent monthly key-health policy.
Review their current protocol-version support, session lifecycle, authentication, and security
before deployment. Keep local listeners on loopback and do not expose an unauthenticated
bridge to a network.

## Why per-process pinning maps cleanly to stdio

A normal stdio client connection owns one upstream process. Environment injection happens
before that process starts, and no other client shares it. This gives an unambiguous session
boundary without parsing initialization state or modifying JSON-RPC. HTTP has no equivalent
one-process boundary, so HTTP support is tracked separately rather than claimed by the MVP.
