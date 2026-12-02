# Research and prior art

## Problem findings

Environment-based stdio MCP servers offer a narrow, provider-independent injection point:
launch the original command with a selected credential. This avoids rewriting each MCP tool
and supports arbitrary servers. MCP stdio's process lifecycle also provides a natural pinning
boundary.

Quota detection cannot be equally generic. Providers expose different APIs and error bodies,
and an MCP server may convert upstream errors into a JSON-RPC error, a failed tool result, or
a log line. The architecture therefore combines a generic core, narrow configurable patterns,
manual administration, and provider adapters.

Important counterexamples to naive rotation:

- GitHub's normal REST limits are temporary windows, not monthly quotas.
- OpenRouter separates credits/budgets from 429 rate limits and can return exact reset data.
- Tavily's 429 responses are request-rate limits, while `/usage` exposes billing-cycle use.
- Several providers share rate or credit pools across keys in one account.

Accordingly, this project does not treat every 429 as monthly exhaustion and does not claim
that key rotation bypasses provider-wide controls.

## Existing solutions evaluated

| Project | What it provides | Difference from this MVP |
| --- | --- | --- |
| [`Sylvan-Cheng/mcp-key-rotator`](https://github.com/Sylvan-Cheng/mcp-key-rotator) | Local request-level proxy focused on Tavily/Firecrawl, cooldowns, retry, and ID pinning. | Different project with the same repository name. This project is a provider-agnostic stdio supervisor with SQLite and monthly state, not that HTTP request proxy. |
| [`sahilchouksey/search-mcp-rotator`](https://github.com/sahilchouksey/search-mcp-rotator) | Search-provider/key rotation. | Provider/domain-specific rather than arbitrary stdio MCP commands. |
| [`pzehrel/tavily-proxy-mcp`](https://github.com/pzehrel/tavily-proxy-mcp) | Tavily proxy/MCP integration. | Tavily-specific. |
| [`xyonium/api-key-rotator`](https://github.com/xyonium/api-key-rotator) | General API-key rotation concepts. | Not specifically an MCP stdio lifecycle wrapper with MCP error observation. |
| [`Parithosh-Varma/pool-anything`](https://github.com/Parithosh-Varma/pool-anything) | A broader API-key pooling service. | Larger service/API approach rather than a minimal environment-injection wrapper. |
| [`sparfenyuk/mcp-proxy`](https://github.com/sparfenyuk/mcp-proxy) | MCP transport proxy/bridge. | Complementary transport conversion; not persistent provider quota management. |
| [`supercorp-ai/supergateway`](https://github.com/supercorp-ai/supergateway) | Bridges MCP stdio and websocket/SSE/HTTP-style transports. | Complementary transport conversion, not key health and monthly reset state. |
| [`open-webui/mcpo`](https://github.com/open-webui/mcpo) | Exposes MCP tools through an OpenAPI HTTP proxy. | Different interface and goal. |

This comparison is architectural, not a security or quality endorsement. The presence of an
unrelated project with the same name is why this repository always links its full owner/name:
`pawandeep006-rgb/mcp-key-rotator`.

## Design alternatives

### HTTP request interception

Intercepting every provider request can rotate per request and classify native status/headers
directly. It also requires provider-specific endpoints, TLS or request-body handling,
idempotency policy, streaming support, and careful prevention of duplicate paid calls. It does
not generalize to arbitrary MCP servers without more provider code.

### MCP tool reimplementation

Implementing GitHub/OpenRouter/Tavily tools directly would expose native API responses but
would duplicate mature MCP servers and their protocol/security maintenance. The supervisor
instead keeps the user's chosen server.

### Stdio process supervision (selected)

This gives arbitrary environment-authenticated stdio servers a common injection mechanism and
safe session pinning. The tradeoff is coarser rotation and dependence on upstream error
preservation. It is a useful MVP, not a universal replacement for native HTTP middleware.

## Primary protocol/provider sources

- [MCP transports](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)
- [MCP lifecycle](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle)
- [MCP authorization](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization)
- [GitHub MCP server](https://github.com/github/github-mcp-server)
- [GitHub REST rate limits](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api)
- [OpenRouter limits](https://openrouter.ai/docs/api/reference/limits)
- [OpenRouter current-key endpoint](https://openrouter.ai/docs/api/api-reference/api-keys/get-current-key)
- [Tavily usage](https://docs.tavily.com/documentation/api-reference/endpoint/usage)
- [Tavily rate limits](https://docs.tavily.com/documentation/rate-limits)

See [PROVIDERS.md](PROVIDERS.md) for exact adapter semantics and
[TRANSPORTS.md](TRANSPORTS.md) for HTTP/SSE constraints.
