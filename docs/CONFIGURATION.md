# Configuration v2

Most users should run `mkr setup` rather than edit YAML. Configuration v2 deliberately removes
v0.1 global settings, adapter mappings, nested injection configuration, explicit environment
references, and mandatory key names/strategies. Legacy files are rejected with a setup hint;
running setup creates a timestamped backup before replacing them.

## Minimal stdio example

```yaml
version: 2
providers:
  github:
    keys:
      - env: GITHUB_TOKEN_1
      - env: GITHUB_TOKEN_2
      - keyring: github/secondary
    server:
      command: github-mcp-server
      args: [stdio]
```

Built-in provider names infer their adapter and upstream credential variable. Key names are
`key-1`, `key-2`, and so on unless an optional `name` is supplied. Round-robin is the default.

## Add keys

An existing provider can accept a literal credential without requiring a per-key environment
variable. MKR stores the value in the OS credential vault and writes only a generated reference:

```bash
mkr keys add openrouter ACTUAL_KEY --name work
# Adds: {name: work, keyring: openrouter/work}
```

For safer hidden input, omit the value. An explicit name is optional in either form:

```bash
mkr keys add openrouter --name work
```

The direct form can expose the credential through shell history or process listings. Environment
references and existing vault entries remain supported with `--env NAME` and `--keyring REFERENCE`.

## Generic stdio provider

```yaml
version: 2
providers:
  acme:
    credential_env: ACME_API_KEY       # expected by the upstream child
    strategy: round_robin              # optional; random is also supported
    keys:
      - env: ACME_KEY_1
      - name: secondary
        env: ACME_KEY_2
    server:
      command: npx
      args: ["-y", "acme-mcp-server@1.2.3"] # pin server versions
      env:
        ACME_REGION: us-east-1         # literal nonsecret values only
      inherit_env: [SSL_CERT_FILE]
      # cwd: /absolute/path/to/server
      cleanup_tree: false              # opt in after testing descendants
```

The child receives a minimal platform environment, explicitly inherited variables, nonsecret
`server.env`, and only the selected credential. Sibling key-source variables are not inherited.
Add runtime-specific values such as `SSL_CERT_FILE`, `DOCKER_HOST`, `DOCKER_CONFIG`, or a provider
configuration directory to `inherit_env` only when required. On Windows, prefer an absolute
executable path including `.exe` or `.cmd` when PATH/PATHEXT resolution is ambiguous; arguments
are passed as an array rather than evaluated as a setup shell command. Pin downloaded server
versions and install their runtimes explicitly.

## Streamable HTTP or legacy HTTP+SSE upstream

```yaml
version: 2
providers:
  acme:
    credential_env: ACME_API_KEY       # retained for stdio/API adapter symmetry
    keys: [ACME_KEY_1, ACME_KEY_2]
    server:
      transport: streamable-http       # or http-sse
      url: https://mcp.example.com/mcp
      credential_header: Authorization # optional default
      credential_scheme: Bearer        # optional; "" sends the raw header value
```

HTTP process fields (`command`, `args`, `env`, `cwd`, `inherit_env`, and `cleanup_tree`) are
invalid. URLs must use HTTPS except for loopback testing and cannot contain user information
or fragments. Never put credentials in URLs.

`mkr run acme` exposes either upstream transport to a stdio client. `mkr serve acme` provides
an authenticated loopback Streamable HTTP endpoint for a Streamable HTTP upstream.

## Advanced quota policy

Built-in adapters own documented provider semantics. Generic providers can add:

```yaml
    quota:
      reset_day: 1                     # 1–28, derived monthly windows only
      timezone: UTC                    # IANA zone
      cooldown_seconds: 60
      transient_cooldown_seconds: 5
      observe_stderr: false
      patterns:
        quota_exhausted:
          - 'monthly (quota|credit limit) (exhausted|exceeded)'
        rate_limited:
          - 'too many requests'
        invalid:
          - 'invalid api[- ]?key'
        billing:
          - 'payment required'
        transient:
          - 'temporarily unavailable'
```

A generic HTTP 429 is always a temporary rate limit, never monthly exhaustion. Provider reset
timestamps take precedence over derived reset windows. Invalid, billing, and disabled states
require manual recovery or an explicitly supported provider transition.

## Environment overrides

- `MKR_CONFIG`: alternate YAML path; `--config PATH` takes precedence when supplied.
- `MKR_STATE_PATH`: alternate SQLite path, primarily for CI/tests.
- `MKR_TELEMETRY=true` and `MKR_LOG_PATH=PATH`: opt into local structured operational events.
- `NO_COLOR`: respected by the Textual interface.

No telemetry setting is required in provider YAML. Events never include message bodies,
provider responses, headers, successful tool content, or credential values.
