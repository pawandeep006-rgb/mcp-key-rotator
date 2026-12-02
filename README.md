# MCP Key Rotator

[![CI](https://github.com/pawandeep006-rgb/mcp-key-rotator/actions/workflows/ci.yml/badge.svg)](https://github.com/pawandeep006-rgb/mcp-key-rotator/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](pyproject.toml)

Provider-agnostic API-key rotation and monthly quota state for **stdio MCP servers**.
One command wraps an existing MCP server, injects a selected environment credential, and
keeps that credential pinned for the entire client session.

> **Alpha (v0.1.0):** the local stdio workflow is implemented and tested with mock MCP
> servers. Native Streamable HTTP/SSE proxying is not implemented yet. See
> [transport compatibility](docs/TRANSPORTS.md).

## Why this exists

Most MCP servers accept one API key through an environment variable. MCP Key Rotator adds
a small local process supervisor around those servers without changing their MCP tools or
JSON-RPC messages:

- one to any number of environment-sourced keys per provider;
- persistent round-robin or random selection;
- one upstream subprocess and one pinned key per client session;
- distinct quota, temporary rate-limit, invalid-auth, billing, and transient states;
- configurable monthly reset day and IANA timezone, plus exact provider reset timestamps;
- SQLite persistence with WAL, transactions, lock timeouts, and concurrent-startup retries;
- safe diagnostics that display key names and counters, never credentials;
- generic regex classification, manual updates, and optional provider quota probes;
- built-in GitHub, OpenRouter, and Tavily adapters and an entry-point plugin interface.

Keys must have **independent quota pools** for rotation to increase capacity. Multiple keys
belonging to one account may share rate limits or credits.

## How it works

```text
MCP client
   │ newline-delimited JSON-RPC over stdio
   ▼
mcp-key-rotator run PROVIDER
   │ select once; retain for this process lifetime
   │ inject only the selected credential into a minimal child environment
   ▼
your existing stdio MCP server subprocess
   │
   ▼
provider API

JSON-RPC errors / failed tool results ──► adapter ──► SQLite health and quota state
```

The proxy forwards traffic unchanged and never retries a tool call on a different key.
A failure can make a key ineligible for **future sessions**; it does not switch the key in
the current process. This avoids surprising mid-session identity or account changes.

## Install

Python 3.11 or newer is required. From a checkout:

```bash
python -m venv .venv
source .venv/bin/activate              # Windows: .venv\Scripts\activate
python -m pip install -e .
mcp-key-rotator --help
```

Or install directly from GitHub:

```bash
python -m pip install "git+https://github.com/pawandeep006-rgb/mcp-key-rotator.git"
```

The only runtime dependencies are PyYAML and, on Windows, IANA `tzdata`. The `mkr` command
is a shorter alias for `mcp-key-rotator`. An [optional Docker image](docs/DOCKER.md) is also
included; host installation is usually simpler when wrapping other local runtimes.

## Quick start

1. Copy the example and replace its server commands with the MCP servers you use:

   ```bash
   cp mcp-key-rotator.example.yaml mcp-key-rotator.yaml
   # Windows: Copy-Item mcp-key-rotator.example.yaml mcp-key-rotator.yaml
   ```

2. Export credentials in the environment of the **MCP client**, not in YAML:

   ```bash
   export GITHUB_TOKEN_1="github_pat_..."
   export GITHUB_TOKEN_2="github_pat_..."
   export GITHUB_TOKEN_3="github_pat_..."
   ```

   ```powershell
   $env:GITHUB_TOKEN_1 = "github_pat_..."
   $env:GITHUB_TOKEN_2 = "github_pat_..."
   $env:GITHUB_TOKEN_3 = "github_pat_..."
   ```

3. Validate and inspect:

   ```bash
   mcp-key-rotator validate
   mcp-key-rotator status
   ```

4. Register the wrapper as the local MCP server. A generic client configuration is:

   ```json
   {
     "mcpServers": {
       "rotated-github": {
         "command": "mcp-key-rotator",
         "args": [
           "--config", "/absolute/path/to/mcp-key-rotator.yaml",
           "run", "github"
         ]
       }
     }
   }
   ```

   Use your client's actual local-server syntax and make sure it inherits the exported
   variables. On Windows, the installed command may be `mcp-key-rotator.exe`. Do not put
   literal keys in the client JSON unless your client offers a protected secret reference.

For OpenCode, the equivalent server entry uses `"type": "local"`, the same `command`
array, and `"enabled": true`; see the current OpenCode MCP documentation for its exact
configuration shape.

## Configure any stdio MCP server

```yaml
settings:
  state_path: .mcp-key-rotator/state.db
  timezone: UTC
  reset_day: 1

providers:
  acme:
    strategy: round_robin       # or random
    adapter: generic
    injection:
      env: ACME_API_KEY         # variable expected by the upstream server
    keys:
      - name: acme_key_1
        env: ACME_KEY_1         # variable read by this wrapper
      - name: acme_key_2
        value: ${ACME_KEY_2}    # equivalent explicit reference; never a literal secret
    quota:
      timezone: UTC
      reset_day: 1
      cooldown_seconds: 60
      transient_cooldown_seconds: 5
      observe_stderr: false
      patterns:
        quota_exhausted:
          - 'monthly (quota|credit limit) (exhausted|exceeded)'
        rate_limited:
          - 'too many requests'
    server:
      command: npx              # use npx.cmd on Windows if your host requires it
      args: ["-y", "@acme/mcp-server"]
      env:
        ACME_REGION: us-east-1
      inherit_env: [SSL_CERT_FILE]  # optional additions to the minimal environment
      # cwd: /absolute/path/to/server
```

`npx`, `uvx`, Python, a compiled binary, and `docker run -i` all work when they launch a
newline-delimited JSON-RPC stdio server. See [configuration reference](docs/CONFIGURATION.md)
and the provider-specific [GitHub/OpenRouter examples](examples/).

## Commands

| Command | Purpose |
| --- | --- |
| `mkr validate` | Validate YAML, adapters, and required environment variables. |
| `mkr status [--provider NAME] [--json]` | Show redacted health, eligibility, usage counters, cooldowns, and resets. |
| `mkr select PROVIDER` | Select once and print only provider, key name, and session UUID. |
| `mkr run PROVIDER` | Start the transparent stdio proxy. |
| `mkr check PROVIDER [--key NAME]` | Query a built-in provider quota API once; never runs in the background. |
| `mkr reset PROVIDER [KEY]` | Manually reactivate one key, or all keys when omitted. |
| `mkr mark PROVIDER KEY STATUS` | Set `exhausted`, `invalid`, `billing`, `disabled`, or `active`. |

Use `--config /path/to/file.yaml` before the subcommand, or set `MKR_CONFIG`.

`check` is intentionally on demand. Provider read endpoints can have their own rate limits.
A healthy result does not silently reactivate a manually disabled or previously failed key;
use `reset` after confirming that it is safe.

## Health and quota semantics

| Observation | Stored effect | New-session behavior |
| --- | --- | --- |
| Resettable spending/monthly quota exhausted | `exhausted`, with reset timestamp | Excluded until reset or manual reactivation. |
| HTTP 429 / documented temporary limit | `active` with a cooldown | Temporarily skipped; **not** marked monthly exhausted. |
| Invalid authentication | `invalid` | Excluded until reset or credential replacement. |
| Credit/billing/budget failure | `billing` | Excluded until manual reset. |
| Transient provider failure | `active` with a short cooldown | Temporarily skipped. |
| Unknown protocol/tool error | No provider-specific state transition | Still forwarded to the client. |

Monthly reset is lazy: the next CLI or proxy operation performs it, so no scheduler or
background daemon is required. `reset_day` accepts 1–28 to avoid ambiguous short months.
Derived monthly exhaustion and adapter-supplied resettable spending windows auto-reset.
Other states require adapter support or manual management.

Detection works through three opt-in/explicit paths:

1. JSON-RPC error objects and MCP tool results with `isError: true`;
2. built-in, on-demand provider API probes;
3. custom patterns, optional stderr observation, and `mark`/`reset`.

Successful tool content is never scanned for phrases such as "quota exceeded." Stderr is
forwarded with redaction but ignored for classification by default, as required by MCP's
stderr semantics.

## Security

- Literal YAML credentials are rejected.
- SQLite stores names, a SHA-256 replacement fingerprint, timestamps, and counters—not keys.
- Child processes receive a minimal environment containing only the selected credential;
  sibling keys are not inherited.
- Configured credentials and common bearer/token headers are redacted from child stderr and
  CLI errors. No status or selection command prints a secret.
- Keep the config, state directory, environment, and client logs private anyway. Redaction is
  defense in depth, not a substitute for OS permissions or secret management.

Read [SECURITY.md](SECURITY.md) and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Current limitations

- Stdio only; use a transport bridge when appropriate or follow the HTTP/SSE roadmap issue.
- Selection occurs per upstream process, not per provider HTTP request.
- No in-flight replay or automatic retry on another key, which avoids duplicate paid or
  non-idempotent operations.
- Error detection depends on the upstream MCP server preserving useful error details.
- Usage counters count observed MCP tool outcomes, not provider tokens/credits.
- Provider probes are mocked in CI. No real paid inference calls are part of the test suite.
- Shutdown targets the direct child; an upstream server that spawns an independent descendant
  should provide its own process-tree/job cleanup.
- Multiple keys in one account may not create additional quota.

## Roadmap

Planned follow-up work is tracked in [GitHub issues](https://github.com/pawandeep006-rgb/mcp-key-rotator/issues):

- native Streamable HTTP and legacy HTTP+SSE transports with explicit session and security semantics;
- more provider adapters and opt-in, read-only provider contract tests;
- optional subprocess-tree/job cleanup and richer operational telemetry;
- release packaging and additional client/server compatibility examples.

## Development

```bash
python -m pip install -e ".[dev]"
ruff check .
python -m unittest discover -v
```

Tests include real local subprocess proxy sessions, pinning and redaction, provider error
classification, timezone/reset boundaries, manual recovery, credential replacement, and
concurrent SQLite updates. They make no external provider requests.

See [CONTRIBUTING.md](CONTRIBUTING.md), [architecture](docs/ARCHITECTURE.md),
[provider research](docs/PROVIDERS.md), and [prior art](docs/RESEARCH.md).

## License

[MIT](LICENSE)
