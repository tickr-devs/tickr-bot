"""Observer feeds as the evaluation makes them: per symbol, the bars read before are
remembered, so a context that grows by new bars is fed as those bars only, and one whose earlier
bars changed (or a new symbol) from its first bar."""

from __future__ import annotations

from typing import Any

from tickr.observers.runner import ObserverFeed
from tickr.strategy.base import SymbolContext


class Feeder:
    def __init__(self) -> None:
        self.read: dict[str, tuple[Any, ...]] = {}
        self.restarts: dict[str, int] = {}

    def __call__(self, context: SymbolContext) -> ObserverFeed:
        bars = tuple(context.bars)
        prior = tuple(tuple(s) for s in context.prior_sessions)
        held = self.read.get(context.symbol, ())
        first = len(held) if held and bars[:len(held)] == held else 0
        self.read[context.symbol] = bars
        restarts = self.restarts.get(context.symbol, 0) + (first == 0)
        self.restarts[context.symbol] = restarts
        return ObserverFeed(context, first, len(bars), bars[first:], restarts,
                            lambda: (bars, prior, len(bars)))
