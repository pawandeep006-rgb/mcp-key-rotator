"""Explicitly opt-in read-only provider probes; never run paid inference."""

from __future__ import annotations

import os
import unittest

from mcp_key_rotator.adapters import (
    GitHubAdapter,
    OpenRouterAdapter,
    ProviderAdapter,
    TavilyAdapter,
)
from mcp_key_rotator.models import Classification


@unittest.skipUnless(os.environ.get("MKR_LIVE_TESTS") == "1", "live provider probes are opt-in")
class LiveProviderContractTests(unittest.TestCase):
    """Run only when a maintainer supplies a dedicated read-only test credential."""

    def assert_read_only_probe(self, adapter: ProviderAdapter, credential: str | None) -> None:
        if not credential:
            self.skipTest("dedicated live credential was not supplied")
        result = adapter.check_quota(credential)
        self.assertTrue(result is None or isinstance(result, Classification))

    def test_github_rate_limit_endpoint(self) -> None:
        self.assert_read_only_probe(GitHubAdapter(), os.environ.get("MKR_LIVE_GITHUB_TOKEN"))

    def test_openrouter_key_metadata_endpoint(self) -> None:
        self.assert_read_only_probe(OpenRouterAdapter(), os.environ.get("MKR_LIVE_OPENROUTER_KEY"))

    def test_tavily_usage_endpoint(self) -> None:
        self.assert_read_only_probe(TavilyAdapter(), os.environ.get("MKR_LIVE_TAVILY_KEY"))


if __name__ == "__main__":
    unittest.main()
