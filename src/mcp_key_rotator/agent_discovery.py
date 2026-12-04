"""Discover credential-bearing MCP servers from catalogued client configs."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .client_catalog import catalog_client, catalog_paths, platform_name
from .clients import _read_document
from .config import _reject_literal_credentials
from .errors import ConfigError

_SECRET_NAME = re.compile(
    r"(?i)(?:token|secret|password|credential|api[-_]?key|private[-_]?key|authorization)"
)
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class DiscoveredMcp:
    client: str
    name: str
    credential_env: str | None
    path: Path
    credential_header: str | None = None
    command: str | None = None
    args: tuple[str, ...] = ()
    url: str | None = None
    transport: str | None = None
    issue: str | None = None

    @property
    def provider(self) -> str:
        provider = re.sub(r"[^A-Za-z0-9_.-]+", "-", self.name).strip("-.").lower()
        return provider or "mcp"

    def manual_command(self, config_path: Path, executable: str = "mkr") -> str | None:
        if self.issue or not self.credential_env:
            return None
        parts = [
            executable,
            "--config",
            str(config_path),
            "setup",
            "--agent",
            "--provider",
            self.provider,
            "--client",
            self.client,
            "--key-env",
            f"{self.credential_env}_1",
            "--key-env",
            f"{self.credential_env}_2",
            "--credential-env",
            self.credential_env,
        ]
        if self.command:
            parts.extend(["--server-command", self.command])
            for arg in self.args:
                parts.extend(["--server-arg", arg])
        elif self.url:
            parts.extend(["--server-url", self.url])
            if self.transport:
                parts.extend(["--transport", self.transport])
            if self.credential_header:
                parts.extend(["--credential-header", self.credential_header])
                if self.credential_header.lower() != "authorization":
                    parts.extend(["--credential-scheme", ""])
        else:
            return None
        parts.append("--apply")
        if os.name == "nt":
            return subprocess.list2cmdline(parts)
        return shlex.join(parts)


@dataclass(frozen=True)
class AgentScan:
    client: str
    installed: bool
    paths: tuple[Path, ...] = ()
    servers: tuple[DiscoveredMcp, ...] = ()
    issues: tuple[str, ...] = field(default_factory=tuple)


def _server_entries(
    document: Mapping[str, Any], client: str
) -> list[tuple[str, Mapping[str, Any]]]:
    key = catalog_client(client).servers_key
    servers = document.get(key, {})
    if client == "opencode" and isinstance(servers, dict):
        servers = servers.get("servers", servers)
    if isinstance(servers, dict):
        return [(str(name), entry) for name, entry in servers.items() if isinstance(entry, dict)]
    if isinstance(servers, list):
        return [
            (entry["name"], entry)
            for entry in servers
            if isinstance(entry, dict) and isinstance(entry.get("name"), str)
        ]
    return []


def _safe_launch(entry: Mapping[str, Any]) -> dict[str, Any]:
    command_value = entry.get("command")
    url = entry.get("url", entry.get("httpUrl", entry.get("serverUrl")))
    try:
        if isinstance(command_value, list) and command_value:
            command, raw_args = command_value[0], command_value[1:]
        elif isinstance(command_value, str) and command_value:
            command = command_value
            raw_args = entry.get("args", [])
        else:
            command = None
            raw_args = []
        if isinstance(command, str) and command:
            if not isinstance(raw_args, list) or not all(isinstance(arg, str) for arg in raw_args):
                return {"issue": "The MCP command has an unsupported argument list."}
            _reject_literal_credentials(command, "upstream command")
            for arg in raw_args:
                _reject_literal_credentials(arg, "upstream arguments")
            return {"command": command, "args": tuple(raw_args), "transport": "stdio"}
        if isinstance(url, str) and url:
            _reject_literal_credentials(url, "upstream URL")
            transport = "http-sse" if entry.get("type") == "sse" else "streamable-http"
            return {"url": url, "transport": transport}
    except ConfigError:
        return {"issue": "Move inline credentials to an external reference before rotating them."}
    return {"issue": "The MCP entry has no supported stdio command or HTTP URL."}


def _credential(entry: Mapping[str, Any], remote: bool) -> tuple[str | None, str | None]:
    environment = entry.get("environment" if "environment" in entry else "env", {})
    if isinstance(environment, dict):
        for name in environment:
            if isinstance(name, str) and _ENV_NAME.fullmatch(name) and _SECRET_NAME.search(name):
                return name, None
    headers = entry.get("headers", {})
    if remote and isinstance(headers, dict):
        for name in headers:
            if isinstance(name, str) and _SECRET_NAME.search(name):
                variable = re.sub(r"[^A-Za-z0-9_]", "_", name).upper()
                if _ENV_NAME.fullmatch(variable):
                    return variable, name
    return None, None


def _entry_requires_credential(entry: Mapping[str, Any]) -> bool:
    for key in ("env", "environment", "headers"):
        values = entry.get(key, {})
        if isinstance(values, dict) and any(
            isinstance(name, str) and _SECRET_NAME.search(name) for name in values
        ):
            return True
    args = entry.get("args", [])
    return isinstance(args, list) and any(
        isinstance(arg, str) and _SECRET_NAME.search(arg) for arg in args
    )


def _discovered_server(
    client: str, name: str, entry: Mapping[str, Any], path: Path
) -> DiscoveredMcp | None:
    if entry.get("disabled") is True or entry.get("enabled") is False:
        return None
    launch = _safe_launch(entry)
    credential_env, credential_header = _credential(entry, "url" in launch)
    issue = launch.get("issue")
    if issue is None and credential_env is None:
        issue = "A credential was detected, but no usable environment variable name was found."
    return DiscoveredMcp(
        client=client,
        name=name,
        credential_env=credential_env,
        path=path,
        credential_header=credential_header,
        command=launch.get("command"),
        args=launch.get("args", ()),
        url=launch.get("url"),
        transport=launch.get("transport"),
        issue=issue,
    )


def scan_agent(
    client: str,
    *,
    root: str | Path | None = None,
    path: Path | None = None,
    platform: str | None = None,
    environ: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> AgentScan:
    spec = catalog_client(client)
    paths = (path,) if path is not None else catalog_paths(
        client, root=root, platform=platform_name(platform), environ=environ
    )
    existing = tuple(location for location in paths if location.is_file())
    installed = bool(existing) or any(which(executable) for executable in spec.executables)
    servers = []
    issues = []
    seen = set()
    for location in existing:
        try:
            document, _ = _read_document(client, location)
            entries = _server_entries(document, client)
        except ConfigError:
            issues.append(f"Could not parse MCP configuration: {location}")
            continue
        for name, entry in entries:
            if name in seen or not _entry_requires_credential(entry):
                continue
            seen.add(name)
            discovered = _discovered_server(client, name, entry, location)
            if discovered is not None:
                servers.append(discovered)
    return AgentScan(client, installed, paths, tuple(servers), tuple(issues))


def scan_agents(
    clients: Sequence[str],
    *,
    root: str | Path | None = None,
    paths: Mapping[str, Path] | None = None,
    platform: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[AgentScan, ...]:
    paths = {} if paths is None else paths
    return tuple(
        scan_agent(
            client,
            root=root,
            path=paths.get(client),
            platform=platform,
            environ=environ,
        )
        for client in clients
    )
