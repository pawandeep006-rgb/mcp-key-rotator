"""Key registry coordinating selection, quota state, and manual management."""

from __future__ import annotations

import random
from collections.abc import Callable
from datetime import datetime

from .errors import UnknownProviderError
from .models import (
    AppConfig,
    Classification,
    KeyStatus,
    KeyView,
    ProviderConfig,
    SelectedKey,
)
from .quota import utc_now
from .selection import SelectionEngine
from .state import StateStore


class KeyRegistry:
    def __init__(
        self,
        config: AppConfig,
        store: StateStore | None = None,
        clock: Callable[[], datetime] = utc_now,
        rng: random.Random | None = None,
    ):
        self.config = config
        self.store = StateStore(config.settings.state_path) if store is None else store
        self.clock = clock
        self.selection = SelectionEngine(rng)

    def provider(self, name: str) -> ProviderConfig:
        try:
            return self.config.providers[name]
        except KeyError as exc:
            raise UnknownProviderError(f"provider '{name}' is not configured") from exc

    def start_session(self, provider_name: str) -> SelectedKey:
        provider = self.provider(provider_name)
        return self.store.select(
            provider,
            self.clock(),
            lambda names, eligible, cursor: self.selection.choose(
                names, eligible, cursor, provider.strategy
            ),
        )

    def observe(self, selected: SelectedKey, classification: Classification) -> None:
        self.store.apply(
            self.provider(selected.provider), selected.name, classification, self.clock()
        )

    def record_success(self, selected: SelectedKey) -> None:
        self.store.record_success(self.provider(selected.provider), selected.name, self.clock())

    def reset(self, provider_name: str, key_name: str | None = None) -> int:
        return self.store.reset(self.provider(provider_name), key_name, self.clock())

    def mark(self, provider_name: str, key_name: str, status: KeyStatus) -> None:
        self.store.mark(self.provider(provider_name), key_name, status, self.clock())

    def views(self, provider_name: str) -> list[KeyView]:
        return self.store.list_views(self.provider(provider_name), self.clock())
