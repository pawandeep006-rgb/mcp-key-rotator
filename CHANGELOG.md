# Changelog

## Unreleased

## 0.3.0 - 2026-12-05

- Added `mkr update` / `mkr upgrade` for uv, pipx, and pip installations. Extended
  `mkr uninstall` to remove the package after managed-entry cleanup, with interactive
  confirmation, `--yes` for automation, and `--keep-package` for cleanup-only removal.
- Added environment-free `mkr keys add PROVIDER [VALUE]` with automatic OS credential-vault
  references, optional hidden input, and existing environment/keyring source compatibility.

## 0.2.0 - 2026-12-03

Guided installation and native HTTP transport release.

- Added the `mkr` dashboard, Textual setup wizard, offline doctor, redacted status/config views,
  key administration, client management, and explicit uninstall workflow.
- Added deterministic `mkr setup --agent --apply --json` with structured missing-input results,
  stable exit codes, environment/upstream/client discovery, previews, timestamped backups,
  atomic writes, idempotence, and per-invocation rollback.
- Added optional OS credential-vault references and hidden interactive onboarding. Credentials
  remain outside generated YAML, client JSON, telemetry, logs, and AI-agent output.
- Simplified to configuration schema v2 with built-in provider defaults, generated key names,
  platform paths, persistent round-robin defaults, and actionable legacy-file migration.
- Added native setup support for OpenCode, Claude Code, Claude Desktop, Codex CLI, Cursor,
  Gemini CLI, and generic JSON clients while preserving unrelated settings.
- Added pinned-key Streamable HTTP and explicitly negotiated legacy HTTP+SSE upstreams, a
  stdio-to-HTTP connector, and an authenticated loopback Streamable HTTP ASGI listener with
  isolated sessions and translated session identifiers.
- Added conservative Brave Search and Exa adapters, plus a versioned adapter plugin SDK and
  offline contract-test kit.
- Added opt-in POSIX process-group/Windows job cleanup and allowlisted local JSON telemetry.
  No request replay, cross-key retry, automatic reconnect, or local event-cache resumption was
  introduced.
- Expanded offline tests and CI across Windows, macOS, Linux, and Python 3.11–3.14, including
  exact-wheel uv/pipx installation and Docker execution.
- Added build provenance, SBOM generation, GitHub Releases, and PyPI Trusted Publishing.

Configuration v2 is intentionally incompatible with v0.1 YAML. Setup backs up a legacy file
before replacing it and preserves existing SQLite health history.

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
