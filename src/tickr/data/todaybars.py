"""Today's M1 bars, one read shared by discovery and the strategy's evaluation.

Discovery reads the deciding session's M1 bars of several hundred symbols every pass;
evaluation needs the same bars for the candidates each completed minute. `TodayBars` keeps, per symbol, the bars of the
latest read and the time that read was SENT, taken from the local clock before the request.
Evaluation of the minute starting at M uses a symbol's kept bars only when that read was sent
at or after M + 1 minute by our clock; otherwise it reads the symbol itself. This is the same
completeness check as a direct read at that moment, and it has the same limit: it trusts the
local clock, and a bar the provider publishes late is simply absent from the read, so the
strategy then decides on the previous bar (as it did before this cache existed). Discovery's
reserve rule (`[market_data] discovery_bars_reserve_requests`) is unchanged.

Keyed by the open of the session being decided in (the regular session's, or an extended
window's: 04:00 or 16:00 ET): the first use for another session drops everything. A put
also drops the reads sent before the minute it was sent in: they can no longer serve the
minute being evaluated, so memory does not grow all session (a remainder of an older minute
then reads for itself). Thread safe (one lock); nothing here sends a request.

Each read is kept with equal values as one object: within the read, each symbol, price and
volume (same type and text, so "12.3" and "12.30" stay apart and every bar keeps exactly what was
read); across the session's reads, each start (matched with its zone, so a start never comes
back in another zone). Discovery
puts up to 390 bars of several hundred symbols every pass: a bar built field by field holds about
790 bytes, shared about 200 (tests/data/test_todaybars.py keeps the sharing).
"""

from __future__ import annotations

import threading
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from tickr.types import Bar


class TodayBars:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._session: datetime | None = None
        self._reads: dict[str, tuple[datetime, tuple[Bar, ...]]] = {}
        # The session's bar starts, one object each, by instant and zone.
        self._starts: dict[tuple[datetime, Any], datetime] = {}

    def _of(self, session_open: datetime) -> dict[str, tuple[datetime, tuple[Bar, ...]]]:
        if self._session != session_open:
            self._session, self._reads, self._starts = session_open, {}, {}
        return self._reads

    def put(self, session_open: datetime, symbols: Sequence[str], bars: Sequence[Bar],
            sent_at: datetime) -> None:
        """The bars one read returned for `symbols` (a symbol with none keeps an empty read),
        sent at `sent_at`. An older read never replaces a newer one."""
        grouped: dict[str, list[Bar]] = {s: [] for s in symbols}
        for bar in bars:
            if bar.symbol in grouped:
                grouped[bar.symbol].append(bar)
        minute = sent_at.replace(second=0, microsecond=0)
        with self._lock:
            reads = self._of(session_open)
            grouped = self._shared(grouped)
            for stale in [s for s, (at, _) in reads.items() if at < minute]:
                del reads[stale]
            for symbol, own in grouped.items():
                kept = reads.get(symbol)
                if kept is None or kept[0] <= sent_at:
                    reads[symbol] = (sent_at, tuple(sorted(own, key=lambda b: b.start)))

    def _shared(self, grouped: dict[str, list[Bar]]) -> dict[str, list[Bar]]:
        """`grouped` rebuilt with equal values as one object (module docstring)."""
        values: dict[tuple[type, str], Any] = {}
        starts = self._starts
        return {symbol: [Bar(values.setdefault((str, b.symbol), b.symbol),
                             starts.setdefault((b.start, b.start.tzinfo), b.start),
                             *(values.setdefault((type(v), str(v)), v)
                               for v in (b.open, b.high, b.low, b.close, b.volume)))
                         for b in own]
                for symbol, own in grouped.items()}

    def __len__(self) -> int:
        with self._lock:
            return len(self._reads)

    def complete(self, session_open: datetime, symbol: str,
                 minute_end: datetime) -> tuple[Bar, ...] | None:
        """The kept bars of `symbol` when its latest read was sent at or after `minute_end`
        (the minute in question was over), else None: the caller reads it itself. The bars may
        include later minutes; the caller cuts them at its minute."""
        with self._lock:
            kept = self._of(session_open).get(symbol)
        if kept is None or kept[0] < minute_end:
            return None
        return kept[1]


def reaches_open(read: Sequence[Bar], session_open: datetime, requested: int) -> bool:
    """True when one symbol's bars read (`requested` bars, newest last) proves that it holds
    every bar of the session from `session_open` on: it reaches back to the open or earlier,
    or it returned fewer bars than asked, so the provider had no older one. Minutes without
    trades have no bar, in the regular session too (docs/webull-facts.md), so a missing 09:30
    bar alone proves nothing either way."""
    return len(read) < requested or min(b.start for b in read) <= session_open
