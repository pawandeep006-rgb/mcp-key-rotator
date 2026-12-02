"""Built-in adapters; no provider behavior is embedded in the rotation engine."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from ..models import Classification, FailureKind
from .base import ProviderAdapter, parse_datetime, parse_retry_after


class GenericAdapter(ProviderAdapter):
    name = "generic"


class GitHubAdapter(ProviderAdapter):
    """GitHub rate limits are temporary windows, not monthly key quotas."""

    name = "github"
    supports_quota_check = True

    def classify_http(
        self, status: int, headers: Mapping[str, str], body: Any = None
    ) -> Classification | None:
        normalized = {key.lower(): value for key, value in headers.items()}
        text = str(body).lower() if body is not None else ""
        rate_limited = (
            status == 429
            or (status == 403 and normalized.get("x-ratelimit-remaining") == "0")
            or (status == 403 and "rate limit" in text)
        )
        if rate_limited:
            retry_after = parse_retry_after(normalized.get("retry-after"))
            if retry_after is None:
                reset = normalized.get("x-ratelimit-reset")
                if reset and reset.isdigit():
                    retry_after = max(0, int(reset) - datetime.now(UTC).timestamp())
            return Classification(FailureKind.RATE_LIMITED, retry_after=retry_after)
        if status == 401:
            return Classification(FailureKind.INVALID)
        if status >= 500:
            return Classification(FailureKind.TRANSIENT)
        return None

    def check_quota(self, secret: str) -> Classification | None:
        status, headers, body = self._get_json("https://api.github.com/rate_limit", secret)
        failure = self.classify_http(status, headers, body)
        if failure:
            return failure
        core = body.get("resources", {}).get("core", {}) if isinstance(body, dict) else {}
        if core.get("remaining") == 0 and isinstance(core.get("reset"), int):
            retry_after = max(0, core["reset"] - datetime.now(UTC).timestamp())
            return Classification(FailureKind.RATE_LIMITED, retry_after=retry_after)
        return None


class OpenRouterAdapter(ProviderAdapter):
    name = "openrouter"
    supports_quota_check = True

    @staticmethod
    def _metadata(body: Any) -> Mapping[str, Any]:
        if not isinstance(body, Mapping):
            return {}
        error = body.get("error")
        if isinstance(error, Mapping) and isinstance(error.get("metadata"), Mapping):
            return error["metadata"]
        return body

    @staticmethod
    def _spending_reset(metadata: Mapping[str, Any]) -> tuple[bool, datetime | None]:
        """Return whether a spend limit resets, using OpenRouter's UTC windows."""

        reset_at = parse_datetime(metadata.get("resets_at"))
        if reset_at is not None:
            return True, reset_at
        interval = metadata.get("reset_interval") or metadata.get("limit_reset")
        now = datetime.now(UTC)
        if interval == "daily":
            next_day = now + timedelta(days=1)
            return True, next_day.replace(hour=0, minute=0, second=0, microsecond=0)
        if interval == "weekly":
            days = 7 - now.weekday()
            return True, (now + timedelta(days=days)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
        if interval == "monthly":
            year, month = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)
            return True, datetime(year, month, 1, tzinfo=UTC)
        return False, None

    @classmethod
    def _spending_classification(cls, metadata: Mapping[str, Any]) -> Classification:
        resettable, reset_at = cls._spending_reset(metadata)
        if resettable:
            return Classification(FailureKind.QUOTA_EXHAUSTED, reset_at=reset_at)
        return Classification(FailureKind.BILLING)

    def classify_http(
        self, status: int, headers: Mapping[str, str], body: Any = None
    ) -> Classification | None:
        metadata = self._metadata(body)
        source = metadata.get("limit_source")
        if status == 402:
            if source == "openrouter_in_flight_budget":
                normalized = {key.lower(): value for key, value in headers.items()}
                retry = parse_retry_after(normalized.get("retry-after"))
                return Classification(FailureKind.TRANSIENT, retry_after=retry)
            if source == "openrouter_key_limit":
                return self._spending_classification(metadata)
            return Classification(FailureKind.BILLING)
        if status == 403 and source in {
            "openrouter_guardrail_budget",
            "openrouter_workspace_budget",
            "openrouter_key_limit",
        }:
            return self._spending_classification(metadata)
        return super().classify_http(status, headers, body)

    def check_quota(self, secret: str) -> Classification | None:
        status, headers, body = self._get_json("https://openrouter.ai/api/v1/key", secret)
        failure = self.classify_http(status, headers, body)
        if failure:
            return failure
        data = body.get("data", {}) if isinstance(body, Mapping) else {}
        budget = data.get("effective_budget")
        if (
            isinstance(budget, Mapping)
            and budget.get("remaining_usd") is not None
            and budget["remaining_usd"] <= 0
        ):
            return self._spending_classification(budget)
        if data.get("limit_remaining") is not None and data["limit_remaining"] <= 0:
            return self._spending_classification(data)
        return None


class TavilyAdapter(ProviderAdapter):
    name = "tavily"
    supports_quota_check = True

    def classify_http(
        self, status: int, headers: Mapping[str, str], body: Any = None
    ) -> Classification | None:
        text = str(body).lower()
        if status == 432 or (
            status == 403 and "usage limit" in text and "month" in text
        ):
            return Classification(FailureKind.QUOTA_EXHAUSTED)
        if status == 433:
            return Classification(FailureKind.BILLING)
        return super().classify_http(status, headers, body)

    def check_quota(self, secret: str) -> Classification | None:
        status, headers, body = self._get_json("https://api.tavily.com/usage", secret)
        failure = self.classify_http(status, headers, body)
        if failure:
            return failure
        key = body.get("key", {}) if isinstance(body, Mapping) else {}
        if key.get("limit") is not None and key.get("usage") >= key["limit"]:
            return Classification(FailureKind.QUOTA_EXHAUSTED)
        return None
