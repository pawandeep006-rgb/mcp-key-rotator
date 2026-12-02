# Architecture

## Design goals

MCP Key Rotator is a supervisor, not an MCP SDK reimplementation. It preserves the upstream
server's protocol behavior while adding credential selection and conservative health state.
The provider-independent core does not import provider SDKs or know provider endpoint rules.

## Components

| Module | Responsibility |
| --- | --- |
| `config.py` | Strict YAML validation and environment-only secret resolution. |
| `models.py` | Immutable provider/key configuration and public health models. Secret-bearing dataclasses omit values from `repr`. |
| `selection.py` | Pure round-robin and random choice over eligible names. |
| `registry.py` | Coordinates provider lookup, sessions, observations, and administration. |
| `state.py` | SQLite schema, atomic selection, transitions, reset logic, and usage counters. |
| `quota.py` | Aware datetime handling and local calendar-month windows. |
| `security.py` | Credential redaction and least-privilege child environments. |
| `proxy.py` | Bidirectional stdio forwarding, subprocess lifecycle, and opt-in observation. |
| `adapters/` | Generic and provider-specific classification/probes; entry-point plugins. |
| `cli.py` | Diagnostics, manual administration, checks, and the proxy entry point. |

## Session flow

1. The MCP host launches `mcp-key-rotator run PROVIDER`.
2. `StateStore.select()` starts a SQLite `BEGIN IMMEDIATE` transaction.
3. The store synchronizes configured key names and credential fingerprints, applies due quota
   resets, and computes eligible keys.
4. Round-robin reads and advances a persistent cursor atomically. Random selection uses
   `SystemRandom`. Both strategies consider only eligible configured names.
5. The selection increments `selected_count` and records a UTC timestamp before commit.
6. The proxy starts exactly one configured child process. Its minimal environment contains
   the selected value under the upstream server's expected variable name.
7. The `SelectedKey` object remains associated with that child until exit. Observations can
   affect later sessions but cannot change the child's environment.

There is no request replay. If all keys are ineligible, no child is started and the first
JSON-RPC request receives a server error (`-32000`) with a safe explanation.

## Transparent stdio forwarding

MCP stdio uses newline-delimited, UTF-8 JSON-RPC messages. Three asynchronous tasks handle:

- client stdin to child stdin;
- child stdout to client stdout;
- child stderr to client stderr through the redactor.

The proxy maps request IDs to methods only to count successful `tools/call` results. It does
not otherwise rewrite messages. It inspects only JSON-RPC `error` objects and tool results
whose `isError` is exactly `true`. Normal result text is not treated as provider telemetry.

On client EOF, the proxy closes child stdin and allows final responses to drain. If the child
does not exit cleanly, shutdown escalates from termination to kill. This follows MCP's stdio
transport lifecycle rather than defining a new shutdown message.

## State model

`providers` stores the round-robin cursor and current local quota period. `key_state` stores:

- provider and configured key name;
- a SHA-256 fingerprint used only to detect credential replacement;
- status (`active`, `exhausted`, `invalid`, `billing`, `disabled`);
- selection, successful-tool, and failed-observation counters;
- last selection/success/error timestamps;
- temporary cooldown, quota reset, reset origin (`derived` or `provider`), and a safe reason code.

No plaintext credential, environment variable value, request payload, or response payload is
written to SQLite. Fingerprints are not password hashes and should not be exposed publicly;
the database remains sensitive operational metadata.

### Concurrency and crashes

Every connection enables foreign keys, `synchronous=NORMAL`, and a ten-second busy timeout.
WAL is initialized once and reused. Initialization retries lock races from simultaneous new
CLI/proxy processes. Short-lived connections avoid leaking handles across requests.

Selection and each health/administrative transition run in `BEGIN IMMEDIATE` transactions.
Therefore concurrent processes cannot both advance from the same round-robin cursor or lose
counter updates. SQLite commits atomically; an interrupted transaction rolls back, while the
last committed state remains available after restart. WAL files must stay beside the database
and should not be deleted while processes are running.

This is appropriate for processes on one machine. SQLite on network filesystems is not a
supported distributed coordination mechanism.

## Quota windows

All persisted timestamps are UTC ISO-8601 strings. A provider's configured IANA timezone and
reset day define local midnight boundaries. Reset days are limited to 1–28 so every month has
the same valid boundary.

Exhausted keys reactivate lazily when either:

- an adapter supplied an exact `reset_at` that has passed; or
- the configured monthly quota window changes.

Invalid, billing, and disabled states never auto-reactivate. Rate-limit and transient states
remain `active` but have an eligibility cooldown. Responses may arrive out of order, so a
successful or unknown response does not erase an existing cooldown, and a later transient
failure cannot shorten a longer rate-limit cooldown. Expired temporary reasons are cleared
during synchronization.

Changing the configured timezone/reset day recomputes only derived timestamps. A reset timestamp
supplied by a provider remains authoritative. Both period changes and same-period timezone
changes are detected.

Replacing the value associated with a configured key name changes its fingerprint and resets
its failure state on the next operation. Reusing the same name/value preserves its history.

## Adapter boundary

`ProviderAdapter` exposes:

- `inject(environment, variable, secret)` for custom injection;
- `classify_message(message)` for MCP/JSON-RPC errors;
- `classify_text(text)` for configured patterns and optional stderr;
- `classify_http(status, headers, body)` for provider responses;
- `check_quota(secret)` for explicit, on-demand API inspection.

Built-ins subclass this interface. Third-party packages can expose a subclass under the
`mcp_key_rotator.adapters` Python entry-point group. Selection, persistence, and proxy code do
not branch on provider names.

Classification is deliberately conservative. A 429 is temporary unless a provider-specific,
documented rule says otherwise. Plugins must never include credentials or raw response bodies
in exceptions. The proxy catches plugin classification exceptions so an observability failure
does not alter MCP traffic.

## Security boundaries

The wrapper process can read all configured environment credentials; it is trusted local code.
The child receives only the selected key, explicit `server.env`, standard platform variables,
and names listed in `inherit_env`. This limits accidental disclosure to the upstream server
but does not sandbox a malicious server: it still receives one valid credential and inherits
the user's OS privileges.

Redaction covers exact configured values and common authorization headers. It cannot identify
every encoded, fragmented, encrypted, or transformed secret. Avoid debug logging of process
environments and provider request headers.

## References

- [MCP transports, protocol 2025-11-25](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)
- [MCP lifecycle, protocol 2025-11-25](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle)
- [SQLite WAL](https://sqlite.org/wal.html)
- [SQLite transaction isolation](https://sqlite.org/isolation.html)
