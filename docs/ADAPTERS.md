# Provider adapter SDK

Adapter API version **1** separates credential injection, error classification, and optional
read-only quota probes from selection and persistence. Built-ins are available for GitHub,
OpenRouter, Tavily, Brave Search, and Exa; `generic` handles arbitrary servers conservatively.

## Entry-point plugin

A package can expose an adapter in its `pyproject.toml`:

```toml
[project.entry-points."mcp_key_rotator.adapters"]
acme = "acme_mkr:AcmeAdapter"
```

Implement `ProviderAdapter` and select it with `adapter: acme` in the provider configuration.
The adapter must never log secrets or request/response bodies. Unsupported quota APIs return
`None`; this means **unsupported**, not healthy.

```python
from mcp_key_rotator.adapters import ProviderAdapter
from mcp_key_rotator.models import Classification, FailureKind


class AcmeAdapter(ProviderAdapter):
    name = "acme"
    supports_quota_check = False

    def classify_http(self, status, headers, body=None):
        if status == 401:
            return Classification(FailureKind.INVALID)
        if status == 402:
            return Classification(FailureKind.BILLING)
        if status == 429:
            return Classification(FailureKind.RATE_LIMITED)
        return super().classify_http(status, headers, body)
```

## Offline contract kit

Use `ADAPTER_API_VERSION` and `AdapterContractMixin` from
`mcp_key_rotator.adapters.testing`:

```python
import unittest
from mcp_key_rotator.adapters.testing import AdapterContractMixin


class AcmeContractTests(AdapterContractMixin, unittest.TestCase):
    def make_adapter(self):
        return AcmeAdapter()
```

The contract covers authentication, billing, generic temporary 429s, transient failures,
malformed bodies, successful-content exclusion, and unsupported probes. Set
`expects_billing_402 = False` when the provider does not document HTTP 402 as billing. Add
provider-specific tests for reset timestamps, exact error codes, and response precedence.

## Live tests

`tests/test_live_adapters.py` contains separately opt-in probes for GitHub's rate-limit endpoint,
OpenRouter's current-key metadata endpoint, and Tavily's usage endpoint. They are skipped by
default and excluded from ordinary CI credentials. A maintainer can explicitly run them with
`MKR_LIVE_TESTS=1` and one or more dedicated `MKR_LIVE_GITHUB_TOKEN`,
`MKR_LIVE_OPENROUTER_KEY`, or `MKR_LIVE_TAVILY_KEY` variables. Missing credentials skip the
corresponding probe. These tests never invoke paid inference or mutating provider APIs and do
not print credential values. This repository's normal suite uses local fakes only.

Rotation increases capacity only when keys have independent quota pools. Keys belonging to one
account can share credits or rate limits; consult [PROVIDERS.md](PROVIDERS.md).
