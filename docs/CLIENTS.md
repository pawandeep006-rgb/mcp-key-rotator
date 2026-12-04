# MCP client compatibility

Setup uses each client's native user-level configuration and registers one stdio connector per
provider named `rotated-PROVIDER`. Unrelated settings and MCP servers are preserved. Files are
backed up with timestamps, writes are atomic, concurrent edits are refused, and malformed files
require manual repair rather than being overwritten.

The packaged `src/mcp_key_rotator/mcp_clients.json` catalog is the source of truth for 15 coding
clients. Each entry records its display name, executables, Windows/macOS/Linux user-level paths,
format, server-map key, environment overrides, and official documentation URL. Current paths are
listed before still-supported legacy alternatives.

| Client | Format and server map |
| --- | --- |
| Amazon Q Developer CLI | JSON; `mcpServers` |
| Augment / Auggie CLI | JSON; `mcpServers` |
| Claude Code | JSON; `mcpServers` |
| Cline | JSON; `mcpServers` |
| Codex CLI | TOML; `mcp_servers` tables |
| Continue | YAML; named `mcpServers` list |
| Copilot CLI | JSON; `mcpServers` |
| Cursor | JSON; `mcpServers` |
| Gemini CLI | JSON; `mcpServers` |
| Kimi Code CLI | JSON; `mcpServers` |
| OpenCode | JSON/JSONC; current `mcp.servers`, legacy direct `mcp` entries |
| VS Code editor-managed MCP | JSON/JSONC; `servers` |
| Warp | JSON; `mcpServers` |
| Windsurf | JSON; `mcpServers` |
| Zed | JSON/JSONC; `context_servers` |
| Claude Desktop (additional) | JSON; `mcpServers` |
| Other MCP clients | `mkr clients generic PROVIDER` portable JSON |

**Validation basis (2026-12-05):** configuration contract fixtures cover path expansion, secret-free
discovery, and native writes. CI cannot launch every client on every runner, and no universal
client-version certification is claimed; desktop startup remains a release checklist item.
Consult each catalog entry's source for version-specific behavior and use
`mkr clients generic PROVIDER` if its native schema differs.

## Commands

```bash
mkr clients detect --json
mkr clients add openrouter --client opencode --client cursor --apply
mkr clients remove cursor --name rotated-openrouter
mkr clients generic openrouter
```

Client entries invoke `mkr --config /absolute/path run PROVIDER` and contain no environment
values. Environment credentials must therefore be visible to the client process; OS-vault
credentials avoid this requirement. Restart clients after changing registrations.

For clients that support native HTTP, `mkr serve PROVIDER` is an advanced alternative. It
requires a bearer token in `MKR_HTTP_TOKEN` (or the variable named by `--auth-env`) and binds
only to loopback. Prefer stdio when a client cannot securely configure HTTP authorization.
