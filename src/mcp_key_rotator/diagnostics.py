"""Offline diagnostics with actionable, credential-free repair guidance."""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

from .adapters import get_adapter
from .clients import detect_clients
from .config import load_config
from .errors import RotatorError


def doctor_report(config_path: Path) -> tuple[dict[str, Any], int]:
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, message: str, repair: str | None = None) -> None:
        item: dict[str, Any] = {"name": name, "ok": ok, "message": message}
        if repair:
            item["repair"] = repair
        checks.append(item)

    try:
        config = load_config(config_path)
    except (RotatorError, OSError) as exc:
        check("configuration", False, str(exc), "Run 'mkr setup' or 'mkr config validate'.")
        return {"outcome": "needs_input", "checks": checks}, 3

    check("configuration", True, f"Loaded schema v2 from {config.source}")
    for provider in config.providers.values():
        try:
            get_adapter(provider)
        except RotatorError as exc:
            check(f"adapter:{provider.name}", False, str(exc), "Install or correct the adapter.")
        else:
            check("adapter:" + provider.name, True, f"Using {provider.adapter}")
        if provider.server is None:
            check(
                f"server:{provider.name}",
                False,
                "No upstream server is configured.",
                "Run 'mkr setup --provider " + provider.name + "'.",
            )
        elif provider.server.transport == "stdio":
            command = shutil.which(provider.server.command)
            check(
                f"runtime:{provider.name}",
                command is not None,
                f"Executable {provider.server.command!r} "
                + ("was found." if command else "was not found on PATH."),
                None if command else "Install the server runtime or correct server.command.",
            )
        else:
            check(
                f"server:{provider.name}",
                True,
                f"Configured {provider.server.transport} upstream; no network request was made.",
            )
    state = config.settings.state_path
    parent = state.parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
        writable = os.access(parent, os.W_OK)
    except OSError:
        writable = False
    check(
        "state",
        writable,
        f"State directory {parent} is " + ("writable." if writable else "not writable."),
        None if writable else "Correct directory permissions or set MKR_STATE_PATH.",
    )
    clients = detect_clients()
    for client in clients:
        if client.exists:
            check(
                f"client:{client.client}",
                client.valid,
                f"{client.path} is " + ("valid." if client.valid else "invalid."),
                None
                if client.valid
                else "Repair the file manually; setup refuses malformed files.",
            )
    ok = all(item["ok"] for item in checks)
    return {
        "outcome": "success" if ok else "error",
        "config_path": str(config.source),
        "state_path": str(state),
        "network_checks": False,
        "checks": checks,
    }, 0 if ok else 2
