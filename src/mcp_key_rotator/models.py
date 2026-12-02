"""Shared domain models. Secret values are excluded from representations."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any


class KeyStatus(StrEnum):
    ACTIVE = "active"
    EXHAUSTED = "exhausted"
    INVALID = "invalid"
    BILLING = "billing"
    DISABLED = "disabled"


class FailureKind(StrEnum):
    SUCCESS = "success"
    QUOTA_EXHAUSTED = "quota_exhausted"
    RATE_LIMITED = "rate_limited"
    INVALID = "invalid"
    BILLING = "billing"
    TRANSIENT = "transient"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class Classification:
    kind: FailureKind
    retry_after: float | None = None
    reset_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class KeyConfig:
    name: str
    value: str = field(repr=False)
    env_name: str = field(repr=False)
    source: str = "env"

    @property
    def fingerprint(self) -> str:
        import hashlib

        return hashlib.sha256(self.value.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class ServerConfig:
    command: str = ""
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    cwd: Path | None = None
    inherit_env: tuple[str, ...] = ()
    transport: str = "stdio"
    url: str | None = None
    credential_header: str = "Authorization"
    credential_scheme: str = "Bearer"
    cleanup_tree: bool = False


@dataclass(frozen=True, slots=True)
class QuotaConfig:
    reset_day: int = 1
    timezone: str = "UTC"
    cooldown_seconds: float = 60.0
    transient_cooldown_seconds: float = 5.0
    observe_stderr: bool = False
    patterns: dict[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ProviderConfig:
    name: str
    strategy: str
    keys: tuple[KeyConfig, ...]
    credential_env: str
    adapter: str = "generic"
    server: ServerConfig | None = None
    quota: QuotaConfig = field(default_factory=QuotaConfig)


@dataclass(frozen=True, slots=True)
class Settings:
    state_path: Path


@dataclass(frozen=True, slots=True)
class AppConfig:
    providers: dict[str, ProviderConfig]
    settings: Settings
    source: Path


@dataclass(frozen=True, slots=True)
class SelectedKey:
    provider: str
    key: KeyConfig
    session_id: str

    @property
    def name(self) -> str:
        return self.key.name

    @property
    def value(self) -> str:
        return self.key.value


@dataclass(frozen=True, slots=True)
class KeyView:
    provider: str
    name: str
    status: KeyStatus
    eligible: bool
    selected_count: int
    success_count: int
    failure_count: int
    last_selected_at: datetime | None
    last_success_at: datetime | None
    last_error_at: datetime | None
    cooldown_until: datetime | None
    reset_at: datetime | None
    reason: str | None


@dataclass(frozen=True, slots=True)
class ErrorEnvelope:
    code: int | None
    message: str
    data: Any = None
