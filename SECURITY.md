# Security policy

## Supported versions

The project is currently alpha. Security fixes are applied to the latest `main` branch; no
long-term support branches exist yet.

## Reporting a vulnerability

Do not open a public issue containing credentials, private request/response data, or an
unpatched exploit. Use GitHub's **Private vulnerability reporting** for
`pawandeep006-rgb/mcp-key-rotator` when available. Otherwise open a minimal public issue that
requests a private contact without including sensitive details.

Include the affected version, platform, reproduction using fake credentials, impact, and a
suggested fix if known. Never attach a real API key or state dump containing private metadata.

## Credential handling rules

- Configuration accepts environment references, not literal credentials.
- Never commit `.env`, local YAML with private data, SQLite state, debug environment dumps, or
  provider responses containing authorization headers.
- Use least-privilege keys from independent quota pools and revoke a suspected leak at the
  provider immediately.
- Keep the state database and its `-wal`/`-shm` files private. They contain fingerprints,
  usage/health metadata, and key names, though not plaintext keys.
- Treat upstream MCP servers as trusted code. The minimal child environment prevents accidental
  inheritance of sibling keys but does not sandbox the server or its one selected credential.
- Do not expose transport bridges or future HTTP listeners without authentication, Origin
  validation, and loopback/network controls.

Redaction is best effort. Exact configured values and common bearer/token headers are covered,
but encoded or transformed secrets may not be recognizable. Review logs before sharing them.
