from __future__ import annotations

import unittest

from mcp_key_rotator.adapters import (
    BraveSearchAdapter,
    ExaAdapter,
    GenericAdapter,
    GitHubAdapter,
    OpenRouterAdapter,
    TavilyAdapter,
)
from mcp_key_rotator.adapters.testing import ADAPTER_API_VERSION, AdapterContractMixin


class GenericContractTests(AdapterContractMixin, unittest.TestCase):
    def make_adapter(self) -> GenericAdapter:
        return GenericAdapter()


class GitHubContractTests(AdapterContractMixin, unittest.TestCase):
    expects_billing_402 = False

    def make_adapter(self) -> GitHubAdapter:
        return GitHubAdapter()


class OpenRouterContractTests(AdapterContractMixin, unittest.TestCase):
    def make_adapter(self) -> OpenRouterAdapter:
        return OpenRouterAdapter()


class TavilyContractTests(AdapterContractMixin, unittest.TestCase):
    def make_adapter(self) -> TavilyAdapter:
        return TavilyAdapter()


class BraveContractTests(AdapterContractMixin, unittest.TestCase):
    def make_adapter(self) -> BraveSearchAdapter:
        return BraveSearchAdapter()


class ExaContractTests(AdapterContractMixin, unittest.TestCase):
    def make_adapter(self) -> ExaAdapter:
        return ExaAdapter()


class SDKTests(unittest.TestCase):
    def test_api_is_explicitly_versioned(self) -> None:
        self.assertEqual(ADAPTER_API_VERSION, 1)


if __name__ == "__main__":
    unittest.main()
