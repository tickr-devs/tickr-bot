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
from the candidate list the loop last collected, every one of them, best first, in slices: a pass
starts groups only for `[runtime] evaluation_slice_seconds`, and the next passes of the same minute
go on from where it stopped, so the loop's broker work and the bot-watched stops' checks never wait
behind the whole list. A minute that ends before its candidates do gets no evaluation of those left
(journaled `evaluation-stopped`, stage `candidates-late`): the next minute is evaluated on its own
bar, never the old one.

Each symbol is kept between minutes (`_Kept`): today's completed M1 bars of that session (from its
window's open) come from `MarketData.session_bars`, read from where the symbol's state is, so each
bar is built and folded once. A strategy that reads a series (`series_needs`, such as
price-action-v1/v3) gets one `SymbolSeries` per symbol, built once from the prior sessions
(`HistoryReader`, one call per group for the symbols whose series is not built yet) and appended
with each new bar; a source that says an earlier bar changed (a repaired hole) starts it again from
that base. The context then carries the series and its latest bars, not the whole history. A
strategy that reads no series gets the history and the session's bars, as a bar list, with the
history read every minute. A symbol's series is kept for the whole trading day, also while it is
not a candidate (about 15 KB for price-action-v3, beside its base: its running values and short
bar tails), so every symbol evaluated that day keeps both; one that comes back reads
on from where it was, with only the bars it missed built and folded, not its whole session again.
A bar list (no series) of a symbol evaluated on neither of the last two minutes is forgotten. As
with any read, completeness trusts the local clock: a bar the provider publishes late is absent, and
the strategy decides on the previous bar. The symbols go in groups of `[market_data]
symbols_per_pass` (positions first), each group's reads before its decisions, so a position never
waits for every symbol's reads. Before the open, `HistoryPreload` (runtime/preload.py) loads the
screeners' symbols' history and builds their bases off the loop. A history refusal is not an error
here: the strategy gets no prior sessions and refuses with its own cause, and the decision is
recorded like any other. Delayed data or a failed read (bars or history) stops the rest of the
minute (journaled); a strategy exception is journaled and that symbol skipped. An unexpected
exception before the positions' symbols are done leaves the minute to the next pass. As soon as a
decision leaves an order needing the loop (an entry sent, an exit asked; runtime/protection.py), the
rest of the minute (candidates included) waits (journaled with the symbols left and their quotes at
that moment), so the fill and its stop are not kept waiting behind more reads. From the first pass
the service runs the strategy again, that remainder is evaluated on the same bar (bars cut at it),
the saved quotes and the daily loss budget of that minute (never the room left at replay time), for
the record only: an ENTER is recorded `not_evaluated`, nothing is sent or asked, the WATCH set is
untouched. It goes in slices like the candidates: what a slice does not reach is put aside again
(stage `remainder-sliced`, keyed `<bar>/<count left>`) for the next passes, and a newly completed
minute's positions' and WATCH phase runs before its next slice (that minute's candidates wait
for the remainder to end). An `evaluation-remainder` row, keyed like the put-aside row it
answers, is written before the records, so a restart never records the remainder twice; a
remainder whose bars or history cannot be read, or that a newer put-aside replaces while still
in slices (`remainder-superseded`), is journaled, never silently dropped. Nothing here ever ends
the trading loop. """

from __future__ import annotations

import itertools
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Protocol

from tickr.broker.base import BrokerError
from tickr.calendar import NEW_YORK, CalendarRefused, MarketDay, SessionCalendar
from tickr.config import Config
from tickr.data.base import MarketData, MarketDataError, ScreenerRow, ScreenerSession
from tickr.data.history import HistoryRead, HistoryReader, SessionHistory
from tickr.engine.core import Engine, Leg
from tickr.observers.runner import ObserverFeed, Whole
from tickr.runtime.entries import EntryDesk, daily_loss_room
from tickr.runtime.market import StreamInbox
from tickr.runtime.preload import HistoryPreload, Spawn, run_in_place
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
REMAINDER = "evaluation-remainder"
REMAINDER_SLICED = "remainder-sliced"
# The put-aside row's key, its bar, the saved quotes of its symbols and the loss budget.
Remainder = tuple[str, datetime, dict[str, Quote | None], Decimal | None]


class CandidateSource(Protocol):
    """What the evaluation needs of `runtime.market.MarketRuntime`."""

    def discover(self) -> None:
        """Start one discovery pass when due (it decides)."""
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


def open_positions(engine: Engine) -> dict[str, PositionView]:
    """What a decision may know of each symbol the bot holds (a filled entry not yet closed)."""
    views = {}
    for trade in engine.trades():
        orders = engine.orders(trade.trade_id)
        quantity = engine.expected_quantity(orders)
        entry = next((o for o in orders if o.leg is Leg.ENTRY), None)
        if quantity > 0 and entry is not None and entry.average_fill_price is not None:
            views[trade.symbol] = PositionView(
                entry.average_fill_price, quantity, engine.entry_stop(trade),
                entry_quantity=entry.filled_quantity,
                filled_at=_first_fill_seen(engine, entry.client_order_id))
    return views


def loss_budget(engine: Engine, config: Config, now: datetime) -> Decimal | None:
    """The daily loss room a decision sizes into. None when today's money is unknown or the room
    is below `[risk] min_daily_room_usd`: the decision then sizes normally and admission refuses
    with its typed cause (DAILY_MONEY_UNKNOWN or DAILY_CEILING), so the refusal is recorded once,
    by the platform."""
    room = daily_loss_room(engine, config, now)
    return None if room is None or room < config.risk.min_daily_room_usd else room


def _chunks(items: Sequence[str], size: int) -> list[Sequence[str]]:
    return [items[i:i + size] for i in range(0, len(items), size)]


@dataclass
class _Kept:
    """One symbol's session as the evaluation keeps it between minutes: where its bars read is
    (`revision`, `count`: `MarketData.session_bars`), and either the strategy's running series
    (`base`: built once from the prior-session history and never appended; `series`: the base
    with the session's bars) or, for a strategy that reads no series, the session's bars.
    `waiting` holds the session's bars read before the base exists (its history not read yet).
    The base serves every window of its trading day and the series every minute of its window:
    a symbol away for minutes keeps both, so history is read and folded once a day per symbol
    and each session bar once, however often it comes back."""

    session_open: datetime
    revision: int = -1
    count: int = 0
    base: SymbolSeries | None = None
    series: SymbolSeries | None = None
    bars: list[Bar] = field(default_factory=list)
    used: datetime | None = None  # the minute (bar start) it was last evaluated on
    restarts: int = 0  # mark of the latest read from the session's first bar: observers compare
    first: int = 0  # the latest read: its bars are the session's `first` .. `count` - 1
    fresh: tuple[Bar, ...] = ()


class Evaluator:
    # The status asks whichever evaluator decides (`runtime.model_evaluation` has values here).
    no_scores: str | None = None  # why a model gives no scores now
    other_version_open: tuple[str, ...] = ()  # symbols whose open trades stop a model's entries

    def __init__(self, engine: Engine, config: Config, source: MarketData, *,
                 strategy: Strategy, desk: EntryDesk, history: HistoryReader,
                 inbox: StreamInbox, calendar: SessionCalendar,
                 now: Callable[[], datetime], spawn: Spawn = run_in_place,
                 monotonic: Callable[[], float] | None = None) -> None:
        """`spawn` runs the pre-open history preload's batches (runtime/preload.py): a daemon
        thread in `tickr run`, in place on a fake clock. `monotonic` times the slices of the
        candidates and of a protect-first remainder (`[runtime] evaluation_slice_seconds`);
        None evaluates each in one pass."""
        self.engine = engine
        self.config = config
        self.source = source
        self.strategy = strategy
        self.desk = desk
        self.history = history
        self.preload = HistoryPreload(engine, config, source, history,
                                      needs=getattr(strategy, "series_needs", None), spawn=spawn)
        self.inbox = inbox
        self.calendar = calendar
        self.now = now
        self.monotonic = monotonic
        self.watch: set[str] = set()
        self.contexts: list[ObserverFeed] = []  # of the latest pass, for observers
        self.evaluated_at: datetime | None = None  # decision time of `contexts`
        self._last_bar: datetime | None = None
        # The bar whose candidates wait for discovery, and the symbols its positions' phase
        # already decided (never twice in a minute).
        self._waiting: tuple[datetime, list[str]] | None = None
        # The bar whose candidates a slice left, and those candidates, in order.
        self._sliced: tuple[datetime, list[str]] | None = None
        # (symbol, day) of a refusal kept all day; (symbol, day, cause) of one that is not
        self._history_refused: set[tuple[object, ...]] = set()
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
        self._restarts = itertools.count(1)

    def _journal(self, kind: str, body: dict[str, object]) -> None:
        with self.engine.store.transaction():
            self.engine.store.append(kind, body, run_id=self.engine.run_id)

    def _positions(self) -> dict[str, PositionView]:
        return open_positions(self.engine)

    def _pending_remainder(self) -> Remainder | None:
        """The latest put-aside remainder (protect-first, or the part a remainder's slice left)
        not yet evaluated (survives restarts)."""
        # The newest such row only, found by SQL, not by decoding every stop ever (T17).
        latest = self.engine.store.query(
            "SELECT key, body FROM journal WHERE kind = ? "
            "AND json_extract(body, '$.stage') IN (?, ?) "
            "AND json_array_length(json_extract(body, '$.remaining')) > 0 "
            "ORDER BY seq DESC LIMIT 1", (EVALUATION_STOPPED, PROTECT_FIRST, REMAINDER_SLICED))
        if not latest or self.engine.store.journal(REMAINDER, latest[0]["key"]):
            return None
        body = json.loads(latest[0]["body"])
        budget = body.get("loss_budget_usd")
        return (latest[0]["key"], datetime.fromisoformat(body["bar_start"]),
                {s: _quote(s, body["quotes"].get(s)) for s in body["remaining"]},
                None if budget is None else Decimal(budget))

    def _loss_budget(self, now: datetime) -> Decimal | None:
        self.desk.refresh_equity(now)
        return loss_budget(self.engine, self.desk.in_force, now)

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
        pending = self._remainder
        if pending is not None and not self._minute_due(now):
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
        if self._sliced is not None and self._sliced[0] != bar_start:
            self._late()  # the minute ended before its candidates did
        if bar_start >= session_open and bar_start != self._last_bar:
            self._late()
            self._forget_series(bar_start)
            positions = self._positions()
            self._budget = self._loss_budget(now)
            first = list(dict.fromkeys([*sorted(positions), *sorted(self.watch)]))
            stopped = self._run(first, bar_start, session_open, positions, late=None,
                                rest=lambda: [s for s in market.candidates()
                                              if s not in first])
            self._last_bar = bar_start  # only once the positions' minute is done
            if pending is not None and self._remainder is not pending:
                self._superseded(pending)
            if stopped:
                return
            self._waiting = (bar_start, first)
        market.discover()  # only a minute's first pass starts one
        if self._remainder is not None:
            return  # the record-only remainder goes on next pass, then these candidates
        if self._sliced is not None:
            left = self._sliced[1]
            self._sliced = None
            self._candidates(left, bar_start, session_open)
            return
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
        later = [s for s in market.candidates() if s not in first]
        self._candidates(later, bar_start, session_open)

    def _candidates(self, symbols: list[str], bar_start: datetime,
                    session_open: datetime) -> None:
        """The minute's candidates, as many groups as one slice starts: the rest wait for the
        next pass of the same minute (the loop's broker work and the watched stops' checks come
        first)."""
        left: list[str] = []
        stopped = self._run(symbols, bar_start, session_open, self._positions(), late=None,
                            deadline=self._deadline(), left=left)
        if left and not stopped:
            self._sliced = (bar_start, left)

    def _deadline(self) -> float | None:
        """When this pass's slice ends (monotonic), or None: no clock, one pass."""
        if self.monotonic is None:
            return None
        return self.monotonic() + float(self.config.runtime.evaluation_slice_seconds)

    def _minute_due(self, now: datetime) -> bool:
        """A completed minute whose positions' and WATCH phase has not run yet: it goes before
        a remainder still in slices (that remainder is for the record only)."""
        try:
            deciding = decision_session(self.calendar.day_at(now), now, self.config)
        except CalendarRefused:
            return False
        if deciding is None:
            return False
        bar_start = now.replace(second=0, microsecond=0) - M1
        return bar_start >= deciding[1] and bar_start != self._last_bar

    def _superseded(self, pending: Remainder) -> None:
        """A newer put-aside replaced a remainder still in slices: its symbols get no record
        (journaled, and answered so a restart does not take it up)."""
        key, bar_start, quotes, _ = pending
        with self.engine.store.transaction():
            self.engine.store.append(EVALUATION_STOPPED, {
                "bar_start": bar_start.isoformat(), "stage": "remainder-superseded",
                "symbols": list(quotes)}, run_id=self.engine.run_id)
            self.engine.store.append(REMAINDER, {"symbols": []}, key=key,
                                     run_id=self.engine.run_id)

    def _late(self) -> None:
        """The candidates of the waiting minute were never evaluated, or a slice left some:
        its minute is over (discovery still in flight, protection held the loop, or the
        slices did not reach the end of the list in time)."""
        if self._sliced is not None:
            bar_start, left = self._sliced
            self._sliced = None
            self._journal(EVALUATION_STOPPED, {"bar_start": bar_start.isoformat(),
                                               "stage": CANDIDATES_LATE, "left": len(left)})
        if self._waiting is None:
            return
        bar_start, _ = self._waiting
        self._waiting = None
        self._journal(EVALUATION_STOPPED, {"bar_start": bar_start.isoformat(),
                                           "stage": CANDIDATES_LATE})

    def _finish_remainder(self, now: datetime) -> None:
        assert self._remainder is not None
        # The current minute's session and room come back after it (its candidates may wait).
        held = (self._session, self._session_open, self._budget)
        try:
            self._remainder_part(now)
        finally:
            self._session, self._session_open, self._budget = held

    def _remainder_part(self, now: datetime) -> None:
        assert self._remainder is not None
        # That minute's room, not today's now.
        key, bar_start, quotes, self._budget = self._remainder
        self._remainder = None
        symbols = list(quotes)
        with self.engine.store.transaction():  # before the records: never twice
            self.engine.store.append(REMAINDER, {"symbols": symbols}, key=key,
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
        left: list[str] = []
        stopped = self._run(symbols, bar_start, session_open, self._positions(), late=quotes,
                            deadline=self._deadline(), left=left)
        if left and not stopped:
            # The slice's end: the rest is put aside again, under its own key, for the next
            # passes (its own `evaluation-remainder` row then, so a restart never records twice).
            rest = {s: quotes[s] for s in left}
            sliced = f"{bar_start.isoformat()}/{len(left)}"  # fewer left each time: unique
            with self.engine.store.transaction():
                self.engine.store.append(EVALUATION_STOPPED, {
                    "bar_start": bar_start.isoformat(), "stage": REMAINDER_SLICED,
                    "remaining": left, "quotes": {s: _quote_body(q) for s, q in rest.items()},
                    "loss_budget_usd": None if self._budget is None else str(self._budget)},
                    key=sliced, run_id=self.engine.run_id)
            self._remainder = (sliced, bar_start, rest, self._budget)

    def _run(self, ordered: list[str], bar_start: datetime, session_open: datetime,
             positions: dict[str, PositionView], late: dict[str, Quote | None] | None,
             rest: Callable[[], list[str]] = list, deadline: float | None = None,
             left: list[str] | None = None) -> bool:
        """Evaluate `ordered` on the bar starting at `bar_start`, `symbols_per_pass` at a time
        (their session bars since the last read, then the prior sessions in one history call of
        the symbols whose series is not built yet, or of all of them for a strategy that reads
        no series). `late`: a remainder, for the record only, with the quotes saved when it was
        put aside. `rest()`: symbols after `ordered` that a stop or a put-aside also concerns.
        True when the minute stopped (a failed read, or a decision that needs the loop).
        `deadline` (monotonic): no group starts after it; the symbols not started go to
        `left`."""
        today = bar_start.astimezone(NEW_YORK).date()
        md = self.config.market_data
        self._reloaded(bar_start, 0)
        stage = "remainder-" if late is not None else ""
        size = md.symbols_per_pass
        for n, chunk in enumerate(_chunks(ordered, size)):
            if (n and deadline is not None and left is not None and self.monotonic is not None
                    and self.monotonic() >= deadline):
                left.extend(ordered[n * size:])
                return False
            remaining = list(ordered[n * size:])
            now = self.now()
            read = self._read(list(chunk), bar_start, session_open)
            if isinstance(read, Exception):  # DelayedData, a failed read
                self._stopped(late, {"bar_start": bar_start.isoformat(),
                                     "stage": stage + "bars", "error": type(read).__name__},
                              remaining + rest())
                return True
            owns = [s for s in chunk if read[s].count > 0]
            if late is not None:
                for symbol in (s for s in chunk if read[s].count == 0):
                    self._stopped(late, {"bar_start": bar_start.isoformat(),
                                         "stage": "remainder-no-bars"}, [symbol])
            if not owns:
                continue
            wanted = [s for s in owns if self._needs is None or read[s].base is None]
            histories = (self.history.prior_sessions(wanted, today, md.history_sessions)
                         if wanted else HistoryRead({}, {}, None, 0))
            self._reloaded(bar_start, histories.reloads)
            for symbol in owns:
                kept, history = read[symbol], None
                kept.used = bar_start
                if symbol in wanted:
                    error, history = self._history(histories, symbol, today)
                    if error is not None:
                        after = remaining[remaining.index(symbol):]
                        self._stopped(late, {"bar_start": bar_start.isoformat(),
                                             "stage": stage + "history", "symbol": symbol,
                                             "error": error}, after + rest())
                        return True
                    refused = histories.refused.get(symbol)
                    self._build(symbol, kept, history, lasting=refused is None
                                or refused.cause.kept_all_day)
                if late is not None:
                    self._evaluate(symbol, kept, history, positions.get(symbol), now,
                                   session_open, late_quote=late.get(symbol), late=True)
                    continue
                self._evaluate(symbol, kept, history, positions.get(symbol), now, session_open)
                cause = busy(self.engine)
                if cause is not None:  # an entry or exit just went out: protect it first
                    after = remaining[remaining.index(symbol) + 1:]
                    self._put_aside(bar_start, symbol, cause, after + rest())
                    return True
        return False

    def _read(self, chunk: list[str], bar_start: datetime,
              session_open: datetime) -> dict[str, _Kept] | Exception:
        """Each symbol's session bars up to the bar of `bar_start`, from where its kept state
        is: the new bars are appended to its series (or its bars); a source that says an
        earlier bar changed (or a remainder on an earlier bar) starts it again from the base.
        The read's error is returned, not raised."""
        since = {s: (k.revision, k.count) for s in chunk
                 if (k := self._kept.get(s)) is not None and k.session_open == session_open}
        try:
            got = self.source.session_bars(chunk, session_open, bar_start + M1, since)
        except (MarketDataError, BrokerError) as exc:  # DelayedData included
            return exc
        out: dict[str, _Kept] = {}
        for symbol in chunk:
            answer = got[symbol]
            kept = self._kept.get(symbol)
            if kept is None or kept.session_open != session_open:
                # another window of the same trading day reads the same prior sessions
                same_day = (kept is not None and kept.session_open.astimezone(NEW_YORK).date()
                            == session_open.astimezone(NEW_YORK).date())
                base = kept.base if same_day and kept is not None else None
                if base is None:  # one the pre-open preload built, if any
                    base = self.preload.take_base(symbol,
                                                  session_open.astimezone(NEW_YORK).date())
                kept = self._kept[symbol] = _Kept(session_open, base=base)
            if answer.first == 0:  # from the session's first bar
                kept.restarts = next(self._restarts)  # never repeats, even after a forget
                kept.bars = []
                kept.series = None if kept.base is None else kept.base.copy()
            if kept.base is not None and kept.series is not None:
                kept.series.extend(answer.bars)  # in the series: no bar list kept
            else:
                kept.bars.extend(answer.bars)
            kept.revision, kept.count = answer.revision, answer.count
            kept.first, kept.fresh = answer.first, answer.bars
            out[symbol] = kept
        return out

    def _build(self, symbol: str, kept: _Kept, history: SessionHistory | None, *,
               lasting: bool) -> None:
        """A series-reading strategy's base from the history (none when refused: the strategy
        then refuses for too little history, as on a bar list), and the series of the session
        read so far. Nothing for a strategy that reads no series. A refusal the reader does
        not remember (`lasting` false: a cache file it could not use, or the source refused
        the symbol's bars read) keeps no base: this
        minute's series is of the session alone, and the next minute asks the history again
        with the session's bars still held."""
        if self._needs is None:
            return
        prior = () if history is None else tuple(history.bars_of(d) for d in history.sessions)
        base = SymbolSeries.of(symbol, () if history is None else history.bars, prior,
                               self._needs)
        kept.series = base.copy()
        kept.series.extend(kept.bars)
        kept.restarts = next(self._restarts)  # a new series: observers take it whole
        if lasting:
            kept.base, kept.bars = base, []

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
            self._remainder = (bar_start.isoformat(), bar_start, quotes, self._budget)

    def _history(self, read: HistoryRead, symbol: str,
                 today: date) -> tuple[str | None, SessionHistory | None]:
        """(error type, prior sessions) of `symbol` in this minute's history read. History
        None when refused (journaled once, as below); an error (delayed data, a failed or
        malformed read) that left it unknown stops this minute: the next minute tries again."""
        found = read.found.get(symbol)
        if found is not None:
            return None, found
        refused = read.refused.get(symbol)
        if refused is not None:
            # A refusal kept all day is journaled once a symbol a day; one that is not (the
            # source refused this read) once a symbol, day and cause, so a lasting refusal
            # after it still gets its row and a repeating one never writes every minute.
            seen = ((symbol, today) if refused.cause.kept_all_day
                    else (symbol, today, refused.cause))
            if seen not in self._history_refused:
                self._history_refused.add(seen)
                self._journal(HISTORY_REFUSED, {"symbol": symbol, "cause": refused.cause,
                                                "detail": refused.detail})
            return None, None
        assert read.error is not None  # neither found nor refused: the error stopped it
        return type(read.error).__name__, None

    def _forget_series(self, bar_start: datetime) -> None:
        """Bound what is kept: every symbol of an earlier trading day is dropped, and so is a
        symbol without a base evaluated on neither of the two minutes before `bar_start` (a bar
        list: built again from its history). A symbol with a base keeps it and its series all
        day (module text): a series holds its running values and short bar tails, about 15 KB
        for price-action-v3 beside the base, and a symbol that comes back reads on from it."""
        since = bar_start - 2 * M1
        today = bar_start.astimezone(NEW_YORK).date()
        for symbol, kept in list(self._kept.items()):
            if kept.session_open.astimezone(NEW_YORK).date() != today:
                del self._kept[symbol]
            elif kept.used is not None and kept.used >= since:
                continue
            elif kept.base is None:
                del self._kept[symbol]
            else:
                kept.fresh = ()  # the bars of its last read: the observers had them

    def _evaluate(self, symbol: str, kept: _Kept, history: SessionHistory | None,
                  position: PositionView | None, now: datetime,
                  session_open: datetime | None, *, late_quote: Quote | None = None,
                  late: bool = False) -> None:
        series = kept.series
        if series is not None:  # the series carries the history: the context its latest bars
            bars, prior = series.tail(), ()
            last = series.last
        else:
            prior = () if history is None else tuple(history.bars_of(d)
                                                     for d in history.sessions)
            bars = (() if history is None else tuple(history.bars)) + tuple(kept.bars)
            last = kept.bars[-1]
        quote = late_quote if late else self.inbox.latest(symbol)
        if position is not None and not late:
            # An exit goes out on the strategy's word alone, with no admission to check the
            # quote's age, so a held position is decided only on a quote admission would take
            # now; an entry keeps the raw quote and admission refuses a stale one by its cause.
            risk = self.config.risk
            quote = usable_quote(quote, self.now(),
                                 timedelta(seconds=float(risk.max_quote_age_seconds)),
                                 timedelta(seconds=float(risk.max_clock_skew_seconds)))
        if not late:
            self.desk.refresh_equity(self.now())
        context = SymbolContext(symbol, bars, prior, quote, position, self._budget,
                                session_open, SizingLimits.of(self.desk.in_force.risk),
                                extended=self._session is not ScreenerSession.REGULAR,
                                series=series)
        try:
            decision = self.strategy.evaluate(context)
        except Exception as exc:  # noqa: BLE001 - a strategy bug never ends the loop
            self._journal(STRATEGY_ERROR, {"symbol": symbol, "error": type(exc).__name__,
                                           "detail": str(exc)})
            return
        if late:
            self.desk.record_late(decision, bar_start=last.start, now=now)
            return
        if decision.verdict is Verdict.WATCH:
            self.watch.add(symbol)
        elif decision.verdict is Verdict.IGNORE:
            self.watch.discard(symbol)
        # Admission compares the quote and the last broker read with the clock, so it gets the
        # time of this decision: the reads above take time, and the tick's own start would make
        # a quote received meanwhile look like the future and an old one look fresh.
        self.desk.on_decision(decision, bar_start=last.start, quote=quote,
                              now=self.now())
        # Observers size on the values their recorded settings version names: the started ones.
        self.contexts.append(ObserverFeed(
            replace(context, sizing=SizingLimits.of(self.config.risk)),
            kept.first, kept.count, kept.fresh, kept.restarts,
            self._whole(symbol, kept.session_open, last.start) if series is not None
            else lambda whole=(bars, prior, kept.count): whole))

    def _whole(self, symbol: str, session_open: datetime,
               last: datetime) -> Callable[[], Whole | None]:
        """What an observer reads of `symbol` when the series carries the history: the prior
        sessions and the session's bars so far, read again only when called (from the
        reader's memory or files, and the source's bars of the session); None when a read
        fails now."""
        today = session_open.astimezone(NEW_YORK).date()

        def read() -> Whole | None:
            got = self.history.prior_sessions([symbol], today,
                                              self.config.market_data.history_sessions)
            if got.error is not None:
                return None
            history = got.found.get(symbol)
            try:
                session = self.source.session_bars([symbol], session_open, last + M1,
                                                   {})[symbol].bars
            except (MarketDataError, BrokerError):
                return None
            prior = () if history is None else tuple(history.bars_of(d)
                                                     for d in history.sessions)
            older = () if history is None else tuple(history.bars)
            return older + session, prior, len(session)

        return read
