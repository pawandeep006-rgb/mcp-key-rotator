# Transport compatibility

## Stdio upstream and client

`mkr run PROVIDER` exchanges newline-delimited UTF-8 JSON-RPC messages with a local MCP client.
For a stdio upstream it starts the configured child, injects one selected credential into a
minimal environment, and pins that key for the process lifetime. Client-to-server and
server-to-client traffic is streamed without a fixed line-size limit; stderr is forwarded and
redacted. EOF allows a bounded final-response drain before the child is terminated.

Set `server.cleanup_tree: true` after compatibility testing to supervise descendants through a
POSIX process group or Windows job/tree. The default only supervises the direct child.

## Streamable HTTP upstream

Set `server.transport: streamable-http` and `server.url`. Two downstream modes are available:

- `mkr run PROVIDER` adapts a stdio client to the remote server.
- `mkr serve PROVIDER` exposes an authenticated loopback Streamable HTTP endpoint.

The connector forwards initialization, negotiated `MCP-Protocol-Version` values,
`MCP-Session-Id`, JSON responses, SSE responses, notifications, server requests, and DELETE
where applicable. The HTTP listener isolates concurrent local sessions, allocates distinct
upstream sessions, pins one key per session, and translates upstream session identifiers before
returning them to clients. Upstream responses are not cached or replayed.

A standalone upstream GET SSE stream is opened after initialization when supported. An HTTP
405 means the server does not offer that optional stream and is not itself a failure.

## Legacy HTTP+SSE upstream

Set `server.transport: http-sse` to use the legacy 2024 transport explicitly. The connector:

1. Opens the configured GET SSE stream.
2. Waits for the legacy `endpoint` event.
3. Resolves the message endpoint against the configured URL.
4. Refuses a different scheme, host, or effective port before sending credentials or messages.
5. POSTs JSON-RPC messages to that same-origin endpoint and routes response messages arriving
   on the original SSE stream.

Redirects are not followed. Legacy and Streamable HTTP are separate implementations; there is
no silent transport fallback. Choose the transport advertised by the upstream server.

## Authentication and local HTTP protections

The selected credential is sent only to the configured upstream, using `credential_header` and
optional `credential_scheme`. URLs require HTTPS except loopback development endpoints and may
not contain user information or fragments.

`mkr serve` is loopback-only and requires a bearer token from `MKR_HTTP_TOKEN` or the variable
named by `--auth-env`. It rejects non-loopback clients, unexpected Host values, disallowed
Origin headers, oversized request bodies, unknown sessions, and malformed messages. Access logs
are disabled. Use a random token and a client that supports HTTP authorization; otherwise use
stdio.

## Deliberate reliability boundaries

- A key is never changed during a session, including after quota or authentication failures.
- Failed requests, notifications, streams, and tool calls are never automatically retried or
  replayed. The caller decides whether an operation is safe to repeat.
- `Last-Event-ID` is forwarded to the upstream, which remains responsible for resumability.
  MCP Key Rotator does not keep an event cache or synthesize missed events.
- The stdio-to-HTTP adapter does not automatically reconnect after disconnect and does not send
  an implicit upstream DELETE on local stdin EOF.
- Pending stdio-to-HTTP operations are cancelled after a bounded shutdown timeout; unfinished
  operations result in a nonzero exit.
- SSE events have a 64 MiB parser limit. Non-SSE HTTP responses are buffered and the local
  listener applies its configured request-body limit.

Protocol references:

- [MCP transports](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)
- [MCP lifecycle](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle)
- [MCP authorization](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization)

Static API-key injection is not an OAuth implementation. Remote servers requiring interactive
OAuth need a client/server flow outside this project.
