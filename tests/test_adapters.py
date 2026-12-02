from __future__ import annotations

import unittest
from datetime import UTC, datetime

from mcp_key_rotator.adapters import GenericAdapter, GitHubAdapter, OpenRouterAdapter, TavilyAdapter
from mcp_key_rotator.models import FailureKind


class AdapterTests(unittest.TestCase):
    def test_successful_tool_content_is_not_scanned(self) -> None:
        message = {
            "result": {
                "content": [{"type": "text", "text": "monthly quota exceeded"}],
            }
        }
        self.assertIsNone(GenericAdapter().classify_message(message))

    def test_generic_429_is_not_monthly_exhaustion(self) -> None:
        result = GenericAdapter().classify_http(429, {"Retry-After": "12"}, {})
        self.assertEqual(result.kind, FailureKind.RATE_LIMITED)
        self.assertEqual(result.retry_after, 12)

    def test_generic_documented_monthly_pattern(self) -> None:
        message = {
            "result": {
                "isError": True,
                "content": [{"type": "text", "text": "Monthly quota exceeded; resets June 1"}],
            }
        }
        self.assertEqual(
            GenericAdapter().classify_message(message).kind, FailureKind.QUOTA_EXHAUSTED
        )

    def test_generic_monthly_availability_is_not_exhaustion(self) -> None:
        message = {
            "result": {
                "isError": True,
                "content": [{"type": "text", "text": "monthly quota is available"}],
            }
        }
        self.assertIsNone(GenericAdapter().classify_message(message))

    def test_github_primary_and_secondary_limits_are_temporary(self) -> None:
        adapter = GitHubAdapter()
        primary = adapter.classify_http(403, {"x-ratelimit-remaining": "0"}, {})
        secondary = adapter.classify_http(403, {}, {"message": "secondary rate limit"})
        self.assertEqual(primary.kind, FailureKind.RATE_LIMITED)
        self.assertEqual(secondary.kind, FailureKind.RATE_LIMITED)
        self.assertIsNone(adapter.classify_http(403, {}, {"message": "Resource forbidden"}))

    def test_openrouter_credit_limit_and_rate_limit_differ(self) -> None:
        adapter = OpenRouterAdapter()
        monthly = adapter.classify_http(
            402,
            {},
            {
                "error": {
                    "metadata": {
                        "limit_source": "openrouter_key_limit",
                        "limit_reset": "monthly",
                        "resets_at": "2027-01-01T00:00:00Z",
                    }
                }
            },
        )
        balance = adapter.classify_http(
            402, {}, {"error": {"metadata": {"limit_source": "openrouter_credits"}}}
        )
        transient = adapter.classify_http(
            402, {}, {"error": {"metadata": {"limit_source": "openrouter_in_flight_budget"}}}
        )
        self.assertEqual(monthly.kind, FailureKind.QUOTA_EXHAUSTED)
        self.assertEqual(monthly.reset_at, datetime(2027, 1, 1, tzinfo=UTC))
        self.assertEqual(balance.kind, FailureKind.BILLING)
        self.assertEqual(transient.kind, FailureKind.TRANSIENT)
        self.assertEqual(adapter.classify_http(429, {}, {}).kind, FailureKind.RATE_LIMITED)

    def test_openrouter_monthly_budget(self) -> None:
        result = OpenRouterAdapter().classify_http(
            403,
            {},
            {
                "error": {
                    "metadata": {
                        "limit_source": "openrouter_guardrail_budget",
                        "reset_interval": "monthly",
                    }
                }
            },
        )
        self.assertEqual(result.kind, FailureKind.QUOTA_EXHAUSTED)

    def test_openrouter_reset_timestamp_does_not_require_interval(self) -> None:
        result = OpenRouterAdapter().classify_http(
            403,
            {},
            {
                "error": {
                    "metadata": {
                        "limit_source": "openrouter_workspace_budget",
                        "resets_at": "2027-01-02T03:04:05Z",
                    }
                }
            },
        )
        self.assertEqual(result.kind, FailureKind.QUOTA_EXHAUSTED)
        self.assertEqual(result.reset_at, datetime(2027, 1, 2, 3, 4, 5, tzinfo=UTC))

    def test_openrouter_daily_and_weekly_limits_are_resettable(self) -> None:
        adapter = OpenRouterAdapter()
        for interval in ("daily", "weekly", "monthly"):
            with self.subTest(interval=interval):
                result = adapter.classify_http(
                    402,
                    {},
                    {
                        "error": {
                            "metadata": {
                                "limit_source": "openrouter_key_limit",
                                "limit_reset": interval,
                            }
                        }
                    },
                )
                self.assertEqual(result.kind, FailureKind.QUOTA_EXHAUSTED)
                self.assertGreater(result.reset_at, datetime.now(UTC))

    def test_openrouter_quota_api_response(self) -> None:
        adapter = OpenRouterAdapter()
        adapter._get_json = lambda *_: (
            200,
            {},
            {"data": {"limit_remaining": 0, "limit_reset": "monthly"}},
        )
        self.assertEqual(adapter.check_quota("secret").kind, FailureKind.QUOTA_EXHAUSTED)

    def test_openrouter_effective_budget_precedes_root_limit(self) -> None:
        adapter = OpenRouterAdapter()
        adapter._get_json = lambda *_: (
            200,
            {},
            {
                "data": {
                    "limit_remaining": 0,
                    "limit_reset": None,
                    "effective_budget": {
                        "remaining_usd": 0,
                        "resets_at": "2027-02-03T00:00:00Z",
                    },
                }
            },
        )
        result = adapter.check_quota("secret")
        self.assertEqual(result.kind, FailureKind.QUOTA_EXHAUSTED)
        self.assertEqual(result.reset_at, datetime(2027, 2, 3, tzinfo=UTC))

    def test_github_quota_api_response(self) -> None:
        adapter = GitHubAdapter()
        adapter._get_json = lambda *_: (
            200,
            {},
            {"resources": {"core": {"remaining": 0, "reset": 2_000_000_000}}},
        )
        self.assertEqual(adapter.check_quota("secret").kind, FailureKind.RATE_LIMITED)

    def test_tavily_quota_api_response(self) -> None:
        adapter = TavilyAdapter()
        adapter._get_json = lambda *_: (200, {}, {"key": {"usage": 1000, "limit": 1000}})
        self.assertEqual(adapter.check_quota("secret").kind, FailureKind.QUOTA_EXHAUSTED)

    def test_tavily_paygo_limit_is_billing_not_monthly_quota(self) -> None:
        result = TavilyAdapter().classify_http(433, {}, {})
        self.assertEqual(result.kind, FailureKind.BILLING)


if __name__ == "__main__":
    unittest.main()
