"""Shared detect, plan, apply, verify, and rollback setup workflow.

The interactive TUI and automation CLI both call this module. Staged credential values are
excluded from its reports, which are safe to serialize as JSON.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import stat
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from .clients import (
    CLIENT_NAMES,
    ClientPlan,
    ClientResult,
    apply_client,
    detect_clients,
    plan_client,
)
from .config import _reject_literal_credentials, default_config_path, load_config
from .credentials import (
    delete_keyring_secret,
    optional_keyring_secret,
    save_keyring_secret,
)
from .errors import ConfigError

ENVIRONMENT_CREDENTIALS: dict[str, tuple[str, ...]] = {
    "github": ("GITHUB_TOKEN", "GITHUB_PERSONAL_ACCESS_TOKEN", "GH_TOKEN"),
    "openrouter": ("OPENROUTER_API_KEY",),
    "tavily": ("TAVILY_API_KEY",),
    "brave-search": ("BRAVE_API_KEY",),
    "exa": ("EXA_API_KEY",),
}
CREDENTIAL_ENV = {
    "github": "GITHUB_PERSONAL_ACCESS_TOKEN",
    "openrouter": "OPENROUTER_API_KEY",
    "tavily": "TAVILY_API_KEY",
    "brave-search": "BRAVE_API_KEY",
    "exa": "EXA_API_KEY",
}
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SECRET_NAME = re.compile(r"(?i)(?:token|secret|password|credential|api[-_]?key|private[-_]?key)")


class SetupError(ConfigError):
    """A safe setup failure."""


@dataclass(slots=True)
class SetupRequest:
    provider: str | None = None
    clients: tuple[str, ...] = ()
    key_envs: tuple[str, ...] = ()
    keyring_refs: tuple[str, ...] = ()
    keyring_values: Mapping[str, str] = field(default_factory=dict, repr=False)
    credential_env: str | None = None
    credential_header: str | None = None
    credential_scheme: str | None = None
    server_command: str | None = None
    server_args: tuple[str, ...] = ()
    server_url: str | None = None
    transport: str | None = None
    strategy: str = "round_robin"
    apply: bool = False
    config_path: Path = field(default_factory=default_config_path)
    executable: str = "mkr"
    root: Path | None = None
    client_paths: dict[str, Path] = field(default_factory=dict)
    environ: Mapping[str, str] = field(default_factory=lambda: os.environ)


@dataclass(slots=True)
class SetupReport:
    outcome: str
    provider: str | None = None
    config_path: Path | None = None
    config_changed: bool = False
    config_diff: str = ""
    clients: list[dict[str, Any]] = field(default_factory=list)
    detected_clients: list[dict[str, Any]] = field(default_factory=list)
    key_sources: list[dict[str, str]] = field(default_factory=list)
    missing: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    backups: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "provider": self.provider,
            "config_path": str(self.config_path) if self.config_path else None,
            "config_changed": self.config_changed,
            "config_diff": self.config_diff,
            "clients": self.clients,
            "detected_clients": self.detected_clients,
            "key_sources": self.key_sources,
            "missing": self.missing,
            "warnings": self.warnings,
            "backups": self.backups,
        }


def _provider_from_keys(request: SetupRequest) -> str | None:
    if request.provider:
        return request.provider
    detected = [
        name
        for name, variables in ENVIRONMENT_CREDENTIALS.items()
        if any(variable in request.environ for variable in variables)
        or any(
            variable in request.environ
            for variable in discover_key_variables(name, request.environ)
        )
    ]
    return detected[0] if len(detected) == 1 else None


def discover_key_variables(provider: str, environ: Mapping[str, str]) -> list[str]:
    """Return only names of likely credentials; values are never inspected or returned."""

    candidates = ENVIRONMENT_CREDENTIALS.get(provider, ())
    prefixes = []
    for candidate in candidates:
        prefixes.extend((candidate + "_", candidate.replace("_API_KEY", "_KEY") + "_"))
    names = {
        name
        for name in environ
        if name in candidates or any(name.startswith(prefix) for prefix in prefixes)
    }
    return sorted(names)


def _validate_provider(provider: str) -> str:
    if not _NAME.fullmatch(provider):
        raise SetupError(
            "provider name must contain only letters, digits, dots, dashes, and underscores"
        )
    return provider


def _existing_document(path: Path) -> tuple[dict[str, Any], bytes | None, list[str]]:
    try:
        original = path.read_bytes()
    except FileNotFoundError:
        return {"version": 2, "providers": {}}, None, []
    except OSError as exc:
        raise SetupError(f"cannot read configuration: {path}") from exc
    try:
        document = yaml.safe_load(original.decode("utf-8"))
    except (UnicodeError, yaml.YAMLError) as exc:
        raise SetupError(
            f"configuration is not valid YAML; repair or move it first: {path}"
        ) from exc
    if not isinstance(document, dict):
        raise SetupError(f"configuration must contain a mapping: {path}")
    warnings: list[str] = []
    if document.get("version") != 2:
        warnings.append("Legacy configuration will be backed up and replaced with schema v2.")
        return {"version": 2, "providers": {}}, original, warnings
    providers = document.get("providers")
    if not isinstance(providers, dict):
        raise SetupError("configuration providers must be a mapping")
    return document, original, warnings


def _existing_provider(document: Mapping[str, Any], provider: str) -> dict[str, Any]:
    value = document.get("providers", {}).get(provider, {})
    if not isinstance(value, dict):
        raise SetupError(f"provider '{provider}' must be a mapping")
    return value


def _key_entries(
    request: SetupRequest, provider: str, existing: Mapping[str, Any]
) -> list[dict[str, str]]:
    variables = list(request.key_envs)
    references = list(request.keyring_refs)
    if not variables and not references:
        variables = discover_key_variables(provider, request.environ)
    old_keys = existing.get("keys", [])
    old_by_reference: dict[tuple[str, str], str] = {}
    if isinstance(old_keys, list):
        for index, item in enumerate(old_keys):
            if not isinstance(item, dict):
                continue
            source = "env" if "env" in item else "keyring" if "keyring" in item else ""
            reference = item.get(source) if source else None
            name = item.get("name", f"key-{index + 1}")
            if source and isinstance(reference, str) and isinstance(name, str):
                old_by_reference[(source, reference)] = name
    entries: list[dict[str, str]] = []
    used_names: set[str] = set()
    for source, items in (("env", variables), ("keyring", references)):
        for reference in items:
            if source == "env" and not _ENV_NAME.fullmatch(reference):
                raise SetupError(f"invalid credential environment variable name: {reference}")
            if not reference or "\x00" in reference:
                raise SetupError("credential references cannot be empty or contain NUL")
            name = old_by_reference.get((source, reference), f"key-{len(entries) + 1}")
            while name in used_names:
                name = f"key-{len(entries) + 1}"
            entry = {"name": name, source: reference}
            entries.append(entry)
            used_names.add(name)
    return entries


def _server_from_existing(existing: Mapping[str, Any]) -> dict[str, Any] | None:
    server = existing.get("server")
    return dict(server) if isinstance(server, dict) else None


def _validate_server_credentials(server: Mapping[str, Any]) -> None:
    url = server.get("url")
    if isinstance(url, str):
        _reject_literal_credentials(url, "upstream URL")
    args = server.get("args", [])
    if isinstance(args, list):
        for arg in args:
            if isinstance(arg, str):
                _reject_literal_credentials(arg, "upstream arguments")


def _server_from_request(request: SetupRequest) -> dict[str, Any] | None:
    if request.server_url:
        return {
            "transport": request.transport or "streamable-http",
            "url": request.server_url,
        }
    if request.server_command:
        server: dict[str, Any] = {
            "transport": request.transport or "stdio",
            "command": request.server_command,
        }
        if request.server_args:
            server["args"] = list(request.server_args)
        return server
    return None


def _candidate_entries(client: str, path: Path) -> list[tuple[str, dict[str, Any]]]:
    """Read server metadata without returning environment values to callers."""

    # Share the client parser so JSONC and TOML validation stay aligned.
    from .clients import _read_document

    try:
        document, original = _read_document(client, path)
    except ConfigError:
        return []
    if original is None:
        return []
    from .client_catalog import catalog_client

    key = (
        "mcpServers"
        if client in {"claude-desktop", "generic"}
        else catalog_client(client).servers_key
    )
    servers = document.get(key, {})
    if client == "opencode" and isinstance(servers, dict):
        servers = servers.get("servers", servers)
    if isinstance(servers, dict):
        return [(str(name), value) for name, value in servers.items() if isinstance(value, dict)]
    if isinstance(servers, list):
        return [
            (entry["name"], entry)
            for entry in servers
            if isinstance(entry, dict) and isinstance(entry.get("name"), str)
        ]
    return []


def discover_upstream(
    provider: str,
    clients: Sequence[str],
    *,
    root: Path | None,
    paths: Mapping[str, Path],
    environ: Mapping[str, str],
) -> dict[str, Any] | None:
    """Find an unambiguous existing provider server and discard literal environment values."""

    from .clients import config_path

    candidates: dict[str, dict[str, Any]] = {}
    for client in clients:
        if client == "generic":
            continue
        path = paths.get(client) or config_path(client, root=root, environ=environ)
        for name, entry in _candidate_entries(client, path):
            env = entry.get("environment" if client == "opencode" else "env", {})
            env_names = set(env) if isinstance(env, dict) else set()
            if provider not in name.lower() and CREDENTIAL_ENV.get(provider) not in env_names:
                continue
            command_value = entry.get("command")
            url = entry.get("url", entry.get("httpUrl"))
            if isinstance(command_value, list):
                if not command_value or not all(isinstance(part, str) for part in command_value):
                    continue
                command, args = command_value[0], command_value[1:]
            elif isinstance(command_value, str):
                raw_args = entry.get("args", [])
                if not isinstance(raw_args, list) or not all(
                    isinstance(arg, str) for arg in raw_args
                ):
                    continue
                command, args = command_value, raw_args
            elif isinstance(url, str):
                command, args = "", []
            else:
                continue
            executable = Path(command).stem.lower()
            if executable in {"mkr", "mcp-key-rotator", "mcp-key-rotator.exe"}:
                continue
            if url:
                server: dict[str, Any] = {
                    "transport": "http-sse" if entry.get("type") == "sse" else "streamable-http",
                    "url": url,
                }
            else:
                server = {"transport": "stdio", "command": command, "args": list(args)}
            inherited = sorted(
                env_name
                for env_name in env_names
                if env_name != CREDENTIAL_ENV.get(provider) and _ENV_NAME.fullmatch(env_name)
            )
            if inherited:
                server["inherit_env"] = inherited
            fingerprint = yaml.safe_dump(server, sort_keys=True)
            candidates[fingerprint] = server
    if len(candidates) == 1:
        return next(iter(candidates.values()))
    return None


def _staged_keyring_values(request: SetupRequest) -> dict[str, str]:
    references = set(request.keyring_refs)
    unknown = set(request.keyring_values) - references
    if unknown:
        raise SetupError("staged credential values do not match the planned vault references")
    staged: dict[str, str] = {}
    for reference in request.keyring_refs:
        if reference not in request.keyring_values:
            continue
        value = request.keyring_values[reference]
        if not isinstance(value, str) or not value or "\x00" in value:
            raise SetupError("credential values must be non-empty strings without NUL")
        staged[reference] = value
    return staged


def add_key_reference(
    path: Path,
    provider: str,
    *,
    source: str,
    reference: str | None,
    name: str | None,
    environ: Mapping[str, str],
    keyring_value: str | None = None,
) -> Path | None:
    """Add one external credential reference and return its backup path."""

    if source not in {"env", "keyring"}:
        raise SetupError("credential source must be env or keyring")
    if source == "env" and (reference is None or not _ENV_NAME.fullmatch(reference)):
        raise SetupError("invalid credential environment variable name")
    if reference is not None and (not reference or "\x00" in reference):
        raise SetupError("credential reference cannot be empty or contain NUL")
    if reference is None and (source != "keyring" or keyring_value is None):
        raise SetupError("credential reference is required without a staged vault value")
    document, original, _ = _existing_document(path)
    if original is None:
        raise SetupError("run 'mkr setup' before adding keys")
    providers = document.get("providers", {})
    if provider not in providers or not isinstance(providers[provider], dict):
        raise SetupError(f"provider '{provider}' is not configured")
    keys = providers[provider].setdefault("keys", [])
    if not isinstance(keys, list):
        raise SetupError(f"provider '{provider}' keys must be a list")
    key_name = name or f"key-{len(keys) + 1}"
    _validate_provider(key_name)
    if any(isinstance(key, dict) and key.get("name") == key_name for key in keys):
        raise SetupError(f"key '{key_name}' already exists for provider '{provider}'")
    if reference is None:
        reference = f"{provider}/{key_name}"
    keys.append({"name": key_name, source: reference})
    encoded = yaml.safe_dump(document, sort_keys=False, allow_unicode=True).encode("utf-8")
    try:
        current = path.read_bytes()
    except FileNotFoundError:
        current = None
    if current != original:
        raise SetupError("configuration changed while adding the key; no files were applied")
    if source != "keyring" and keyring_value is not None:
        raise SetupError("a staged credential value is only valid for a vault reference")
    staged = {reference: keyring_value} if keyring_value is not None else {}
    if keyring_value is not None and (not keyring_value or "\x00" in keyring_value):
        raise SetupError("credential values must be non-empty strings without NUL")
    previous_vault = optional_keyring_secret(reference) if staged else None
    backup = _backup(path, original)
    config_written = False
    vault_attempted = False
    try:
        _atomic_write(path, encoded)
        config_written = True
        # Validate the full plan against the staged value before mutating the vault.
        load_config(path, environ, keyring_values=staged)
        if keyring_value is not None:
            vault_attempted = True
            save_keyring_secret(reference, keyring_value)
        load_config(path, environ)
    except Exception:
        try:
            if config_written:
                _atomic_write(path, original)
        finally:
            if vault_attempted:
                if previous_vault is None:
                    delete_keyring_secret(reference, suppress_errors=False)
                else:
                    save_keyring_secret(reference, previous_vault)
        raise
    return backup


def _timestamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")


def _atomic_write(path: Path, content: bytes, mode: int | None = None) -> None:
    if mode is None:
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
        except FileNotFoundError:
            mode = 0o600
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _backup(path: Path, original: bytes) -> Path:
    backup = path.with_name(f"{path.name}.{_timestamp()}.bak")
    mode = stat.S_IMODE(path.stat().st_mode)
    _atomic_write(backup, original, mode)
    return backup


def _client_result(result: ClientResult) -> dict[str, Any]:
    return {
        "client": result.client,
        "path": str(result.path),
        "server_name": result.server_name,
        "action": result.action,
        "changed": result.changed,
        "written": result.written,
        "dry_run": result.dry_run,
        "diff": result.diff,
        "backup_path": str(result.backup_path) if result.backup_path else None,
    }


def run_setup(request: SetupRequest) -> tuple[SetupReport, list[ClientPlan]]:
    """Create or apply a setup plan. Missing input never causes a partial write."""

    path = request.config_path.expanduser().resolve()
    report = SetupReport(outcome="planned", config_path=path)
    document, original, warnings = _existing_document(path)
    report.warnings.extend(warnings)
    provider = _provider_from_keys(request)
    if provider is None:
        report.outcome = "needs_input"
        report.missing.append(
            {
                "field": "provider",
                "message": "Choose a provider or export one supported provider credential.",
                "choices": sorted(ENVIRONMENT_CREDENTIALS),
            }
        )
        return report, []
    provider = _validate_provider(provider)
    report.provider = provider
    existing = _existing_provider(document, provider)
    entries = _key_entries(request, provider, existing)
    if not entries:
        report.outcome = "needs_input"
        report.missing.append(
            {
                "field": "keys",
                "message": (
                    "Export a credential or supply --key-env VARIABLE / --keyring REFERENCE."
                ),
            }
        )
        return report, []
    for entry in entries:
        if "env" in entry and not request.environ.get(entry["env"]):
            report.missing.append(
                {
                    "field": "credential",
                    "message": f"Environment variable {entry['env']} is not set.",
                }
            )
    report.key_sources = [dict(entry) for entry in entries]

    selected_clients = request.clients
    if not selected_clients:
        detected = detect_clients(
            root=request.root,
            paths=request.client_paths,
            environ=request.environ,
        )
        report.detected_clients = [
            {
                "client": item.client,
                "path": str(item.path) if item.path else None,
                "exists": item.exists,
                "configured": item.configured,
                "valid": item.valid,
                "error": item.error,
            }
            for item in detected
        ]
        selected_clients = tuple(item.client for item in detected if item.exists and item.valid)
        if not selected_clients:
            # A valid, empty default configuration is still useful for agent-driven setup.
            selected_clients = ("opencode",)
    unknown = set(selected_clients) - set(CLIENT_NAMES)
    if unknown:
        raise SetupError(f"unsupported client(s): {', '.join(sorted(unknown))}")

    server = _server_from_request(request) or _server_from_existing(existing)
    if server is None:
        server = discover_upstream(
            provider,
            selected_clients,
            root=request.root,
            paths=request.client_paths,
            environ=request.environ,
        )
    if server is not None:
        _validate_server_credentials(server)
    if server is None:
        report.missing.append(
            {
                "field": "server",
                "message": (
                    "Supply --server-command and --server-arg, or --server-url; "
                    "no runtime was installed automatically."
                ),
            }
        )
    if report.missing:
        report.outcome = "needs_input"
        return report, []

    new_provider = dict(existing)
    new_provider.update({"keys": entries, "server": server})
    if (
        provider not in CREDENTIAL_ENV
        and not request.credential_env
        and "credential_env" not in new_provider
    ):
        report.outcome = "needs_input"
        report.missing.append(
            {
                "field": "credential_env",
                "message": "Specify the environment variable expected by the upstream server.",
            }
        )
        return report, []
    if request.credential_env or provider in CREDENTIAL_ENV or "credential_env" not in new_provider:
        new_provider["credential_env"] = request.credential_env or CREDENTIAL_ENV[provider]
    if request.credential_header is not None or request.credential_scheme is not None:
        if server.get("transport", "stdio") == "stdio":
            raise SetupError("HTTP credential headers require an upstream HTTP URL")
        new_provider["server"] = dict(server)
        if request.credential_header is not None:
            new_provider["server"]["credential_header"] = request.credential_header
        if request.credential_scheme is not None:
            new_provider["server"]["credential_scheme"] = request.credential_scheme
    if request.strategy != "round_robin" or "strategy" in existing:
        new_provider["strategy"] = request.strategy
    document = dict(document)
    document["version"] = 2
    document["providers"] = dict(document.get("providers", {}))
    document["providers"][provider] = new_provider
    encoded = (yaml.safe_dump(document, sort_keys=False, allow_unicode=True)).encode("utf-8")
    report.config_changed = encoded != original
    if report.config_changed:
        # A semantic summary cannot disclose literal values from an existing server.env,
        # URL, argument, or other free-form field in a unified YAML diff.
        report.config_diff = (
            f"~ providers.{provider}: {len(entries)} credential reference(s), "
            f"{server.get('transport', 'stdio')} upstream\n"
        )

    server_name = f"rotated-{provider}"
    plans = [
        plan_client(
            client,
            server_name,
            command=request.executable,
            args=["--config", str(path), "run", provider],
            root=request.root,
            path=request.client_paths.get(client),
            environ=request.environ,
        )
        for client in selected_clients
    ]
    report.clients = [
        {
            "client": plan.client,
            "path": str(plan.path),
            "server_name": plan.server_name,
            "action": plan.action,
            "changed": plan.changed,
            "written": False,
            "dry_run": not request.apply,
            "diff": plan.diff,
            "backup_path": None,
        }
        for plan in plans
    ]
    staged = _staged_keyring_values(request)
    if not request.apply:
        report.outcome = "dry_run"
        return report, plans

    # Snapshot every destination before changing either YAML or vault state.
    previous_vault = {reference: optional_keyring_secret(reference) for reference in staged}
    vault_attempted: list[str] = []
    config_written = False
    config_backup: Path | None = None
    try:
        if report.config_changed:
            try:
                current = path.read_bytes()
            except FileNotFoundError:
                current = None
            if current != original:
                raise SetupError("configuration changed during setup; no files were applied")
            if original is not None:
                config_backup = _backup(path, original)
                report.backups.append(str(config_backup))
            _atomic_write(path, encoded)
            config_written = True
        # Validate the complete plan with staged values before touching the vault or clients.
        load_config(path, request.environ, keyring_values=staged)
        for reference, value in staged.items():
            vault_attempted.append(reference)
            save_keyring_secret(reference, value)
        results = []
        for plan in plans:
            result = apply_client(plan)
            results.append(result)
            if result.backup_path:
                report.backups.append(str(result.backup_path))
        report.clients = [_client_result(result) for result in results]
        report.outcome = "success"
        return report, plans
    except Exception:
        try:
            # Include a plan whose writer failed after replacing its file. Plans that
            # refused a concurrent modification were never applied and are not restored.
            for plan in reversed([item for item in plans if item._applied]):
                if plan._original is None:
                    plan.path.unlink(missing_ok=True)
                else:
                    _atomic_write(plan.path, plan._original)
            if config_written:
                if original is None:
                    path.unlink(missing_ok=True)
                else:
                    _atomic_write(path, original)
        finally:
            for reference in reversed(vault_attempted):
                previous = previous_vault[reference]
                if previous is None:
                    delete_keyring_secret(reference, suppress_errors=False)
                else:
                    save_keyring_secret(reference, previous)
        raise


def split_command(command: str) -> tuple[str, tuple[str, ...]]:
    """Parse a guided-setup command without invoking a shell."""

    try:
        parts = shlex.split(command, posix=os.name != "nt")
    except ValueError as exc:
        raise SetupError("server command contains an unmatched quote") from exc
    if not parts:
        raise SetupError("server command cannot be empty")
    if os.name == "nt":
        parts = [
            part[1:-1] if len(part) >= 2 and part[0] == part[-1] and part[0] in {'"', "'"} else part
            for part in parts
        ]
    return parts[0], tuple(parts[1:])


def runtime_available(command: str) -> bool:
    return shutil.which(command) is not None
