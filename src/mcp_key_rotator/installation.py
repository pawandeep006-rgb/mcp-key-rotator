from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Literal

from .errors import RotatorError

PACKAGE_NAME = "mcp-key-rotator"
PackageManager = Literal["uv", "pipx", "pip"]


def detect_package_manager(prefix: Path | None = None) -> PackageManager:
    prefix = (prefix or Path(sys.prefix)).resolve()
    for variable, manager in (("PIPX_HOME", "pipx"), ("UV_TOOL_DIR", "uv")):
        root = os.environ.get(variable)
        if root and (prefix == Path(root).resolve() or Path(root).resolve() in prefix.parents):
            return manager
    parts = {part.lower() for part in prefix.parts}
    if "pipx" in parts:
        return "pipx"
    if "uv" in parts and "tools" in parts:
        return "uv"
    return "pip"


def package_command(
    operation: Literal["update", "uninstall"], manager: PackageManager | None = None
) -> list[str]:
    manager = manager or detect_package_manager()
    if manager == "pip":
        action = ["install", "--upgrade"] if operation == "update" else ["uninstall", "--yes"]
        return [sys.executable, "-m", "pip", *action, PACKAGE_NAME]

    executable = shutil.which(manager)
    if executable is None:
        raise RotatorError(
            f"this installation is managed by {manager}, but '{manager}' was not found on PATH"
        )
    if manager == "uv":
        action = "upgrade" if operation == "update" else "uninstall"
        return [executable, "tool", action, PACKAGE_NAME]
    action = "upgrade" if operation == "update" else "uninstall"
    return [executable, action, PACKAGE_NAME]


def _run_after_exit(command: list[str], operation: str) -> None:
    comspec = os.environ.get("COMSPEC") or shutil.which("cmd")
    if comspec is None:
        raise RotatorError("could not find cmd.exe to finish the package operation after mkr exits")
    delayed = f"ping 127.0.0.1 -n 3 >nul & {subprocess.list2cmdline(command)}"
    flags = (
        subprocess.CREATE_NEW_PROCESS_GROUP
        | subprocess.DETACHED_PROCESS
        | subprocess.CREATE_NO_WINDOW
    )
    subprocess.Popen(
        [comspec, "/d", "/s", "/c", delayed],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=flags,
    )
    print(f"Package {operation} scheduled; it will finish after mkr exits.", flush=True)


def run_package_command(operation: Literal["update", "uninstall"]) -> None:
    command = package_command(operation)
    print(f"Running: {shlex.join(command)}", flush=True)
    if os.name == "nt":
        _run_after_exit(command, operation)
        return
    result = subprocess.run(command, check=False)
    if result.returncode:
        raise RotatorError(f"package {operation} failed with exit code {result.returncode}")
    print(f"Package {operation} completed successfully.", flush=True)
