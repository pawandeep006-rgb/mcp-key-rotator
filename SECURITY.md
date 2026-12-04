# Security policy

## Supported versions

Security fixes are applied to the latest 0.2.x release and `main`. Version 0.1.0 is retained as
the original MVP tag but does not have a long-term support branch.

## Reporting a vulnerability

Do not open a public issue containing credentials, private request/response data, or an
unpatched exploit. Use GitHub's **Private vulnerability reporting** for
`pawandeep006-rgb/mcp-key-rotator` when available. Otherwise open a minimal public issue that
requests a private contact without including sensitive details.

Include the affected version, platform, reproduction using fake credentials, impact, and a
suggested fix if known. Never attach a real API key or state dump containing private metadata.

## Credential handling rules

- Configuration accepts environment variable names or OS credential-vault references, never
  literal key values. Do not put credentials in URLs, headers maps, YAML, client
  JSON/TOML/JSONC, issue reports, or AI chats.
- `mkr keys add PROVIDER VALUE` stores a command-line credential in the OS vault without writing
  it to YAML. Command arguments may be retained in shell history or visible in process listings;
  prefer `mkr keys add PROVIDER` for hidden input. Never pass real credentials through AI chats.
- Interactive vault input is hidden. Agent mode never prompts for or prints credential values.
  Preview and cancellation do not modify the vault; apply snapshots prior entries and restores
  them, or removes newly created entries, if setup rolls back.
- Never commit `.env`, private local YAML, SQLite state, debug environment dumps, provider
  responses containing authorization headers, or private telemetry files.
- Use least-privilege keys from independent quota pools and revoke a suspected leak at the
  provider immediately. Rotating a leaked key in MCP Key Rotator is not a substitute for
  revocation.
- Keep state, backups, configuration, keyring databases, and telemetry readable only by the
  owning user. Timestamped backups preserve the original file contents and permissions; manage
  their retention according to the sensitivity of the original files.
- Client dry-run diffs are semantic previews of generated launch fields with environment values
  redacted; existing entry values are not rendered. `mkr config show` also redacts environment
  values, arguments, and URLs. Review paths and generated settings before sharing output.

## Process and network boundaries

- Stdio children receive a minimal environment and one selected credential. Explicitly inherited
  variables and literal `server.env` values are administrator-controlled; never place secrets
  in literal settings.
- `cleanup_tree` is opt-in because process-group/job behavior can affect descendants launched by
  an upstream server. Test it with each server before enabling.
- Upstream HTTP URLs must use HTTPS except loopback development, cannot include user information,
  fragments, or credential-like query parameters, and redirects are not followed by legacy
  endpoint negotiation. Credential-like command arguments are rejected; discovery refuses to
  migrate them into YAML.
- Legacy HTTP+SSE POST endpoints must remain on the original scheme, host, and effective port.
  This prevents endpoint events from redirecting credentials to another origin.
- `mkr serve` binds only to loopback, requires a separate bearer token, checks client/Host/Origin,
  limits request bodies, and disables access logs. It is not an Internet-facing gateway. Do not
  expose it through a tunnel or reverse proxy without an independent security review.
- TLS certificate verification uses `httpx` defaults. Do not disable it.

## Operational safety

There is no automatic request replay, cross-key retry, or stream reconnect. This avoids repeating
non-idempotent tools or incurring duplicate cost after an ambiguous failure. The proxy does not
implement OAuth and must not be used to bypass a server's authorization or quota policy.

Telemetry is local and opt-in. It allowlists operational fields and drops request/response
bodies, headers, successful tool content, and arbitrary metadata. Diagnostic provider checks are
explicit and read-only where supported; ordinary setup, doctor, tests, and CI make no provider
calls.

## Release integrity

CI includes secret scanning, dependency auditing, package execution, cross-platform installation,
and Docker execution. Tagged releases build distributions and an SBOM, create GitHub build
provenance attestations, and publish to PyPI through Trusted Publishing rather than a stored
PyPI password. Verify the tag, release assets, and provenance when installing in a high-assurance
environment.
