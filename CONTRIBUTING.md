# Contributing

## Local setup

Python 3.11+ is required.

```bash
python -m venv .venv
source .venv/bin/activate              # Windows: .venv\Scripts\activate
python -m pip install -e ".[dev]"
ruff check .
python -m unittest discover -v
```

Tests must use fake credentials and local mocks by default. Do not add paid provider calls or
live credentials to the normal suite. Any future opt-in provider contract test must be skipped
unless explicitly enabled and should use read-only endpoints where possible.

## Design constraints

- Keep provider rules in adapters, not selection/state/proxy code.
- Preserve one pinned credential for the entire stdio process or upstream HTTP session.
- Never automatically replay a paid or non-idempotent operation on another key.
- Do not classify all 429 responses as monthly exhaustion.
- Do not scan successful tool output for quota errors.
- Preserve newline-delimited JSON-RPC and forward MCP traffic unchanged.
- Use short SQLite transactions and avoid storing secret values or raw payloads.
- Add tests for every new failure class, reset rule, concurrency path, or redaction behavior.
- Keep error messages free of credentials and raw provider response bodies.

## Provider adapters

Built-ins live in `src/mcp_key_rotator/adapters/builtin.py` and `search.py`. External packages
can register a `ProviderAdapter` subclass through the `mcp_key_rotator.adapters` entry-point
group and should run the offline mixin in `mcp_key_rotator.adapters.testing`:

```toml
[project.entry-points."mcp_key_rotator.adapters"]
acme = "acme_mcp_adapter:AcmeAdapter"
```

Set `adapter: acme` in YAML. A new built-in should include official documentation links,
mocked response fixtures, classification tests for non-quota 429s, and safe behavior when
fields are absent or malformed.

## Commits and pull requests

Keep changes focused and commits small. Update documentation and examples with behavior
changes. Run Ruff and the full test suite before submitting. Explain any manually verified
integration that automated tests cannot cover, and identify residual limitations plainly.
