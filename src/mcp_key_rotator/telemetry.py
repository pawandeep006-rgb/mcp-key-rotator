"""Opt-in structured operational events with a strict field allowlist."""

from __future__ import annotations

import json
import os
import threading
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .security import SecretRedactor

_ALLOWED_FIELDS = {
    "provider",
    "key",
    "session",
    "classification",
    "returncode",
    "duration_ms",
    "reason",
    "transport",
    "status",
}


class Telemetry:
    """Write safe operational events; never accepts message bodies or arbitrary metadata."""

    def __init__(self, path: Path | None = None, secrets: tuple[str, ...] = ()):
        self.path = path
        self.redactor = SecretRedactor(secrets)
        self.counters: Counter[str] = Counter()
        self._lock = threading.Lock()

    @classmethod
    def from_environment(cls, secrets: tuple[str, ...] = ()) -> Telemetry:
        enabled = os.environ.get("MKR_TELEMETRY", "").lower() in {"1", "true", "yes"}
        configured = os.environ.get("MKR_LOG_PATH")
        path = Path(configured).expanduser() if enabled and configured else None
        return cls(path=path if enabled else None, secrets=secrets)

    @property
    def enabled(self) -> bool:
        return self.path is not None

    def emit(self, event: str, **fields: Any) -> None:
        with self._lock:
            self.counters[event] += 1
        if self.path is None:
            return
        record = {
            "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "event": event,
        }
        for name, value in fields.items():
            if name not in _ALLOWED_FIELDS or not isinstance(
                value, (str, int, float, bool, type(None))
            ):
                continue
            record[name] = self.redactor.redact(value) if isinstance(value, str) else value
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, separators=(",", ":")) + "\n")
