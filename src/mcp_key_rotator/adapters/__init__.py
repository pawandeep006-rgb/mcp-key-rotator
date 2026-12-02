"""Adapter registry with Python entry-point plugin support."""

from __future__ import annotations

from importlib.metadata import entry_points

from ..errors import ConfigError
from ..models import ProviderConfig
from .base import ProviderAdapter, extract_envelope
from .builtin import GenericAdapter, GitHubAdapter, OpenRouterAdapter, TavilyAdapter
from .search import BraveSearchAdapter, ExaAdapter

_ADAPTERS: dict[str, type[ProviderAdapter]] = {
    "generic": GenericAdapter,
    "github": GitHubAdapter,
    "openrouter": OpenRouterAdapter,
    "tavily": TavilyAdapter,
    "brave-search": BraveSearchAdapter,
    "exa": ExaAdapter,
}


def register_adapter(name: str, adapter: type[ProviderAdapter]) -> None:
    """Register an adapter programmatically (primarily for embedding and tests)."""

    _ADAPTERS[name] = adapter


def get_adapter(provider: ProviderConfig) -> ProviderAdapter:
    adapter_type = _ADAPTERS.get(provider.adapter)
    if adapter_type is None:
        for entry in entry_points(group="mcp_key_rotator.adapters"):
            if entry.name == provider.adapter:
                adapter_type = entry.load()
                break
    if adapter_type is None:
        raise ConfigError(f"unknown provider adapter: {provider.adapter}")
    return adapter_type(provider.quota.patterns)


__all__ = [
    "GenericAdapter",
    "GitHubAdapter",
    "OpenRouterAdapter",
    "ProviderAdapter",
    "TavilyAdapter",
    "extract_envelope",
    "get_adapter",
    "register_adapter",
]
