# MCP client compatibility

Setup uses each client's native user-level configuration and registers one stdio connector per
provider named `rotated-PROVIDER`. Unrelated settings and MCP servers are preserved. Files are
backed up with timestamps, writes are atomic, concurrent edits are refused, and malformed files
require manual repair rather than being overwritten.

| Client | Native location and format | Automation |
| --- | --- | --- |
| OpenCode | `opencode.json` / `opencode.jsonc`; current `mcp.servers`, legacy direct `mcp` entries | Detect, add/update, validate, remove |
| Claude Code | `~/.claude.json`; `mcpServers` | Detect, add/update, validate, remove |
| Claude Desktop | Platform Claude configuration directory; `claude_desktop_config.json` | Detect, add/update, validate, remove |
| Codex CLI | `~/.codex/config.toml` or `CODEX_HOME`; `mcp_servers` tables | Detect, add/update, validate, remove |
| Cursor | `~/.cursor/mcp.json`; `mcpServers` | Detect, add/update, validate, remove |
| Gemini CLI | `~/.gemini/settings.json`; `mcpServers` | Detect, add/update, validate, remove |
| Other MCP clients | `mkr clients generic PROVIDER` | Portable JSON snippet |

**Validation basis (2026-12-03):** configuration contract fixtures run on Windows, macOS, and
Linux with Python 3.11–3.14. OpenCode's current native `mcp.servers` layout and Codex's
`mcp_servers` TOML layout are covered explicitly. CI cannot launch every desktop client on every
runner, and no universal client-version certification is claimed; desktop startup remains a
release checklist item. Consult each client's current documentation for version-specific
behavior and use `mkr clients generic PROVIDER` if its native schema differs.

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
