"""Credential redaction and least-privilege child environments."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping

from .models import ServerConfig

_POSIX_ENV = ("HOME", "LOGNAME", "PATH", "SHELL", "TERM", "USER")
_WINDOWS_ENV = (
    "APPDATA",
    "COMSPEC",
    "HOMEDRIVE",
    "HOMEPATH",
    "LOCALAPPDATA",
    "PATH",
    "PATHEXT",
    "PROCESSOR_ARCHITECTURE",
    "SYSTEMDRIVE",
    "SYSTEMROOT",
    "TEMP",
    "TMP",
    "USERNAME",
    "USERPROFILE",
)
_AUTH_PATTERN = re.compile(r"(?i)(authorization\s*[:=]\s*(?:bearer|token)\s+)([^\s,;]+)")


class SecretRedactor:
    """Redact configured credentials and common authorization headers from text."""

    def __init__(self, secrets: Iterable[str]):
        self._secrets = tuple(sorted({value for value in secrets if value}, key=len, reverse=True))

    def redact(self, value: object) -> str:
        text = str(value)
        for secret in self._secrets:
            text = text.replace(secret, "[REDACTED]")
        return _AUTH_PATTERN.sub(r"\1[REDACTED]", text)


def child_environment(
    server: ServerConfig,
    credential_env: str,
    credential: str,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build a minimal environment without leaking the other configured keys."""

    source = os.environ if environ is None else environ
    inherited = _WINDOWS_ENV if os.name == "nt" else _POSIX_ENV
    result = {name: source[name] for name in inherited if name in source}
    for name in server.inherit_env:
        if name in source:
            result[name] = source[name]
    result.update(server.env)
    result[credential_env] = credential
    return result
