# Architecture

## Design goals

MCP Key Rotator is a supervisor, not an MCP SDK reimplementation. It preserves upstream protocol
behavior while adding credential selection, conservative health state, safe client setup, and
bounded lifecycle management. Provider-independent code does not import provider SDKs.

The central invariant is **one selected credential per local session**. A failure can affect
future selection but never changes the current session's key or causes automatic request replay.

## Components

| Module | Responsibility |
| --- | --- |
| `config.py` | Strict schema-v2 YAML validation, platform paths, defaults, and credential resolution. |
| `models.py` | Immutable provider/key/server configuration and public health models. Secret-bearing representations omit values. |
| `credentials.py` | Hidden OS credential-vault storage and retrieval through `keyring`. |
| `selection.py` | Pure round-robin and random choice over eligible key names. |
| `registry.py` | Coordinates provider lookup, sessions, observations, and administration. |
| `state.py` | SQLite migrations, atomic selection, health transitions, reset logic, and usage counters. |
| `quota.py` | Aware datetimes, retry windows, and local calendar-derived reset windows. |
| `security.py` | Credential redaction and least-privilege child environments. |
| `proxy.py` | Stdio forwarding, subprocess supervision, response observation, and bounded shutdown. |
| `http_proxy.py` | Streamable HTTP and legacy HTTP+SSE connectors plus the loopback ASGI listener. |
| `http_stdio.py` | Ordered stdio-to-HTTP adaptation, response routing, and cancellation. |
| `processes.py` | Opt-in POSIX process-group and Windows job/tree containment. |
| `telemetry.py` | Opt-in local structured events with strict field allowlisting. |
| `adapters/` | Built-in provider injection/classification/probes and the plugin contract kit. |
| `clients.py` | Native client discovery, semantic diffs, atomic updates, validation, and removal. |
| `setup.py` | Shared detect → plan → preview → back up → apply → verify → roll back engine. |
| `tui.py` | Interactive dashboard and setup wizard over the same registry/setup APIs. |
| `diagnostics.py` | Offline configuration, adapter, runtime, state, and client checks. |
| `cli.py` | Human and JSON command surfaces, exit codes, and compatibility aliases. |

## Setup transaction

Interactive and agent setup call the same engine:

1. Detect credential variable **names**, supported client files, and unambiguous existing
   upstream server definitions. Never copy environment values.
2. Resolve explicit choices or return structured `needs_input` without writing files.
3. Generate schema-v2 YAML and native client changes in memory.
4. Validate all current files and produce credential-free semantic diffs.
5. On `--apply`, create timestamped backups and write atomically.
6. Validate the resulting YAML and client documents.
7. If any write or validation fails, restore every file changed by that invocation and surface
   the original error. Backups remain available for diagnosis.

Concurrent edits are detected by comparing the original bytes before replacement. Reapplying an
unchanged plan is a no-op. A legacy YAML file is backed up before regeneration; existing SQLite
state is not removed.

## Credential flow

A key is configured as an environment variable name or OS-vault reference. Values are resolved
only when needed. For stdio, the child receives a minimal platform environment, explicitly
inherited variables, literal nonsecret server settings, and the selected credential under the
upstream's expected variable name. Sibling key-source variables are removed.

For HTTP, the selected credential is placed in the configured upstream header. The stdio-to-HTTP
and loopback HTTP paths share provider adapters and registry observations. Client registrations
contain only `mkr --config ABSOLUTE_PATH run PROVIDER`, never key material.

The loopback listener additionally requires a separate local bearer token, validates Host and
Origin, checks peer addresses, limits body size, and disables HTTP access logs. The token is not
the provider key and is never forwarded upstream.

## Session and transport model

### Stdio

A client starts `mkr run`. The registry atomically selects a key, the supervisor launches one
upstream process, and independent tasks forward stdin/stdout/stderr. JSON-RPC errors and failed
MCP tool results are classified; successful tool content is not scanned. Client EOF closes child
stdin and permits a short response drain. Process-group/job cleanup is optional.

### Streamable HTTP

Each downstream session owns a connector and pinned selection. Initialization establishes the
upstream session and protocol version. Local session identifiers are mapped to distinct upstream
identifiers, and upstream IDs are translated before responses reach clients. POST JSON and SSE
responses, optional standalone GET SSE, server requests, and DELETE are forwarded without
application-level replay.

### Legacy HTTP+SSE

The legacy connector waits for an `endpoint` event on the original GET SSE stream. Only a
same-origin resolved POST endpoint is accepted. Responses are correlated by JSON-RPC ID on that
stream. Legacy negotiation is explicit; no silent protocol fallback occurs.

### Shutdown and resumption

Network failures are surfaced, not hidden by reconnects. Pending stdio-to-HTTP tasks have a
bounded shutdown. `Last-Event-ID` passes through to the upstream; there is no proxy event cache.
An upstream disconnect does not authorize replay because the original operation may already have
executed or incurred cost.

## Health state

Keys are active, exhausted, invalid, billing-blocked, or disabled. Eligibility also considers
temporary cooldowns and reset timestamps:

- Documented resettable quota exhaustion stores `exhausted` and a provider/derived reset.
- Generic HTTP 429 stores a temporary rate-limit cooldown, not monthly exhaustion.
- Invalid authentication and billing/credit failures require manual or provider-supported
  recovery.
- Transient failures receive short cooldowns.
- Unknown errors do not cause provider-specific transitions.

Provider-supplied reset timestamps take precedence over derived monthly windows. Out-of-order
observations cannot shorten an existing cooldown. Usage counters represent observed MCP tool
outcomes, not provider tokens, credits, or exact consumption.

## Persistence and concurrency

SQLite uses WAL, short `BEGIN IMMEDIATE` transactions, migrations, lock timeouts, and atomic
selection cursor updates. Selection and observation survive process restarts and concurrent MCP
client sessions. Configuration changes that alter derived reset origins recompute only derived
windows, preserving explicit provider deadlines.

## Observability

Normal stderr diagnostics contain provider/key/session names and redacted classifications, never
message bodies or credentials. Telemetry is disabled by default. Setting `MKR_TELEMETRY=true`
and `MKR_LOG_PATH` enables local JSONL lifecycle/classification events with an allowlist for
provider, key, session, transport, return code, duration, reason, and related operational fields.
Headers, request bodies, response bodies, and arbitrary metadata are dropped.

## Testing boundaries

The normal suite uses fake credentials, local subprocesses, ASGI/HTTP mocks, and headless Textual
pilot tests. Adapter contract tests are offline. Desktop application startup and live provider
behavior are release-checklist items; no paid inference or mutating provider calls belong in CI.
