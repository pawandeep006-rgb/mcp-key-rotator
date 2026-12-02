"""Opt-in subprocess descendant containment for POSIX and Windows."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
from contextlib import suppress
from pathlib import PureWindowsPath
from typing import Any

_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9


class TreeController:
    """Own a child process group or Windows job when explicitly enabled."""

    def __init__(self, enabled: bool):
        self.enabled = enabled
        self._job: int | None = None

    def launch_options(self) -> dict[str, Any]:
        if not self.enabled:
            return {}
        if os.name == "nt":
            return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)}
        return {"start_new_session": True}

    def attach(self, process: asyncio.subprocess.Process) -> None:
        """Assign a Windows child to a kill-on-close job, with taskkill fallback."""

        if not self.enabled or os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes

            kernel = ctypes.windll.kernel32
            kernel.CreateJobObjectW.restype = wintypes.HANDLE
            kernel.OpenProcess.restype = wintypes.HANDLE
            job = kernel.CreateJobObjectW(None, None)
            if not job:
                return

            class BasicLimit(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
                    ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class IoCounters(ctypes.Structure):
                _fields_ = [
                    (name, ctypes.c_uint64)
                    for name in (
                        "ReadOperationCount",
                        "WriteOperationCount",
                        "OtherOperationCount",
                        "ReadTransferCount",
                        "WriteTransferCount",
                        "OtherTransferCount",
                    )
                ]

            class ExtendedLimit(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", BasicLimit),
                    ("IoInfo", IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            limits = ExtendedLimit()
            limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            child = kernel.OpenProcess(0x0101, False, process.pid)  # SET_QUOTA | TERMINATE
            assigned = False
            if child:
                configured = kernel.SetInformationJobObject(
                    job,
                    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                    ctypes.byref(limits),
                    ctypes.sizeof(limits),
                )
                assigned = bool(configured and kernel.AssignProcessToJobObject(job, child))
                kernel.CloseHandle(child)
            if assigned:
                self._job = int(job)
            else:
                kernel.CloseHandle(job)
        except (AttributeError, OSError, TypeError, ValueError):
            self._job = None

    def terminate(self, process: asyncio.subprocess.Process, *, force: bool = False) -> None:
        if not self.enabled:
            with suppress(ProcessLookupError):
                process.kill() if force else process.terminate()
            return
        if os.name == "nt":
            if self._job:
                try:
                    import ctypes

                    if ctypes.windll.kernel32.TerminateJobObject(self._job, 1):
                        return
                except (AttributeError, OSError):
                    pass
            taskkill = (
                PureWindowsPath(os.environ.get("SYSTEMROOT", r"C:\Windows"))
                / "System32"
                / "taskkill.exe"
            )
            with suppress(OSError):
                subprocess.run(
                    [str(taskkill), "/PID", str(process.pid), "/T", "/F"],
                    capture_output=True,
                    timeout=3,
                    check=False,
                )
            return
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL if force else signal.SIGTERM)

    def close(self) -> None:
        """Close a Windows job, terminating any descendants still attached to it."""

        if self._job:
            try:
                import ctypes

                ctypes.windll.kernel32.CloseHandle(self._job)
            except (AttributeError, OSError):
                pass
            self._job = None
