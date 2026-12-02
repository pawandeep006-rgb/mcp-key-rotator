from __future__ import annotations

import json
import unittest
from datetime import UTC, datetime
from types import SimpleNamespace

from textual.widgets import Checkbox, DataTable, Input, Select, Static

from mcp_key_rotator.models import KeyStatus, KeyView
from mcp_key_rotator.tui import DashboardApp, SetupWizardApp, dashboard_rows, parse_env_names


def key_view(
    provider: str = "demo",
    name: str = "primary",
    *,
    status: KeyStatus = KeyStatus.ACTIVE,
    eligible: bool = True,
) -> KeyView:
    return KeyView(
        provider=provider,
        name=name,
        status=status,
        eligible=eligible,
        selected_count=4,
        success_count=3,
        failure_count=1,
        last_selected_at=datetime(2026, 1, 2, 3, 4, tzinfo=UTC),
        last_success_at=datetime(2026, 1, 2, 3, 5, tzinfo=UTC),
        last_error_at=None,
        cooldown_until=None if eligible else datetime(2026, 1, 2, 4, tzinfo=UTC),
        reset_at=datetime(2026, 2, 1, tzinfo=UTC),
        reason=None if eligible else "rate_limited",
    )


class FakeRegistry:
    def __init__(self, views: dict[str, list[KeyView]] | None = None):
        self.views_by_provider = views or {}
        # Include credential-shaped configuration to prove the table only uses KeyView.
        self.config = SimpleNamespace(
            providers={
                name: SimpleNamespace(
                    keys=(SimpleNamespace(value=f"secret-for-{name}", env_name="PRIVATE"),)
                )
                for name in self.views_by_provider
            }
        )
        self.calls: list[str] = []

    def views(self, provider_name: str) -> list[KeyView]:
        self.calls.append(provider_name)
        return self.views_by_provider[provider_name]


class DashboardTests(unittest.IsolatedAsyncioTestCase):
    async def test_dashboard_shows_health_counters_and_resets_without_secrets(self) -> None:
        registry = FakeRegistry(
            {
                "demo": [key_view()],
                "other": [
                    key_view(
                        "other",
                        "backup",
                        status=KeyStatus.EXHAUSTED,
                        eligible=False,
                    )
                ],
            }
        )
        app = DashboardApp(registry)
        async with app.run_test(size=(140, 35)) as pilot:
            table = app.query_one("#keys", DataTable)
            self.assertEqual(table.row_count, 2)
            first = [str(cell) for cell in table.get_row_at(0)]
            self.assertEqual(first[:7], ["demo", "primary", "active", "yes", "4", "3", "1"])
            self.assertEqual(first[7], "2026-01-02T03:05:00Z")
            self.assertEqual(first[9], "2026-02-01T00:00:00Z")
            second = [str(cell) for cell in table.get_row_at(1)]
            self.assertEqual(second[2:4], ["exhausted", "no"])
            rendered_cells = " ".join(first + second)
            self.assertNotIn("secret-for-demo", rendered_cells)
            self.assertNotIn("secret-for-other", rendered_cells)
            self.assertIn("1 eligible", str(app.query_one("#summary", Static).render()))

            registry.views_by_provider["demo"] = [
                key_view(status=KeyStatus.DISABLED, eligible=False)
            ]
            await pilot.press("r")
            self.assertEqual(str(table.get_cell_at((0, 2))), "disabled")
            self.assertEqual(registry.calls, ["demo", "other", "demo", "other"])

    async def test_empty_registry_has_an_accessible_text_state(self) -> None:
        app = DashboardApp(FakeRegistry())
        async with app.run_test():
            self.assertEqual(app.query_one("#keys", DataTable).row_count, 0)
            state = str(app.query_one("#state", Static).render())
            self.assertIn("No providers are configured", state)

    def test_presentation_rows_are_safe_strings(self) -> None:
        rows = dashboard_rows([key_view(eligible=False)])
        self.assertEqual(rows[0][3], "no")
        self.assertEqual(rows[0][8], "2026-01-02T04:00:00Z")
        self.assertEqual(rows[0][10], "rate_limited")


class SetupWizardTests(unittest.IsolatedAsyncioTestCase):
    async def test_guided_wizard_returns_serializable_choices(self) -> None:
        app = SetupWizardApp()
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.click("#client-opencode")
            await pilot.click("#client-cursor")
            app.query_one("#provider", Select).value = "openrouter"
            await pilot.pause()
            await pilot.click("#next")
            await pilot.pause()
            self.assertEqual(app.step, 2)

            app.query_one("#credential-env", Input).value = "CUSTOM_UPSTREAM_KEY"
            app.query_one("#key-envs", Input).value = "TEAM_KEY_A, TEAM_KEY_B"
            app.query_one("#use-keyring", Checkbox).value = True
            await pilot.click("#next")
            await pilot.pause()
            self.assertEqual(app.step, 3)
            review = str(app.query_one("#review-text", Static).render())
            self.assertIn("OpenRouter", review)
            self.assertIn("TEAM_KEY_A", review)
            self.assertNotIn("secret", review.lower())

            await pilot.click("#finish")

        self.assertEqual(
            app.return_value,
            {
                "provider": "openrouter",
                "clients": ["opencode", "cursor"],
                "env_vars": {
                    "credential": "CUSTOM_UPSTREAM_KEY",
                    "keys": ["TEAM_KEY_A", "TEAM_KEY_B"],
                },
                "use_keyring": True,
            },
        )
        json.dumps(app.return_value)

    async def test_wizard_requires_a_client_and_valid_env_names(self) -> None:
        app = SetupWizardApp()
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.click("#next")
            await pilot.pause()
            self.assertEqual(app.step, 1)
            self.assertIn(
                "at least one MCP client",
                str(app.query_one("#error", Static).render()),
            )

            await pilot.click("#client-opencode")
            await pilot.click("#next")
            await pilot.pause()
            app.query_one("#key-envs", Input).value = "NOT-VALID"
            await pilot.click("#next")
            await pilot.pause()
            self.assertEqual(app.step, 2)
            self.assertIn(
                "not a valid environment variable",
                str(app.query_one("#error", Static).render()),
            )

            app.query_one("#key-envs", Input).value = "VALID_KEY"
            await pilot.pause()
            await pilot.click("#next")
            await pilot.pause()
            self.assertEqual(app.step, 3, str(app.query_one("#error", Static).render()))
            await pilot.click("#back")
            await pilot.pause()
            self.assertEqual(app.step, 2)
            await pilot.press("escape")
        self.assertIsNone(app.return_value)

    async def test_wizard_cancel_returns_none(self) -> None:
        app = SetupWizardApp()
        async with app.run_test() as pilot:
            await pilot.click("#cancel")
        self.assertIsNone(app.return_value)

    def test_env_name_parser_rejects_duplicates(self) -> None:
        self.assertEqual(parse_env_names("ONE, TWO\nTHREE"), ["ONE", "TWO", "THREE"])
        with self.assertRaises(ValueError):
            parse_env_names("ONE ONE")
        with self.assertRaises(ValueError):
            parse_env_names("")


if __name__ == "__main__":
    unittest.main()
