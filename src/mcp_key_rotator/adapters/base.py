"""Provider adapter contract and conservative generic HTTP/error classification."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from email.message import Message
from typing import Any
from urllib.request import Request, urlopen

from ..errors import AdapterError
from ..models import Classification, ErrorEnvelope, FailureKind


def parse_retry_after(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return None


def parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def extract_envelope(message: Mapping[str, Any]) -> ErrorEnvelope | None:
    """Inspect protocol errors and failed tool results, never successful content."""

    error = message.get("error")
    if isinstance(error, Mapping):
        code = error.get("code") if isinstance(error.get("code"), int) else None
        return ErrorEnvelope(
            code=code,
            message=str(error.get("message", "")),
            data=error.get("data"),
        )
    result = message.get("result")
    if isinstance(result, Mapping) and result.get("isError") is True:
        texts = []
        content = result.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, Mapping) and block.get("type") == "text":
                    texts.append(str(block.get("text", "")))
        if result.get("structuredContent") is not None:
            texts.append(json.dumps(result["structuredContent"], default=str))
        return ErrorEnvelope(code=None, message="\n".join(texts))
    return None


class ProviderAdapter:
    """Provider-specific classification and optional on-demand quota inspection."""

    name = "generic"
    supports_quota_check = False

    def __init__(self, patterns: Mapping[str, tuple[str, ...]] | None = None):
        self.patterns = {
            kind: tuple(re.compile(pattern, re.IGNORECASE) for pattern in expressions)
            for kind, expressions in (patterns or {}).items()
        }

    def inject(self, environment: dict[str, str], variable: str, secret: str) -> None:
        environment[variable] = secret

    def classify_message(self, message: Mapping[str, Any]) -> Classification | None:
        envelope = extract_envelope(message)
        if envelope is None:
            return None
        if envelope.code is not None and 100 <= envelope.code <= 599:
            body: Any = {"error": {"code": envelope.code, "message": envelope.message}}
            if isinstance(envelope.data, Mapping):
                body["error"]["metadata"] = envelope.data.get("metadata", envelope.data)
            return self.classify_http(envelope.code, {}, body)
        return self.classify_text(envelope.message)

    def classify_text(self, text: str) -> Classification | None:
        # Specific quota/auth/billing matches take precedence over generic rate limits.
        for kind in (
            "quota_exhausted",
            "invalid",
            "billing",
            "rate_limited",
            "transient",
        ):
            if any(pattern.search(text) for pattern in self.patterns.get(kind, ())):
                return Classification(FailureKind(kind))
        monthly_limit = re.search(
            r"\bmonthly\b.*\b(?:quota|limit|credits?)\b", text, re.I
        )
        exhausted = re.search(
            r"\b(?:exceeded|exhausted|used up|reached)\b", text, re.I
        )
        if monthly_limit and exhausted:
            return Classification(FailureKind.QUOTA_EXHAUSTED)
        if re.search(r"\b(?:invalid|incorrect)\b.*\b(?:api[- ]?key|token)\b", text, re.I):
            return Classification(FailureKind.INVALID)
        if re.search(r"\b(?:rate limit|too many requests)\b", text, re.I):
            return Classification(FailureKind.RATE_LIMITED)
        return None

    def classify_http(
        self, status: int, headers: Mapping[str, str], body: Any = None
    ) -> Classification | None:
        normalized = {key.lower(): value for key, value in headers.items()}
        text = json.dumps(body, default=str) if body is not None else ""
        custom = self.classify_text(text)
        if custom and custom.kind == FailureKind.QUOTA_EXHAUSTED:
            return custom
        if status == 401:
            return Classification(FailureKind.INVALID)
        if status == 402:
            return Classification(FailureKind.BILLING)
        if status in {408, 429}:
            return Classification(
                FailureKind.RATE_LIMITED,
                retry_after=parse_retry_after(normalized.get("retry-after")),
            )
        if status >= 500:
            return Classification(FailureKind.TRANSIENT)
        return custom

    def check_quota(self, secret: str) -> Classification | None:
        """Return observed state, or None when the provider has no implemented probe."""

        return None

    def _get_json(self, url: str, secret: str, timeout: float = 10) -> tuple[int, Message, Any]:
        request = Request(  # noqa: S310 - built-ins supply fixed HTTPS provider URLs
            url,
            headers={
                "Authorization": f"Bearer {secret}",
                "Accept": "application/json",
                "User-Agent": "mcp-key-rotator/0.1",
            },
        )
        try:
            with urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed provider URLs
                return response.status, response.headers, json.load(response)
        except Exception as exc:
            # HTTPError is also a response and carries useful classification metadata.
            from urllib.error import HTTPError

            if isinstance(exc, HTTPError):
                try:
                    body = json.loads(exc.read().decode("utf-8"))
                except (ValueError, UnicodeError):
                    body = None
                return exc.code, exc.headers, body
            raise AdapterError(
                f"{self.name} quota check failed without returning a response"
            ) from exc
