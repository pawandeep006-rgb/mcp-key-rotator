"""Strict YAML configuration loading with environment-only credentials."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from .errors import ConfigError
from .models import (
    AppConfig,
    KeyConfig,
    ProviderConfig,
    QuotaConfig,
    ServerConfig,
    Settings,
)

_ENV_REFERENCE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")
_ENV_INTERPOLATION = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PATTERN_KINDS = {
    "quota_exhausted",
    "rate_limited",
    "invalid",
    "billing",
    "transient",
}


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


def _load_key(raw: Any, context: str, environ: Mapping[str, str]) -> KeyConfig:
    data = _mapping(raw, context)
    _allowed(data, {"name", "env", "value"}, context)
    name = _name(data.get("name"), f"{context}.name")
    has_env = "env" in data
    has_value = "value" in data
    if has_env == has_value:
        raise ConfigError(f"{context} must define exactly one of env or value")

    if has_env:
        env_name = _string(data["env"], f"{context}.env")
        if not _ENV_NAME.fullmatch(env_name):
            raise ConfigError(f"{context}.env is not a valid environment variable name")
    else:
        reference = _string(data["value"], f"{context}.value")
        match = _ENV_REFERENCE.fullmatch(reference)
        if not match:
            raise ConfigError(
                f"{context} must reference an environment variable as ${{VARIABLE}}; "
                "literal credentials are not accepted"
            )
        env_name = match.group(1)

    if env_name not in environ or not environ[env_name]:
        raise ConfigError(f"environment variable {env_name} required by {context} is not set")
    return KeyConfig(name=name, value=environ[env_name], env_name=env_name)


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


def _load_quota(raw: Any, settings: Settings, provider: str) -> QuotaConfig:
    if raw is None:
        raw = {}
    data = _mapping(raw, f"providers.{provider}.quota")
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
        reset_day=_reset_day(
            data.get("reset_day", settings.reset_day), f"providers.{provider}.quota.reset_day"
        ),
        timezone=_timezone(
            data.get("timezone", settings.timezone), f"providers.{provider}.quota.timezone"
        ),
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
    _allowed(data, {"command", "args", "env", "cwd", "inherit_env"}, context)
    command = _string(data.get("command"), f"{context}.command")
    raw_args = data.get("args", [])
    if not isinstance(raw_args, list):
        raise ConfigError(f"{context}.args must be a list")
    args = tuple(_expand(arg, f"{context}.args", environ) for arg in raw_args)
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
    return ServerConfig(command=command, args=args, env=env, cwd=cwd, inherit_env=inherit)


def load_config(path: str | Path, environ: Mapping[str, str] | None = None) -> AppConfig:
    """Load and validate configuration, resolving secrets only from the environment."""

    source = Path(path).expanduser().resolve()
    environ = os.environ if environ is None else environ
    try:
        with source.open("r", encoding="utf-8") as handle:
            raw = yaml.safe_load(handle)
    except OSError as exc:
        raise ConfigError(f"cannot read configuration file: {source}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in configuration file: {source}") from exc

    root = _mapping(raw, "configuration")
    _allowed(root, {"providers", "settings"}, "configuration")
    raw_settings = _mapping(root.get("settings", {}), "settings")
    _allowed(raw_settings, {"state_path", "timezone", "reset_day", "quota_reset"}, "settings")
    if raw_settings.get("quota_reset", "monthly") != "monthly":
        raise ConfigError("settings.quota_reset currently supports only 'monthly'")
    timezone = _timezone(raw_settings.get("timezone", "UTC"), "settings.timezone")
    reset_day = _reset_day(raw_settings.get("reset_day", 1), "settings.reset_day")
    state_path = Path(
        _expand(
            raw_settings.get("state_path", "~/.mcp-key-rotator/state.db"),
            "settings.state_path",
            environ,
        )
    ).expanduser()
    if not state_path.is_absolute():
        state_path = source.parent / state_path
    settings = Settings(state_path=state_path.resolve(), timezone=timezone, reset_day=reset_day)

    raw_providers = _mapping(root.get("providers"), "providers")
    if not raw_providers:
        raise ConfigError("at least one provider must be configured")
    providers: dict[str, ProviderConfig] = {}
    for raw_name, raw_provider in raw_providers.items():
        name = _name(raw_name, "provider name")
        context = f"providers.{name}"
        data = _mapping(raw_provider, context)
        _allowed(data, {"strategy", "adapter", "injection", "server", "quota", "keys"}, context)
        strategy = _string(data.get("strategy", "round_robin"), f"{context}.strategy")
        if strategy not in {"round_robin", "random"}:
            raise ConfigError(f"{context}.strategy must be round_robin or random")

        raw_adapter = data.get("adapter", "generic")
        if isinstance(raw_adapter, Mapping):
            _allowed(raw_adapter, {"type"}, f"{context}.adapter")
            adapter = _name(raw_adapter.get("type"), f"{context}.adapter.type")
        else:
            adapter = _name(raw_adapter, f"{context}.adapter")

        injection = _mapping(data.get("injection"), f"{context}.injection")
        _allowed(injection, {"env"}, f"{context}.injection")
        credential_env = _string(injection.get("env"), f"{context}.injection.env")
        if not _ENV_NAME.fullmatch(credential_env):
            raise ConfigError(f"{context}.injection.env is not a valid environment variable name")

        raw_keys = data.get("keys")
        if not isinstance(raw_keys, list) or not raw_keys:
            raise ConfigError(f"{context}.keys must contain at least one key")
        keys = tuple(
            _load_key(item, f"{context}.keys[{index}]", environ)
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
            quota=_load_quota(data.get("quota"), settings, name),
        )
    return AppConfig(providers=providers, settings=settings, source=source)
