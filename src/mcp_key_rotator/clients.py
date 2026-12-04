"""Safe registration of the rotator as a stdio MCP server.

The public workflow is ``plan_client`` followed by ``apply_client``.  Plans are
also useful for dry runs: their semantic diff contains only generated launch
fields and redacted environment names, never unrestricted existing values. No
credentials are read from the process environment.
"""

from __future__ import annotations

import copy
import json
import os
import re
import stat
import sys
import tempfile
import tomllib
from collections.abc import Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import tomli_w
import yaml

from .client_catalog import catalog_client, catalog_config_path
from .errors import ConfigError

DEFAULT_SERVER_NAME = "mcp-key-rotator"
CLIENT_NAMES = (
    "amazon-q",
    "augment",
    "claude-code",
    "claude-desktop",
    "cline",
    "codex",
    "continue",
    "copilot",
    "cursor",
    "gemini",
    "kimi",
    "opencode",
    "vscode",
    "warp",
    "windsurf",
    "zed",
)
SUPPORTED_CLIENTS = (*CLIENT_NAMES, "generic")

_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_JSON_EXTENSIONS = {".json", ".jsonc"}


@dataclass(frozen=True)
class ClientStatus:
    """Observed client configuration state; detection never modifies files."""

    client: str
    path: Path | None
    exists: bool
    configured: bool
    valid: bool
    error: str | None = None


@dataclass
class ClientPlan:
    """A validated, atomic configuration change.

    Private byte fields are excluded from repr because the output may contain
    caller-supplied environment values.  Reapplying an already applied plan is
    a no-op.
    """

    client: str
    path: Path
    server_name: str
    action: str
    diff: str
    backup_path: Path | None
    _original: bytes | None = field(repr=False)
    _output: bytes | None = field(repr=False)
    _applied: bool = field(default=False, init=False, repr=False)

    @property
    def changed(self) -> bool:
        return self.action != "none"


@dataclass(frozen=True)
class ClientResult:
    """The outcome of applying a plan (including a dry-run application)."""

    client: str
    path: Path
    server_name: str
    action: str
    changed: bool
    written: bool
    dry_run: bool
    diff: str
    backup_path: Path | None


def _absolute(path: str | Path) -> Path:
    return Path(path).expanduser().resolve(strict=False)


def config_path(
    client: str,
    *,
    root: str | Path | None = None,
    path: str | Path | None = None,
    platform: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Return a client's user-level configuration path.

    ``root`` is a fake home directory, primarily for tests and setup tools that
    target another account.  ``path`` selects an exact file instead.  Host
    environment overrides are deliberately ignored when ``root`` is supplied.
    """

    _check_client(client)
    if root is not None and path is not None:
        raise ConfigError("specify either root or path, not both")
    if path is not None:
        return _absolute(path)

    platform = sys.platform if platform is None else platform
    environ = os.environ if environ is None else environ
    explicit_root = root is not None
    home = _absolute(Path.home() if root is None else root)

    if client == "generic":
        if root is None:
            raise ConfigError("generic JSON output requires an explicit root or path")
        return home / "mcp.json"

    if client == "claude-desktop":
        if platform.startswith("win"):
            if not explicit_root and environ.get("APPDATA"):
                base = _absolute(environ["APPDATA"])
            else:
                base = home / "AppData" / "Roaming"
        elif platform == "darwin":
            base = home / "Library" / "Application Support"
        else:
            if not explicit_root and environ.get("XDG_CONFIG_HOME"):
                base = _absolute(environ["XDG_CONFIG_HOME"])
            else:
                base = home / ".config"
        return base / "Claude" / "claude_desktop_config.json"
    return catalog_config_path(client, root=root, platform=platform, environ=environ)


def _check_client(client: str) -> None:
    if client not in SUPPORTED_CLIENTS:
        raise ConfigError(
            f"unsupported MCP client {client!r}; choose from {', '.join(SUPPORTED_CLIENTS)}"
        )


def _format(client: str, path: Path) -> str:
    if client == "claude-desktop" or client == "generic":
        file_format = "json"
    else:
        file_format = catalog_client(client).format
    if file_format in {"json", "jsonc"} and path.suffix.lower() not in _JSON_EXTENSIONS:
        raise ConfigError(f"client configuration must be JSON or JSONC: {path}")
    return file_format


def _reject_constant(_value: str) -> None:
    raise ValueError("non-standard JSON number")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _strip_jsonc(text: str) -> str:
    """Remove JSONC comments/trailing commas without touching string contents."""

    output: list[str] = []
    index = 0
    in_string = False
    escaped = False
    while index < len(text):
        char = text[index]
        if in_string:
            output.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            output.append(char)
            index += 1
            continue
        if char == "/" and index + 1 < len(text) and text[index + 1] == "/":
            index += 2
            while index < len(text) and text[index] not in "\r\n":
                index += 1
            continue
        if char == "/" and index + 1 < len(text) and text[index + 1] == "*":
            end = text.find("*/", index + 2)
            if end < 0:
                raise ValueError("unterminated JSONC comment")
            # Preserve line numbers in parser errors and leave whitespace tokens.
            output.extend("\n" if item == "\n" else " " for item in text[index : end + 2])
            index = end + 2
            continue
        if char == ",":
            lookahead = index + 1
            while lookahead < len(text):
                if text[lookahead].isspace():
                    lookahead += 1
                    continue
                if text.startswith("//", lookahead):
                    newline = text.find("\n", lookahead + 2)
                    lookahead = len(text) if newline < 0 else newline + 1
                    continue
                if text.startswith("/*", lookahead):
                    end = text.find("*/", lookahead + 2)
                    if end < 0:
                        raise ValueError("unterminated JSONC comment")
                    lookahead = end + 2
                    continue
                break
            if lookahead < len(text) and text[lookahead] in "}]":
                index += 1
                continue
        output.append(char)
        index += 1
    return "".join(output)


def _read_document(client: str, path: Path) -> tuple[dict[str, Any], bytes | None]:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}, None
    except OSError as exc:
        raise ConfigError(f"cannot read client configuration: {path}") from exc

    file_format = _format(client, path)
    try:
        text = raw.decode("utf-8-sig")
        if file_format in {"json", "jsonc"}:
            if file_format == "jsonc":
                text = _strip_jsonc(text)
            document = json.loads(
                text,
                object_pairs_hook=_unique_object,
                parse_constant=_reject_constant,
            )
        elif file_format == "toml":
            document = tomllib.loads(text)
        else:
            document = yaml.safe_load(text)
    except (UnicodeError, ValueError, tomllib.TOMLDecodeError, yaml.YAMLError) as exc:
        raise ConfigError(f"invalid {file_format.upper()} configuration: {path}") from exc
    if not isinstance(document, dict):
        raise ConfigError(f"client configuration must contain an object/table: {path}")
    return document, raw


def _mapping(value: Any, context: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ConfigError(f"{context} must be an object/table")
    return value


class _NamedServerList(dict[str, Any]):
    def __init__(self, entries: list[Any]):
        self.entries = entries
        super().__init__()
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
                raise ConfigError("Continue mcpServers entries must be mappings with names")
            super().__setitem__(entry["name"], entry)

    def __setitem__(self, name: str, entry: Any) -> None:
        if isinstance(entry, dict):
            entry = dict(entry)
            entry["name"] = name
            for index, existing in enumerate(self.entries):
                if isinstance(existing, dict) and existing.get("name") == name:
                    self.entries[index] = entry
                    break
            else:
                self.entries.append(entry)
        super().__setitem__(name, entry)

    def __delitem__(self, name: str) -> None:
        self.entries[:] = [
            entry
            for entry in self.entries
            if not isinstance(entry, dict) or entry.get("name") != name
        ]
        super().__delitem__(name)


def _server_map(
    document: dict[str, Any], client: str, server_name: str, *, create: bool
) -> dict[str, Any] | None:
    """Locate a server map, optionally creating missing parent objects."""

    if client == "opencode":
        mcp = document.get("mcp")
        if mcp is None:
            if not create:
                return None
            mcp = {}
            document["mcp"] = mcp
        mcp = _mapping(mcp, "OpenCode mcp")
        if "servers" in mcp:
            return _mapping(mcp["servers"], "OpenCode mcp.servers")
        if server_name in mcp:
            # OpenCode v1 placed server names directly below `mcp`.
            entry = mcp[server_name]
            if not isinstance(entry, dict):
                raise ConfigError("OpenCode MCP server entry must be an object")
            return mcp
        if not create:
            return None
        servers: dict[str, Any] = {}
        mcp["servers"] = servers
        return servers
    else:
        key = (
            "mcpServers"
            if client in {"claude-desktop", "generic"}
            else catalog_client(client).servers_key
        )

    value = document.get(key)
    if value is None:
        if not create:
            return None
        value = [] if client == "continue" else {}
        document[key] = value
    if client == "continue":
        if not isinstance(value, list):
            raise ConfigError("Continue mcpServers must be a list")
        servers = _NamedServerList(value)
    else:
        servers = _mapping(value, key)
    if server_name in servers and not isinstance(servers[server_name], dict):
        raise ConfigError(f"{key}.{server_name} must be an object/table")
    return servers


def _configured(document: dict[str, Any], client: str, server_name: str | None) -> bool:
    servers = _server_map(document, client, server_name or DEFAULT_SERVER_NAME, create=False)
    if servers is None:
        return False
    if server_name is not None:
        return server_name in servers
    return any(name == DEFAULT_SERVER_NAME or name.startswith("rotated-") for name in servers)


def detect_client(
    client: str,
    server_name: str | None = None,
    *,
    root: str | Path | None = None,
    path: str | Path | None = None,
    platform: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> ClientStatus:
    """Inspect one client without raising for an unreadable/malformed config."""

    if server_name is not None:
        _validate_server_name(server_name)
    location = config_path(client, root=root, path=path, platform=platform, environ=environ)
    try:
        document, raw = _read_document(client, location)
        configured = _configured(document, client, server_name)
    except ConfigError as exc:
        return ClientStatus(
            client=client,
            path=location,
            exists=location.exists(),
            configured=False,
            valid=False,
            error=str(exc),
        )
    return ClientStatus(
        client=client,
        path=location,
        exists=raw is not None,
        configured=configured,
        valid=True,
    )


def detect_clients(
    server_name: str | None = None,
    *,
    clients: Iterable[str] = CLIENT_NAMES,
    root: str | Path | None = None,
    roots: Mapping[str, str | Path] | None = None,
    paths: Mapping[str, str | Path] | None = None,
    platform: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[ClientStatus, ...]:
    """Detect clients in a stable order, retaining per-client parse errors."""

    roots = {} if roots is None else roots
    paths = {} if paths is None else paths
    return tuple(
        detect_client(
            client,
            server_name,
            root=roots.get(client, root),
            path=paths.get(client),
            platform=platform,
            environ=environ,
        )
        for client in clients
    )


def _validate_server_name(server_name: str) -> None:
    if not isinstance(server_name, str) or not server_name.strip() or "\x00" in server_name:
        raise ConfigError("server_name must be a non-empty string without NUL")


def _command_parts(command: str, args: Iterable[str]) -> tuple[str, list[str]]:
    if not isinstance(command, str) or not command.strip() or "\x00" in command:
        raise ConfigError("command must be a non-empty string without NUL")
    parts = list(args)
    if any(not isinstance(arg, str) or "\x00" in arg for arg in parts):
        raise ConfigError("args must contain only strings without NUL")
    return command, parts


def _environment(env: Mapping[str, str] | None) -> dict[str, str] | None:
    if env is None:
        return None
    result: dict[str, str] = {}
    for name, value in env.items():
        if not isinstance(name, str) or not _ENV_NAME.fullmatch(name):
            raise ConfigError("environment variable names must be valid identifiers")
        if not isinstance(value, str) or "\x00" in value:
            raise ConfigError(f"environment value for {name} must be a string without NUL")
        result[name] = value
    return result


def _server_entry(
    client: str,
    existing: Mapping[str, Any] | None,
    command: str,
    args: list[str],
    env: dict[str, str] | None,
) -> dict[str, Any]:
    # Preserve options such as cwd, timeout, trust, and tool filters.  Transport
    # fields and launch settings are owned by this operation.
    entry = copy.deepcopy(existing) if existing is not None else {}
    for key in ("url", "httpUrl"):
        entry.pop(key, None)

    if client == "opencode":
        entry.update({"type": "local", "command": [command, *args]})
        entry.pop("environment", None)
        if env:
            entry["environment"] = env
    else:
        entry.update({"command": command, "args": args})
        entry.pop("env", None)
        if env:
            entry["env"] = env
        if client in {"claude-code", "cursor"}:
            entry["type"] = "stdio"
    return entry


def _entry_diff(client: str, server_name: str, before: Any, after: Any) -> str:
    """Preview only generated launch fields, never unrestricted existing values."""

    if before == after:
        return ""
    if after is None:
        return f"~ remove {client}/{server_name}; existing entry values are not displayed\n"
    preview: dict[str, Any] = {}
    for key in ("command", "args"):
        if key in after:
            preview[key] = after[key]
    if after.get("type") in {"local", "stdio"}:
        preview["type"] = after["type"]
    for key in ("env", "environment"):
        if isinstance(after.get(key), dict):
            preview[key] = {name: "<redacted>" for name in after[key]}
    rendered = json.dumps(preview, indent=2, sort_keys=True, ensure_ascii=False)
    operation = "update" if before is not None else "create"
    return (
        f"~ {operation} {client}/{server_name}; existing and unrelated values are not displayed\n"
        f"{rendered}\n"
    )


def _serialize(client: str, path: Path, document: dict[str, Any]) -> bytes:
    file_format = _format(client, path)
    if file_format == "toml":
        return tomli_w.dumps(document).encode("utf-8")
    if file_format == "yaml":
        return yaml.safe_dump(document, sort_keys=False, allow_unicode=True).encode("utf-8")
    return (json.dumps(document, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _make_plan(
    client: str,
    server_name: str,
    *,
    remove: bool,
    command: str = "mcp-key-rotator",
    args: Iterable[str] = (),
    env: Mapping[str, str] | None = None,
    root: str | Path | None = None,
    path: str | Path | None = None,
    platform: str | None = None,
    environ: Mapping[str, str] | None = None,
    backup: bool = True,
) -> ClientPlan:
    _check_client(client)
    _validate_server_name(server_name)
    location = config_path(client, root=root, path=path, platform=platform, environ=environ)
    document, original = _read_document(client, location)
    servers = _server_map(document, client, server_name, create=False)
    exists = servers is not None and server_name in servers
    existing = servers[server_name] if exists else None
    if exists and not isinstance(existing, dict):
        raise ConfigError(f"MCP server entry {server_name!r} must be an object/table")

    updated = copy.deepcopy(document)
    if remove:
        if not exists:
            return ClientPlan(client, location, server_name, "none", "", None, original, original)
        updated_servers = cast(
            dict[str, Any], _server_map(updated, client, server_name, create=False)
        )
        del updated_servers[server_name]
        after = None
        action = "remove"
    else:
        command, command_args = _command_parts(command, args)
        environment = _environment(env)
        entry = _server_entry(client, existing, command, command_args, environment)
        updated_servers = cast(
            dict[str, Any], _server_map(updated, client, server_name, create=True)
        )
        updated_servers[server_name] = entry
        after = entry
        if existing == entry:
            return ClientPlan(client, location, server_name, "none", "", None, original, original)
        action = "update" if original is not None else "create"

    output = _serialize(client, location, updated)
    if output == original:
        return ClientPlan(client, location, server_name, "none", "", None, original, original)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    backup_path = (
        location.with_name(f"{location.name}.{stamp}.bak")
        if backup and original is not None
        else None
    )
    return ClientPlan(
        client=client,
        path=location,
        server_name=server_name,
        action=action,
        diff=_entry_diff(client, server_name, existing, after),
        backup_path=backup_path,
        _original=original,
        _output=output,
    )


def plan_client(
    client: str,
    server_name: str = DEFAULT_SERVER_NAME,
    *,
    command: str = "mcp-key-rotator",
    args: Iterable[str] = (),
    env: Mapping[str, str] | None = None,
    root: str | Path | None = None,
    path: str | Path | None = None,
    platform: str | None = None,
    environ: Mapping[str, str] | None = None,
    backup: bool = True,
) -> ClientPlan:
    """Plan creation/update of one stdio server without touching the filesystem."""

    return _make_plan(
        client,
        server_name,
        remove=False,
        command=command,
        args=args,
        env=env,
        root=root,
        path=path,
        platform=platform,
        environ=environ,
        backup=backup,
    )


def plan_removal(
    client: str,
    server_name: str = DEFAULT_SERVER_NAME,
    *,
    root: str | Path | None = None,
    path: str | Path | None = None,
    platform: str | None = None,
    environ: Mapping[str, str] | None = None,
    backup: bool = True,
) -> ClientPlan:
    """Plan removal of only the named server, preserving every other setting."""

    return _make_plan(
        client,
        server_name,
        remove=True,
        root=root,
        path=path,
        platform=platform,
        environ=environ,
        backup=backup,
    )


def _current_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ConfigError(f"cannot read client configuration: {path}") from exc


def _atomic_write(path: Path, content: bytes, mode: int) -> None:
    descriptor: int | None = None
    temporary: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
        )
        temporary = Path(temporary_name)
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = None
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
        if os.name != "nt":
            try:
                directory = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            except OSError:
                # Some filesystems do not support fsync on directories.  The
                # file itself has already been flushed and atomically replaced.
                pass
    except OSError as exc:
        raise ConfigError(f"cannot write client configuration: {path}") from exc
    finally:
        if descriptor is not None:
            with suppress(OSError):
                os.close(descriptor)
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink()


def apply_client(plan: ClientPlan, *, dry_run: bool = False) -> ClientResult:
    """Apply a plan atomically, refusing changes made since it was created."""

    if plan._applied:
        return ClientResult(
            plan.client,
            plan.path,
            plan.server_name,
            plan.action,
            False,
            False,
            dry_run,
            plan.diff,
            None,
        )
    if not plan.changed:
        return ClientResult(
            plan.client,
            plan.path,
            plan.server_name,
            "none",
            False,
            False,
            dry_run,
            "",
            None,
        )
    if dry_run:
        return ClientResult(
            plan.client,
            plan.path,
            plan.server_name,
            plan.action,
            True,
            False,
            True,
            plan.diff,
            plan.backup_path,
        )

    if _current_bytes(plan.path) != plan._original:
        raise ConfigError(
            f"client configuration changed after planning; create a new plan: {plan.path}"
        )
    output = cast(bytes, plan._output)
    original_mode = stat.S_IMODE(plan.path.stat().st_mode) if plan._original is not None else 0o600
    if plan.backup_path is not None:
        _atomic_write(plan.backup_path, cast(bytes, plan._original), original_mode)
    _atomic_write(plan.path, output, original_mode)
    plan._applied = True
    return ClientResult(
        plan.client,
        plan.path,
        plan.server_name,
        plan.action,
        True,
        True,
        False,
        plan.diff,
        plan.backup_path,
    )


def remove_client(
    client: str,
    server_name: str = DEFAULT_SERVER_NAME,
    *,
    root: str | Path | None = None,
    path: str | Path | None = None,
    platform: str | None = None,
    environ: Mapping[str, str] | None = None,
    backup: bool = True,
    dry_run: bool = False,
) -> ClientResult:
    """Plan and apply removal in one call."""

    plan = plan_removal(
        client,
        server_name,
        root=root,
        path=path,
        platform=platform,
        environ=environ,
        backup=backup,
    )
    return apply_client(plan, dry_run=dry_run)


def generic_config(
    server_name: str = DEFAULT_SERVER_NAME,
    *,
    command: str = "mcp-key-rotator",
    args: Iterable[str] = (),
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Return portable ``mcpServers`` JSON data, without writing it anywhere."""

    _validate_server_name(server_name)
    command, command_args = _command_parts(command, args)
    environment = _environment(env)
    entry = _server_entry("generic", None, command, command_args, environment)
    return {"mcpServers": {server_name: entry}}


# Short aliases are convenient for an interactive setup module.
detect = detect_clients
plan = plan_client
apply = apply_client
remove = remove_client

__all__ = [
    "CLIENT_NAMES",
    "DEFAULT_SERVER_NAME",
    "SUPPORTED_CLIENTS",
    "ClientPlan",
    "ClientResult",
    "ClientStatus",
    "apply",
    "apply_client",
    "config_path",
    "detect",
    "detect_client",
    "detect_clients",
    "generic_config",
    "plan",
    "plan_client",
    "plan_removal",
    "remove",
    "remove_client",
]
