"""The books a bot-watched stop is checked against (design v2.1 sections 3 and 4).

Once per loop pass, while an extended-hours trade holds shares, one extended snapshot read
(Webull snapshot with `extend_hour_required`, probe Q1) for those symbols gives each one's book
and newest extended-session trade. The engine's `watch_quote` reads the result.

Liveness is decided per symbol, never for the whole feed: a symbol whose own newest trade is at
most `[session] extended_liveness_seconds` old is proven live, so its unchanged book is a thin
book and not a dead one. Without that proof the book must be fresh by its own provider time
(risk.watched_stop.book_refusal). A read that fails, or an answer that cannot be trusted whole
(a symbol twice or not asked for, a non-positive trade price, a trade time ahead of our clock),
gives no book at all: the watch goes blind in its time rather than act on a guess. A result
older than `[session] extended_watch_max_gap_seconds` is not given out either.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from tickr.config import Config
from tickr.data.base import ExtendedQuotes
from tickr.risk.watched_stop import WatchQuote
from tickr.store import Store
from tickr.types import ExtendedQuote

# Journal rows: a read that failed or was refused (the cause), once per streak, and the first
# answered read after one.
WATCH_READ_FAILED = "extended-watch-read-failed"
WATCH_READ_ANSWERED = "extended-watch-read-answered"


@dataclass(frozen=True)
class _Seen:
    quote: WatchQuote
    read_at: float  # monotonic seconds of the read


def answer_refusal(asked: Sequence[str], found: Sequence[ExtendedQuote], now: datetime,
                   max_skew: Decimal) -> str | None:
    """Why a whole answer cannot be trusted, or None."""
    symbols = [e.quote.symbol for e in found]
    twice = sorted({s for s in symbols if symbols.count(s) > 1})
    if twice:
        return f"symbol answered twice: {', '.join(twice)}"
    stray = sorted(set(symbols) - set(asked))
    if stray:
        return f"symbols not asked for: {', '.join(stray)}"
    for e in found:
        if e.last_price is not None and e.last_price <= 0:
            return f"{e.quote.symbol}: extended trade price {e.last_price} not above 0"
        if e.last_trade_time is not None:
            ahead = Decimal(str((e.last_trade_time - now).total_seconds()))
            if ahead > max_skew:
                return (f"{e.quote.symbol}: extended trade time {ahead} s ahead of our clock "
                        f"> {max_skew} s")
    return None


def symbol_alive(found: ExtendedQuote, now: datetime, liveness: Decimal) -> bool:
    """Whether this symbol's own newest extended trade proves the feed live for it. Its price
    is not used: it may be old (judged only by its time)."""
    if found.last_trade_time is None:
        return False
    age = Decimal(str((now - found.last_trade_time).total_seconds()))
    return age <= liveness


class ExtendedWatchFeed:
    """Reads the extended snapshot for the symbols the engine watches; serves `quote`."""

    def __init__(self, config: Config, market: ExtendedQuotes, store: Store, run_id: str,
                 now: Callable[[], datetime], monotonic: Callable[[], float]) -> None:
        self.config = config
        self.market = market
        self.store = store
        self.run_id = run_id
        self.now = now
        self.monotonic = monotonic
        self._seen: dict[str, _Seen] = {}
        self._failing = False

    def refresh(self, symbols: Sequence[str]) -> None:
        """One read for `symbols` (none: nothing is read and nothing is kept)."""
        wanted = sorted(set(symbols))
        if not wanted:
            self._seen.clear()
            return
        mono = self.monotonic()
        try:
            found = self.market.extended_snapshot(wanted)
        except Exception as exc:  # noqa: BLE001 - any failure of this read is "no book"
            # Whatever the adapter raised, the watch must still run (it goes blind in its time)
            # and the engine step after it must not be skipped.
            self._failed(wanted, f"read failed: {type(exc).__name__}")
            return
        now = self.now()
        refusal = answer_refusal(wanted, found, now, self.config.risk.max_clock_skew_seconds)
        if refusal is not None:
            self._failed(wanted, refusal)
            return
        liveness = self.config.session.extended_liveness_seconds
        self._seen = {e.quote.symbol: _Seen(WatchQuote(e.quote, symbol_alive(e, now, liveness),
                                                       e.last_price, e.last_trade_time), mono)
                      for e in found}
        if self._failing:
            self._failing = False
            with self.store.transaction():
                self.store.append(WATCH_READ_ANSWERED, {"symbols": wanted}, run_id=self.run_id)

    def _failed(self, symbols: list[str], cause: str) -> None:
        self._seen.clear()
        if not self._failing:
            self._failing = True
            with self.store.transaction():
                self.store.append(WATCH_READ_FAILED, {"symbols": symbols, "cause": cause},
                                  run_id=self.run_id)

    def quote(self, symbol: str) -> WatchQuote | None:
        """The symbol's latest book, or None when the latest read gave none or is too old."""
        seen = self._seen.get(symbol)
        if seen is None:
            return None
        if self.monotonic() - seen.read_at > float(
                self.config.session.extended_watch_max_gap_seconds):
            return None
        return seen.quote
