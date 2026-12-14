"""Run the active strategy once per completed minute (spec 5) and hand each decision to the
entry desk with exactly the bar and quote the strategy saw.

Per completed minute, in a session the active strategy decides in (the regular one, and an
enabled pre-market or post-market window it is listed for: `runtime.screeners.decision_session`),
its bar fixed once: first the open positions' symbols
and the WATCH symbols, with their own today's-bars read and their own history call, so a position's
decision never waits behind discovery or the candidates; then, unless a decision now needs the
loop, discovery starts on its own thread (`MarketRuntime.discover`, when due) and the loop goes on
with its broker work. The latest discovery candidates are evaluated on the first
loop pass of that same minute where no discovery pass is in flight (at once when none was started),
from the candidate list the loop last collected, at most `[market_data] max_candidates_per_minute`
of them, best first (more are journaled `candidates-capped` with the count and not evaluated: the
whole minute runs inside one loop pass, and every candidate costs a bars read and a prior-session
history in memory); a minute that ends before that gets no candidate
evaluation (journaled `evaluation-stopped`, stage `candidates-late`): the next minute is evaluated
on its own bar, never the old one. Today's completed M1 bars of that session (from its window's
open) come from `TodayBars`
when a read was sent after the minute was over by our clock (discovery's, data/todaybars.py), else
from `MarketData.bars` (only the symbols missing). As with any read, completeness trusts the local
clock: a bar the provider publishes late is absent, and the strategy decides on the previous bar.
The symbols go in groups of `[market_data] symbols_per_pass` (positions first), each group's reads
before its decisions, so a position never waits for every symbol's reads. The prior sessions come
from `HistoryReader`, one call per group (the symbols already known for the day cost nothing),
then cached. Before the open, `HistoryPreload` (runtime/preload.py) loads the screeners'
symbols' history. A history refusal is not an error here: the strategy gets no prior sessions and
refuses with its own cause, and the decision is recorded like any other. Delayed data or a failed
read (bars or history) stops the rest of the minute (journaled); a strategy exception is journaled
and that symbol skipped. An unexpected exception before the positions' symbols are done leaves
the minute to the next pass. As soon as a decision leaves an order needing the loop (an entry sent,
an exit asked; runtime/protection.py), the rest of the minute (candidates included) waits (journaled
with the symbols left and their quotes at that moment), so the fill and its stop are not kept
waiting behind more reads. On the first pass the service runs the strategy again, that remainder is
evaluated on the same bar (bars cut at it), the saved quotes and the daily loss budget of that
minute (never the room left at replay time), for the record only: an ENTER is recorded
`not_evaluated`, nothing is sent or asked, the WATCH set is untouched. A `evaluation-remainder` row
(keyed by the bar) is written before the records, so a restart never records the remainder twice; a
remainder whose bars or history cannot be read is journaled, never silently dropped. Nothing here
ever ends the trading loop.
"""

from __future__ import annotations

import json
import weakref
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Protocol

from tickr.broker.base import BrokerError
from tickr.calendar import NEW_YORK, CalendarRefused, MarketDay, SessionCalendar
from tickr.config import Config
from tickr.data.base import MarketData, MarketDataError, ScreenerRow, ScreenerSession
from tickr.data.history import HistoryRead, HistoryReader, SessionHistory
from tickr.data.todaybars import TodayBars, reaches_open
from tickr.engine.core import Engine, Leg
from tickr.runtime.entries import EntryDesk, daily_loss_room
from tickr.runtime.market import StreamInbox
from tickr.runtime.preload import HistoryPreload
from tickr.runtime.protection import busy
from tickr.runtime.screeners import decision_session
from tickr.strategy.base import (
    PositionView,
    SizingLimits,
    Strategy,
    SymbolContext,
    Verdict,
    usable_quote,
)
from tickr.strategy.series import SeriesNeeds, SymbolSeries
from tickr.types import Bar, Quote

M1 = timedelta(minutes=1)
ZERO = Decimal(0)
EVALUATION_STOPPED = "evaluation-stopped"
STRATEGY_ERROR = "strategy-error"
HISTORY_REFUSED = "history-refused"
HISTORY_RELOADED = "history-reloaded"
PROTECT_FIRST = "protect-first"
CANDIDATES_LATE = "candidates-late"
CANDIDATES_CAPPED = "candidates-capped"
REMAINDER = "evaluation-remainder"
Remainder = tuple[datetime, dict[str, Quote | None], Decimal | None]


class CandidateSource(Protocol):
    """What the evaluation needs of `runtime.market.MarketRuntime`."""

    def discover(self) -> None:
        """Start one discovery pass when due (it decides); its bars reads go to TodayBars."""
        ...

    def collect(self) -> None:
        """Take a finished discovery pass, if any (never waits)."""
        ...

    def discovering(self) -> bool:
        """A discovery pass is still in flight."""
        ...

    def candidates(self) -> list[str]:
        """The latest discovery's candidate symbols, best first."""
        ...

    def record_screeners(self, day: MarketDay, now: datetime) -> list[ScreenerRow] | None:
        """Outside the regular session: one screener round when due (runtime.screeners)."""
        ...


def _quote_body(quote: Quote | None) -> dict[str, str] | None:
    if quote is None:
        return None
    return {"bid": str(quote.bid), "ask": str(quote.ask), "bid_size": str(quote.bid_size),
            "ask_size": str(quote.ask_size), "provider_time": quote.provider_time.isoformat(),
            "receipt_time": quote.receipt_time.isoformat()}


def _quote(symbol: str, body: dict[str, str] | None) -> Quote | None:
    if body is None:
        return None
    return Quote(symbol, Decimal(body["bid"]), Decimal(body["ask"]), Decimal(body["bid_size"]),
                 Decimal(body["ask_size"]), datetime.fromisoformat(body["provider_time"]),
                 datetime.fromisoformat(body["receipt_time"]))


def _first_fill_seen(engine: Engine, client_order_id: str) -> datetime | None:
    """Time of the first Detail read that showed the entry filled (store clock), or None."""
    for row in engine.store.journal("order-observed", client_order_id):
        if Decimal(row.body["filled_quantity"]) > 0:
            return datetime.fromisoformat(row.at_utc)
    return None


def _chunks(items: Sequence[str], size: int) -> list[Sequence[str]]:
    return [items[i:i + size] for i in range(0, len(items), size)]


@dataclass
class _Kept:
    """One symbol's running series: built once from its prior-session history (`base`, never
    appended), then appended with each minute's new bars of the session (`folded`: the bars in
    it, the very objects the bar source returned)."""

    history: weakref.ref[SessionHistory] | None  # the history it was built from, not kept alive
    session_open: datetime
    base: SymbolSeries
    series: SymbolSeries
    folded: tuple[Bar, ...]
    used: datetime  # start of the latest bar it was evaluated on


class Evaluator:
    def __init__(self, engine: Engine, config: Config, source: MarketData, *,
                 strategy: Strategy, desk: EntryDesk, history: HistoryReader,
                 inbox: StreamInbox, calendar: SessionCalendar, today_bars: TodayBars,
                 now: Callable[[], datetime]) -> None:
        self.engine = engine
        self.config = config
        self.source = source
        self.strategy = strategy
        self.desk = desk
        self.history = history
        self.today_bars = today_bars  # shared with discovery
        self.preload = HistoryPreload(engine, config, source, history)
        self.inbox = inbox
        self.calendar = calendar
        self.now = now
        self.watch: set[str] = set()
        self.contexts: list[SymbolContext] = []  # of the latest pass, for observers
        self.evaluated_at: datetime | None = None  # decision time of `contexts`
        self._last_bar: datetime | None = None
        # The bar whose candidates wait for discovery, and the symbols its positions' phase
        # already decided (never twice in a minute).
        self._waiting: tuple[datetime, list[str]] | None = None
        self._history_refused: set[tuple[str, date]] = set()
        # The minute being evaluated and how many histories it read back from their files.
        self._reloads: tuple[datetime, int] | None = None
        self._budget: Decimal | None = None  # daily loss room of the current minute
        # The session the strategy decides in now (its bars are read from it).
        self._session = ScreenerSession.REGULAR
        self._session_open: datetime | None = None
        self._remainder = self._pending_remainder()
        # The active strategy's running series per symbol (when it reads one).
        self._needs: SeriesNeeds | None = getattr(strategy, "series_needs", None)
        self._kept: dict[str, _Kept] = {}

    def _journal(self, kind: str, body: dict[str, object]) -> None:
        with self.engine.store.transaction():
            self.engine.store.append(kind, body, run_id=self.engine.run_id)

    def _positions(self) -> dict[str, PositionView]:
        views = {}
        for trade in self.engine.trades():
            orders = self.engine.orders(trade.trade_id)
            quantity = self.engine.expected_quantity(orders)
            entry = next((o for o in orders if o.leg is Leg.ENTRY), None)
            if quantity > 0 and entry is not None and entry.average_fill_price is not None:
                views[trade.symbol] = PositionView(
                    entry.average_fill_price, quantity, self.engine.entry_stop(trade),
                    entry_quantity=entry.filled_quantity,
                    filled_at=_first_fill_seen(self.engine, entry.client_order_id))
        return views

    def _pending_remainder(self) -> Remainder | None:  # bar, saved quotes, loss budget
        """The latest protect-first remainder not yet evaluated (survives restarts)."""
        # The newest such row only, found by SQL, not by decoding every stop ever (T17).
        latest = self.engine.store.query(
            "SELECT key, body FROM journal WHERE kind = ? AND json_extract(body, '$.stage') = ? "
            "AND json_array_length(json_extract(body, '$.remaining')) > 0 "
            "ORDER BY seq DESC LIMIT 1", (EVALUATION_STOPPED, PROTECT_FIRST))
        if not latest or self.engine.store.journal(REMAINDER, latest[0]["key"]):
            return None
        body = json.loads(latest[0]["body"])
        budget = body.get("loss_budget_usd")
        return (datetime.fromisoformat(body["bar_start"]),
                {s: _quote(s, body["quotes"].get(s)) for s in body["remaining"]},
                None if budget is None else Decimal(budget))

    def _loss_budget(self, now: datetime) -> Decimal | None:
        """The strategy sizes into this room. None when today's
        money is unknown or the room is below `[risk] min_daily_room_usd`: the strategy then
        sizes normally and admission refuses with its typed cause (DAILY_MONEY_UNKNOWN or
        DAILY_CEILING), so the refusal is recorded once, by the platform."""
        room = daily_loss_room(self.engine, self.config, now)
        if room is None or room < self.config.risk.min_daily_room_usd:
            return None
        return room

    def tick(self, market: CandidateSource) -> None:
        """Once per loop pass; does work only when a new minute has completed, its candidates
        wait, or a minute's remainder waits (then only that, this pass). A new minute, its bar
        fixed once: first the positions' and WATCH symbols (their own reads); then, unless a
        decision now needs the loop, `market.discover()` (it starts a pass only when due) and,
        on this or a later pass of the same minute once no pass is in flight, the
        candidates."""
        self.contexts = []
        now = self.now()
        self.evaluated_at = now
        if self._remainder is not None:
            self._finish_remainder(now)
            return
        try:
            day = self.calendar.day_at(now)
            deciding = decision_session(day, now, self.config)
        except CalendarRefused:
            return
        if not day.in_regular_session(now):
            # Outside the regular session the screener recorder and, before the open, the
            # history preload of its rows run whether or not the strategy decides there.
            rows = market.record_screeners(day, now)
            if now < day.regular_open:
                self.preload.tick(day, now, rows)
        if deciding is None:
            return  # reads only: outside every session the active strategy decides in
        self._session, session_open = deciding
        self._session_open = session_open
        bar_start = now.replace(second=0, microsecond=0) - M1
        if bar_start >= session_open and bar_start != self._last_bar:
            self._late()
            self._forget_series(bar_start)
            positions = self._positions()
            self._budget = self._loss_budget(now)
            first = list(dict.fromkeys([*sorted(positions), *sorted(self.watch)]))
            stopped = self._run(first, bar_start, session_open, positions, late=None,
                                rest=lambda: self._capped(
                                    bar_start, [s for s in market.candidates()
                                                if s not in first]))
            self._last_bar = bar_start  # only once the positions' minute is done
            if stopped:
                return
            self._waiting = (bar_start, first)
        market.discover()
        if self._waiting is None:
            return
        if self._waiting[0] != bar_start:
            self._late()  # its minute is over: never evaluated on a later minute's clock
            return
        market.collect()
        if market.discovering():
            return  # the loop's broker work goes on; a later pass of this minute evaluates
        first = self._waiting[1]
        self._waiting = None
        later = self._capped(bar_start, [s for s in market.candidates() if s not in first])
        self._run(later, bar_start, session_open, self._positions(), late=None)

    def _capped(self, bar_start: datetime, candidates: list[str]) -> list[str]:
        """The first `max_candidates_per_minute` of a minute's candidates, best first, the
        cut journaled: the candidates' phase evaluates them, and a remainder put aside in the
        positions' phase takes them too (it is evaluated in one loop pass as well)."""
        cap = self.config.market_data.max_candidates_per_minute
        if len(candidates) <= cap:
            return candidates
        self._journal(CANDIDATES_CAPPED, {"bar_start": bar_start.isoformat(),
                                          "candidates": len(candidates), "evaluated": cap})
        return candidates[:cap]

    def _late(self) -> None:
        """The candidates of the waiting minute were never evaluated: its minute is over
        (discovery still in flight, or protection held the loop until then)."""
        if self._waiting is None:
            return
        bar_start, _ = self._waiting
        self._waiting = None
        self._journal(EVALUATION_STOPPED, {"bar_start": bar_start.isoformat(),
                                           "stage": CANDIDATES_LATE})

    def _finish_remainder(self, now: datetime) -> None:
        assert self._remainder is not None
        bar_start, quotes, self._budget = self._remainder  # that minute's room, not today's now
        self._remainder = None
        symbols = list(quotes)
        with self.engine.store.transaction():  # before the records: never twice
            self.engine.store.append(REMAINDER, {"symbols": symbols}, key=bar_start.isoformat(),
                                     run_id=self.engine.run_id)
        try:
            deciding = decision_session(self.calendar.day_at(bar_start), bar_start, self.config)
        except CalendarRefused as exc:
            self._journal(EVALUATION_STOPPED, {"bar_start": bar_start.isoformat(),
                                               "stage": "remainder", "symbols": symbols,
                                               "error": exc.cause})
            return
        if deciding is None:  # the bar is of no session the strategy decides in (config changed)
            self._journal(EVALUATION_STOPPED, {"bar_start": bar_start.isoformat(),
                                               "stage": "remainder", "symbols": symbols,
                                               "error": "no-session"})
            return
        self._session, session_open = deciding
        self._session_open = session_open
        self._run(symbols, bar_start, session_open, self._positions(), late=quotes)

    def _run(self, ordered: list[str], bar_start: datetime, session_open: datetime,
             positions: dict[str, PositionView], late: dict[str, Quote | None] | None,
             rest: Callable[[], list[str]] = list) -> bool:
        """Evaluate `ordered` on the bar starting at `bar_start`, `symbols_per_pass` at a time
        (their today's bars, then their prior sessions in one history call). `late`: a remainder,
        for the record only, with the quotes saved when it was put aside. `rest()`: symbols after
        `ordered` that a stop or a put-aside also concerns. True when the minute stopped (a failed
        read, or a decision that needs the loop)."""
        today = bar_start.astimezone(NEW_YORK).date()
        md = self.config.market_data
        self._reloaded(bar_start, 0)
        stage = "remainder-" if late is not None else ""
        size = md.symbols_per_pass
        for n, chunk in enumerate(_chunks(ordered, size)):
            left = list(ordered[n * size:])
            now = self.now()
            read = self._today_bars(list(chunk), bar_start, session_open)
            if isinstance(read, Exception):  # DelayedData, a failed read
                self._stopped(late, {"bar_start": bar_start.isoformat(),
                                     "stage": stage + "bars", "error": type(read).__name__},
                              left + rest())
                return True
            owns: dict[str, list[Bar]] = {}
            whole: set[str] = set()
            for symbol in chunk:
                own = [b for b in read[symbol]
                       if session_open <= b.start <= bar_start and b.start + M1 <= now]
                if own:
                    owns[symbol] = own
                    if reaches_open(read[symbol], session_open, md.bars_per_symbol):
                        whole.add(symbol)
                elif late is not None:
                    self._stopped(late, {"bar_start": bar_start.isoformat(),
                                         "stage": "remainder-no-bars"}, [symbol])
            if not owns:
                continue
            histories = self.history.prior_sessions(list(owns), today, md.history_sessions)
            self._reloaded(bar_start, histories.reloads)
            for symbol in owns:
                error, history = self._history(histories, symbol, today)
                if error is not None:
                    after = left[left.index(symbol):]
                    self._stopped(late, {"bar_start": bar_start.isoformat(),
                                         "stage": stage + "history", "symbol": symbol,
                                         "error": error}, after + rest())
                    return True
                if late is not None:
                    self._evaluate(symbol, owns[symbol], history, positions.get(symbol), now,
                                   session_open if symbol in whole else None,
                                   late_quote=late.get(symbol), late=True)
                    continue
                self._evaluate(symbol, owns[symbol], history, positions.get(symbol), now,
                               session_open if symbol in whole else None)
                cause = busy(self.engine)
                if cause is not None:  # an entry or exit just went out: protect it first
                    after = left[left.index(symbol) + 1:]
                    self._put_aside(bar_start, symbol, cause, after + rest())
                    return True
        return False

    def _reloaded(self, bar_start: datetime, count: int) -> None:
        """Add `count` histories read back from disk to the minute of `bar_start`; a minute
        before it that read any is journaled once (`history-reloaded`): a memory cache smaller
        than what a minute asks shows there instead of as growth."""
        held = self._reloads
        if held is not None and held[0] != bar_start:
            self._journal(HISTORY_RELOADED, {"bar_start": held[0].isoformat(),
                                              "reloads": held[1]})
            held = None
        if count:
            held = (bar_start, count + (0 if held is None else held[1]))
        self._reloads = held

    def _today_bars(self, chunk: list[str], bar_start: datetime,
                    session_open: datetime) -> dict[str, tuple[Bar, ...]] | Exception:
        """Today's bars of `chunk`: discovery's read when it was sent after the minute was
        over, else one read here of the symbols missing (kept for later minutes and
        remainders too). The read's error is returned, not raised."""
        md = self.config.market_data
        found: dict[str, tuple[Bar, ...]] = {}
        missing: list[str] = []
        for symbol in chunk:
            kept = self.today_bars.complete(session_open, symbol, bar_start + M1)
            if kept is None:
                missing.append(symbol)
            else:
                found[symbol] = kept
        if not missing:
            return found
        sent = self.now()  # before the request (see TodayBars)
        try:
            bars = self.source.bars(missing, md.bars_per_symbol, session=self._session)
        except (MarketDataError, BrokerError) as exc:  # DelayedData included
            return exc
        self.today_bars.put(session_open, missing, bars, sent)
        grouped: dict[str, list[Bar]] = {s: [] for s in missing}
        for bar in bars:
            if bar.symbol in grouped:
                grouped[bar.symbol].append(bar)
        for symbol in missing:
            found[symbol] = tuple(grouped[symbol])
        return found

    def _stopped(self, late: dict[str, Quote | None] | None, body: dict[str, object],
                 left: list[str]) -> None:
        """Journal a stop; for a remainder, name the symbols that get no record."""
        self._journal(EVALUATION_STOPPED, body if late is None else {**body, "symbols": left})

    def _put_aside(self, bar_start: datetime, symbol: str, cause: str,
                   remaining: list[str]) -> None:
        quotes = {s: self.inbox.latest(s) for s in remaining}
        with self.engine.store.transaction():
            self.engine.store.append(EVALUATION_STOPPED, {
                "bar_start": bar_start.isoformat(), "stage": PROTECT_FIRST, "symbol": symbol,
                "cause": cause, "remaining": remaining,
                "quotes": {s: _quote_body(q) for s, q in quotes.items()},
                "loss_budget_usd": None if self._budget is None else str(self._budget)},
                key=bar_start.isoformat(), run_id=self.engine.run_id)
        if remaining:
            self._remainder = (bar_start, quotes, self._budget)

    def _history(self, read: HistoryRead, symbol: str,
                 today: date) -> tuple[str | None, SessionHistory | None]:
        """(error type, prior sessions) of `symbol` in this minute's history read. History
        None when refused (recorded once a day); an error (delayed data, a failed or
        malformed read) that left it unknown stops this minute: the next minute tries again."""
        found = read.found.get(symbol)
        if found is not None:
            return None, found
        refused = read.refused.get(symbol)
        if refused is not None:
            if (symbol, today) not in self._history_refused:
                self._history_refused.add((symbol, today))
                self._journal(HISTORY_REFUSED, {"symbol": symbol, "cause": refused.cause,
                                                "detail": refused.detail})
            return None, None
        assert read.error is not None  # neither found nor refused: the error stopped it
        return type(read.error).__name__, None

    def _series(self, symbol: str, today_bars: list[Bar], history: SessionHistory | None,
                prior: tuple[tuple[Bar, ...], ...]) -> SymbolSeries | None:
        """The running series of exactly the history and `today_bars`: the kept one appended
        with the bars after those it holds, when those are the same bar objects in the same
        order (the bar source keeps a bar until it replaces it); else the history's base copied
        and appended with every bar of today (another session, a history read again, a bar
        replaced by a repair, a remainder on an earlier bar). None when the strategy reads
        none."""
        if self._needs is None or not today_bars:
            return None
        session_open = self._session_open
        assert session_open is not None  # set with the session before any read
        kept = self._kept.get(symbol)
        # "Built with no history" and "built from a history no longer held" stay distinct: a
        # dead reference never matches, so a history refused after it was dropped rebuilds too.
        same = (history is None if kept is None or kept.history is None
                else history is not None and kept.history() is history)
        if kept is None or kept.session_open != session_open or not same:
            base = SymbolSeries.of(symbol, () if history is None else history.bars, prior,
                                   self._needs)
            kept = _Kept(None if history is None else weakref.ref(history), session_open, base,
                         base.copy(), (), today_bars[-1].start)
            self._kept[symbol] = kept
        held = kept.folded
        if len(today_bars) < len(held) or any(
                a is not b for a, b in zip(held, today_bars, strict=False)):
            kept.series, held = kept.base.copy(), ()
        kept.series.extend(today_bars[len(held):])
        kept.folded = tuple(today_bars)
        kept.used = today_bars[-1].start
        return kept.series

    def _forget_series(self, bar_start: datetime) -> None:
        """Drop the series of symbols evaluated on neither of the two minutes before
        `bar_start` (they hold that symbol's bars of the day): one that comes back is built
        again from its history."""
        since = bar_start - 2 * M1
        for symbol in [s for s, k in self._kept.items() if k.used < since]:
            del self._kept[symbol]

    def _evaluate(self, symbol: str, today_bars: list[Bar], history: SessionHistory | None,
                  position: PositionView | None, now: datetime,
                  session_open: datetime | None, *, late_quote: Quote | None = None,
                  late: bool = False) -> None:
        prior = () if history is None else tuple(history.bars_of(d) for d in history.sessions)
        bars = ([] if history is None else list(history.bars)) + today_bars
        quote, previous = ((late_quote, None) if late
                           else self.inbox.latest_and_previous(symbol))
        if position is not None and not late:
            # An exit goes out on the strategy's word alone, with no admission to check the
            # quote's age, so a held position is decided only on a quote admission would take
            # now; an entry keeps the raw quote and admission refuses a stale one by its cause.
            risk = self.config.risk
            quote = usable_quote(quote, self.now(),
                                 timedelta(seconds=float(risk.max_quote_age_seconds)),
                                 timedelta(seconds=float(risk.max_clock_skew_seconds)))
        context = SymbolContext(symbol, tuple(bars), prior, quote, position, self._budget,
                                session_open, SizingLimits.of(self.config.risk),
                                extended=self._session is not ScreenerSession.REGULAR,
                                series=self._series(symbol, today_bars, history, prior))
        try:
            decision = self.strategy.evaluate(context)
        except Exception as exc:  # noqa: BLE001 - a strategy bug never ends the loop
            self._journal(STRATEGY_ERROR, {"symbol": symbol, "error": type(exc).__name__,
                                           "detail": str(exc)})
            return
        if late:
            self.desk.record_late(decision, bar_start=today_bars[-1].start, now=now)
            return
        if decision.verdict is Verdict.WATCH:
            self.watch.add(symbol)
        elif decision.verdict is Verdict.IGNORE:
            self.watch.discard(symbol)
        # Admission compares the quote and the last broker read with the clock, so it gets the
        # time of this decision: the reads above take time, and the tick's own start would make
        # a quote received meanwhile look like the future and an old one look fresh.
        self.desk.on_decision(decision, bar_start=today_bars[-1].start, quote=quote,
                              now=self.now(), last_bar=today_bars[-1],
                              previous_quote=previous)
        self.contexts.append(context)
