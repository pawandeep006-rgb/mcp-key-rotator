"""Offline contract tests for third-party provider adapters.

Subclass ``AdapterContractMixin`` together with ``unittest.TestCase`` and implement
``make_adapter``.  The mixin intentionally makes no network requests.
"""

from __future__ import annotations

from typing import Any

from ..models import FailureKind
from .base import ProviderAdapter

ADAPTER_API_VERSION = 1


class AdapterContractMixin:
    """Reusable conservative-classification tests for adapter authors."""

    expects_billing_402 = True

    def make_adapter(self) -> ProviderAdapter:
        raise NotImplementedError

    def assert_classification(self, kind: FailureKind, status: int, body: Any = None) -> None:
        result = self.make_adapter().classify_http(status, {}, body)
        self.assertIsNotNone(result)
        self.assertEqual(result.kind, kind)

    def test_contract_invalid_authentication(self) -> None:
        self.assert_classification(FailureKind.INVALID, 401)

    def test_contract_billing_is_not_quota(self) -> None:
        result = self.make_adapter().classify_http(402, {}, {})
        if self.expects_billing_402:
            self.assertIsNotNone(result)
            self.assertEqual(result.kind, FailureKind.BILLING)
        elif result is not None:
            self.assertNotEqual(result.kind, FailureKind.QUOTA_EXHAUSTED)

    def test_contract_generic_429_is_temporary(self) -> None:
        result = self.make_adapter().classify_http(429, {"Retry-After": "3"}, {})
        self.assertIsNotNone(result)
        self.assertEqual(result.kind, FailureKind.RATE_LIMITED)
        self.assertEqual(result.retry_after, 3)

    def test_contract_server_failure_is_transient(self) -> None:
        self.assert_classification(FailureKind.TRANSIENT, 503)

    def test_contract_successful_content_is_not_an_error(self) -> None:
        message = {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"content": [{"type": "text", "text": "monthly quota exceeded"}]},
        }
        self.assertIsNone(self.make_adapter().classify_message(message))

    def test_contract_malformed_bodies_do_not_raise(self) -> None:
        for body in (None, "", [], {"error": None}, {"error": {"metadata": []}}):
            self.make_adapter().classify_http(400, {}, body)

    def test_contract_unsupported_probe_is_not_healthy(self) -> None:
        adapter = self.make_adapter()
        if not adapter.supports_quota_check:
            self.assertIsNone(adapter.check_quota("fake-contract-credential"))
