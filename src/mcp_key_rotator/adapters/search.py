"""Conservative adapters for Brave Search and Exa search providers.

Official references:
- Brave: https://api-dashboard.search.brave.com/documentation/guides/rate-limiting
- Brave errors: https://api-dashboard.search.brave.com/api-reference/web/search/get
- Exa: https://docs.exa.ai/reference/error-codes
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from ..models import Classification, FailureKind
from .base import ProviderAdapter, parse_retry_after


def _error_code(body: Any) -> str | None:
    """Return a provider error code without confusing it with a numeric HTTP code."""

    if not isinstance(body, Mapping):
        return None
    candidates = [body.get("code"), body.get("tag")]
    error = body.get("error")
    if isinstance(error, Mapping):
        candidates.extend((error.get("code"), error.get("tag")))
        metadata = error.get("metadata")
        if isinstance(metadata, Mapping):
            candidates.extend((metadata.get("code"), metadata.get("tag")))
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip().upper()
    return None


def _headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {key.lower(): value for key, value in headers.items()}


class BraveSearchAdapter(ProviderAdapter):
    """Classify Brave's documented subscription, quota, and billing errors."""

    name = "brave"
    # Brave's read-only Admin API requires a separate admin key, not a search key.
    supports_quota_check = False

    def classify_text(self, text: str) -> Classification | None:
        normalized = text.upper()
        if "SUBSCRIPTION_TOKEN_INVALID" in normalized:
            return Classification(FailureKind.INVALID)
        if "CREDIT_EXHAUSTED" in normalized:
            return Classification(FailureKind.BILLING)
        if "USAGE_LIMIT_EXCEEDED" in normalized or "QUOTA_LIMITED" in normalized:
            return Classification(FailureKind.QUOTA_EXHAUSTED)
        if "RATE_LIMITED" in normalized:
            return Classification(FailureKind.RATE_LIMITED)
        return super().classify_text(text)

    @staticmethod
    def _rate_retry_after(headers: Mapping[str, str]) -> float | None:
        # Search API documents the first X-RateLimit-Reset value as the per-second
        # window. Retry-After is a fallback for proxies and other Brave endpoints.
        reset = headers.get("x-ratelimit-reset", "").split(",", 1)[0]
        retry_after = parse_retry_after(reset)
        if retry_after is not None:
            return retry_after
        return parse_retry_after(headers.get("retry-after"))

    @staticmethod
    def _quota_reset_at(headers: Mapping[str, str]) -> datetime | None:
        # The second value is explicitly documented as seconds until the monthly
        # plan quota resets. A single value describes only the per-second window.
        values = headers.get("x-ratelimit-reset", "").split(",")
        if len(values) < 2:
            return None
        seconds = parse_retry_after(values[1])
        if seconds is None:
            return None
        return datetime.now(UTC) + timedelta(seconds=seconds)

    def classify_http(
        self, status: int, headers: Mapping[str, str], body: Any = None
    ) -> Classification | None:
        normalized = _headers(headers)
        if status >= 500:
            return Classification(FailureKind.TRANSIENT)
        code = _error_code(body)
        if code == "SUBSCRIPTION_TOKEN_INVALID":
            return Classification(FailureKind.INVALID)
        if status == 402:
            if code == "USAGE_LIMIT_EXCEEDED":
                # This is a monthly usage limit, but no exact reset is assumed.
                return Classification(FailureKind.QUOTA_EXHAUSTED)
            # CREDIT_EXHAUSTED is a prepaid balance problem, not monthly quota.
            return Classification(FailureKind.BILLING)
        if status == 429 and code == "QUOTA_LIMITED":
            return Classification(
                FailureKind.QUOTA_EXHAUSTED,
                reset_at=self._quota_reset_at(normalized),
            )
        if status == 429 and code == "RATE_LIMITED":
            return Classification(
                FailureKind.RATE_LIMITED,
                retry_after=self._rate_retry_after(normalized),
            )
        result = super().classify_http(status, normalized, body)
        if (
            status == 429
            and result is not None
            and result.kind == FailureKind.RATE_LIMITED
            and result.retry_after is None
        ):
            return Classification(
                FailureKind.RATE_LIMITED,
                retry_after=self._rate_retry_after(normalized),
            )
        return result


class ExaAdapter(ProviderAdapter):
    """Classify Exa authentication, payment, temporary, and server failures."""

    name = "exa"
    # Team credit/usage endpoints use separately enabled management credentials.
    supports_quota_check = False

    def classify_text(self, text: str) -> Classification | None:
        normalized = text.upper()
        if "INVALID_API_KEY" in normalized or "X402_PAYMENT_REQUIRED" in normalized:
            return Classification(FailureKind.INVALID)
        if any(
            tag in normalized
            for tag in (
                "NO_MORE_CREDITS",
                "API_KEY_BUDGET_EXCEEDED",
                "TEAM_BUDGET_EXCEEDED",
            )
        ):
            return Classification(FailureKind.BILLING)
        if "RATE_LIMIT_EXCEEDED" in normalized:
            return Classification(FailureKind.RATE_LIMITED)
        if "SERVICE_OVERLOADED" in normalized:
            return Classification(FailureKind.TRANSIENT)
        return super().classify_text(text)

    def classify_http(
        self, status: int, headers: Mapping[str, str], body: Any = None
    ) -> Classification | None:
        normalized = _headers(headers)
        if status == 401:
            return Classification(FailureKind.INVALID)
        if status == 402:
            if _error_code(body) == "X402_PAYMENT_REQUIRED":
                # Exa documents this specific challenge as a missing API key.
                return Classification(FailureKind.INVALID)
            # Credits and current-period spending budgets require billing action;
            # their reset timing is not exposed by this error response.
            return Classification(FailureKind.BILLING)
        if status == 403:
            # Feature/plan denials and content policy blocks are not invalid keys.
            return None
        if status == 429:
            # Exa documents 429 as rate/concurrency limiting (including x402
            # payment rate limits), never as monthly credit exhaustion.
            return Classification(
                FailureKind.RATE_LIMITED,
                retry_after=parse_retry_after(normalized.get("retry-after")),
            )
        if status >= 500:
            return Classification(FailureKind.TRANSIENT)
        return super().classify_http(status, normalized, body)


__all__ = ["BraveSearchAdapter", "ExaAdapter"]
