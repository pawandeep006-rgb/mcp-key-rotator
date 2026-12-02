# Configuration reference

Configuration is strict YAML: unknown fields, invalid names/patterns, missing environment
variables, and literal key values fail validation before a server starts.

```yaml
settings:
  state_path: ~/.mcp-key-rotator/state.db
  timezone: UTC
  reset_day: 1
  quota_reset: monthly

providers:
  provider_name:
    strategy: round_robin
    adapter: generic
    injection:
      env: UPSTREAM_API_KEY
    keys:
      - name: key_1
        env: SOURCE_KEY_1
      - name: key_2
        value: ${SOURCE_KEY_2}
    quota:
      reset_day: 1
      timezone: UTC
      cooldown_seconds: 60
      transient_cooldown_seconds: 5
      observe_stderr: false
      patterns: {}
    server:
      command: executable
      args: []
      env: {}
      inherit_env: []
      # cwd: .
```

## `settings`

| Field | Default | Meaning |
| --- | --- | --- |
| `state_path` | `~/.mcp-key-rotator/state.db` | SQLite path. Relative paths resolve from the YAML file's directory. Environment references are expanded. |
| `timezone` | `UTC` | Default IANA timezone for monthly windows. |
| `reset_day` | `1` | Default local monthly reset day, 1–28. |
| `quota_reset` | `monthly` | Reserved explicit reset mode; only `monthly` is currently accepted. |

## Provider fields

| Field | Required | Meaning |
| --- | --- | --- |
| `strategy` | No | `round_robin` (default) or `random`. |
| `adapter` | No | `generic` (default), `github`, `openrouter`, `tavily`, or an installed plugin name. The mapping form `{type: github}` is also accepted. |
| `injection.env` | Yes | Environment variable expected by the upstream MCP server. |
| `keys` | Yes | One or more uniquely named credentials. |
| `quota` | No | Reset, cooldown, and classification behavior. |
| `server` | For `run` | Child command and environment. Administrative commands do not require it. |

Provider and key names may contain ASCII letters, digits, `_`, `.`, and `-`, and must start
with an alphanumeric character. Names appear in logs; do not put secrets in names.

## Keys

Both forms resolve from the environment of the wrapper process:

```yaml
- name: first
  env: ACME_KEY_1
- name: second
  value: ${ACME_KEY_2}
```

`value` must be exactly one `${VARIABLE}` reference. A literal such as
`value: sk-live-secret` is rejected and is not echoed in the validation error.

The key `name` is a stable administrative identity. Changing its environment variable or
secret value is treated as credential replacement and clears old failure state. Removing a
key hides it from new selections and views without deleting its historical row.

## Quota

| Field | Default | Meaning |
| --- | --- | --- |
| `reset_day` | Provider inherits settings | Local day of month, 1–28. |
| `timezone` | Provider inherits settings | IANA name such as `UTC`, `America/New_York`, or `Asia/Kolkata`. |
| `cooldown_seconds` | `60` | Temporary rate-limit cooldown when no numeric `Retry-After` is available. |
| `transient_cooldown_seconds` | `5` | Cooldown for transient failures; zero is allowed. |
| `observe_stderr` | `false` | Also classify redacted child stderr. Enable only for a server with documented, machine-stable stderr errors. |
| `patterns` | `{}` | Additional case-insensitive Python regular expressions. |

Pattern classes are `quota_exhausted`, `rate_limited`, `invalid`, `billing`, and `transient`:

```yaml
patterns:
  quota_exhausted:
    - 'monthly (quota|credit limit) (exhausted|exceeded)'
    - 'plan credits reset next month'
  rate_limited:
    - 'requests per minute (exceeded|exhausted)'
  invalid:
    - 'api key (revoked|is invalid)'
  billing:
    - 'payment required'
  transient:
    - 'temporarily unavailable'
```

Specific custom matches are evaluated before generic rate-limit text. Keep expressions
narrow. A generic `429` or `too many requests` expression must not be used as monthly quota
evidence. Invalid regular expressions fail `validate`.

## Server

```yaml
server:
  command: docker
  args:
    - run
    - -i
    - --rm
    - -e
    - GITHUB_PERSONAL_ACCESS_TOKEN
    - ghcr.io/github/github-mcp-server
  env:
    GITHUB_TOOLSETS: default,repos,issues
  inherit_env: [DOCKER_CONFIG, DOCKER_HOST]
```

- `command` and each argument are passed directly without a shell.
- `args`, `env` values, and `cwd` support `${VARIABLE}` interpolation for non-secret settings.
- `cwd` is resolved relative to the YAML file when not absolute.
- `inherit_env` adds selected parent variables to the otherwise minimal child environment.
- `env` sets literal or interpolated non-secret values. Use `injection.env` for the selected
  credential rather than duplicating it in `env`.

Only a small set of platform variables (`PATH`, home/temp locations, and similar) is inherited
by default. If a runtime needs certificates, proxy settings, language paths, or package-manager
configuration, list those variables explicitly.

## Client registration

The client must launch the wrapper with all `keys[].env` variables available. It should not
launch the original upstream command separately. The wrapper replaces that command in the
client's local MCP configuration:

```json
{
  "command": "mcp-key-rotator",
  "args": ["-c", "/absolute/path/config.yaml", "run", "acme"]
}
```

Each client process gets its own child and pinned key. Restarting a client starts a new
selection. Long-lived clients therefore do not rotate until the client reconnects.

## State administration

```bash
mkr status --json
mkr mark acme key_1 exhausted
mkr reset acme key_1
mkr mark acme key_2 disabled
mkr reset acme             # all keys for this provider
```

Back up `state.db` together with its `-wal` file using SQLite-aware backup procedures. Do not
copy only the main file while another process is writing. To intentionally discard all local
health and counter state, stop every wrapper process and remove the database plus its `-wal`
and `-shm` sidecars.
