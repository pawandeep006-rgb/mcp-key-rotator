# AI-agent installation guide

Use this runbook when a user asks an AI coding agent to install MCP Key Rotator. The intended
single prompt is:

> Install and configure MCP Key Rotator using its official AI-agent installation guide at
> https://github.com/pawandeep006-rgb/mcp-key-rotator/blob/main/docs/AI_AGENT_INSTALL.md.
> Detect my supported MCP clients and existing environment credentials, configure my MCP
> servers with safe defaults, and validate the installation. Do not print secrets or place
> them in YAML, client JSON, or chat. Ask before installing additional server runtimes or if
> information is missing. Back up and preserve all unrelated client settings.

## Deterministic runbook

1. Read this whole guide. Do not ask the user to paste credentials into chat.
2. Check whether `uv` is available. If absent, install it using the official instructions at
   https://docs.astral.sh/uv/getting-started/installation/ for the current operating system.
   `uv` supplies a compatible Python runtime automatically. If installation requires elevated
   privileges or a new terminal, explain that action and wait when necessary.
3. Install or upgrade the exact released package:

   ```bash
   uv tool install --upgrade mcp-key-rotator
   ```

4. Ensure `uv`'s tool directory is on `PATH`, then run:

   ```bash
   mkr setup --agent --apply --json
   ```

   Setup detects GitHub, OpenRouter, Tavily, Brave Search, and Exa environment variable
   **names**, detects existing MCP client configurations, reuses an unambiguous matching
   upstream server, selects round-robin, and applies timestamped backups. It does not install
   server runtimes, call provider APIs, run paid inference, or print credential values.

5. If the result is `needs_input`, ask only about fields in `missing`:

   - Provider: use `--provider github`, `openrouter`, `tavily`, `brave-search`, or `exa`.
   - Clients: repeat `--client opencode`, `claude-code`, `claude-desktop`, `codex`, `cursor`,
     or `gemini`.
   - Environment source: repeat `--key-env VARIABLE_NAME`. Never supply the variable's value.
   - Upstream stdio: use `--server-command EXECUTABLE` and repeat `--server-arg ARGUMENT`.
   - Upstream HTTP: use `--server-url https://host/mcp` and optionally
     `--transport streamable-http` or `--transport http-sse`.
   - Generic upstream credential variable: use `--credential-env VARIABLE_NAME`.

   Example with nonsecret references only:

   ```bash
   mkr setup --agent --apply --json \
     --provider openrouter --client opencode \
     --key-env OPENROUTER_KEY_1 --key-env OPENROUTER_KEY_2 \
     --server-command node --server-arg /absolute/path/to/server.js
   ```

6. If credentials are not exported, ask the user to export the variables and restart the client,
   or to configure external vault references manually. Agent mode must not prompt for secrets.
   Existing vault entries can be referenced explicitly with `--keyring provider/key-name`.
7. Run offline diagnostics:

   ```bash
   mkr doctor --json
   ```

8. Report only provider names, key names, credential source variable names/reference names,
   client files, backups, and remaining actions. Restart affected MCP clients after setup.
   Never report environment values, vault contents, authorization headers, or raw provider
   responses.

## Agent guarantees and exit codes

- `0`: setup succeeded or a dry run was produced.
- `2`: configuration, validation, or application error.
- `3`: focused user input is required; no partial setup was written.

`--apply` is required to modify files. Omit it for a dry run. Repeating an unchanged setup is
a no-op. Setup refuses malformed client files, concurrent edits, and credential-like upstream
URLs or arguments. It rolls back all files from an invocation if any selected client update fails.
Interactive vault writes occur only after apply confirmation and participate in the same rollback.
Existing SQLite state is not deleted.

Use `mkr clients generic PROVIDER` for an unsupported client. Use `mkr update` (or `mkr upgrade`)
to update through the active package manager. Use `mkr uninstall --yes` to remove managed client
entries and the package; adding `--data` also removes configuration and state, and `--credentials`
also removes explicitly managed vault entries. Add `--keep-package` for cleanup-only removal.
