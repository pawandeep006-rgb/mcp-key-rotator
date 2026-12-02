from __future__ import annotations

import random
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from mcp_key_rotator.errors import NoEligibleKeysError
from mcp_key_rotator.models import (
    Classification,
    FailureKind,
    KeyStatus,
    QuotaConfig,
    SelectedKey,
)
from mcp_key_rotator.quota import format_time
from mcp_key_rotator.registry import KeyRegistry
from mcp_key_rotator.state import _SCHEMA, StateStore

from .helpers import make_config, make_provider


class SelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "state.db"
        self.now = [datetime(2026, 12, 15, 12, tzinfo=UTC)]

    def tearDown(self) -> None:
        self.temp.cleanup()

    def registry(self, provider=None) -> KeyRegistry:
        provider = provider or make_provider()
        return KeyRegistry(
            make_config(self.db, provider),
            StateStore(self.db),
            clock=lambda: self.now[0],
            rng=random.Random(7),  # noqa: S311 - deterministic non-security test randomness
        )

    def test_round_robin_selection(self) -> None:
        registry = self.registry()
        selected = [registry.start_session("test").name for _ in range(7)]
        self.assertEqual(selected, ["key_1", "key_2", "key_3"] * 2 + ["key_1"])

    def test_random_selection_uses_eligible_keys(self) -> None:
        registry = self.registry(make_provider(strategy="random"))
        selected = [registry.start_session("test").name for _ in range(60)]
        self.assertGreater(len(set(selected)), 1)
        self.assertTrue(set(selected) <= {"key_1", "key_2", "key_3"})

    def test_session_selection_is_pinned(self) -> None:
        selected = self.registry().start_session("test")
        first = selected.value
        self.assertEqual(selected.value, first)
        self.assertEqual(selected.value, first)
        self.assertNotIn(first, repr(selected))

    def test_round_robin_survives_restart(self) -> None:
        self.assertEqual(self.registry().start_session("test").name, "key_1")
        self.assertEqual(self.registry().start_session("test").name, "key_2")

    def test_concurrent_sessions_do_not_lose_cursor_updates(self) -> None:
        provider = make_provider()

        def select_one(_) -> str:
            registry = KeyRegistry(
                make_config(self.db, provider), StateStore(self.db), clock=lambda: self.now[0]
            )
            return registry.start_session("test").name

        with ThreadPoolExecutor(max_workers=8) as pool:
            selected = list(pool.map(select_one, range(30)))
        self.assertEqual(len(selected), 30)
        self.assertEqual({name: selected.count(name) for name in set(selected)}, {
            "key_1": 10, "key_2": 10, "key_3": 10
        })

    def test_exhausted_key_is_excluded_until_monthly_reset(self) -> None:
        registry = self.registry()
        first = registry.start_session("test")
        registry.observe(first, Classification(FailureKind.QUOTA_EXHAUSTED))
        self.assertEqual(registry.start_session("test").name, "key_2")
        view = registry.views("test")[0]
        self.assertEqual(view.status, KeyStatus.EXHAUSTED)
        self.assertFalse(view.eligible)
        self.now[0] = datetime(2027, 1, 1, tzinfo=UTC)
        self.assertTrue(registry.views("test")[0].eligible)
        self.assertEqual(registry.start_session("test").name, "key_1")

    def test_configured_reset_day_and_timezone(self) -> None:
        quota = QuotaConfig(reset_day=15, timezone="Asia/Kolkata")
        registry = self.registry(make_provider(quota=quota))
        selected = registry.start_session("test")
        registry.observe(selected, Classification(FailureKind.QUOTA_EXHAUSTED))
        self.assertFalse(registry.views("test")[0].eligible)
        self.now[0] = datetime(2027, 1, 14, 18, 29, tzinfo=UTC)
        self.assertFalse(registry.views("test")[0].eligible)
        self.now[0] = datetime(2027, 1, 14, 18, 30, tzinfo=UTC)
        self.assertTrue(registry.views("test")[0].eligible)

    def test_provider_supplied_reset_timestamp(self) -> None:
        registry = self.registry()
        selected = registry.start_session("test")
        reset = self.now[0] + timedelta(hours=2)
        registry.observe(selected, Classification(FailureKind.QUOTA_EXHAUSTED, reset_at=reset))
        self.now[0] = reset + timedelta(seconds=1)
        self.assertTrue(registry.views("test")[0].eligible)

    def test_rate_limit_is_temporary_not_monthly_exhaustion(self) -> None:
        registry = self.registry()
        selected = registry.start_session("test")
        registry.observe(selected, Classification(FailureKind.RATE_LIMITED, retry_after=30))
        view = registry.views("test")[0]
        self.assertEqual(view.status, KeyStatus.ACTIVE)
        self.assertEqual(view.reason, "rate_limited")
        self.assertFalse(view.eligible)
        self.now[0] += timedelta(seconds=31)
        self.assertTrue(registry.views("test")[0].eligible)

    def test_invalid_billing_and_transient_failures_are_distinct(self) -> None:
        provider = make_provider()
        registry = self.registry(provider)
        for name, kind, status in (
            ("key_1", FailureKind.INVALID, KeyStatus.INVALID),
            ("key_2", FailureKind.BILLING, KeyStatus.BILLING),
        ):
            key = next(key for key in provider.keys if key.name == name)
            registry.observe(SelectedKey("test", key, "test"), Classification(kind))
            self.assertEqual(registry.views("test")[int(name[-1]) - 1].status, status)
        selected = SelectedKey("test", provider.keys[2], "test")
        registry.observe(selected, Classification(FailureKind.TRANSIENT, retry_after=1))
        self.assertEqual(registry.views("test")[2].status, KeyStatus.ACTIVE)

    def test_all_keys_exhausted_has_clear_error(self) -> None:
        registry = self.registry(make_provider(count=1))
        selected = registry.start_session("test")
        registry.observe(selected, Classification(FailureKind.QUOTA_EXHAUSTED))
        with self.assertRaisesRegex(NoEligibleKeysError, "no eligible API keys"):
            registry.start_session("test")

    def test_manual_reset_and_replacement_reactivate_key(self) -> None:
        provider = make_provider(count=1)
        registry = self.registry(provider)
        selected = registry.start_session("test")
        registry.observe(selected, Classification(FailureKind.INVALID))
        self.assertFalse(registry.views("test")[0].eligible)
        registry.reset("test", "key_1")
        self.assertTrue(registry.views("test")[0].eligible)
        registry.observe(selected, Classification(FailureKind.INVALID))
        # Frozen key dataclasses are intentionally immutable; replace the provider value.
        replacement_key = replace(provider.keys[0], value="replacement-secret")
        replacement = replace(provider, keys=(replacement_key,))
        restarted = self.registry(replacement)
        self.assertTrue(restarted.views("test")[0].eligible)

    def test_out_of_order_observations_preserve_longest_cooldown(self) -> None:
        provider = make_provider(count=1)
        registry = self.registry(provider)
        selected = registry.start_session("test")
        registry.observe(selected, Classification(FailureKind.RATE_LIMITED, retry_after=60))
        expected = registry.views("test")[0].cooldown_until

        registry.observe(selected, Classification(FailureKind.UNKNOWN))
        registry.record_success(selected)
        registry.observe(selected, Classification(FailureKind.TRANSIENT, retry_after=1))
        view = registry.views("test")[0]
        self.assertEqual(view.cooldown_until, expected)
        self.assertEqual(view.reason, FailureKind.RATE_LIMITED.value)
        self.assertFalse(view.eligible)

        self.now[0] += timedelta(seconds=61)
        view = registry.views("test")[0]
        self.assertTrue(view.eligible)
        self.assertIsNone(view.reason)

    def test_changing_timezone_recomputes_only_derived_reset(self) -> None:
        provider = make_provider(count=1)
        registry = self.registry(provider)
        selected = registry.start_session("test")
        registry.observe(selected, Classification(FailureKind.QUOTA_EXHAUSTED))
        self.assertEqual(
            registry.views("test")[0].reset_at,
            datetime(2027, 1, 1, tzinfo=UTC),
        )

        changed = replace(provider, quota=QuotaConfig(timezone="Asia/Kolkata"))
        restarted = self.registry(changed)
        self.assertEqual(
            restarted.views("test")[0].reset_at,
            datetime(2026, 12, 31, 18, 30, tzinfo=UTC),
        )
        self.now[0] = datetime(2026, 12, 31, 18, 29, tzinfo=UTC)
        self.assertFalse(restarted.views("test")[0].eligible)
        self.now[0] = datetime(2026, 12, 31, 18, 30, tzinfo=UTC)
        self.assertTrue(restarted.views("test")[0].eligible)

    def test_changing_reset_day_later_does_not_reactivate_early(self) -> None:
        provider = make_provider(count=1, quota=QuotaConfig(reset_day=1))
        registry = self.registry(provider)
        selected = registry.start_session("test")
        registry.observe(selected, Classification(FailureKind.QUOTA_EXHAUSTED))

        changed = replace(provider, quota=QuotaConfig(reset_day=20))
        restarted = self.registry(changed)
        view = restarted.views("test")[0]
        self.assertFalse(view.eligible)
        self.assertEqual(view.reset_at, datetime(2026, 12, 20, tzinfo=UTC))
        self.now[0] = datetime(2026, 12, 20, tzinfo=UTC)
        self.assertTrue(restarted.views("test")[0].eligible)

    def test_changing_reset_day_earlier_recomputes_deadline(self) -> None:
        provider = make_provider(count=1, quota=QuotaConfig(reset_day=20))
        registry = self.registry(provider)
        selected = registry.start_session("test")
        registry.observe(selected, Classification(FailureKind.QUOTA_EXHAUSTED))

        changed = replace(provider, quota=QuotaConfig(reset_day=1))
        restarted = self.registry(changed)
        view = restarted.views("test")[0]
        self.assertFalse(view.eligible)
        self.assertEqual(view.reset_at, datetime(2027, 1, 1, tzinfo=UTC))

    def test_changing_timezone_preserves_provider_reset(self) -> None:
        provider = make_provider(count=1)
        registry = self.registry(provider)
        selected = registry.start_session("test")
        exact = datetime(2027, 1, 5, tzinfo=UTC)
        registry.observe(selected, Classification(FailureKind.QUOTA_EXHAUSTED, reset_at=exact))
        changed = replace(provider, quota=QuotaConfig(timezone="Asia/Kolkata"))
        self.assertEqual(self.registry(changed).views("test")[0].reset_at, exact)

    def test_concurrent_success_updates_are_not_lost(self) -> None:
        provider = make_provider(count=1)
        registry = self.registry(provider)
        selected = registry.start_session("test")

        def success(_) -> None:
            worker = KeyRegistry(
                make_config(self.db, provider), StateStore(self.db), clock=lambda: self.now[0]
            )
            worker.record_success(selected)

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(success, range(20)))
        self.assertEqual(registry.views("test")[0].success_count, 20)

    def test_concurrent_first_time_initialization(self) -> None:
        fresh = self.db.parent / "fresh" / "state.db"
        with ThreadPoolExecutor(max_workers=8) as pool:
            stores = list(pool.map(lambda _: StateStore(fresh), range(16)))
        self.assertEqual(len(stores), 16)
        provider = make_provider(count=2)
        registry = KeyRegistry(
            make_config(fresh, provider), stores[0], clock=lambda: self.now[0]
        )
        self.assertEqual(registry.start_session("test").name, "key_1")

    def test_interrupted_transaction_rolls_back(self) -> None:
        provider = make_provider(count=1)
        registry = self.registry(provider)
        registry.start_session("test")
        connection = sqlite3.connect(self.db, isolation_level=None)
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "UPDATE key_state SET selected_count = 999 WHERE provider = 'test'"
        )
        connection.close()  # An interrupted writer must not commit its partial transaction.

        view = registry.views("test")[0]
        self.assertEqual(view.selected_count, 1)
        self.assertTrue(view.eligible)

    def test_legacy_schema_migration_preserves_reset_origins(self) -> None:
        legacy = self.db.parent / "legacy.db"
        provider = make_provider(count=2)
        with sqlite3.connect(legacy) as connection:
            connection.executescript(_SCHEMA.replace("    reset_source TEXT,\n", ""))
            connection.execute(
                "INSERT INTO providers VALUES ('test', 0, '2026-12-01', '2027-01-01T00:00:00Z')"
            )
            for key, reset_at in zip(
                provider.keys, ("2027-01-01T00:00:00Z", "2027-01-05T00:00:00Z"), strict=True
            ):
                connection.execute(
                    """
                    INSERT INTO key_state(
                        provider, name, fingerprint, status, reset_at, created_at, updated_at
                    ) VALUES ('test', ?, ?, 'exhausted', ?, ?, ?)
                    """,
                    (
                        key.name,
                        key.fingerprint,
                        reset_at,
                        format_time(self.now[0]),
                        format_time(self.now[0]),
                    ),
                )
        connection.close()

        StateStore(legacy)
        changed = replace(provider, quota=QuotaConfig(timezone="Asia/Kolkata"))
        registry = KeyRegistry(
            make_config(legacy, changed), StateStore(legacy), clock=lambda: self.now[0]
        )
        views = registry.views("test")
        self.assertEqual(views[0].reset_at, datetime(2026, 12, 31, 18, 30, tzinfo=UTC))
        self.assertEqual(views[1].reset_at, datetime(2027, 1, 5, tzinfo=UTC))


if __name__ == "__main__":
    unittest.main()
