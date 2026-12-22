from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

import pytest
from baseline import load_baseline
from funded import FUNDS

from tickr import config
from tickr.broker.fake import FakeBroker
from tickr.calendar import NEW_YORK, SessionCalendar
from tickr.config import GateResult
from tickr.data.base import (
    FakeMarketData,
    MarketDataError,
    ScreenerKind,
    ScreenerRow,
    SymbolReadsRefused,
)
from tickr.data.history import (
    HistoryCause,
    HistoryRead,
    HistoryReader,
    HistorySettings,
    HistoryUnavailable,
)
from tickr.engine.core import Engine
from tickr.observers.log import DecisionLog
from tickr.research.records import Admission as RecordAdmission
from tickr.research.records import load_records
from tickr.risk.causes import AdmissionCause
from tickr.runtime import evaluation
from tickr.runtime.entries import EntryDesk
from tickr.runtime.evaluation import (
    EVALUATION_STOPPED,
    HISTORY_REFUSED,
    HISTORY_RELOADED,
    REMAINDER,
    STRATEGY_ERROR,
    Evaluator,
)
from tickr.runtime.market import StreamInbox
from tickr.runtime.massive_bars import BarsRefused
from tickr.runtime.preload import PRELOAD
from tickr.runtime.screeners import ScreenerRecorder
from tickr.store import Store
from tickr.strategy.base import Check, Decision, SizingLimits, SymbolContext, Verdict
from tickr.types import Bar, Quote

ROOT = Path(__file__).resolve().parents[2]
CFG = load_baseline()
CALENDAR = SessionCalendar.load((ROOT / CFG.session.calendar_file).parent)
MONDAY = date(2026, 11, 16)
OPEN = datetime(2026, 11, 16, 9, 30, tzinfo=NEW_YORK)
NOW = datetime(2026, 11, 16, 9, 35, 20, tzinfo=NEW_YORK)  # 09:34 is the last completed bar
GATE_OPEN = config.trading_gate(CFG).open


def bars(symbol: str, start: datetime, count: int) -> list[Bar]:
    return [Bar(symbol, start + timedelta(minutes=i), D(10), D("10.05"), D("9.95"), D(10),
                D(1000)) for i in range(count)]


def prior_bars(symbol: str) -> list[Bar]:
    out: list[Bar] = []
    for day in (date(2026, 11, 9), date(2026, 11, 10), date(2026, 11, 11),
                date(2026, 11, 12), date(2026, 11, 13)):
        out += bars(symbol, datetime(day.year, day.month, day.day, 9, 30, tzinfo=NEW_YORK), 3)
    return out


class Market:
    """The evaluation's view of runtime.market: fixed candidates, discovery passes counted."""

    def __init__(self, symbols, on_discover=None, recorder=None) -> None:
        self.symbols = list(symbols)
        self.discovered = 0
        self.on_discover = on_discover
        self.recorder = recorder  # runtime.screeners.ScreenerRecorder, or none outside tests of it

    def record_screeners(self, day, now):
        return None if self.recorder is None else self.recorder.tick(day, now)

    def discover(self) -> None:
        self.discovered += 1
        if self.on_discover is not None:
            self.on_discover()

    def collect(self) -> None:
        """Every pass runs in place here: nothing is ever in flight."""

    def discovering(self) -> bool:
        return False

    def candidates(self) -> list[str]:
        return list(self.symbols)


class Scripted:
    """A strategy that returns scripted verdicts and remembers what it was shown."""

    name = CFG.strategy.active
    version = "1"

    def __init__(self) -> None:
        self.verdicts: dict[str, Verdict] = {}
        self.seen: list[SymbolContext] = []
        self.broken: set[str] = set()

    def evaluate(self, context: SymbolContext) -> Decision:
        self.seen.append(context)
        if context.symbol in self.broken:
            raise ValueError("strategy bug")
        verdict = self.verdicts.get(context.symbol, Verdict.IGNORE)
        values: dict[str, object] = {}
        if verdict is Verdict.ENTER:
            values = dict(setup="breakout", trigger=D(10), invalidation=D("9.5"),
                          entry_low=D(10), entry_high=D("10.10"), stop=D("9.75"),
                          quantity=D(10))
        return Decision(self.name, self.version, context.symbol, verdict,
                        (Check("rule", D(1), ">=", D(1), True),), **values)


class Rig:
    def __init__(self, tmp_path: Path, history: object | None = None) -> None:
        self.broker = FakeBroker(funds=FUNDS)
        self.store = Store.open(tmp_path / "db.sqlite3", busy_timeout_seconds=0)
        self.engine = Engine(self.store, self.broker, CFG, "eval0001",
                             lambda: GateResult(True, "t"))
        self.engine.recover()
        self.source = FakeMarketData()
        self.inbox = StreamInbox()
        self.now = NOW
        self.strategy = Scripted()
        self.dir = tmp_path / "decisions"
        desk = EntryDesk(self.engine, CFG, calendar=CALENDAR, last_broker_read_at=lambda: self.now,
                         log=DecisionLog(self.dir))
        reader = history or HistoryReader(self.source, CALENDAR, HistorySettings.from_config(CFG),
                                          None)
        self.evaluator = Evaluator(self.engine, CFG, self.source, strategy=self.strategy,
                                   desk=desk, history=reader, inbox=self.inbox,
                                   calendar=CALENDAR,
                                   now=lambda: self.now)

    def symbol(self, symbol: str, with_quote: bool = True) -> None:
        self.source.add_bars(prior_bars(symbol))
        # Pre-market bar, the five completed regular bars and the forming 09:35 bar.
        self.source.add_bars(bars(symbol, OPEN - timedelta(minutes=1), 7))
        if with_quote:
            self.inbox.on_quote(Quote(symbol, D("10.04"), D("10.05"), D(100), D(100),
                                      self.now, self.now))


def test_strategy_sees_prior_sessions_and_completed_regular_bars_only(tmp_path):
    rig = Rig(tmp_path)
    rig.symbol("ABC")
    rig.evaluator.tick(Market(["ABC"]))
    (context,) = rig.strategy.seen
    assert rig.store.journal(HISTORY_REFUSED) == []
    assert len(context.prior_sessions) == CFG.market_data.history_sessions
    assert all(len(session) == 3 for session in context.prior_sessions)
    today = [b for b in context.bars if b.start.date() == MONDAY]
    assert [b.start.minute for b in today] == [30, 31, 32, 33, 34]
    assert context.quote is not None and context.quote.ask == D("10.05")
    assert [f.context for f in rig.evaluator.contexts] == [context]


def test_the_strategy_gets_the_open_its_bars_are_proven_to_reach(tmp_path):
    rig = Rig(tmp_path)
    rig.symbol("ABC")  # the read reaches the pre-market bar before the open
    rig.evaluator.tick(Market(["ABC"]))
    (context,) = rig.strategy.seen
    assert context.session_open == OPEN


def test_runs_once_per_completed_minute_and_only_in_the_session(tmp_path):
    rig = Rig(tmp_path)
    rig.symbol("ABC")
    rig.evaluator.tick(Market(["ABC"]))
    rig.now = NOW + timedelta(seconds=30)
    rig.evaluator.tick(Market(["ABC"]))
    assert len(rig.strategy.seen) == 1 and rig.evaluator.contexts == []
    rig.now = NOW + timedelta(minutes=1)
    rig.evaluator.tick(Market(["ABC"]))
    assert len(rig.strategy.seen) == 2
    rig.now = datetime(2026, 11, 14, 11, 0, tzinfo=NEW_YORK)  # Saturday
    rig.evaluator.tick(Market(["ABC"]))
    assert len(rig.strategy.seen) == 2


def test_order_is_positions_then_watch_then_candidates(tmp_path):
    rig = Rig(tmp_path)
    for symbol in ("POS", "WAT", "CAN"):
        rig.symbol(symbol)
    trade = rig.engine.open_trade("POS", D(1), D(10), D(9), D(1))
    rig.broker.fill(rig.engine.orders(trade)[0].client_order_id, D(1), D(10))
    for _ in range(3):
        rig.engine.step()
    rig.evaluator.watch.add("WAT")
    rig.evaluator.tick(Market(["CAN", "WAT"]))
    seen = rig.strategy.seen
    assert [c.symbol for c in seen] == ["POS", "WAT", "CAN"]
    assert seen[0].position is not None and seen[0].position.quantity == D(1)


def test_watch_set_follows_the_verdicts(tmp_path):
    rig = Rig(tmp_path)
    rig.symbol("ABC")
    rig.strategy.verdicts["ABC"] = Verdict.WATCH
    rig.evaluator.tick(Market(["ABC"]))
    assert rig.evaluator.watch == {"ABC"}
    rig.strategy.verdicts["ABC"] = Verdict.IGNORE
    rig.now += timedelta(minutes=1)
    rig.evaluator.tick(Market([]))  # still evaluated: it is watched
    assert rig.evaluator.watch == set()


@pytest.mark.skipif(not GATE_OPEN, reason="the configured trading gate is closed")
def test_enter_goes_through_the_desk_and_every_decision_is_recorded(tmp_path):
    rig = Rig(tmp_path)
    rig.symbol("ABC")
    rig.symbol("XYZ")
    rig.strategy.verdicts["ABC"] = Verdict.ENTER
    rig.evaluator.tick(Market(["XYZ", "ABC"]))  # the ENTER comes last: see the next test
    (trade,) = rig.engine.trades()
    assert trade.symbol == "ABC"
    rig.evaluator.desk.log.close()
    records = load_records([rig.dir / MONDAY.isoformat() / "decisions.jsonl"])
    assert [(r.symbol, r.admission) for r in records] == [("XYZ", "not_applicable"),
                                                          ("ABC", "taken")]


@pytest.mark.skipif(not GATE_OPEN, reason="the configured trading gate is closed")
def test_an_entry_sent_drops_the_rest_of_the_minute_so_its_fill_is_seen_first(tmp_path):
    rig = Rig(tmp_path)
    rig.symbol("ABC")
    rig.symbol("XYZ")
    rig.strategy.verdicts["ABC"] = Verdict.ENTER
    rig.evaluator.tick(Market(["ABC", "XYZ"]))
    assert [c.symbol for c in rig.strategy.seen] == ["ABC"]  # XYZ waits: see below
    (stopped,) = rig.store.journal(EVALUATION_STOPPED)
    assert stopped.body["stage"] == "protect-first" and stopped.body["symbol"] == "ABC"
    assert stopped.body["cause"].endswith("entry working")
    assert stopped.body["remaining"] == ["XYZ"]


BREAKOUT = ("ABC", "DEF", "GHI")


def breakout(tmp_path: Path) -> Rig:
    """Three symbols say ENTER in the 09:34 minute; ABC is taken, DEF and GHI put aside."""
    rig = Rig(tmp_path)
    for symbol in BREAKOUT:
        rig.symbol(symbol)
        rig.strategy.verdicts[symbol] = Verdict.ENTER
    rig.evaluator.tick(Market(list(BREAKOUT)))
    assert [c.symbol for c in rig.strategy.seen] == ["ABC"]
    return rig


def protect(rig: Rig) -> None:
    """ABC fills and its stop is verified: the service would run the strategy again."""
    (trade,) = rig.engine.trades()
    rig.broker.fill(rig.engine.orders(trade.trade_id)[0].client_order_id, D(10), D("10.05"))
    for _ in range(2):
        rig.engine.step()


def records(rig: Rig) -> list[tuple[str, str, str]]:
    rig.evaluator.desk.log.close()
    return [(r.symbol, r.bar_start.astimezone(NEW_YORK).strftime("%H:%M"), r.admission) for r in
            load_records([rig.dir / MONDAY.isoformat() / "decisions.jsonl"])]


def restarted(rig: Rig) -> Evaluator:
    """A new evaluator on the same database and decision folder (a bot restart)."""
    rig.evaluator.desk.log.close()
    desk = EntryDesk(rig.engine, CFG, calendar=CALENDAR, last_broker_read_at=lambda: rig.now,
                     log=DecisionLog(rig.dir))
    return Evaluator(rig.engine, CFG, rig.source, strategy=rig.strategy, desk=desk,
                     history=rig.evaluator.history, inbox=rig.inbox, calendar=CALENDAR,
                     now=lambda: rig.now)


@pytest.mark.skipif(not GATE_OPEN, reason="the configured trading gate is closed")
def test_the_rest_of_a_breakout_minute_is_recorded_once_protection_is_done(tmp_path):
    rig = breakout(tmp_path)
    protect(rig)
    rig.now += timedelta(seconds=20)  # 09:35:40: still the 09:34 decision minute
    rig.evaluator.tick(Market(list(BREAKOUT)))
    late = rig.strategy.seen[1:]
    assert [c.symbol for c in late] == ["DEF", "GHI"]
    assert all(c.bars[-1].start.strftime("%H:%M") == "09:34" for c in late)
    assert all(c.quote is not None and c.quote.provider_time == NOW for c in late)  # saved
    assert len(rig.engine.trades()) == 1  # record only: nothing sent
    rig.evaluator.tick(Market(list(BREAKOUT)))  # done: nothing twice
    assert len(rig.strategy.seen) == 3
    assert records(rig) == [("ABC", "09:34", "taken"), ("DEF", "09:34", "not_evaluated"),
                            ("GHI", "09:34", "not_evaluated")]
    (done,) = rig.store.journal(REMAINDER)
    assert done.body == {"symbols": ["DEF", "GHI"]}


class Sizing(Scripted):
    """Sizes an ENTER from the daily loss budget it is given: one share per 5 USD of room."""

    def evaluate(self, context: SymbolContext) -> Decision:
        decision = super().evaluate(context)
        if decision.verdict is not Verdict.ENTER or context.loss_budget_usd is None:
            return decision
        return replace(decision, quantity=context.loss_budget_usd // D(5))


@pytest.mark.skipif(not GATE_OPEN, reason="the configured trading gate is closed")
def test_a_remainder_is_sized_with_the_budget_of_its_own_minute(tmp_path, monkeypatch):
    # 50 USD of room in the breakout minute; the entry's reservation leaves 20 afterwards.
    monkeypatch.setattr(evaluation, "daily_loss_room",
                        lambda engine, config, now: D(20) if engine.trades() else D(50))
    rig = Rig(tmp_path)
    rig.strategy = rig.evaluator.strategy = Sizing()
    for symbol in BREAKOUT:
        rig.symbol(symbol)
        rig.strategy.verdicts[symbol] = Verdict.ENTER
    rig.evaluator.tick(Market(list(BREAKOUT)))
    (stopped,) = rig.store.journal(EVALUATION_STOPPED)
    assert stopped.body["loss_budget_usd"] == "50"
    protect(rig)
    rig.evaluator = restarted(rig)  # the budget comes back from the journal row too
    rig.evaluator.strategy = rig.strategy
    rig.now += timedelta(seconds=20)
    # After the restart the minute's positions' phase runs first (today's room), then the
    # remainder with its own minute's room.
    rig.evaluator.tick(Market(list(BREAKOUT)))
    rig.evaluator.tick(Market(list(BREAKOUT)))
    assert [(c.symbol, c.loss_budget_usd) for c in rig.strategy.seen] == [
        ("ABC", D(50)), ("ABC", D(20)), ("DEF", D(50)), ("GHI", D(50))]
    assert evaluation.daily_loss_room(rig.engine, CFG, rig.now) == D(20)  # not used late
    rig.evaluator.desk.log.close()
    late = load_records([rig.dir / MONDAY.isoformat() / "decisions.jsonl"])
    assert [(r.symbol, r.decision.quantity, r.admission) for r in late if r.symbol != "ABC"
            or r.admission == "taken"] == [
        ("ABC", D(10), "taken"), ("DEF", D(10), "not_evaluated"),
        ("GHI", D(10), "not_evaluated")]


@pytest.mark.skipif(not GATE_OPEN, reason="the configured trading gate is closed")
def test_a_remainder_freed_after_the_next_bar_still_uses_its_own_bar(tmp_path):
    rig = breakout(tmp_path)
    protect(rig)
    rig.now += timedelta(minutes=2)  # 09:37:20: later bars have completed meanwhile
    rig.evaluator.tick(Market(list(BREAKOUT)))  # the new minute's position first
    rig.evaluator.tick(Market(list(BREAKOUT)))  # then the remainder, on its own bar
    assert [(c.symbol, c.bars[-1].start.strftime("%H:%M")) for c in rig.strategy.seen[1:]] == [
        ("ABC", "09:35"), ("DEF", "09:34"), ("GHI", "09:34")]
    rig.evaluator.tick(Market(list(BREAKOUT)))  # then the current minute's candidates
    assert records(rig) == [
        ("ABC", "09:34", "taken"), ("ABC", "09:35", "refused"),
        ("DEF", "09:34", "not_evaluated"), ("GHI", "09:34", "not_evaluated"),
        ("DEF", "09:35", "refused"), ("GHI", "09:35", "refused")]


@pytest.mark.skipif(not GATE_OPEN, reason="the configured trading gate is closed")
def test_a_remainder_is_recorded_once_across_restarts(tmp_path):
    rig = breakout(tmp_path)
    protect(rig)
    rig.evaluator = restarted(rig)  # restart before the remainder ran: it is not lost
    rig.now += timedelta(seconds=20)
    rig.evaluator.tick(Market(list(BREAKOUT)))  # the restarted minute's position first
    rig.evaluator.tick(Market(list(BREAKOUT)))  # then the remainder
    rig.evaluator = restarted(rig)  # restart after: it is not run again
    rig.now += timedelta(minutes=1)
    rig.evaluator.tick(Market(list(BREAKOUT)))
    assert [r[:2] for r in records(rig)] == [
        ("ABC", "09:34"), ("ABC", "09:34"), ("DEF", "09:34"), ("GHI", "09:34"),
        ("ABC", "09:35"), ("DEF", "09:35"), ("GHI", "09:35")]


@pytest.mark.skipif(not GATE_OPEN, reason="the configured trading gate is closed")
def test_a_remainder_that_cannot_be_read_is_journaled_never_silent(tmp_path):
    rig = breakout(tmp_path)
    protect(rig)
    rig.source.delay_bars(D(15))
    rig.evaluator._kept.clear()  # as after a restart: nothing kept
    rig.now += timedelta(seconds=20)
    rig.evaluator.tick(Market(list(BREAKOUT)))
    row = rig.store.journal(EVALUATION_STOPPED)[-1]
    assert (row.body["stage"], row.body["symbols"]) == ("remainder-bars", ["DEF", "GHI"])
    assert [r[0] for r in records(rig)] == ["ABC"]


def test_a_strategy_exception_is_journaled_and_other_symbols_go_on(tmp_path):
    rig = Rig(tmp_path)
    rig.symbol("BAD")
    rig.symbol("ABC")
    rig.strategy.broken.add("BAD")
    rig.evaluator.tick(Market(["BAD", "ABC"]))
    (row,) = rig.store.journal(STRATEGY_ERROR)
    assert row.body["symbol"] == "BAD" and row.body["error"] == "ValueError"
    assert [f.context.symbol for f in rig.evaluator.contexts] == ["ABC"]


class RefusingHistory:
    def __init__(self, error: Exception) -> None:
        self.error = error
        self.calls = 0

    def prior_sessions(self, symbols, before, sessions):
        self.calls += 1
        if isinstance(self.error, HistoryUnavailable):
            return HistoryRead({}, {s: self.error for s in symbols}, None, 0)
        return HistoryRead({}, {}, self.error, 0)


def test_history_refusal_is_recorded_once_a_day_and_the_strategy_still_decides(tmp_path):
    history = RefusingHistory(HistoryUnavailable("ABC", HistoryCause.LOOKBACK,
                                                 "no sessions in range"))
    rig = Rig(tmp_path, history=history)
    rig.symbol("ABC")
    rig.evaluator.tick(Market(["ABC"]))
    rig.now += timedelta(minutes=1)
    rig.evaluator.tick(Market(["ABC"]))
    assert len(rig.store.journal(HISTORY_REFUSED)) == 1
    assert [len(c.prior_sessions) for c in rig.strategy.seen] == [0, 0]


def test_histories_read_back_from_disk_are_journaled_once_per_minute(tmp_path):
    """A memory cache smaller than what a minute asks reads files every minute: the minute's
    count is journaled once the next minute is evaluated."""
    settings = replace(HistorySettings.from_config(CFG), memory_symbols=1)
    rig = Rig(tmp_path)
    rig.evaluator.history = HistoryReader(rig.source, CALENDAR, settings, tmp_path / "history")
    for symbol in ("ABC", "XYZ"):
        rig.symbol(symbol)
    rig.evaluator.tick(Market(["ABC", "XYZ"]))  # both fetched; XYZ pushes ABC out
    rig.now += timedelta(minutes=1)
    rig.evaluator.tick(Market(["ABC", "XYZ"]))  # each read back, pushing the other out
    assert rig.store.journal(HISTORY_RELOADED) == []  # its minute is not over yet
    rig.now += timedelta(minutes=1)
    rig.evaluator.tick(Market(["ABC", "XYZ"]))
    (row,) = rig.store.journal(HISTORY_RELOADED)
    minute = NOW.replace(second=0, microsecond=0)  # the bar of the second tick
    assert row.body == {"bar_start": minute.isoformat(), "reloads": 2}


def test_a_failed_history_read_or_delayed_data_stops_the_minute(tmp_path):
    rig = Rig(tmp_path, history=RefusingHistory(MarketDataError("history")))
    rig.symbol("ABC")
    rig.evaluator.tick(Market(["ABC"]))
    assert rig.strategy.seen == []
    (row,) = rig.store.journal(EVALUATION_STOPPED)
    assert row.body["stage"] == "history"
    rig.source.delay_bars(D(15))
    rig.now += timedelta(minutes=1)
    rig.evaluator.tick(Market(["ABC"]))
    assert rig.store.journal(EVALUATION_STOPPED)[-1].body == {
        "bar_start": "2026-11-16T09:35:00-05:00", "stage": "bars", "error": "DelayedData"}


@pytest.mark.parametrize("error", [BarsRefused("bars_backfill_failed", "ABC: http 500"),
                                   MarketDataError("http 500")])
def test_a_failed_history_read_stops_the_minute_and_is_retried(tmp_path, error):
    rig = Rig(tmp_path)
    rig.symbol("ABC")
    healthy = rig.source.bars_before

    def broken(symbols, end, count):
        raise error

    rig.source.bars_before = broken  # type: ignore[method-assign]
    rig.evaluator.tick(Market(["ABC"]))  # never raises into the service loop
    (row,) = rig.store.journal(EVALUATION_STOPPED)
    assert row.body["stage"] == "history" and row.body["error"] == type(error).__name__
    rig.source.bars_before = healthy  # type: ignore[method-assign]
    rig.now += timedelta(minutes=1)
    rig.evaluator.tick(Market(["ABC"]))
    assert [c.symbol for c in rig.strategy.seen] == ["ABC"]


def test_one_symbols_refused_bars_read_never_stops_the_minute(tmp_path):
    """The source refuses one symbol's own history answer: that symbol is decided without
    prior sessions (its refusal journaled once), every other symbol of the minute is decided
    with its history, and the next minute asks the refused symbol again."""
    rig = Rig(tmp_path)
    rig.evaluator.history = HistoryReader(rig.source, CALENDAR,
                                          HistorySettings.from_config(CFG), tmp_path / "history")
    symbols = [f"S{i:02d}" for i in range(25)]
    for symbol in symbols:
        rig.symbol(symbol)
    healthy = rig.source.bars_before
    asked: list[list[str]] = []

    def one_refused(names, end, count):
        asked.append(list(names))
        rows = healthy([s for s in names if s != "S03"], end, count)
        if "S03" not in names:
            return rows
        raise SymbolReadsRefused(rows, {"S03": "bars_backfill_failed: S03: http_failed"})

    rig.source.bars_before = one_refused  # type: ignore[method-assign]
    rig.evaluator.tick(Market(symbols))
    assert rig.store.journal(EVALUATION_STOPPED) == []
    assert [c.symbol for c in rig.strategy.seen] == symbols
    seen = {c.symbol: len(c.prior_sessions) for c in rig.strategy.seen}
    assert seen["S03"] == 0 and all(n > 0 for s, n in seen.items() if s != "S03")
    (refused,) = rig.store.journal(HISTORY_REFUSED)
    assert refused.body["symbol"] == "S03" and refused.body["cause"] == "BARS_REFUSED"
    rig.source.bars_before = healthy  # type: ignore[method-assign]
    rig.strategy.seen.clear()
    rig.now += timedelta(minutes=1)
    rig.evaluator.tick(Market(symbols))
    assert [c.symbol for c in rig.strategy.seen] == symbols
    assert all(len(c.prior_sessions) > 0 for c in rig.strategy.seen)  # S03 asked again
    assert len(rig.store.journal(HISTORY_REFUSED)) == 1


def test_a_lasting_refusal_after_a_refused_read_still_gets_its_row(tmp_path):
    """BARS_REFUSED on one minute, a refusal kept all day on the next: two rows; the
    lasting one is then not written again."""
    answers = [HistoryUnavailable("ABC", HistoryCause.BARS_REFUSED, "http_status: 429"),
               HistoryUnavailable("ABC", HistoryCause.BARS_REFUSED, "http_status: 429"),
               HistoryUnavailable("ABC", HistoryCause.EMPTY_SESSION, "no bars on 2026-11-13"),
               HistoryUnavailable("ABC", HistoryCause.EMPTY_SESSION, "no bars on 2026-11-13")]

    class Changing:
        def prior_sessions(self, symbols, before, sessions):
            return HistoryRead({}, {s: answers.pop(0) for s in symbols}, None, 1)

    rig = Rig(tmp_path, history=Changing())
    rig.symbol("ABC")
    for _ in range(4):
        rig.evaluator.tick(Market(["ABC"]))
        rig.now += timedelta(minutes=1)
    assert [r.body["cause"] for r in rig.store.journal(HISTORY_REFUSED)] == [
        "BARS_REFUSED", "EMPTY_SESSION"]
    assert len(rig.strategy.seen) == 4 and rig.store.journal(EVALUATION_STOPPED) == []


def test_preload_keeps_a_symbol_whose_read_was_refused_queued_and_pauses(tmp_path):
    rig = Rig(tmp_path)
    for symbol in ("AAA", "BBB"):
        rig.source.add_bars(prior_bars(symbol))
    screener(rig, ["AAA", "BBB"])
    healthy = rig.source.bars_before
    refusing = [True]

    def one_refused(names, end, count):
        if not refusing[0] or "BBB" not in names:
            return healthy(names, end, count)
        rows = healthy([s for s in names if s != "BBB"], end, count)
        raise SymbolReadsRefused(rows, {"BBB": "bars_backfill_failed: BBB: http_status 429"})

    rig.source.bars_before = one_refused  # type: ignore[method-assign]
    market = Market([], recorder=ScreenerRecorder(CFG, rig.source, None))
    rig.now = datetime(2026, 11, 16, 9, 10, tzinfo=NEW_YORK)
    rig.evaluator.tick(market)  # screeners
    rig.now += timedelta(seconds=1)
    rig.evaluator.tick(market)  # AAA loaded, BBB refused this read: kept queued, a pause
    rig.now += timedelta(seconds=1)
    rig.evaluator.tick(market)
    assert [r.body for r in rig.store.journal(PRELOAD)] == [
        {"symbols": 2, "loaded": 1, "refused": 0, "requests": 1, "queued": 1, "retry": 1}]
    refusing[0] = False
    rig.now += timedelta(seconds=float(CFG.market_data.history_preload_retry_seconds))
    rig.evaluator.tick(market)  # the recorder's next round takes this pass
    rig.evaluator.tick(market)
    assert rig.store.journal(PRELOAD)[-1].body == {
        "symbols": 1, "loaded": 1, "refused": 0, "requests": 1, "queued": 0}


def test_preload_settles_a_cache_refusal_without_a_pause(tmp_path):
    """An unreadable cache file is refused as CACHE on every ask (never fetched over): the
    preload counts it refused, drops it from the queue and does not pause."""
    rig = Rig(tmp_path)
    rig.source.add_bars(prior_bars("AAA"))
    screener(rig, ["AAA"])
    reader = HistoryReader(rig.source, CALENDAR, HistorySettings.from_config(CFG),
                           tmp_path / "history")
    rig.evaluator.history = rig.evaluator.preload.history = reader
    bad = reader._path(MONDAY, "AAA", CFG.market_data.history_sessions)  # noqa: SLF001
    assert bad is not None
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("not a bar\n")
    market = Market([], recorder=ScreenerRecorder(CFG, rig.source, None))
    rig.now = datetime(2026, 11, 16, 9, 10, tzinfo=NEW_YORK)
    rig.evaluator.tick(market)  # screeners
    rig.now += timedelta(seconds=1)
    rig.evaluator.tick(market)
    rig.now += timedelta(seconds=1)
    rig.evaluator.tick(market)
    assert [r.body for r in rig.store.journal(PRELOAD)] == [
        {"symbols": 1, "loaded": 0, "refused": 1, "requests": 0, "queued": 0}]
    assert rig.evaluator.preload._paused_until is None  # noqa: SLF001


@pytest.mark.parametrize(("room", "budget"), [
    (None, None),                                  # money unknown: admission refuses it
    (CFG.risk.min_daily_room_usd - D("0.01"), None),  # below the minimum: admission refuses
    (CFG.risk.min_daily_room_usd, CFG.risk.min_daily_room_usd),
    (D(120), D(120)),
])
def test_the_strategy_sizes_into_the_daily_room_only_above_the_minimum(tmp_path, monkeypatch,
                                                                       room, budget):
    monkeypatch.setattr(evaluation, "daily_loss_room", lambda engine, config, now: room)
    rig = Rig(tmp_path)
    rig.symbol("ABC")
    rig.evaluator.tick(Market(["ABC"]))
    (context,) = rig.strategy.seen
    assert context.loss_budget_usd == budget


def test_a_tightened_loss_per_trade_and_position_cap_size_the_next_evaluation(tmp_path):
    rig = Rig(tmp_path)
    rig.symbol("ABC")
    tighter = replace(CFG.risk, planned_loss_usd=D(20), position_notional_cap_usd=D(400))
    rig.evaluator.desk.adopt(tighter, None)
    rig.evaluator.tick(Market(["ABC"]))
    (context,) = rig.strategy.seen
    # Sized on the values admission checks, so a tightening makes entries smaller, not refused.
    assert (context.sizing.planned_loss_usd, context.sizing.notional_cap_usd) == (D(20), D(400))
    assert rig.evaluator.desk.limits.planned_loss_usd == D(20)
    # An observer keeps the limits its recorded settings version names: the started ones.
    (feed,) = rig.evaluator.contexts
    assert feed.context.sizing == SizingLimits.of(CFG.risk)
    assert replace(feed.context, sizing=context.sizing) == context


def _reads_take(rig: Rig, delay: timedelta, quote_on_the_way: bool) -> None:
    """Make the bar read last `delay`, optionally with an L1 quote arriving during it."""
    read = rig.source.session_bars

    def slow(symbols, start, until, since):
        rig.now += delay
        if quote_on_the_way:
            rig.inbox.on_quote(Quote("ABC", D("10.04"), D("10.05"), D(100), D(100),
                                     rig.now, rig.now))
        return read(symbols, start, until, since)

    rig.source.session_bars = slow
    rig.evaluator.desk.last_broker_read_at = lambda: rig.now


def test_a_quote_received_during_the_bar_read_is_admitted(tmp_path):
    rig = Rig(tmp_path)
    rig.symbol("ABC")
    rig.strategy.verdicts["ABC"] = Verdict.ENTER
    _reads_take(rig, timedelta(milliseconds=300), quote_on_the_way=True)
    rig.evaluator.tick(Market(["ABC"]))
    (record,) = load_records(list(rig.dir.rglob("*.jsonl")))
    assert record.refusal_cause is None and record.admission is RecordAdmission.TAKEN
    assert record.time == rig.now


def test_a_slow_bar_read_cannot_hide_the_age_of_the_quote(tmp_path):
    rig = Rig(tmp_path)
    rig.symbol("ABC")  # its quote is received before the read starts
    rig.strategy.verdicts["ABC"] = Verdict.ENTER
    slow = timedelta(seconds=float(CFG.risk.max_quote_age_seconds) + 1)
    _reads_take(rig, slow, quote_on_the_way=False)
    rig.evaluator.tick(Market(["ABC"]))
    (record,) = load_records(list(rig.dir.rglob("*.jsonl")))
    assert record.admission is RecordAdmission.REFUSED
    assert record.refusal_cause.startswith(AdmissionCause.QUOTE_STALE)
    assert rig.broker.sent == []


# --- one bars read shared with discovery, history in batches, pre-open preload ---------------


def bars_calls(rig: Rig, method: str = "bars") -> list[tuple[str, ...]]:
    return [args for name, args in rig.source.calls if name == method]


def test_history_for_new_symbols_goes_twenty_per_request(tmp_path):
    rig = Rig(tmp_path)
    symbols = [f"S{i:02d}" for i in range(45)]
    for symbol in symbols:
        rig.symbol(symbol)
    rig.evaluator.watch = {"S44"}
    rig.evaluator.tick(Market(symbols))
    history = bars_calls(rig, "bars_before")
    # The WATCH symbol first, on its own; then the candidates `symbols_per_pass` (20) at a
    # time in discovery order, one history read per group.
    assert [len(c) for c in history] == [1, 20, 20, 4]
    assert history[0] == ("S44",) and history[1][0] == "S00"
    assert bars_calls(rig)[0] == ("S44",)
    assert len(rig.strategy.seen) == 45 and rig.store.journal(EVALUATION_STOPPED) == []
    rig.now += timedelta(minutes=1)
    rig.evaluator.tick(Market(symbols))
    assert len(bars_calls(rig, "bars_before")) == 4  # the next minute: history from memory


class Ticking(Scripted):
    """Each evaluation takes `cost` seconds of the rig's monotonic clock."""

    def __init__(self, clock: list[float], cost: float) -> None:
        super().__init__()
        self.clock, self.cost = clock, cost

    def evaluate(self, context: SymbolContext) -> Decision:
        self.clock[0] += self.cost
        return super().evaluate(context)


def sliced(rig: Rig, cost: float) -> list[float]:
    """The rig's evaluator timed by a clock each evaluation moves by `cost` seconds (a hair
    more, so a whole group reaches the slice's end whatever the float sums)."""
    clock = [0.0]
    rig.strategy = Ticking(clock, cost * (1 + 1e-9))
    rig.evaluator.strategy = rig.strategy
    rig.evaluator.monotonic = lambda: clock[0]
    return clock


def test_candidates_go_in_slices_over_the_passes_of_their_minute(tmp_path):
    rig = Rig(tmp_path)
    symbols = [f"S{i:02d}" for i in range(45)]
    for symbol in symbols:
        rig.symbol(symbol)
    # One group (symbols_per_pass, 20) fills the 2 s slice: each pass starts one group.
    sliced(rig, float(CFG.runtime.evaluation_slice_seconds) / CFG.market_data.symbols_per_pass)
    rig.evaluator.watch = {"S44"}
    market = Market(symbols)
    rig.evaluator.tick(market)
    assert [c.symbol for c in rig.strategy.seen] == ["S44", *symbols[:20]]
    rig.now += timedelta(seconds=3)  # the next pass, same minute
    rig.evaluator.tick(market)
    assert len(rig.strategy.seen) == 41
    rig.now += timedelta(seconds=3)
    rig.evaluator.tick(market)
    # Every candidate once, in order; the WATCH symbol only in its own phase.
    assert [c.symbol for c in rig.strategy.seen] == ["S44", *symbols[:44]]
    assert rig.store.journal(EVALUATION_STOPPED) == []
    rig.now += timedelta(seconds=3)
    rig.evaluator.tick(market)  # nothing left this minute
    assert len(rig.strategy.seen) == 45


def test_candidates_a_minute_has_no_time_for_are_late_never_on_the_next_bar(tmp_path):
    rig = Rig(tmp_path)
    symbols = [f"S{i:02d}" for i in range(45)]
    for symbol in symbols:
        rig.symbol(symbol)
    sliced(rig, float(CFG.runtime.evaluation_slice_seconds) / CFG.market_data.symbols_per_pass)
    market = Market(symbols)
    rig.evaluator.tick(market)
    assert len(rig.strategy.seen) == 20
    rig.now += timedelta(minutes=1)  # the next bar: its own list from the start
    rig.evaluator.tick(market)
    (late,) = rig.store.journal(EVALUATION_STOPPED)
    assert late.body["stage"] == "candidates-late" and late.body["left"] == 25
    assert [c.symbol for c in rig.strategy.seen[20:]] == symbols[:20]
    assert {c.bars[-1].start.minute for c in rig.strategy.seen[:20]} == {34}
    assert {c.bars[-1].start.minute for c in rig.strategy.seen[20:]} == {35}


FORTY_FIVE = [f"S{i:02d}" for i in range(45)]


def slicing(tmp_path: Path) -> Rig:
    """45 candidates, one group (symbols_per_pass, 20) per 2 s slice; the first pass is done."""
    rig = Rig(tmp_path)
    for symbol in FORTY_FIVE:
        rig.symbol(symbol)
    sliced(rig, float(CFG.runtime.evaluation_slice_seconds) / CFG.market_data.symbols_per_pass)
    rig.evaluator.tick(Market(FORTY_FIVE))
    assert len(rig.strategy.seen) == 20
    return rig


@pytest.mark.skipif(not GATE_OPEN, reason="the configured trading gate is closed")
def test_an_entry_in_a_later_slice_puts_aside_exactly_the_candidates_not_evaluated(tmp_path):
    rig = slicing(tmp_path)
    rig.strategy.verdicts["S20"] = Verdict.ENTER
    rig.now += timedelta(seconds=3)
    rig.evaluator.tick(Market(FORTY_FIVE))
    assert [c.symbol for c in rig.strategy.seen[20:]] == ["S20"]
    (aside,) = rig.store.journal(EVALUATION_STOPPED)
    assert (aside.body["stage"], aside.body["remaining"]) == ("protect-first", FORTY_FIVE[21:])
    protect(rig)
    # The remainder goes in slices too (S21..S40, then S41..S44); the candidates' own slices
    # never resume.
    for _ in range(3):
        rig.now += timedelta(seconds=3)
        rig.evaluator.tick(Market(FORTY_FIVE))
    assert [c.symbol for c in rig.strategy.seen] == FORTY_FIVE  # each once, none lost
    assert len(rig.engine.trades()) == 1
    assert [r.body["symbols"] for r in rig.store.journal(REMAINDER)] == [
        FORTY_FIVE[21:], FORTY_FIVE[41:]]
    stages = [(r.body["stage"], r.body.get("remaining")) for r in
              rig.store.journal(EVALUATION_STOPPED)]
    assert stages == [("protect-first", FORTY_FIVE[21:]), ("remainder-sliced", FORTY_FIVE[41:])]
    assert [r[0] for r in records(rig)] == FORTY_FIVE


@pytest.mark.skipif(not GATE_OPEN, reason="the configured trading gate is closed")
def test_a_sliced_remainder_left_at_a_restart_is_still_recorded_once(tmp_path):
    rig = slicing(tmp_path)
    rig.strategy.verdicts["S20"] = Verdict.ENTER
    rig.now += timedelta(seconds=3)
    rig.evaluator.tick(Market(FORTY_FIVE))
    protect(rig)
    rig.now += timedelta(seconds=3)
    rig.evaluator.tick(Market(FORTY_FIVE))  # the remainder's first slice: S21..S40
    clock = rig.evaluator.monotonic
    rig.evaluator = restarted(rig)
    rig.evaluator.monotonic = clock
    rig.evaluator._last_bar = NOW.replace(second=0) - timedelta(minutes=1)  # noqa: SLF001
    rig.now += timedelta(seconds=3)  # (its minute's positions' phase is done)
    rig.evaluator.tick(Market(FORTY_FIVE))  # S41..S44 from the saved row
    assert [r[0] for r in records(rig)] == FORTY_FIVE
    assert [r.body["symbols"] for r in rig.store.journal(REMAINDER)] == [
        FORTY_FIVE[21:], FORTY_FIVE[41:]]


def remainder_in_slices(tmp_path: Path) -> Rig:
    """S20 is entered on the second pass; its remainder (S21..S44) has done one slice."""
    rig = slicing(tmp_path)
    rig.strategy.verdicts["S20"] = Verdict.ENTER
    rig.now += timedelta(seconds=3)
    rig.evaluator.tick(Market(FORTY_FIVE))
    protect(rig)
    rig.now += timedelta(seconds=3)
    rig.evaluator.tick(Market(FORTY_FIVE))
    assert [c.symbol for c in rig.strategy.seen[21:]] == FORTY_FIVE[21:41]
    return rig


@pytest.mark.skipif(not GATE_OPEN, reason="the configured trading gate is closed")
def test_a_new_minutes_position_goes_before_a_remainder_still_in_slices(tmp_path):
    rig = remainder_in_slices(tmp_path)
    rig.now += timedelta(minutes=1)  # 09:36:26: the 09:35 minute is due
    market = Market(FORTY_FIVE)
    rig.evaluator.tick(market)
    assert market.discovered == 1  # the minute's first pass starts its discovery
    (position,) = rig.strategy.seen[41:]
    assert position.symbol == "S20" and position.position is not None
    assert position.bars[-1].start.astimezone(NEW_YORK).strftime("%H:%M") == "09:35"
    rig.evaluator.tick(market)  # the remainder's last slice, on its own bar
    assert [c.symbol for c in rig.strategy.seen[42:]] == FORTY_FIVE[41:]
    assert {c.bars[-1].start.astimezone(NEW_YORK).strftime("%H:%M")
            for c in rig.strategy.seen[42:]} == {"09:34"}
    market.symbols = list(reversed(FORTY_FIVE))  # the list that minute's discovery found
    rig.evaluator.tick(market)  # then the 09:35 candidates, in slices
    assert [c.symbol for c in rig.strategy.seen[46:]] == [
        s for s in reversed(FORTY_FIVE) if s != "S20"][:20]
    taken = [r for r in records(rig) if r[1] == "09:34"]
    assert [r[0] for r in taken] == FORTY_FIVE  # each once
    assert [r.body["symbols"] for r in rig.store.journal(REMAINDER)] == [
        FORTY_FIVE[21:], FORTY_FIVE[41:]]


@pytest.mark.skipif(not GATE_OPEN, reason="the configured trading gate is closed")
def test_a_new_put_aside_supersedes_a_remainder_still_in_slices_journaled(tmp_path,
                                                                       monkeypatch):
    rig = remainder_in_slices(tmp_path)
    # The new minute's first decision (the position's) leaves an order working.
    rig.now += timedelta(minutes=1)
    calls = iter(["entry working"])
    monkeypatch.setattr(evaluation, "busy", lambda engine: next(calls, None))
    rig.evaluator.tick(Market(FORTY_FIVE))
    rows = [r for r in rig.store.journal(EVALUATION_STOPPED)]
    assert [r.body["stage"] for r in rows] == [
        "protect-first", "remainder-sliced", "protect-first", "remainder-superseded"]
    assert rows[-1].body["symbols"] == FORTY_FIVE[41:]
    assert rig.store.journal(REMAINDER, rows[1].key)  # answered: never taken up again
    rig.evaluator = restarted(rig)
    assert rig.evaluator._remainder is not None  # noqa: SLF001
    assert rig.evaluator._remainder[0] == rows[2].key  # noqa: SLF001


def test_a_failed_read_in_a_later_slice_stops_the_minute(tmp_path):
    rig = slicing(tmp_path)
    rig.source.delay_bars(D(15))
    rig.now += timedelta(seconds=3)
    rig.evaluator.tick(Market(FORTY_FIVE))
    (stop,) = rig.store.journal(EVALUATION_STOPPED)
    assert stop.body["stage"] == "bars"
    rig.now += timedelta(seconds=3)
    rig.evaluator.tick(Market(FORTY_FIVE))  # no later pass goes on with the list
    stages = [r.body["stage"] for r in rig.store.journal(EVALUATION_STOPPED)]
    assert stages == ["bars"] and len(rig.strategy.seen) == 20


def test_a_failed_history_read_evaluates_the_symbols_found_before_it_in_order(tmp_path):
    rig = Rig(tmp_path)
    symbols = [f"S{i:02d}" for i in range(25)]
    for symbol in symbols:
        rig.symbol(symbol)
    rig.source.fail_after("bars_before", 1)  # the first group of 20 only
    rig.evaluator.tick(Market(symbols))
    assert [c.symbol for c in rig.strategy.seen] == symbols[:20]
    (row,) = rig.store.journal(EVALUATION_STOPPED)
    assert row.body["stage"] == "history" and row.body["symbol"] == "S20"
    assert row.body["error"] == "MarketDataError"


PRE = datetime(2026, 11, 16, 8, 59, 59, tzinfo=NEW_YORK)  # one second before the window


def screener(rig: Rig, symbols: list[str], kind: ScreenerKind = ScreenerKind.GAINERS,
             security: str = "COMMON_STOCK") -> None:
    rig.source.set_screener(kind, [ScreenerRow(kind, n, f"id-{s}", s, "XNAS", "USD", security)
                                   for n, s in enumerate(symbols, start=1)])


def test_preload_loads_screener_history_before_the_open_in_bounded_batches(tmp_path):
    rig = Rig(tmp_path)
    symbols = [f"P{i:02d}" for i in range(25)]
    for symbol in symbols:
        rig.source.add_bars(prior_bars(symbol))
    screener(rig, symbols)
    screener(rig, ["ETF1"], ScreenerKind.TOP_ACTIVES, security="ETF")  # not in the universe
    market = Market([], recorder=ScreenerRecorder(CFG, rig.source, None))
    rig.now = PRE
    rig.evaluator.tick(market)
    # Before the window the recorder reads its pre-market round; nothing is queued.
    assert [n for n, _ in rig.source.calls] == ["screener"] * 3
    rig.now += timedelta(seconds=1)  # 09:00:00, the recorder's next round
    rig.evaluator.tick(market)
    assert [n for n, _ in rig.source.calls] == ["screener"] * 6  # this pass: screeners only
    for _ in range(3):
        rig.now += timedelta(seconds=1)
        rig.evaluator.tick(market)
    loads = bars_calls(rig, "bars_before")
    assert [len(c) for c in loads] == [20, 5]  # one batch per pass, then nothing left
    assert [r.body for r in rig.store.journal(PRELOAD)] == [
        {"symbols": 20, "loaded": 20, "refused": 0, "requests": 1, "queued": 5},
        {"symbols": 5, "loaded": 5, "refused": 0, "requests": 1, "queued": 0}]
    assert rig.strategy.seen == []  # nothing decides before the open
    rig.now = NOW  # 09:35:20: the strategy runs on the preloaded history
    for symbol in symbols[:2]:
        rig.source.add_bars(bars(symbol, OPEN, 6))
    rig.evaluator.tick(Market(symbols[:2]))
    assert len(bars_calls(rig, "bars_before")) == 2  # no new history request
    assert [len(c.prior_sessions) for c in rig.strategy.seen] == [5, 5]


def test_preload_pauses_after_a_refused_read_and_stops_at_the_open(tmp_path):
    rig = Rig(tmp_path)
    rig.source.add_bars(prior_bars("AAA"))
    screener(rig, ["AAA"])
    rig.source.fail_after("bars_before", 0)
    market = Market([], recorder=ScreenerRecorder(CFG, rig.source, None))
    rig.now = datetime(2026, 11, 16, 9, 10, tzinfo=NEW_YORK)
    rig.evaluator.tick(market)  # screeners
    rig.now += timedelta(seconds=1)
    rig.evaluator.tick(market)  # refused by the source: one row with the error, a pause
    rig.now += timedelta(seconds=1)
    rig.evaluator.tick(market)
    assert [r.body["error"] for r in rig.store.journal(PRELOAD)] == ["MarketDataError"]
    rig.source.fail_after("bars_before", 100)
    assert bars_calls(rig, "bars_before") == []
    rig.now += timedelta(seconds=float(CFG.market_data.history_preload_retry_seconds))
    rig.evaluator.tick(market)  # the recorder's next round takes this pass
    rig.evaluator.tick(market)
    assert bars_calls(rig, "bars_before") == [("AAA",)]
    assert rig.store.journal(PRELOAD)[-1].body["loaded"] == 1
    screener(rig, ["BBB"])
    rig.source.add_bars(prior_bars("BBB"))
    screens = [n for n, _ in rig.source.calls].count("screener")
    rig.now = OPEN  # the window ends at the open, whatever is queued
    rig.evaluator.tick(market)
    assert [n for n, _ in rig.source.calls].count("screener") == screens  # discovery's job now
    assert bars_calls(rig, "bars_before") == [("AAA",)]


def _held(rig: Rig, symbol: str) -> None:
    trade = rig.engine.open_trade(symbol, D(1), D(10), D(9), D(1))
    rig.broker.fill(rig.engine.orders(trade)[0].client_order_id, D(1), D(10))
    for _ in range(3):
        rig.engine.step()


@pytest.mark.parametrize("held", [True, False])
def test_a_held_position_is_decided_only_on_a_fresh_quote(tmp_path, held):
    """No admission checks an exit, so the strategy never decides a held position on an old
    quote; an entry keeps it and admission refuses it as stale."""
    rig = Rig(tmp_path)
    rig.symbol("ABC")  # its quote is received before the read starts
    if held:
        _held(rig, "ABC")
    _reads_take(rig, timedelta(seconds=float(CFG.risk.max_quote_age_seconds) + 1),
                quote_on_the_way=False)
    rig.evaluator.tick(Market([] if held else ["ABC"]))
    (context,) = rig.strategy.seen
    assert (context.position is not None) is held
    assert (context.quote is None) is held


def test_a_tightened_quote_age_leaves_the_exit_of_an_open_trade_as_it_was(tmp_path):
    rig = Rig(tmp_path)
    rig.symbol("ABC")
    _held(rig, "ABC")
    rig.evaluator.desk.adopt(replace(CFG.risk, max_quote_age_seconds=D(1)), None)
    _reads_take(rig, timedelta(seconds=2), quote_on_the_way=False)
    rig.evaluator.tick(Market([]))
    (context,) = rig.strategy.seen
    assert context.position is not None and context.quote is not None


def test_a_held_position_keeps_a_fresh_quote(tmp_path):
    rig = Rig(tmp_path)
    rig.symbol("ABC")
    _held(rig, "ABC")
    rig.evaluator.tick(Market([]))
    (context,) = rig.strategy.seen
    assert context.position is not None and context.quote is not None


def test_positions_and_watch_are_decided_before_discovery_runs(tmp_path):
    rig = Rig(tmp_path)
    for symbol in ("WAT", "CAN"):
        rig.symbol(symbol)
    rig.evaluator.watch = {"WAT"}
    seen_at_discovery: list[list[str]] = []
    market = Market(["CAN", "WAT"], on_discover=lambda: seen_at_discovery.append(
        [c.symbol for c in rig.strategy.seen]))
    rig.evaluator.tick(market)
    assert seen_at_discovery == [["WAT"]]  # WAT decided before discovery started
    assert [c.symbol for c in rig.strategy.seen] == ["WAT", "CAN"]  # WAT once
    rig.evaluator.tick(market)  # same minute: discovery may be asked (it gates itself)
    assert len(rig.strategy.seen) == 2 and market.discovered == 2


@pytest.mark.skipif(not GATE_OPEN, reason="the configured trading gate is closed")
def test_a_watch_entry_puts_the_candidates_aside_without_running_discovery(tmp_path):
    rig = Rig(tmp_path)
    for symbol in ("WAT", "CAN"):
        rig.symbol(symbol)
    rig.evaluator.watch = {"WAT"}
    rig.strategy.verdicts["WAT"] = Verdict.ENTER
    market = Market(["CAN"])
    rig.evaluator.tick(market)
    assert market.discovered == 0 and [c.symbol for c in rig.strategy.seen] == ["WAT"]
    (row,) = rig.store.journal(EVALUATION_STOPPED)
    assert row.body["stage"] == "protect-first" and row.body["remaining"] == ["CAN"]


class BreaksOn:
    """History that raises an unexpected error for one symbol (a bug, not a typed refusal)."""

    def __init__(self, inner: HistoryReader, symbol: str) -> None:
        self.inner, self.symbol = inner, symbol

    def prior_sessions(self, symbols, before, sessions):
        if self.symbol in symbols:
            raise KeyError("bug")
        return self.inner.prior_sessions(symbols, before, sessions)


def test_a_candidate_bug_never_skips_the_positions_minute(tmp_path):
    rig = Rig(tmp_path)
    rig.evaluator.history = BreaksOn(rig.evaluator.history, "CAN")
    for symbol in ("WAT", "CAN"):
        rig.symbol(symbol)
    rig.evaluator.watch = {"WAT"}
    rig.strategy.verdicts["WAT"] = Verdict.WATCH
    with pytest.raises(KeyError):  # the service journals it as evaluation-failed
        rig.evaluator.tick(Market(["CAN"]))
    assert [c.symbol for c in rig.strategy.seen] == ["WAT"]
    rig.evaluator.history = BreaksOn(rig.evaluator.history.inner, "WAT")
    rig.now += timedelta(minutes=1)
    with pytest.raises(KeyError):  # the positions' phase itself fails: retried next pass
        rig.evaluator.tick(Market(["CAN"]))
    rig.evaluator.history = rig.evaluator.history.inner
    rig.evaluator.tick(Market(["CAN"]))
    assert [c.symbol for c in rig.strategy.seen] == ["WAT", "WAT", "CAN"]


def _collared(rig: Rig, bar: str = "0", quote: str = "0") -> None:
    desk = rig.evaluator.desk
    desk.limits = replace(desk.limits, collar_bar_ratio=D(bar), collar_quote_ratio=D(quote))


@pytest.mark.skipif(not GATE_OPEN, reason="the configured trading gate is closed")
def test_the_collar_gets_the_decision_bar_and_the_quote_before_the_current_one(tmp_path):
    """SYNTHETIC bars (every close 10) and quotes: the decision bar is the 09:34 bar and the
    previous quote is the one the newest replaced in the stream inbox."""
    rig = Rig(tmp_path)
    rig.inbox.on_quote(Quote("ABC", D("9.00"), D("9.01"), D(100), D(100),
                             rig.now - timedelta(seconds=1), rig.now - timedelta(seconds=1)))
    rig.symbol("ABC")  # the current quote, ask 10.05
    rig.strategy.verdicts["ABC"] = Verdict.ENTER
    _collared(rig, bar="0.05", quote="0.05")  # limit 10.10: 0.01 from the bar, 0.1210 from 9.01
    rig.evaluator.tick(Market(["ABC"]))
    (record,) = load_records(list(rig.dir.rglob("*.jsonl")))
    assert record.admission is RecordAdmission.REFUSED
    assert record.refusal_cause == (
        f"{AdmissionCause.PRICE_COLLAR_BREACH}: limit 10.10 is 0.0100 from bar close 10 "
        "(max 0.05) and 0.1210 from previous ask 9.01 (max 0.05)")
    assert rig.broker.sent == []


@pytest.mark.skipif(not GATE_OPEN, reason="the configured trading gate is closed")
def test_the_collar_needs_a_previous_quote_and_passes_a_close_one(tmp_path):
    rig = Rig(tmp_path)
    rig.symbol("ABC")  # one quote only
    rig.strategy.verdicts["ABC"] = Verdict.ENTER
    _collared(rig, bar="0.05")
    rig.evaluator.tick(Market(["ABC"]))
    rig.now = NOW + timedelta(minutes=1)
    for seconds in (1, 0):  # a fresh previous quote, then the newest
        at = rig.now - timedelta(seconds=seconds)
        rig.inbox.on_quote(Quote("ABC", D("10.04"), D("10.06"), D(100), D(100), at, at))
    rig.source.add_bars(bars("ABC", OPEN + timedelta(minutes=6), 1))
    rig.evaluator.tick(Market(["ABC"]))
    first, second = load_records(list(rig.dir.rglob("*.jsonl")))
    assert first.refusal_cause == f"{AdmissionCause.PRICE_COLLAR_UNKNOWN}: no previous quote"
    assert second.admission is RecordAdmission.TAKEN, second.refusal_cause


@pytest.mark.skipif(not GATE_OPEN, reason="the configured trading gate is closed")
def test_with_the_collar_on_a_remainder_is_recorded_not_evaluated(tmp_path):
    """A remainder (the rest of a breakout minute put aside for protection) is never admitted:
    its ENTERs are recorded `not_evaluated`, never PRICE_COLLAR_UNKNOWN for want of a
    reference. SYNTHETIC bars and quotes."""
    rig = Rig(tmp_path)
    _collared(rig, bar="0.05", quote="0.05")
    for symbol in BREAKOUT:
        rig.inbox.on_quote(Quote(symbol, D("10.03"), D("10.04"), D(100), D(100),
                                 rig.now - timedelta(seconds=1), rig.now - timedelta(seconds=1)))
        rig.symbol(symbol)
        rig.strategy.verdicts[symbol] = Verdict.ENTER
    rig.evaluator.tick(Market(list(BREAKOUT)))
    protect(rig)
    rig.now += timedelta(seconds=20)
    rig.evaluator.tick(Market(list(BREAKOUT)))
    assert records(rig) == [("ABC", "09:34", "taken"), ("DEF", "09:34", "not_evaluated"),
                            ("GHI", "09:34", "not_evaluated")]


class Discovering(Market):
    """Discovery is in flight on the first pass, so the candidates wait for a later pass."""

    def __init__(self, symbols) -> None:
        super().__init__(symbols)
        self.passes = 0

    def discovering(self) -> bool:
        self.passes += 1
        return self.passes == 1


@pytest.mark.skipif(not GATE_OPEN, reason="the configured trading gate is closed")
def test_candidates_evaluated_on_a_later_pass_get_the_collar_references(tmp_path):
    """Candidates that wait for discovery are evaluated later in their minute with the
    inbox's newest quote and the one it replaced, so the collar sees real references.
    SYNTHETIC bars and quotes."""
    rig = Rig(tmp_path)
    rig.inbox.on_quote(Quote("ABC", D("10.03"), D("10.04"), D(100), D(100),
                             rig.now - timedelta(seconds=1), rig.now - timedelta(seconds=1)))
    rig.symbol("ABC")
    rig.strategy.verdicts["ABC"] = Verdict.ENTER
    _collared(rig, bar="0.05", quote="0.05")
    market = Discovering(["ABC"])
    rig.evaluator.tick(market)
    assert rig.strategy.seen == []
    rig.now += timedelta(seconds=10)
    for seconds in (1, 0):  # a fresh previous quote, then the newest
        at = rig.now - timedelta(seconds=seconds)
        rig.inbox.on_quote(Quote("ABC", D("10.04"), D("10.06"), D(100), D(100), at, at))
    rig.evaluator.tick(market)
    (record,) = load_records(list(rig.dir.rglob("*.jsonl")))
    assert record.admission is RecordAdmission.TAKEN, record.refusal_cause


@pytest.mark.skipif(not GATE_OPEN, reason="the configured trading gate is closed")
def test_a_stale_previous_quote_is_no_collar_reference(tmp_path):
    """The quote the newest replaced is older than [risk] max_quote_age_seconds: refused as
    PRICE_COLLAR_UNKNOWN, nothing sent. SYNTHETIC bars and quotes."""
    rig = Rig(tmp_path)
    stale = rig.now - timedelta(seconds=float(CFG.risk.max_quote_age_seconds) + 1)
    rig.inbox.on_quote(Quote("ABC", D("10.03"), D("10.04"), D(100), D(100), stale, stale))
    rig.symbol("ABC")  # the newest quote, at now
    rig.strategy.verdicts["ABC"] = Verdict.ENTER
    _collared(rig, quote="0.05")
    rig.evaluator.tick(Market(["ABC"]))
    (record,) = load_records(list(rig.dir.rglob("*.jsonl")))
    assert record.refusal_cause == (f"{AdmissionCause.PRICE_COLLAR_UNKNOWN}: previous quote "
                                    "6.0 s old > 5 s (regular)")
    assert rig.broker.sent == []


def test_a_strategy_sees_the_entry_stop_of_a_trailed_position(tmp_path):
    from tickr.engine.core import STOP_TRAILED

    rig = Rig(tmp_path)
    rig.symbol("POS")
    trade = rig.engine.open_trade("POS", D(1), D(10), D(9), D(1))
    rig.broker.fill(rig.engine.orders(trade)[0].client_order_id, D(1), D(10))
    for _ in range(3):
        rig.engine.step()
    with rig.store.transaction():  # as Engine._trail raises it
        rig.store.execute("UPDATE trades SET stop_price = ? WHERE trade_id = ?", ("9.50", trade))
        rig.store.append(STOP_TRAILED, {"from": D(9), "to": D("9.50"), "bid": D("10.50"),
                                        "distance": D(1)}, key=trade, run_id="eval0001")
    rig.evaluator.tick(Market([]))
    (seen,) = rig.strategy.seen
    assert rig.engine.trade(trade).stop_price == D("9.50")
    assert seen.position is not None and seen.position.stop == D(9)


def test_in_the_pre_market_the_listed_strategy_decides_on_that_session_s_bars(tmp_path):
    from dataclasses import replace as dc_replace

    rig = Rig(tmp_path)
    pre_open = datetime(2026, 11, 16, 4, 0, tzinfo=NEW_YORK)
    rig.now = datetime(2026, 11, 16, 4, 5, 20, tzinfo=NEW_YORK)
    rig.evaluator.config = dc_replace(CFG, session=dc_replace(CFG.session, premarket_enabled=True))
    starts: list[datetime] = []
    read = rig.source.session_bars

    def bars_of(symbols, start, until, since):
        starts.append(start)
        return read(symbols, start, until, since)

    rig.source.session_bars = bars_of
    rig.source.add_bars(prior_bars("ABC"))
    rig.source.add_bars(bars("ABC", pre_open, 6))  # 04:00-04:04 completed, 04:05 forming
    rig.inbox.on_quote(Quote("ABC", D("10.04"), D("10.05"), D(100), D(100), rig.now, rig.now))
    rig.evaluator.tick(Market(["ABC"]))
    (context,) = rig.strategy.seen
    assert context.extended and starts == [pre_open]
    today = [b for b in context.bars if b.start.date() == MONDAY]
    assert [b.start.minute for b in today] == [0, 1, 2, 3, 4]


def test_outside_every_deciding_session_nothing_is_evaluated(tmp_path):
    rig = Rig(tmp_path)  # the platform tests' config: the extended windows off
    rig.symbol("ABC")
    rig.now = datetime(2026, 11, 16, 17, 0, 20, tzinfo=NEW_YORK)
    rig.evaluator.tick(Market(["ABC"]))
    assert rig.strategy.seen == []


def test_a_remainder_of_a_bar_in_no_deciding_session_is_journaled_not_evaluated(tmp_path):
    rig = Rig(tmp_path)  # the extended windows off: 17:00 is in no deciding session
    bar_start = datetime(2026, 11, 16, 17, 0, tzinfo=NEW_YORK)
    rig.evaluator._remainder = (bar_start.isoformat(), bar_start, {"ABC": None},  # noqa: SLF001
                               None)
    rig.evaluator._finish_remainder(bar_start + timedelta(minutes=1))  # noqa: SLF001
    row = rig.store.journal(EVALUATION_STOPPED)[-1]
    assert (row.body["stage"], row.body["symbols"], row.body["error"]) == (
        "remainder", ["ABC"], "no-session")
    assert rig.strategy.seen == [] and len(rig.store.journal(REMAINDER)) == 1


def test_in_a_deciding_pre_market_the_recorder_and_the_preload_still_run(tmp_path):
    from dataclasses import replace as dc_replace

    rig = Rig(tmp_path)
    rig.now = datetime(2026, 11, 16, 9, 10, 20, tzinfo=NEW_YORK)
    rig.evaluator.config = dc_replace(CFG, session=dc_replace(CFG.session, premarket_enabled=True))
    recorded, preloaded = [], []

    class Recorder:
        def tick(self, day, now):
            recorded.append(now)
            return []

    rig.evaluator.preload.tick = lambda day, now, rows: preloaded.append(rows)
    rig.evaluator.tick(Market([], recorder=Recorder()))
    assert recorded == [rig.now] and preloaded == [[]]


def test_a_series_reading_strategy_gets_a_running_series_of_exactly_its_bars(tmp_path):
    """The series is kept between minutes and appended (the same object), and always equals one
    built from the history and the session's bars; a replaced bar rebuilds it from the base."""
    from tickr.strategy.series import SeriesNeeds, SymbolSeries

    needs = SeriesNeeds((2, 4), (3,), 3, 2, 5)
    rig = Rig(tmp_path)
    rig.strategy.series_needs = needs
    rig.evaluator._needs = needs
    rig.symbol("ABC")

    def check(context: SymbolContext) -> SymbolSeries:
        series = context.series
        assert series is not None and context.bars == series.tail()
        held = sorted((b for b in rig.source._bars["ABC"] if b.start <= series.last.start
                       and (b.start.date() != MONDAY or b.start >= OPEN)),  # session only
                      key=lambda b: b.start)
        days = sorted({b.start.date() for b in held} - {MONDAY})
        prior = tuple(tuple(b for b in held if b.start.date() == d) for d in days)
        built = SymbolSeries.of("ABC", held, prior, needs)
        assert (series.count, series.ema(2), series.ema(4), series.atr(3), series.vwap(),
                series.tail(), series.session_tail(), series.relative_volume(5)) == (
            built.count, built.ema(2), built.ema(4), built.atr(3), built.vwap(),
            built.tail(), built.session_tail(), built.relative_volume(5))
        return series

    rig.evaluator.tick(Market(["ABC"]))
    first = check(rig.strategy.seen[-1])
    rig.source.add_bars([Bar("ABC", OPEN + timedelta(minutes=6), D(11), D("11.5"), D("10.5"),
                             D(11), D(5000))])
    rig.now = NOW + timedelta(minutes=1)
    rig.evaluator.tick(Market(["ABC"]))
    second = check(rig.strategy.seen[-1])
    assert second is first
    held = rig.source._bars["ABC"]
    held[-3] = replace(held[-3], close=D("10.2"))  # a repair replaced a completed bar
    rig.now = NOW + timedelta(minutes=2)
    rig.evaluator.tick(Market(["ABC"]))
    check(rig.strategy.seen[-1])


def test_a_series_reading_strategy_reads_a_symbol_s_history_once_a_session(tmp_path):
    """The series carries the history: a later minute reads only the session's new bars, even
    when the reader no longer holds the history in memory."""
    from tickr.strategy.series import SeriesNeeds

    needs = SeriesNeeds((2,), (3,), 3, 2, 5)
    rig = Rig(tmp_path)
    rig.strategy.series_needs = needs
    rig.evaluator._needs = needs
    rig.symbol("ABC")
    rig.evaluator.tick(Market(["ABC"]))
    reads = len(bars_calls(rig, "bars_before"))
    rig.evaluator.history._memory.clear()  # pushed out of the reader's memory
    rig.now = NOW + timedelta(minutes=1)
    rig.evaluator.tick(Market(["ABC"]))
    assert len(rig.strategy.seen) == 2 and len(bars_calls(rig, "bars_before")) == reads


@pytest.mark.parametrize("series", [True, False])
def test_the_observers_get_the_new_bars_and_the_whole_history_on_ask(tmp_path, series):
    """A strategy's context may carry only its latest bars (its series carries the rest): the
    observers' feed gives the session's bars read new, and the history and session whole."""
    from tickr.strategy.series import SeriesNeeds

    rig = Rig(tmp_path)
    if series:
        needs = SeriesNeeds((2,), (3,), 3, 2, 5)
        rig.strategy.series_needs = needs
        rig.evaluator._needs = needs
    rig.symbol("ABC")
    rig.evaluator.tick(Market(["ABC"]))
    (first,) = rig.evaluator.contexts
    held = sorted(rig.source._bars["ABC"], key=lambda b: b.start)
    session = [b for b in held if OPEN <= b.start < NOW.replace(second=0)]
    history = [b for b in held if b.start.date() != MONDAY]
    assert (first.first, first.count, first.fresh) == (0, 5, tuple(session))
    bars_, prior, count = first.whole()
    assert bars_ == tuple(history + session) and count == 5 and len(prior) == 5
    rig.source.add_bars([Bar("ABC", OPEN + timedelta(minutes=6), D(11), D("11.5"), D("10.5"),
                             D(11), D(5000))])
    rig.now = NOW + timedelta(minutes=2)
    rig.evaluator.tick(Market(["ABC"]))
    (later,) = rig.evaluator.contexts
    assert (later.first, later.count) == (5, 7)
    assert [b.start.minute for b in later.fresh] == [35, 36]


def _series_rig(tmp_path, **kw) -> Rig:
    from tickr.strategy.series import SeriesNeeds

    needs = SeriesNeeds((2,), (3,), 3, 2, 5)
    rig = Rig(tmp_path, **kw)
    rig.strategy.series_needs = needs
    rig.evaluator._needs = needs
    return rig


def test_a_quiet_symbol_keeps_its_series_while_it_is_evaluated(tmp_path):
    """Kept by the minute it was evaluated in, not by its latest bar: a symbol with no new bar
    for minutes reads its history once and builds its base once."""
    rig = _series_rig(tmp_path)
    rig.symbol("ABC")  # its last bar is 09:35; nothing after
    for minute in range(5):
        rig.now = NOW + timedelta(minutes=minute)
        rig.evaluator.tick(Market(["ABC"]))
    assert len(rig.strategy.seen) == 5
    assert len(bars_calls(rig, "bars_before")) == 1
    assert len({id(c.series) for c in rig.strategy.seen}) == 1  # one series, never rebuilt


def test_a_cache_refusal_keeps_no_base_and_the_history_is_asked_again(tmp_path):
    """The reader does not remember a refusal of its own cache, so neither does the series:
    the next minute asks the history again and builds the base with it."""
    rig = _series_rig(tmp_path)
    rig.symbol("ABC")
    reader = rig.evaluator.history
    answers = [HistoryRead({}, {"ABC": HistoryUnavailable("ABC", HistoryCause.CACHE, "unreadable")},
                           None, 0)]

    def prior_sessions(symbols, before, sessions):
        return answers.pop() if answers else reader.prior_sessions(symbols, before, sessions)

    rig.evaluator.history = SimpleNamespace(prior_sessions=prior_sessions)
    rig.evaluator.tick(Market(["ABC"]))
    first = rig.strategy.seen[-1].series
    assert first.prior_count == 0 and first.count == 5  # the session alone this minute
    rig.now = NOW + timedelta(minutes=1)
    rig.evaluator.tick(Market(["ABC"]))
    later = rig.strategy.seen[-1].series
    assert later.prior_count == 5 and later.count == 15 + 6


def test_a_restart_mark_never_repeats_after_a_symbol_is_forgotten(tmp_path):
    rig = _series_rig(tmp_path)
    rig.symbol("ABC")
    rig.evaluator.tick(Market(["ABC"]))
    (first,) = rig.evaluator.contexts
    rig.evaluator._kept.clear()  # forgotten, as a symbol of an earlier day or without a base
    rig.now = NOW + timedelta(minutes=1)
    rig.evaluator.tick(Market(["ABC"]))
    (back,) = rig.evaluator.contexts
    assert back.first == 0 and back.restarts != first.restarts


def test_a_symbol_back_after_minutes_away_reads_on_from_its_series(tmp_path):
    """Away for minutes, a symbol keeps its base and its series: it comes back with only the
    bars it missed folded in, the same values as a series built afresh, no second history
    read, and the observers get those bars on from where they were."""
    rig = _series_rig(tmp_path)
    rig.symbol("ABC")
    rig.evaluator.tick(Market(["ABC"]))
    first = rig.evaluator.contexts[0]
    for minute in (1, 2, 3, 4):
        rig.now = NOW + timedelta(minutes=minute)
        rig.evaluator.tick(Market([]))
    kept = rig.evaluator._kept["ABC"]
    assert kept.base is not None and kept.series is not None and kept.fresh == ()
    rig.source.add_bars([Bar("ABC", OPEN + timedelta(minutes=6), D(11), D("11.5"),
                             D("10.5"), D(11), D(5000))])
    rig.now = NOW + timedelta(minutes=5)
    rig.evaluator.tick(Market(["ABC"]))
    assert len(bars_calls(rig, "bars_before")) == 1
    back = rig.strategy.seen[-1].series
    fresh = _series_rig(tmp_path / "fresh")
    fresh.symbol("ABC")
    fresh.source.add_bars([Bar("ABC", OPEN + timedelta(minutes=6), D(11), D("11.5"),
                               D("10.5"), D(11), D(5000))])
    fresh.now = rig.now
    fresh.evaluator.tick(Market(["ABC"]))
    built = fresh.strategy.seen[-1].series
    assert (back.count, back.session_count, back.ema(2), back.atr(3), back.tail()) == (
        built.count, built.session_count, built.ema(2), built.atr(3), built.tail())
    feed = rig.evaluator.contexts[0]
    assert feed.restarts == first.restarts and feed.first == first.count  # read on
    assert [b.start for b in feed.fresh] == [b.start for b in back.tail()[-2:]]


def test_a_symbol_away_while_its_tape_was_repaired_starts_again_from_its_base(tmp_path):
    """The kept series is read on only while the source's revision is the one it read: a bar
    replaced while the symbol was away rebuilds it from the base, and the observers take it
    whole."""
    from tickr.strategy.series import SymbolSeries

    rig = _series_rig(tmp_path)
    rig.symbol("ABC")
    rig.evaluator.tick(Market(["ABC"]))
    (first,) = rig.evaluator.contexts
    for minute in (1, 2, 3, 4):
        rig.now = NOW + timedelta(minutes=minute)
        rig.evaluator.tick(Market([]))
    held = rig.source._bars["ABC"]
    held[-3] = replace(held[-3], close=D("10.2"))  # a repair replaced a completed bar
    rig.now = NOW + timedelta(minutes=5)
    rig.evaluator.tick(Market(["ABC"]))
    back = rig.strategy.seen[-1].series
    session = sorted((b for b in held if b.start.date() == MONDAY and OPEN <= b.start
                      and b.start <= back.last.start), key=lambda b: b.start)
    prior = sorted((b for b in held if b.start.date() != MONDAY), key=lambda b: b.start)
    days = sorted({b.start.date() for b in prior})
    built = SymbolSeries.of("ABC", prior + session,
                            tuple(tuple(b for b in prior if b.start.date() == d) for d in days),
                            rig.evaluator._needs)
    assert (back.count, back.ema(2), back.atr(3), back.vwap(), back.tail()) == (
        built.count, built.ema(2), built.atr(3), built.vwap(), built.tail())
    (feed,) = rig.evaluator.contexts
    assert feed.first == 0 and feed.restarts != first.restarts


def test_a_bar_list_is_still_forgotten_after_two_idle_minutes(tmp_path):
    """A strategy that reads no series keeps the session's bars as a list: a symbol evaluated
    on neither of the two minutes before is dropped (its history is read again)."""
    rig = Rig(tmp_path)  # Scripted reads no series
    rig.symbol("ABC")
    rig.evaluator.tick(Market(["ABC"]))
    assert rig.evaluator._kept["ABC"].bars
    rig.now = NOW + timedelta(minutes=2)
    rig.evaluator.tick(Market([]))
    assert "ABC" in rig.evaluator._kept  # evaluated one of the two minutes before
    rig.now = NOW + timedelta(minutes=3)
    rig.evaluator.tick(Market([]))
    assert "ABC" not in rig.evaluator._kept


def test_the_base_serves_every_window_of_its_trading_day_only(tmp_path):
    rig = _series_rig(tmp_path)
    rig.symbol("ABC")
    rig.evaluator.tick(Market(["ABC"]))
    base = rig.evaluator._kept["ABC"].base
    bar_start = NOW.replace(second=0) - timedelta(minutes=1)
    later_window = OPEN + timedelta(hours=7)  # another window's open, the same day
    rig.evaluator._read(["ABC"], bar_start, later_window)
    assert rig.evaluator._kept["ABC"].base is base
    next_day = OPEN + timedelta(days=1)
    rig.evaluator._read(["ABC"], bar_start, next_day)
    assert rig.evaluator._kept["ABC"].base is None
    rig.evaluator._kept["ABC"] = rig.evaluator._kept["ABC"].__class__(OPEN, base=base)
    rig.evaluator._forget_series(bar_start + timedelta(days=1))
    assert "ABC" not in rig.evaluator._kept  # an earlier day's base is dropped


def test_a_preload_batch_runs_off_the_loop_and_its_bases_serve_the_open(tmp_path):
    """The batch runs where `spawn` puts it (a thread in `tickr run`): the pass that starts it
    does not read; a later pass journals it. At the open the evaluation takes the bases it
    built: no history read, the same series as one built there."""
    from tickr.strategy.series import SeriesNeeds

    needs = SeriesNeeds((2,), (3,), 3, 2, 5)
    rig = _series_rig(tmp_path)
    jobs: list = []
    rig.evaluator.preload._spawn = jobs.append  # held: run when the test says
    rig.evaluator.preload.needs = needs
    rig.source.add_bars(prior_bars("AAA"))
    screener(rig, ["AAA"])
    market = Market([], recorder=ScreenerRecorder(CFG, rig.source, None))
    rig.now = datetime(2026, 11, 16, 9, 10, tzinfo=NEW_YORK)
    rig.evaluator.tick(market)  # screeners
    rig.now += timedelta(seconds=1)
    rig.evaluator.tick(market)  # starts the batch: nothing read on this pass
    assert len(jobs) == 1 and bars_calls(rig, "bars_before") == []
    rig.now += timedelta(seconds=1)
    rig.evaluator.tick(market)  # one batch in flight at a time
    assert len(jobs) == 1 and rig.store.journal(PRELOAD) == []
    jobs.pop()()  # the thread's work
    rig.now += timedelta(seconds=1)
    rig.evaluator.tick(market)
    assert [r.body["loaded"] for r in rig.store.journal(PRELOAD)] == [1]
    reads = len(bars_calls(rig, "bars_before"))
    rig.now = NOW
    rig.source.add_bars(bars("AAA", OPEN, 6))
    rig.evaluator.tick(Market(["AAA"]))
    assert len(bars_calls(rig, "bars_before")) == reads  # the base came from the preload
    seen = rig.strategy.seen[-1].series
    fresh = _series_rig(tmp_path / "fresh")
    fresh.source.add_bars(prior_bars("AAA"))
    fresh.source.add_bars(bars("AAA", OPEN, 6))
    fresh.now = NOW
    fresh.evaluator.tick(Market(["AAA"]))
    built = fresh.strategy.seen[-1].series
    assert (seen.count, seen.prior_count, seen.ema(2), seen.atr(3), seen.tail()) == (
        built.count, built.prior_count, built.ema(2), built.atr(3), built.tail())
    assert rig.evaluator.preload.take_base("AAA", MONDAY) is None  # taken once


def _preload_rig(tmp_path, symbols: list[str]):
    """A series rig before the open with `symbols` on a screener; its preload batches wait in
    `jobs` until the test runs them."""
    from tickr.strategy.series import SeriesNeeds

    rig = _series_rig(tmp_path)
    jobs: list = []
    rig.evaluator.preload._spawn = jobs.append
    rig.evaluator.preload.needs = SeriesNeeds((2,), (3,), 3, 2, 5)
    for symbol in symbols:
        rig.source.add_bars(prior_bars(symbol))
    screener(rig, symbols)
    market = Market([], recorder=ScreenerRecorder(CFG, rig.source, None))
    rig.now = datetime(2026, 11, 16, 9, 10, tzinfo=NEW_YORK)
    rig.evaluator.tick(market)  # screeners
    return rig, jobs, market


def test_a_preload_batch_that_raises_is_journaled_and_pauses(tmp_path):
    rig, jobs, market = _preload_rig(tmp_path, ["AAA"])

    def broken(symbols, before, sessions):
        raise RuntimeError("reader bug")

    rig.evaluator.preload.history = SimpleNamespace(prior_sessions=broken)
    rig.now += timedelta(seconds=1)
    rig.evaluator.tick(market)
    jobs.pop()()
    rig.now += timedelta(seconds=1)
    rig.evaluator.tick(market)
    (row,) = rig.store.journal(PRELOAD)
    assert row.body["error"] == "RuntimeError" and row.body["queued"] == 1
    rig.now += timedelta(seconds=1)
    rig.evaluator.tick(market)
    assert jobs == []  # paused
    rig.now += timedelta(seconds=float(CFG.market_data.history_preload_retry_seconds))
    rig.evaluator.tick(market)  # the recorder's next round takes this pass
    rig.evaluator.tick(market)
    assert len(jobs) == 1  # the next batch after the pause


def test_a_spawn_that_fails_leaves_the_preload_able_to_start_again(tmp_path):
    rig, jobs, market = _preload_rig(tmp_path, ["AAA"])

    def cannot(run):
        raise RuntimeError("can't start new thread")

    rig.evaluator.preload._spawn = cannot
    rig.now += timedelta(seconds=1)
    with pytest.raises(RuntimeError):
        rig.evaluator.preload.tick(CALENDAR.day(MONDAY), rig.now, None)
    rig.evaluator.preload._spawn = jobs.append
    rig.evaluator.preload.tick(CALENDAR.day(MONDAY), rig.now, None)
    assert len(jobs) == 1


def test_a_base_that_cannot_be_built_costs_only_that_symbol(tmp_path):
    """The read is kept: the batch leaves the queue, the row has the true counts and the
    error, and the other symbols keep their bases."""
    from tickr.strategy import series as series_module

    rig, jobs, market = _preload_rig(tmp_path, ["AAA", "BBB"])
    plain = series_module.SymbolSeries.of

    def of(symbol, *args):
        if symbol == "AAA":
            raise ValueError("fold bug")
        return plain(symbol, *args)

    rig.now += timedelta(seconds=1)
    rig.evaluator.tick(market)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(series_module.SymbolSeries, "of", staticmethod(of))
        jobs.pop()()
    rig.now += timedelta(seconds=1)
    rig.evaluator.tick(market)
    (row,) = rig.store.journal(PRELOAD)
    assert row.body == {"symbols": 2, "loaded": 2, "refused": 0, "requests": 1, "queued": 0,
                        "error": "ValueError"}
    assert rig.evaluator.preload.take_base("AAA", MONDAY) is None
    assert rig.evaluator.preload.take_base("BBB", MONDAY) is not None
    retry = timedelta(seconds=float(CFG.market_data.history_preload_retry_seconds))
    assert rig.evaluator.preload._paused_until == rig.now + retry  # the base's error pauses


def test_a_batch_finishing_after_the_open_writes_no_row_and_serves_its_bases(tmp_path):
    rig, jobs, market = _preload_rig(tmp_path, ["AAA"])
    rig.now += timedelta(seconds=1)
    rig.evaluator.tick(market)
    rig.now = NOW  # the open passed while the batch was in flight
    jobs.pop()()
    rig.source.add_bars(bars("AAA", OPEN, 6))
    reads = len(bars_calls(rig, "bars_before"))
    rig.evaluator.tick(Market(["AAA"]))
    assert len(bars_calls(rig, "bars_before")) == reads
    assert rig.evaluator._kept["AAA"].base is not None  # the batch's base, taken
    assert rig.evaluator.preload._bases == {}
    assert rig.store.journal(PRELOAD) == []
    tuesday = CALENDAR.day(date(2026, 11, 17))
    rig.evaluator.preload.tick(tuesday, tuesday.regular_open - timedelta(minutes=10), None)
    assert rig.store.journal(PRELOAD) == []  # the stale batch is never journaled


def test_a_base_of_another_trading_day_is_not_served(tmp_path):
    rig, jobs, market = _preload_rig(tmp_path, ["AAA"])
    rig.now += timedelta(seconds=1)
    rig.evaluator.tick(market)
    jobs.pop()()
    preload = rig.evaluator.preload
    assert preload.take_base("AAA", date(2026, 11, 17)) is None  # a later day: dropped
    assert preload.take_base("AAA", MONDAY) is None


def test_the_next_days_first_preload_pass_drops_the_earlier_days_bases(tmp_path):
    rig, jobs, market = _preload_rig(tmp_path, ["AAA"])
    rig.now += timedelta(seconds=1)
    rig.evaluator.tick(market)
    jobs.pop()()
    tuesday = CALENDAR.day(date(2026, 11, 17))
    rig.evaluator.preload.tick(tuesday, tuesday.regular_open - timedelta(minutes=10), None)
    assert rig.evaluator.preload.take_base("AAA", MONDAY) is None
