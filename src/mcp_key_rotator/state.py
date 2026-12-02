"""Crash-safe SQLite state with cross-process serialized transitions."""

from __future__ import annotations

import os
import sqlite3
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .errors import NoEligibleKeysError, UnknownKeyError
from .models import Classification, FailureKind, KeyStatus, KeyView, ProviderConfig, SelectedKey
from .quota import format_time, parse_time, quota_window

_SCHEMA = """
CREATE TABLE IF NOT EXISTS providers (
    name TEXT PRIMARY KEY,
    cursor INTEGER NOT NULL DEFAULT 0,
    current_period TEXT NOT NULL,
    reset_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS key_state (
    provider TEXT NOT NULL,
    name TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    selected_count INTEGER NOT NULL DEFAULT 0,
    success_count INTEGER NOT NULL DEFAULT 0,
    failure_count INTEGER NOT NULL DEFAULT 0,
    last_selected_at TEXT,
    last_success_at TEXT,
    last_error_at TEXT,
    cooldown_until TEXT,
    reset_at TEXT,
    reset_source TEXT,
    reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (provider, name),
    FOREIGN KEY (provider) REFERENCES providers(name) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS key_state_eligibility
    ON key_state(provider, status, cooldown_until);
"""


class StateStore:
    """Each operation uses an IMMEDIATE transaction and a short-lived connection."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()
        if os.name != "nt":
            with suppress(OSError):
                self.path.chmod(0o600)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 10000")
        connection.execute("PRAGMA synchronous = NORMAL")
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _initialize(self) -> None:
        # journal_mode=WAL is persistent. Setting it on every connection can itself
        # contend with another writer, so do it only during retried initialization.
        for attempt in range(50):
            connection = self._connect()
            try:
                if connection.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                    connection.execute("PRAGMA journal_mode = WAL")
                connection.executescript(_SCHEMA)
                connection.execute("BEGIN IMMEDIATE")
                columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(key_state)")
                }
                if "reset_source" not in columns:
                    connection.execute("ALTER TABLE key_state ADD COLUMN reset_source TEXT")
                connection.execute("COMMIT")
                return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or attempt == 49:
                    raise
                time.sleep(min(0.02 * (attempt + 1), 0.2))
            finally:
                connection.close()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    def _sync_provider(
        self, connection: sqlite3.Connection, provider: ProviderConfig, now: datetime
    ) -> None:
        now_text = format_time(now)
        window = quota_window(now, provider.quota.reset_day, provider.quota.timezone)
        window_reset = format_time(window.reset_at)
        connection.execute(
            "INSERT OR IGNORE INTO providers(name, current_period, reset_at) VALUES (?, ?, ?)",
            (provider.name, window.period, window_reset),
        )
        state = connection.execute(
            "SELECT current_period, reset_at FROM providers WHERE name = ?", (provider.name,)
        ).fetchone()
        period_changed = state["current_period"] != window.period
        window_changed = period_changed or state["reset_at"] != window_reset

        # Databases created before reset_source existed can infer its origin from
        # the provider's previous derived window. New states record it explicitly.
        connection.execute(
            """
            UPDATE key_state
            SET reset_source = CASE WHEN reset_at = ? THEN 'derived' ELSE 'provider' END
            WHERE provider = ? AND reset_source IS NULL
            """,
            (state["reset_at"], provider.name),
        )
        if window_changed:
            if period_changed:
                connection.execute(
                    """
                    UPDATE providers
                    SET current_period = ?, reset_at = ?, cursor = 0 WHERE name = ?
                    """,
                    (window.period, window_reset, provider.name),
                )
                if state["reset_at"] <= now_text:
                    connection.execute(
                        """
                        UPDATE key_state
                        SET status = 'active', cooldown_until = NULL, reason = NULL,
                            updated_at = ?
                        WHERE provider = ? AND status = 'exhausted'
                          AND reset_source = 'derived'
                        """,
                        (now_text, provider.name),
                    )
            else:
                connection.execute(
                    "UPDATE providers SET reset_at = ? WHERE name = ?",
                    (window_reset, provider.name),
                )
            connection.execute(
                """
                UPDATE key_state
                SET reset_at = ?, updated_at = ?
                WHERE provider = ? AND reset_source = 'derived'
                """,
                (window_reset, now_text, provider.name),
            )
        connection.execute(
            """
            UPDATE key_state
            SET status = 'active', reason = NULL, reset_at = ?, reset_source = 'derived',
                updated_at = ?
            WHERE provider = ? AND status = 'exhausted'
              AND reset_at IS NOT NULL AND reset_at <= ?
            """,
            (window_reset, now_text, provider.name, now_text),
        )
        connection.execute(
            """
            UPDATE key_state
            SET cooldown_until = NULL, reason = NULL, updated_at = ?
            WHERE provider = ? AND status = 'active' AND cooldown_until IS NOT NULL
              AND cooldown_until <= ? AND reason IN ('rate_limited', 'transient')
            """,
            (now_text, provider.name, now_text),
        )

        for key in provider.keys:
            existing = connection.execute(
                "SELECT fingerprint FROM key_state WHERE provider = ? AND name = ?",
                (provider.name, key.name),
            ).fetchone()
            if existing is None:
                connection.execute(
                    """
                    INSERT INTO key_state(
                        provider, name, fingerprint, reset_at, reset_source,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'derived', ?, ?)
                    """,
                    (provider.name, key.name, key.fingerprint, window_reset, now_text, now_text),
                )
            elif existing["fingerprint"] != key.fingerprint:
                # Replacing a credential is an explicit administrative action. Start clean.
                connection.execute(
                    """
                    UPDATE key_state
                    SET fingerprint = ?, status = 'active', cooldown_until = NULL,
                        reset_at = ?, reset_source = 'derived', reason = NULL,
                        last_error_at = NULL, updated_at = ?
                    WHERE provider = ? AND name = ?
                    """,
                    (key.fingerprint, window_reset, now_text, provider.name, key.name),
                )

    def select(
        self,
        provider: ProviderConfig,
        now: datetime,
        chooser: Callable[[list[str], set[str], int], tuple[str, int]],
    ) -> SelectedKey:
        with self._write() as connection:
            self._sync_provider(connection, provider, now)
            now_text = format_time(now)
            rows = connection.execute(
                "SELECT * FROM key_state WHERE provider = ?", (provider.name,)
            ).fetchall()
            by_name = {row["name"]: row for row in rows}
            names = [key.name for key in provider.keys]
            eligible = {
                name
                for name in names
                if by_name[name]["status"] == KeyStatus.ACTIVE
                and (
                    by_name[name]["cooldown_until"] is None
                    or by_name[name]["cooldown_until"] <= now_text
                )
            }
            if not eligible:
                counts = Counter(by_name[name]["status"] for name in names)
                cooling = sum(
                    by_name[name]["status"] == KeyStatus.ACTIVE and name not in eligible
                    for name in names
                )
                if cooling:
                    counts[KeyStatus.ACTIVE] -= cooling
                    counts["cooling"] += cooling
                details = ", ".join(f"{key}={value}" for key, value in sorted(counts.items()))
                raise NoEligibleKeysError(
                    f"provider '{provider.name}' has no eligible API keys ({details}); "
                    "wait for the reset/cooldown or reactivate a key manually"
                )
            cursor = connection.execute(
                "SELECT cursor FROM providers WHERE name = ?", (provider.name,)
            ).fetchone()["cursor"]
            selected, next_cursor = chooser(names, eligible, cursor)
            connection.execute(
                "UPDATE providers SET cursor = ? WHERE name = ?", (next_cursor, provider.name)
            )
            connection.execute(
                """
                UPDATE key_state
                SET selected_count = selected_count + 1, last_selected_at = ?, updated_at = ?
                WHERE provider = ? AND name = ?
                """,
                (now_text, now_text, provider.name, selected),
            )
        key = next(item for item in provider.keys if item.name == selected)
        return SelectedKey(provider=provider.name, key=key, session_id=str(uuid.uuid4()))

    def apply(
        self,
        provider: ProviderConfig,
        key_name: str,
        classification: Classification,
        now: datetime,
    ) -> None:
        if classification.kind == FailureKind.SUCCESS:
            self.record_success(provider, key_name, now)
            return
        with self._write() as connection:
            self._sync_provider(connection, provider, now)
            self._require_key(connection, provider, key_name)
            row = connection.execute(
                "SELECT cooldown_until, reason FROM key_state WHERE provider = ? AND name = ?",
                (provider.name, key_name),
            ).fetchone()
            now_text = format_time(now)
            if classification.kind == FailureKind.UNKNOWN:
                connection.execute(
                    """
                    UPDATE key_state
                    SET failure_count = failure_count + 1, last_error_at = ?, updated_at = ?
                    WHERE provider = ? AND name = ?
                    """,
                    (now_text, now_text, provider.name, key_name),
                )
                return

            window = quota_window(now, provider.quota.reset_day, provider.quota.timezone)
            status = None
            cooldown = None
            reset_at = None
            reset_source = None
            reason = classification.kind.value
            if classification.kind == FailureKind.QUOTA_EXHAUSTED:
                status = KeyStatus.EXHAUSTED.value
                reset_at = format_time(classification.reset_at or window.reset_at)
                reset_source = "provider" if classification.reset_at else "derived"
            elif classification.kind in {FailureKind.RATE_LIMITED, FailureKind.TRANSIENT}:
                default_seconds = (
                    provider.quota.cooldown_seconds
                    if classification.kind == FailureKind.RATE_LIMITED
                    else provider.quota.transient_cooldown_seconds
                )
                seconds = (
                    default_seconds
                    if classification.retry_after is None
                    else max(0, classification.retry_after)
                )
                candidate = now + timedelta(seconds=seconds)
                existing = parse_time(row["cooldown_until"])
                if existing is not None and existing > candidate:
                    # Responses can arrive out of order; never shorten a live cooldown.
                    cooldown = row["cooldown_until"]
                    reason = row["reason"]
                else:
                    cooldown = format_time(candidate)
            elif classification.kind == FailureKind.INVALID:
                status = KeyStatus.INVALID.value
            elif classification.kind == FailureKind.BILLING:
                status = KeyStatus.BILLING.value

            connection.execute(
                """
                UPDATE key_state
                SET status = COALESCE(?, status),
                    cooldown_until = ?,
                    reset_at = COALESCE(?, reset_at),
                    reset_source = COALESCE(?, reset_source),
                    failure_count = failure_count + 1,
                    last_error_at = ?, reason = ?, updated_at = ?
                WHERE provider = ? AND name = ?
                """,
                (
                    status,
                    cooldown,
                    reset_at,
                    reset_source,
                    now_text,
                    reason,
                    now_text,
                    provider.name,
                    key_name,
                ),
            )

    def record_success(
        self, provider: ProviderConfig, key_name: str, now: datetime
    ) -> None:
        with self._write() as connection:
            self._sync_provider(connection, provider, now)
            self._require_key(connection, provider, key_name)
            now_text = format_time(now)
            connection.execute(
                """
                UPDATE key_state
                SET success_count = success_count + 1, last_success_at = ?, updated_at = ?
                WHERE provider = ? AND name = ?
                """,
                (now_text, now_text, provider.name, key_name),
            )

    def reset(
        self, provider: ProviderConfig, key_name: str | None, now: datetime
    ) -> int:
        with self._write() as connection:
            self._sync_provider(connection, provider, now)
            if key_name is not None:
                self._require_key(connection, provider, key_name)
            now_text = format_time(now)
            reset_at = format_time(
                quota_window(now, provider.quota.reset_day, provider.quota.timezone).reset_at
            )
            if key_name is None:
                cursor = connection.execute(
                    """
                    UPDATE key_state
                    SET status = 'active', cooldown_until = NULL, reset_at = ?,
                        reset_source = 'derived', reason = NULL,
                        last_error_at = NULL, updated_at = ?
                    WHERE provider = ?
                    """,
                    (reset_at, now_text, provider.name),
                )
            else:
                cursor = connection.execute(
                    """
                    UPDATE key_state
                    SET status = 'active', cooldown_until = NULL, reset_at = ?,
                        reset_source = 'derived', reason = NULL,
                        last_error_at = NULL, updated_at = ?
                    WHERE provider = ? AND name = ?
                    """,
                    (reset_at, now_text, provider.name, key_name),
                )
            return cursor.rowcount

    def mark(
        self,
        provider: ProviderConfig,
        key_name: str,
        status: KeyStatus,
        now: datetime,
    ) -> None:
        with self._write() as connection:
            self._sync_provider(connection, provider, now)
            self._require_key(connection, provider, key_name)
            now_text = format_time(now)
            window = quota_window(now, provider.quota.reset_day, provider.quota.timezone)
            exhausted = status == KeyStatus.EXHAUSTED
            reset_at = format_time(window.reset_at) if exhausted else None
            reset_source = "derived" if exhausted else None
            connection.execute(
                """
                UPDATE key_state
                SET status = ?, cooldown_until = NULL,
                    reset_at = COALESCE(?, reset_at),
                    reset_source = COALESCE(?, reset_source),
                    reason = 'manual', updated_at = ?
                WHERE provider = ? AND name = ?
                """,
                (status.value, reset_at, reset_source, now_text, provider.name, key_name),
            )

    def list_views(self, provider: ProviderConfig, now: datetime) -> list[KeyView]:
        with self._write() as connection:
            self._sync_provider(connection, provider, now)
            rows = connection.execute(
                "SELECT * FROM key_state WHERE provider = ?", (provider.name,)
            ).fetchall()
        by_name = {row["name"]: row for row in rows}
        now_text = format_time(now)
        result = []
        for key in provider.keys:
            row = by_name[key.name]
            cooldown = parse_time(row["cooldown_until"])
            eligible = row["status"] == KeyStatus.ACTIVE and (
                row["cooldown_until"] is None or row["cooldown_until"] <= now_text
            )
            result.append(
                KeyView(
                    provider=provider.name,
                    name=key.name,
                    status=KeyStatus(row["status"]),
                    eligible=eligible,
                    selected_count=row["selected_count"],
                    success_count=row["success_count"],
                    failure_count=row["failure_count"],
                    last_selected_at=parse_time(row["last_selected_at"]),
                    last_success_at=parse_time(row["last_success_at"]),
                    last_error_at=parse_time(row["last_error_at"]),
                    cooldown_until=cooldown,
                    reset_at=parse_time(row["reset_at"]),
                    reason=row["reason"],
                )
            )
        return result

    @staticmethod
    def _require_key(
        connection: sqlite3.Connection, provider: ProviderConfig, key_name: str
    ) -> None:
        if key_name not in {key.name for key in provider.keys}:
            raise UnknownKeyError(
                f"key '{key_name}' is not configured for provider '{provider.name}'"
            )


def current_time() -> datetime:
    return datetime.now(UTC)
