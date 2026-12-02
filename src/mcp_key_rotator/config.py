"""Strict, small v2 YAML configuration with environment or OS-vault credentials."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from platformdirs import user_config_path, user_data_path

from .credentials import environment_secret, keyring_secret
from .errors import ConfigError
from .models import (
    AppConfig,
    KeyConfig,
    ProviderConfig,
    QuotaConfig,
    ServerConfig,
    Settings,
)

_ENV_INTERPOLATION = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_HEADER_NAME = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_PATTERN_KINDS = {"quota_exhausted", "rate_limited", "invalid", "billing", "transient"}
_CREDENTIAL_ENV = {
    "github": "GITHUB_PERSONAL_ACCESS_TOKEN",
    "openrouter": "OPENROUTER_API_KEY",
    "tavily": "TAVILY_API_KEY",
    "brave": "BRAVE_API_KEY",
    "brave-search": "BRAVE_API_KEY",
    "exa": "EXA_API_KEY",
}
_ADAPTERS = {"github", "openrouter", "tavily", "brave-search", "exa"}
_TRANSPORTS = {"stdio", "streamable-http", "http-sse"}
_SECRET_NAME = re.compile(r"(?i)(?:token|secret|password|credential|api[-_]?key|private[-_]?key)")
_SECRET_ARGUMENT = re.compile(
    r"(?i)^--?(?:\w*[-_])?(?:token|secret|password|credential|api[-_]?key|private[-_]?key)(?:=|$)"
)


def _reject_literal_credentials(value: str, context: str) -> None:
    """Reject common inline credential forms instead of persisting them in YAML."""

    if _SECRET_ARGUMENT.match(value) or _SECRET_NAME.search(value) and "=" in value:
        raise ConfigError(
            f"{context} contains a credential-like argument; use an external reference"
        )
    try:
        parsed = urlsplit(value)
    except ValueError:
        return
    if parsed.scheme and parsed.netloc:
        if parsed.username or parsed.password:
            raise ConfigError(f"{context} must not contain URL user information")
        if any(_SECRET_NAME.search(name) for name, _ in parse_qsl(parsed.query)):
            raise ConfigError(f"{context} must not contain credentials in URL query parameters")


def default_config_path() -> Path:
    configured = os.environ.get("MKR_CONFIG")
    if configured:
        return Path(configured).expanduser().resolve()
    return user_config_path("mcp-key-rotator", appauthor=False) / "config.yaml"


def default_state_path() -> Path:
    configured = os.environ.get("MKR_STATE_PATH")
    if configured:
        return Path(configured).expanduser().resolve()
    return user_data_path("mcp-key-rotator", appauthor=False) / "state.db"


def _mapping(value: Any, context: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ConfigError(f"{context} must be a mapping")
    return value


def _allowed(data: Mapping[str, Any], names: set[str], context: str) -> None:
    unknown = sorted(set(data) - names)
    if unknown:
        raise ConfigError(f"unknown {context} field(s): {', '.join(unknown)}")


def _string(value: Any, context: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{context} must be a non-empty string")
    return value.strip()


def _name(value: Any, context: str) -> str:
    name = _string(value, context)
    if not _NAME.fullmatch(name):
        raise ConfigError(f"{context} contains unsupported characters")
    return name


def _positive_number(value: Any, context: str, *, allow_zero: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{context} must be a number")
    if value < 0 or (value == 0 and not allow_zero):
        comparator = "non-negative" if allow_zero else "greater than zero"
        raise ConfigError(f"{context} must be {comparator}")
    return float(value)


def _reset_day(value: Any, context: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 28:
        raise ConfigError(f"{context} must be an integer from 1 to 28")
    return value


def _timezone(value: Any, context: str) -> str:
    timezone = _string(value, context)
    try:
        ZoneInfo(timezone)
    except ZoneInfoNotFoundError as exc:
        raise ConfigError(f"unknown time zone in {context}: {timezone}") from exc
    return timezone


def _expand(value: Any, context: str, environ: Mapping[str, str]) -> str:
    text = _string(value, context)

    def replace(match: re.Match[str]) -> str:
        variable = match.group(1)
        if variable not in environ:
            raise ConfigError(f"environment variable {variable} required by {context} is not set")
        return environ[variable]

    return _ENV_INTERPOLATION.sub(replace, text)


def _load_key(
    raw: Any,
    index: int,
    context: str,
    environ: Mapping[str, str],
    keyring_values: Mapping[str, str] | None,
) -> KeyConfig:
    if isinstance(raw, str):
        raw = {"env": raw}
    data = _mapping(raw, context)
    _allowed(data, {"name", "env", "keyring"}, context)
    name = _name(data.get("name", f"key-{index + 1}"), f"{context}.name")
    has_env = "env" in data
    has_keyring = "keyring" in data
    if has_env == has_keyring:
        raise ConfigError(f"{context} must define exactly one of env or keyring")
    if has_env:
        reference = _string(data["env"], f"{context}.env")
        if not _ENV_NAME.fullmatch(reference):
            raise ConfigError(f"{context}.env is not a valid environment variable name")
        return KeyConfig(name, environment_secret(reference, environ), reference, "env")
    reference = _string(data["keyring"], f"{context}.keyring")
    if keyring_values is not None and reference in keyring_values:
        value = keyring_values[reference]
        if not isinstance(value, str) or not value:
            raise ConfigError(f"staged credential for '{reference}' is empty")
        return KeyConfig(name, value, reference, "keyring")
    return KeyConfig(name, keyring_secret(reference), reference, "keyring")


def _load_patterns(raw: Any, context: str) -> dict[str, tuple[str, ...]]:
    if raw is None:
        return {}
    data = _mapping(raw, context)
    unknown = sorted(set(data) - _PATTERN_KINDS)
    if unknown:
        raise ConfigError(f"unknown {context} classification(s): {', '.join(unknown)}")
    result: dict[str, tuple[str, ...]] = {}
    for kind, patterns in data.items():
        if not isinstance(patterns, list) or not patterns:
            raise ConfigError(f"{context}.{kind} must be a non-empty list of regular expressions")
        loaded = tuple(_string(item, f"{context}.{kind}") for item in patterns)
        for pattern in loaded:
            try:
                re.compile(pattern, re.IGNORECASE)
            except re.error as exc:
                raise ConfigError(f"invalid regular expression in {context}.{kind}") from exc
        result[kind] = loaded
    return result


def _load_quota(raw: Any, provider: str) -> QuotaConfig:
    data = _mapping(raw or {}, f"providers.{provider}.quota")
    _allowed(
        data,
        {
            "reset_day",
            "timezone",
            "cooldown_seconds",
            "transient_cooldown_seconds",
            "observe_stderr",
            "patterns",
        },
        f"providers.{provider}.quota",
    )
    observe = data.get("observe_stderr", False)
    if not isinstance(observe, bool):
        raise ConfigError(f"providers.{provider}.quota.observe_stderr must be a boolean")
    return QuotaConfig(
        reset_day=_reset_day(data.get("reset_day", 1), f"providers.{provider}.quota.reset_day"),
        timezone=_timezone(data.get("timezone", "UTC"), f"providers.{provider}.quota.timezone"),
        cooldown_seconds=_positive_number(
            data.get("cooldown_seconds", 60), f"providers.{provider}.quota.cooldown_seconds"
        ),
        transient_cooldown_seconds=_positive_number(
            data.get("transient_cooldown_seconds", 5),
            f"providers.{provider}.quota.transient_cooldown_seconds",
            allow_zero=True,
        ),
        observe_stderr=observe,
        patterns=_load_patterns(data.get("patterns"), f"providers.{provider}.quota.patterns"),
    )


def _load_server(
    raw: Any, provider: str, base: Path, environ: Mapping[str, str]
) -> ServerConfig | None:
    if raw is None:
        return None
    context = f"providers.{provider}.server"
    data = _mapping(raw, context)
    _allowed(
        data,
        {
            "command",
            "args",
            "env",
            "cwd",
            "inherit_env",
            "transport",
            "url",
            "credential_header",
            "credential_scheme",
            "cleanup_tree",
        },
        context,
    )
    transport = _string(
        data.get("transport", "streamable-http" if "url" in data else "stdio"),
        f"{context}.transport",
    )
    if transport not in _TRANSPORTS:
        raise ConfigError(f"{context}.transport must be stdio, streamable-http, or http-sse")
    url = None
    command = ""
    if transport == "stdio":
        command = _string(data.get("command"), f"{context}.command")
        if {"url", "credential_header", "credential_scheme"}.intersection(data):
            raise ConfigError(f"{context} HTTP fields are only valid for HTTP transports")
    else:
        process_fields = {"command", "args", "env", "cwd", "inherit_env", "cleanup_tree"}
        if process_fields.intersection(data):
            raise ConfigError(f"{context} process fields are only valid for stdio")
        url = _string(data.get("url"), f"{context}.url")
        parsed = urlsplit(url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.fragment
        ):
            raise ConfigError(
                f"{context}.url must be an HTTP(S) URL without user information or a fragment"
            )
        if parsed.scheme != "https" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise ConfigError(f"{context}.url must use HTTPS outside loopback testing")
        _reject_literal_credentials(url, f"{context}.url")
    raw_args = data.get("args", [])
    if not isinstance(raw_args, list):
        raise ConfigError(f"{context}.args must be a list")
    args = tuple(_expand(arg, f"{context}.args", environ) for arg in raw_args)
    for arg in args:
        _reject_literal_credentials(arg, f"{context}.args")
    raw_env = _mapping(data.get("env", {}), f"{context}.env")
    env = {
        _string(key, f"{context}.env key"): _expand(value, f"{context}.env.{key}", environ)
        for key, value in raw_env.items()
    }
    raw_inherit = data.get("inherit_env", [])
    if not isinstance(raw_inherit, list):
        raise ConfigError(f"{context}.inherit_env must be a list")
    inherit = tuple(_string(item, f"{context}.inherit_env") for item in raw_inherit)
    for variable in inherit:
        if not _ENV_NAME.fullmatch(variable):
            raise ConfigError(f"invalid environment variable name in {context}.inherit_env")
    cwd = None
    if "cwd" in data:
        cwd = Path(_expand(data["cwd"], f"{context}.cwd", environ)).expanduser()
        if not cwd.is_absolute():
            cwd = base / cwd
    cleanup = data.get("cleanup_tree", False)
    if not isinstance(cleanup, bool):
        raise ConfigError(f"{context}.cleanup_tree must be a boolean")
    credential_header = _string(
        data.get("credential_header", "Authorization"), f"{context}.credential_header"
    )
    if not _HEADER_NAME.fullmatch(credential_header):
        raise ConfigError(f"{context}.credential_header is not a valid HTTP header name")
    credential_scheme = data.get("credential_scheme", "Bearer")
    if not isinstance(credential_scheme, str) or any(
        character in credential_scheme for character in "\r\n"
    ):
        raise ConfigError(f"{context}.credential_scheme contains invalid characters")
    return ServerConfig(
        command=command,
        args=args,
        env=env,
        cwd=cwd,
        inherit_env=inherit,
        transport=transport,
        url=url,
        credential_header=credential_header,
        credential_scheme=credential_scheme.strip(),
        cleanup_tree=cleanup,
    )


def load_config(
    path: str | Path,
    environ: Mapping[str, str] | None = None,
    *,
    keyring_values: Mapping[str, str] | None = None,
) -> AppConfig:
    """Load v2 configuration, optionally resolving staged vault values in memory."""

    source = Path(path).expanduser().resolve()
    environ = os.environ if environ is None else environ
    try:
        with source.open("r", encoding="utf-8") as handle:
            raw = yaml.safe_load(handle)
    except OSError as exc:
        raise ConfigError(f"cannot read configuration file: {source}; run 'mkr setup'") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in configuration file: {source}") from exc
    root = _mapping(raw, "configuration")
    if root.get("version") != 2:
        raise ConfigError("unsupported configuration version; run 'mkr setup' to create a v2 file")
    _allowed(root, {"version", "providers"}, "configuration")

    state_override = environ.get("MKR_STATE_PATH")
    state_path = (
        Path(state_override).expanduser().resolve() if state_override else default_state_path()
    )
    settings = Settings(state_path=state_path)
    raw_providers = _mapping(root.get("providers"), "providers")
    if not raw_providers:
        raise ConfigError("at least one provider must be configured")
    providers: dict[str, ProviderConfig] = {}
    for raw_name, raw_provider in raw_providers.items():
        name = _name(raw_name, "provider name")
        context = f"providers.{name}"
        data = _mapping(raw_provider, context)
        _allowed(
            data, {"strategy", "adapter", "credential_env", "server", "quota", "keys"}, context
        )
        strategy = _string(data.get("strategy", "round_robin"), f"{context}.strategy")
        if strategy not in {"round_robin", "random"}:
            raise ConfigError(f"{context}.strategy must be round_robin or random")
        adapter = _name(
            data.get("adapter", name if name in _ADAPTERS else "generic"), f"{context}.adapter"
        )
        if adapter == "brave":
            adapter = "brave-search"
        credential_default = _CREDENTIAL_ENV.get(name) or _CREDENTIAL_ENV.get(adapter)
        credential_env = _string(
            data.get("credential_env", credential_default), f"{context}.credential_env"
        )
        if not _ENV_NAME.fullmatch(credential_env):
            raise ConfigError(f"{context}.credential_env is not a valid environment variable name")
        raw_keys = data.get("keys")
        if not isinstance(raw_keys, list) or not raw_keys:
            raise ConfigError(f"{context}.keys must contain at least one key")
        keys = tuple(
            _load_key(item, index, f"{context}.keys[{index}]", environ, keyring_values)
            for index, item in enumerate(raw_keys)
        )
        key_names = [key.name for key in keys]
        if len(set(key_names)) != len(key_names):
            raise ConfigError(f"{context}.keys contains duplicate names")
        providers[name] = ProviderConfig(
            name=name,
            strategy=strategy,
            keys=keys,
            credential_env=credential_env,
            adapter=adapter,
            server=_load_server(data.get("server"), name, source.parent, environ),
            quota=_load_quota(data.get("quota"), name),
        )
    return AppConfig(providers=providers, settings=settings, source=source)
