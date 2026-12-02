# Changelog

## 0.1.0 - 2026-12-03

Initial public MVP.

- Environment-only credentials with random or persistent round-robin selection.
- Per-stdio-session subprocess and credential pinning.
- SQLite health, selection, usage counters, cooldowns, monthly windows, and manual reset.
- Conservative generic classification and GitHub, OpenRouter, and Tavily adapters.
- On-demand GitHub, OpenRouter, and Tavily quota/rate-limit probes.
- Redacted diagnostics and minimal child environments.
- Arbitrary stdio MCP server configuration and provider examples.
- Offline unit/integration/concurrency tests, cross-platform CI, and optional Docker image.

Native Streamable HTTP/SSE proxying and automatic in-flight request retry are intentionally
not included.
