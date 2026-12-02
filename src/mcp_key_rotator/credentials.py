"""Credential sources. Secret values never enter configuration files or logs."""

from __future__ import annotations

from collections.abc import Mapping

from .errors import ConfigError

SERVICE_NAME = "mcp-key-rotator"


def environment_secret(name: str, environ: Mapping[str, str]) -> str:
    value = environ.get(name, "")
    if not value:
        raise ConfigError(f"environment variable {name} is not set or is empty")
    return value


def optional_keyring_secret(reference: str) -> str | None:
    """Read a vault value for transactional setup without exposing it to callers' reports."""

    try:
        import keyring

        return keyring.get_password(SERVICE_NAME, reference)
    except Exception as exc:
        raise ConfigError(
            f"OS credential vault is unavailable for '{reference}'; use an environment key instead"
        ) from exc


def keyring_secret(reference: str) -> str:
    value = optional_keyring_secret(reference)
    if not value:
        raise ConfigError(f"OS credential vault entry '{reference}' is missing or empty")
    return value


def save_keyring_secret(reference: str, value: str) -> None:
    if not value:
        raise ConfigError("credential value cannot be empty")
    try:
        import keyring

        keyring.set_password(SERVICE_NAME, reference, value)
    except Exception as exc:
        raise ConfigError("could not save the credential in the OS credential vault") from exc


def delete_keyring_secret(reference: str, *, suppress_errors: bool = True) -> None:
    try:
        import keyring

        keyring.delete_password(SERVICE_NAME, reference)
    except Exception as exc:
        if not suppress_errors:
            raise ConfigError("could not restore the OS credential vault during rollback") from exc
        # Uninstall must not fail merely because a vault is locked or an entry is absent.
        return
