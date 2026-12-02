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

A trade handed to the regular session keeps this watch until its broker stop is verified. After
09:30 the snapshot's extended trade stops at the last pre-market print and its `price` is the
book, not a trade (probe Q1, the open), so for those symbols the trade comes from the ticks read
instead, regular session only. The ticks route takes one symbol per request: each pass reads the
symbols in the order of their last sent read, answered or failed (never tried first, then the
one tried longest ago), as many as that route's budget sends now (never waiting). A read covers
the time since the previous answered one; the first covers from the regular session's open,
inclusive, so the opening cross is seen. The watch is given every print of that span (each
distinct time at or under the stop counts once), so a print under the stop followed by higher
ones is still seen. The ticks add to the book rule and never weaken it: the book is checked on
every pass whatever the ticks read did. A full page that does not reach back that far is a
coverage gap: its prints are still given and the gap is journaled for the measure (a busy
symbol's tape cannot be covered: there the book is the proof). A sent read that failed, or an
answer with a print ahead of our clock by more than `[risk] max_clock_skew_seconds`, gives no
prints that pass; it is journaled once per streak, as is a read the budget did not send. A
coverage gap is not counted as an answered read. Either way the last prints' times age out of
liveness.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from tickr.broker.budget import BudgetExhausted
from tickr.calendar import CalendarRefused, SessionCalendar
from tickr.config import Config
from tickr.data.base import ExtendedQuotes, RegularTrades
from tickr.risk.watched_stop import WatchQuote
from tickr.store import Store
from tickr.types import ExtendedQuote, TradePrint

# Journal rows: a read that failed or was refused (the cause), once per streak, and the first
# answered read after one.
WATCH_READ_FAILED = "extended-watch-read-failed"
WATCH_READ_ANSWERED = "extended-watch-read-answered"
# Ticks reads of handed-over symbols: a sent read that failed or was refused (a print ahead of
# our clock; once per streak per symbol), a page that does not reach back to the previous read
# (each occurrence), a pass whose budget sent none or not all (once per streak), and per symbol
# when it leaves the handed-over watch, its counts (answered = reads that covered their span)
# and the longest time between two such reads (the measure).
TICKS_READ_FAILED = "handed-watch-ticks-failed"
TICKS_COVERAGE_GAP = "handed-watch-ticks-gap"
TICKS_NOT_SENT = "handed-watch-ticks-not-sent"
TICKS_SUMMARY = "handed-watch-ticks-summary"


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


@dataclass
class _Ticks:
    """One handed-over symbol's ticks reads: what the last answer covered and gave."""

    covered_to: datetime  # prints up to this time were given to the watch
    inclusive: bool = True  # no read answered yet: a print AT covered_to (the open) is new
    at_edge: int = 0  # prints seen with time == covered_to (one millisecond holds several)
    attempted_at: float | None = None  # monotonic seconds of the last sent read, any outcome
    answered_at: float | None = None  # monotonic seconds of the last read that covered its span
    given: tuple[TradePrint, ...] = ()  # the prints of the last answered read not given before
    newest: TradePrint | None = None  # the newest print seen (liveness, and recovery)
    answered: int = 0
    failed: int = 0
    gaps: int = 0
    longest_between: float = 0.0  # seconds between two answered reads, the longest
    failing: bool = field(default=False)  # the last sent read failed (journaled once)


def new_prints(prints: Sequence[TradePrint], after: datetime, inclusive: bool,
               at_edge: int) -> tuple[TradePrint, ...]:
    """The prints after `after`, oldest first. At `after` itself: all of them when `inclusive`
    (the first read, from the open), or when the answer holds more of them than the `at_edge`
    already seen (a millisecond holds several prints; which ones are new cannot be told, so all
    are given; the watch counts each time once)."""
    edge = [p for p in prints if p.time == after]
    take_edge = inclusive or len(edge) > at_edge
    return tuple(sorted((p for p in prints if p.time > after or (take_edge and p.time == after)),
                        key=lambda p: p.time))


def covers(prints: Sequence[TradePrint], count: int, since: datetime) -> bool:
    """Whether an answer reaches back past `since`: a page shorter than asked is taken to hold
    every print there is (UNPROVEN, docs/webull-facts.md Q1); a full one must hold a print
    strictly before `since` (more prints of `since`'s millisecond may lie beyond the page)."""
    return len(prints) < count or min(p.time for p in prints) < since


def regular_open(calendar: SessionCalendar | None, at: datetime) -> datetime | None:
    """The regular session's open on the New York date of `at`, None when not known (no
    calendar, or a day it refuses): the first ticks read then covers from the hand-over."""
    if calendar is None:
        return None
    try:
        return calendar.day_at(at).regular_open
    except CalendarRefused:
        return None


class ExtendedWatchFeed:
    """Reads the extended snapshot for the symbols the engine watches; serves `quote`."""

    def __init__(self, config: Config, market: ExtendedQuotes, store: Store, run_id: str,
                 now: Callable[[], datetime], monotonic: Callable[[], float],
                 regular_open: Callable[[datetime], datetime | None] = lambda _at: None,
                 ) -> None:
        self.config = config
        self.market = market
        self.store = store
        self.run_id = run_id
        self.now = now
        self.monotonic = monotonic
        # The regular session's open on the day of an instant (None: not known); a handed-over
        # symbol's first ticks read covers from there.
        self.regular_open = regular_open
        self._seen: dict[str, _Seen] = {}
        self._failing = False
        self._ticks: dict[str, _Ticks] = {}
        self._not_sent = False

    def refresh(self, symbols: Sequence[str],
                handed: Mapping[str, datetime] | None = None) -> None:
        """One read for `symbols` (none: nothing is read and nothing is kept). `handed`: the
        symbols of trades handed to the regular session and still watched, each with its
        hand-over time; their trades come from the ticks read."""
        handed = dict(handed or {})
        self._end_ticks(set(handed))
        wanted = sorted(set(symbols) | set(handed))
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
        if handed:
            self._read_ticks(handed, mono)
        self._seen = {e.quote.symbol: _Seen(self._watch_quote(e, now, liveness), mono)
                      for e in found}
        if self._failing:
            self._failing = False
            with self.store.transaction():
                self.store.append(WATCH_READ_ANSWERED, {"symbols": wanted}, run_id=self.run_id)

    def _watch_quote(self, found: ExtendedQuote, now: datetime,
                     liveness: Decimal) -> WatchQuote:
        """The book with its trade: a handed-over symbol's prints from its ticks reads (liveness
        by the newest), never the snapshot's extended trade."""
        ticks = self._ticks.get(found.quote.symbol)
        if ticks is None:
            return WatchQuote(found.quote, symbol_alive(found, now, liveness), found.last_price,
                              found.last_trade_time)
        newest = ticks.newest
        alive = symbol_alive(ExtendedQuote(found.quote, None,
                                           None if newest is None else newest.time),
                             now, liveness)
        return WatchQuote(found.quote, alive,
                          prints=tuple((p.price, p.time) for p in ticks.given),
                          newest_print=None if newest is None else (newest.price, newest.time))

    def _read_ticks(self, handed: Mapping[str, datetime], mono: float) -> None:
        for symbol, at in handed.items():
            if symbol not in self._ticks:
                opened = self.regular_open(at)
                self._ticks[symbol] = _Ticks(
                    covered_to=opened if opened is not None and opened <= at else at)
        # Never tried first, then the longest since the last attempt (answered or failed), so
        # a symbol whose reads fail goes to the back and cannot take the whole budget.
        order = sorted(handed, key=lambda s: (self._ticks[s].attempted_at is not None,
                                              self._ticks[s].attempted_at or 0.0, s))
        count = self.config.session.handed_watch_ticks_count
        skew = self.config.risk.max_clock_skew_seconds
        reader = self.market if isinstance(self.market, RegularTrades) else None
        for index, symbol in enumerate(order):
            ticks = self._ticks[symbol]
            try:
                if reader is None:
                    raise TypeError("this market data has no ticks read")
                prints = reader.regular_trades(symbol, count)
            except BudgetExhausted as exc:
                self._ticks_not_sent(order[index:], exc)
                return
            except Exception as exc:  # noqa: BLE001 - a sent read that failed: no prints
                self._ticks_failed(ticks, symbol, type(exc).__name__, mono)
                continue
            now = self.now()
            ahead = max((Decimal(str((p.time - now).total_seconds())) for p in prints),
                        default=Decimal(0))
            if ahead > skew:
                self._ticks_failed(ticks, symbol,
                                   f"print {ahead} s ahead of our clock > {skew} s", mono)
                continue
            ticks.failing = False
            ticks.attempted_at = mono
            reached_back_to = ticks.covered_to  # the gap row's edge, before it advances
            covered = covers(prints, count, ticks.covered_to)
            ticks.given = new_prints(prints, ticks.covered_to, ticks.inclusive, ticks.at_edge)
            if prints:
                ticks.inclusive = False  # an empty first read keeps the open inclusive
                # the newest print; of several in its millisecond, the lowest (conservative)
                top = max(prints, key=lambda p: (p.time, -p.price))
                if ticks.newest is None or top.time >= ticks.newest.time:
                    ticks.newest = top
                newest = top.time
                if newest > ticks.covered_to:
                    ticks.covered_to, ticks.at_edge = newest, 0
                ticks.at_edge = max(ticks.at_edge,
                                    sum(1 for p in prints if p.time == ticks.covered_to))
            if not covered:
                ticks.gaps += 1
                self._journal(TICKS_COVERAGE_GAP, {
                    "symbol": symbol, "covered_to": reached_back_to.isoformat(),
                    "oldest": min(p.time for p in prints).isoformat(), "prints": len(prints)})
                continue
            if ticks.answered_at is not None:
                ticks.longest_between = max(ticks.longest_between, mono - ticks.answered_at)
            ticks.answered_at = mono
            ticks.answered += 1
        if self._not_sent:
            self._not_sent = False

    def _ticks_failed(self, ticks: _Ticks, symbol: str, cause: str, mono: float) -> None:
        ticks.failed += 1
        ticks.attempted_at = mono
        ticks.given = ()
        if not ticks.failing:
            ticks.failing = True
            self._journal(TICKS_READ_FAILED, {"symbol": symbol, "cause": cause})

    def _ticks_not_sent(self, symbols: Sequence[str], exc: BudgetExhausted) -> None:
        if not self._not_sent:
            self._not_sent = True
            self._journal(TICKS_NOT_SENT, {"symbols": list(symbols), "cause": exc.cause})

    def _end_ticks(self, handed: set[str]) -> None:
        """Symbols that left the handed-over watch: journal their measure and forget them."""
        for symbol in sorted(set(self._ticks) - handed):
            t = self._ticks.pop(symbol)
            self._journal(TICKS_SUMMARY, {
                "symbol": symbol, "answered": t.answered, "failed": t.failed, "gaps": t.gaps,
                "longest_between_seconds": round(t.longest_between, 3)})

    def _journal(self, kind: str, body: dict[str, object]) -> None:
        with self.store.transaction():
            self.store.append(kind, body, run_id=self.run_id)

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
