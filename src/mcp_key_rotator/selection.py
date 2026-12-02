"""Pure key-selection strategies, independent of storage and providers."""

from __future__ import annotations

import random
from collections.abc import Sequence


class SelectionEngine:
    def __init__(self, rng: random.Random | None = None):
        self._rng = random.SystemRandom() if rng is None else rng

    def choose(
        self,
        names: Sequence[str],
        eligible: set[str],
        cursor: int,
        strategy: str,
    ) -> tuple[str, int]:
        if not eligible:
            raise ValueError("cannot choose from an empty eligible set")
        if strategy == "random":
            choices = [name for name in names if name in eligible]
            return self._rng.choice(choices), cursor
        if strategy != "round_robin":
            raise ValueError(f"unsupported selection strategy: {strategy}")
        for offset in range(len(names)):
            index = (cursor + offset) % len(names)
            if names[index] in eligible:
                return names[index], (index + 1) % len(names)
        raise ValueError("no configured key is eligible")
