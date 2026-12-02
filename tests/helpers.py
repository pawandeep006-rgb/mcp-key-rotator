from __future__ import annotations

from pathlib import Path

from mcp_key_rotator.models import (
    AppConfig,
    KeyConfig,
    ProviderConfig,
    QuotaConfig,
    ServerConfig,
    Settings,
)


def make_provider(
    name: str = "test",
    count: int = 3,
    strategy: str = "round_robin",
    quota: QuotaConfig | None = None,
    server: ServerConfig | None = None,
    adapter: str = "generic",
) -> ProviderConfig:
    return ProviderConfig(
        name=name,
        strategy=strategy,
        keys=tuple(
            KeyConfig(f"key_{index + 1}", f"test-secret-{index + 1}", f"TEST_KEY_{index + 1}")
            for index in range(count)
        ),
        credential_env="TEST_API_KEY",
        adapter=adapter,
        server=server,
        quota=quota or QuotaConfig(),
    )


def make_config(path: Path, provider: ProviderConfig) -> AppConfig:
    return AppConfig(
        providers={provider.name: provider},
        settings=Settings(state_path=path),
        source=path.parent / "config.yaml",
    )
