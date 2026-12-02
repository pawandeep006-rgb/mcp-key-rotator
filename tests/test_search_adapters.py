from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from mcp_key_rotator.adapters.search import BraveSearchAdapter, ExaAdapter
from mcp_key_rotator.models import FailureKind


class BraveSearchAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = BraveSearchAdapter()

    def test_no_search_key_quota_probe(self) -> None:
        self.assertEqual(self.adapter.name, "brave")
        self.assertFalse(self.adapter.supports_quota_check)
        self.assertIsNone(self.adapter.check_quota("fake-secret"))

    def test_documented_invalid_subscription_token(self) -> None:
        result = self.adapter.classify_http(
            422,
            {},
            {
                "error": {
                    "code": "SUBSCRIPTION_TOKEN_INVALID",
                    "detail": "The provided API key is invalid.",
                    "status": 422,
                }
            },
        )
        self.assertEqual(result.kind, FailureKind.INVALID)

    def test_401_is_invalid_but_plan_403_is_not_an_invalid_key(self) -> None:
        unauthorized = self.adapter.classify_http(401, {}, {})
        not_in_plan = self.adapter.classify_http(403, {}, {"error": {"code": "OPTION_NOT_IN_PLAN"}})
        self.assertEqual(unauthorized.kind, FailureKind.INVALID)
        self.assertIsNone(not_in_plan)

    def test_credit_exhaustion_is_billing(self) -> None:
        result = self.adapter.classify_http(402, {}, {"error": {"code": "CREDIT_EXHAUSTED"}})
        self.assertEqual(result.kind, FailureKind.BILLING)
        self.assertIsNone(result.reset_at)

    def test_unknown_402_is_conservatively_billing(self) -> None:
        result = self.adapter.classify_http(402, {}, {})
        self.assertEqual(result.kind, FailureKind.BILLING)

    def test_monthly_usage_limit_has_no_invented_reset(self) -> None:
        result = self.adapter.classify_http(
            402,
            {"X-RateLimit-Reset": "1, 3600"},
            {"error": {"code": "USAGE_LIMIT_EXCEEDED"}},
        )
        self.assertEqual(result.kind, FailureKind.QUOTA_EXHAUSTED)
        self.assertIsNone(result.reset_at)

    def test_rate_limit_uses_documented_per_second_reset(self) -> None:
        result = self.adapter.classify_http(
            429,
            {"X-RateLimit-Reset": "1.5, 3600"},
            {"error": {"code": "RATE_LIMITED"}},
        )
        self.assertEqual(result.kind, FailureKind.RATE_LIMITED)
        self.assertEqual(result.retry_after, 1.5)
        self.assertIsNone(result.reset_at)

    def test_rate_limit_falls_back_to_retry_after(self) -> None:
        result = self.adapter.classify_http(
            429,
            {"Retry-After": "3"},
            {"error": {"code": "RATE_LIMITED"}},
        )
        self.assertEqual(result.kind, FailureKind.RATE_LIMITED)
        self.assertEqual(result.retry_after, 3)

    def test_monthly_quota_uses_only_documented_second_reset_value(self) -> None:
        before = datetime.now(UTC)
        result = self.adapter.classify_http(
            429,
            {"X-RateLimit-Reset": "1, 3600"},
            {"error": {"code": "QUOTA_LIMITED"}},
        )
        after = datetime.now(UTC)
        self.assertEqual(result.kind, FailureKind.QUOTA_EXHAUSTED)
        self.assertGreaterEqual(result.reset_at, before + timedelta(seconds=3600))
        self.assertLessEqual(result.reset_at, after + timedelta(seconds=3600))

    def test_monthly_quota_does_not_reuse_per_second_reset(self) -> None:
        result = self.adapter.classify_http(
            429,
            {"X-RateLimit-Reset": "1"},
            {"error": {"code": "QUOTA_LIMITED"}},
        )
        self.assertEqual(result.kind, FailureKind.QUOTA_EXHAUSTED)
        self.assertIsNone(result.reset_at)

    def test_generic_429_is_temporary_not_monthly_exhaustion(self) -> None:
        result = self.adapter.classify_http(429, {"X-RateLimit-Reset": "2, 3600"}, {})
        self.assertEqual(result.kind, FailureKind.RATE_LIMITED)
        self.assertEqual(result.retry_after, 2)
        self.assertIsNone(result.reset_at)

    def test_transient_server_errors(self) -> None:
        for status in (500, 502, 503, 504):
            with self.subTest(status=status):
                result = self.adapter.classify_http(
                    status,
                    {},
                    {"error": {"code": "INTERNAL", "detail": "monthly quota exceeded"}},
                )
                self.assertEqual(result.kind, FailureKind.TRANSIENT)

    def test_malformed_error_details_are_safe(self) -> None:
        for body in (None, "error", [], {"error": "unavailable"}):
            with self.subTest(body=body):
                result = self.adapter.classify_http(429, {"X-RateLimit-Reset": "invalid"}, body)
                self.assertEqual(result.kind, FailureKind.RATE_LIMITED)
                self.assertIsNone(result.retry_after)

    def test_failed_tool_message_recognizes_machine_codes(self) -> None:
        message = {
            "result": {
                "isError": True,
                "content": [{"type": "text", "text": "Brave: QUOTA_LIMITED"}],
            }
        }
        self.assertEqual(
            self.adapter.classify_message(message).kind,
            FailureKind.QUOTA_EXHAUSTED,
        )

    def test_successful_tool_content_is_not_scanned(self) -> None:
        message = {
            "result": {
                "content": [{"type": "text", "text": "QUOTA_LIMITED"}],
            }
        }
        self.assertIsNone(self.adapter.classify_message(message))


class ExaAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = ExaAdapter()

    def test_no_search_key_quota_probe(self) -> None:
        self.assertEqual(self.adapter.name, "exa")
        self.assertFalse(self.adapter.supports_quota_check)
        self.assertIsNone(self.adapter.check_quota("fake-secret"))

    def test_invalid_api_key_is_authentication_failure(self) -> None:
        result = self.adapter.classify_http(
            401, {}, {"tag": "INVALID_API_KEY", "error": "Invalid API key"}
        )
        self.assertEqual(result.kind, FailureKind.INVALID)

    def test_credit_and_spending_budget_failures_are_billing(self) -> None:
        for tag in (
            "NO_MORE_CREDITS",
            "API_KEY_BUDGET_EXCEEDED",
            "TEAM_BUDGET_EXCEEDED",
        ):
            with self.subTest(tag=tag):
                result = self.adapter.classify_http(402, {}, {"tag": tag})
                self.assertEqual(result.kind, FailureKind.BILLING)
                self.assertIsNone(result.reset_at)

    def test_unknown_402_is_conservatively_billing(self) -> None:
        result = self.adapter.classify_http(402, {}, {})
        self.assertEqual(result.kind, FailureKind.BILLING)

    def test_x402_payment_challenge_indicates_missing_api_key(self) -> None:
        result = self.adapter.classify_http(402, {}, {"tag": "X402_PAYMENT_REQUIRED"})
        self.assertEqual(result.kind, FailureKind.INVALID)

    def test_403_feature_and_policy_denials_are_not_invalid_keys(self) -> None:
        for tag in ("FEATURE_DISABLED", "PROHIBITED_CONTENT", "TEAM_BLOCKED"):
            with self.subTest(tag=tag):
                self.assertIsNone(self.adapter.classify_http(403, {}, {"tag": tag}))

    def test_429_is_temporary_with_retry_after(self) -> None:
        result = self.adapter.classify_http(
            429,
            {"Retry-After": "0.25"},
            {"tag": "RATE_LIMIT_EXCEEDED"},
        )
        self.assertEqual(result.kind, FailureKind.RATE_LIMITED)
        self.assertEqual(result.retry_after, 0.25)
        self.assertIsNone(result.reset_at)

    def test_generic_429_is_never_monthly_exhaustion(self) -> None:
        for body in ({}, {"error": "monthly quota exceeded"}, None):
            with self.subTest(body=body):
                result = self.adapter.classify_http(429, {}, body)
                self.assertEqual(result.kind, FailureKind.RATE_LIMITED)
                self.assertIsNone(result.reset_at)

    def test_transient_server_errors(self) -> None:
        for status in (500, 502, 503, 504):
            with self.subTest(status=status):
                result = self.adapter.classify_http(
                    status,
                    {},
                    {"tag": "SERVICE_OVERLOADED", "error": "monthly quota exceeded"},
                )
                self.assertEqual(result.kind, FailureKind.TRANSIENT)

    def test_malformed_error_details_are_safe(self) -> None:
        for body in (None, "error", [], {"error": {"code": 429}}):
            with self.subTest(body=body):
                result = self.adapter.classify_http(429, {"Retry-After": "invalid"}, body)
                self.assertEqual(result.kind, FailureKind.RATE_LIMITED)
                self.assertIsNone(result.retry_after)

    def test_protocol_error_metadata_preserves_exa_tag(self) -> None:
        message = {
            "error": {
                "code": 402,
                "message": "Payment required",
                "data": {"tag": "NO_MORE_CREDITS"},
            }
        }
        self.assertEqual(
            self.adapter.classify_message(message).kind,
            FailureKind.BILLING,
        )

    def test_failed_tool_message_recognizes_machine_tags(self) -> None:
        cases = {
            "INVALID_API_KEY": FailureKind.INVALID,
            "NO_MORE_CREDITS": FailureKind.BILLING,
            "RATE_LIMIT_EXCEEDED": FailureKind.RATE_LIMITED,
            "SERVICE_OVERLOADED": FailureKind.TRANSIENT,
        }
        for tag, expected in cases.items():
            with self.subTest(tag=tag):
                message = {
                    "result": {
                        "isError": True,
                        "content": [{"type": "text", "text": f"Exa: {tag}"}],
                    }
                }
                self.assertEqual(self.adapter.classify_message(message).kind, expected)

    def test_successful_tool_content_is_not_scanned(self) -> None:
        message = {
            "result": {
                "content": [{"type": "text", "text": "NO_MORE_CREDITS"}],
            }
        }
        self.assertIsNone(self.adapter.classify_message(message))


if __name__ == "__main__":
    unittest.main()
