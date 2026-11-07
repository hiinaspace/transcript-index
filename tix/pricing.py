"""Query-time pricing. ONE place, ASSUMED list prices -- not what any plan actually charges.

Tokens are stored raw in `usage`; dollars are computed at query time, so editing
this table (or setting TIX_PRICES=/path/prices.json) re-prices history instantly.

Assumptions (Anthropic): cache read = 0.1x input, cache write (5-min) = 1.25x input.
Not modelled: 1-hour cache writes (2x), context-length price bands, batch/priority tiers.
agentsview (see round log) instead imports LiteLLM's catalog including context bands,
with effective-dated overrides; we deliberately keep a 4-line hand table.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

ASSUMED = "ASSUMED list prices ($/MTok), 2026-11-07; Fable 5.1 is a guess"


@dataclass(frozen=True)
class Price:
    input: float
    output: float
    cache_read: float
    cache_write: float


def _anthropic(i: float, o: float) -> Price:
    return Price(i, o, i * 0.1, i * 1.25)


# Substring match on the model id, first hit wins (order matters).
PRICES: dict[str, Price] = {
    "fable": _anthropic(15, 75),
    "opus": _anthropic(5, 25),
    "sonnet": _anthropic(3, 15),
    "haiku": _anthropic(1, 5),
}


def _load_override() -> None:
    p = os.environ.get("TIX_PRICES")
    if p:
        for k, v in json.loads(Path(p).read_text()).items():
            PRICES[k] = Price(*v) if isinstance(v, list) else Price(**v)


_load_override()
_cache: dict[str, Price | None] = {}


def price_for(model: str | None) -> Price | None:
    m = model or ""
    if m not in _cache:
        _cache[m] = next((p for k, p in PRICES.items() if k in m), None)
    return _cache[m]


def cost(model: str | None, inp: int, out: int, cr: int, cw: int) -> float | None:
    """Dollars, or None if the model is unpriced (Codex/OpenAI models are unpriced here)."""
    p = price_for(model)
    if p is None:
        return None
    return (inp * p.input + out * p.output + cr * p.cache_read + cw * p.cache_write) / 1e6
