# Installation and guided setup

## Option 1: ask an AI coding agent

Copy the single prompt from [AI_AGENT_INSTALL.md](AI_AGENT_INSTALL.md). The agent installs the
application, detects existing clients and credential variable names, previews safe changes,
and runs offline diagnostics. It must never ask for credentials in chat.

## Option 2: guided manual installation

### 1. Install uv

`uv` installs and manages Python for you; no separate Python installation or virtual
environment is needed.

- **Windows PowerShell:**

  ```powershell
  powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
  ```

- **macOS or Linux:**

  ```bash
  curl -LsSf https://astral.sh/uv/install.sh | sh
  ```

See the [official uv installation instructions](https://docs.astral.sh/uv/getting-started/installation/)
for package-manager alternatives. Open a new terminal if `uv` is not yet on `PATH`.

### 2. Install MCP Key Rotator

```bash
uv tool install mcp-key-rotator
```

### 3. Run guided setup

```bash
mkr setup
```

The wizard asks for a provider and clients. It detects existing credential variable names,
can store credentials with hidden input in the operating system credential vault, discovers
an existing upstream MCP server when possible, and shows a change preview before applying.
No YAML editing is required.

If no existing upstream server is found, enter its normal launch command when prompted. MCP
Key Rotator does not silently install Node, Docker, Python packages, or an unpinned server.

### 4. Validate and restart

```bash
mkr doctor
mkr status
```

Restart the selected MCP clients so they load their updated configuration. Running `mkr`
opens the interactive health dashboard.

## Fallback installers

If `uv` is unavailable, `pipx` provides the same isolated-command model:

```bash
pipx install mcp-key-rotator
mkr setup
```

Standard pip is also supported inside an existing Python 3.11+ environment:

```bash
python -m pip install mcp-key-rotator
mkr setup
```

The commands, configuration paths, backups, and client formats are consistent on Windows,
macOS, and Linux. Environment-only mode remains suitable for CI and headless systems.

## Upgrade and uninstall

```bash
uv tool install --upgrade mcp-key-rotator
mkr doctor
```

Remove managed client entries without deleting health history:

```bash
mkr uninstall --yes
```

Also delete configuration and SQLite state:

```bash
mkr uninstall --yes --data
```

Add `--credentials` only when the managed OS-vault entries should also be deleted. To remove
the application itself, use `uv tool uninstall mcp-key-rotator` or
`pipx uninstall mcp-key-rotator`.

## Configuration and credential locations

- `mkr config path` prints the active YAML path.
- State uses the platform's application-data directory. Set `MKR_STATE_PATH` only for advanced
  or CI use.
- Set `MKR_CONFIG` or pass `--config PATH` before a command to use a nonstandard file.
- Credentials remain in environment variables or the OS vault, never generated YAML/client
  JSON. MCP clients must inherit environment credentials when that source is selected.
