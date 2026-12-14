"""Discovery's running session state per symbol: each completed bar of the session is folded in
once, so a pass over every listed symbol costs the minutes that are new since the last pass, not
each symbol's whole session again.

`SessionFolds.read(source, symbols, start, until, needs)` asks the source for each symbol's bars
of the span that starts at `start` from where its fold is (`MarketData.session_bars`) and folds
the new ones into the symbol's session series (`tickr.strategy.series.SymbolSeries`, no prior
sessions). When the source says an earlier bar changed (another revision), that symbol's fold
starts again from the span's first bar. A new `start` (the next session) drops every fold.

The active strategy says what its liquidity rules read of a session (`series_needs`); a
strategy that reads none gets the session's bars themselves (`Fold.bars`, kept whole).

Discovery runs on its own thread, one pass at a time; one lock guards the folds anyway.
"""

from __future__ import annotations

import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime

from tickr.data.base import MarketData
from tickr.strategy.series import SeriesNeeds, SymbolSeries
from tickr.types import Bar


@dataclass
class Fold:
    """One symbol's session so far: its source revision and bar count, its running series,
    and the bars themselves when the strategy reads no series."""

    revision: int
    count: int
    series: SymbolSeries
    bars: list[Bar] | None
    new: tuple[Bar, ...] = field(default=())
    """The bars this read folded in (all of them after a restart of the fold)."""


def session_needs(needs: SeriesNeeds) -> SeriesNeeds:
    """What discovery folds: the session's sums and its latest bars, no indicator."""
    return SeriesNeeds((), (), 1, max(needs.session_tail_bars, 1))


class SessionFolds:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._start: datetime | None = None
        self._folds: dict[str, Fold] = {}

    def read(self, source: MarketData, symbols: Sequence[str], start: datetime,
             until: datetime, needs: SeriesNeeds | None) -> dict[str, Fold]:
        """The fold of every symbol of `symbols` with its bars that start at or after `start`
        and ended by `until` (the source's refusals propagate)."""
        with self._lock:
            if self._start != start:
                self._start, self._folds = start, {}
            since = {s: (f.revision, f.count) for s in symbols
                     if (f := self._folds.get(s)) is not None}
        got = source.session_bars(symbols, start, until, since)
        out: dict[str, Fold] = {}
        with self._lock:
            for symbol in symbols:
                read = got[symbol]
                fold = self._folds.get(symbol)
                if fold is None or read.first == 0:
                    fold = Fold(read.revision, 0, SymbolSeries(
                        symbol, session_needs(needs) if needs is not None
                        else SeriesNeeds((), (), 1, 1)), None if needs is not None else [])
                    self._folds[symbol] = fold
                fold.series.extend(read.bars)
                if fold.bars is not None:
                    fold.bars.extend(read.bars)
                fold.revision, fold.count, fold.new = read.revision, read.count, read.bars
                out[symbol] = fold
        return out
