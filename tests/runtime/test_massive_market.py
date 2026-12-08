"""MassiveMarket (runtime/massive_market.py): the bot's quotes and trades from Massive."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

from tickr import config
from tickr.data.base import (
    BarSpan,
    ScreenerKind,
    ScreenerSession,
    SourceRefused,
    StreamNotice,
    StreamTrade,
)
from tickr.data.massive_lists import ListsRefused
from tickr.data.massive_profiles import ProfilesUnavailable, UnknownSymbols
from tickr.data.previous_closes import PreviousClosesRefused
from tickr.runtime.market import StreamInbox
from tickr.runtime.massive_bars import BarsRefused, StreamBars
from tickr.runtime.massive_feed import QUOTE_BAD_INDICATORS, IdleFeed
from tickr.runtime.massive_market import (
    BarSinks,
    DayLists,
    GuardedTotals,
    MassiveMarket,
    known_by,
)
from tickr.types import Quote

ROOT = Path(__file__).resolve().parents[2]
AT = datetime(2026, 12, 7, 15, tzinfo=UTC)


def quote_row(symbol: str, bid: float) -> dict[str, object]:
    return {"ticker": symbol, "bid_price": bid, "ask_price": bid + 0.01, "bid_size": 1,
            "ask_size": 1, "sip_timestamp": 1}


def trade_row(symbol: str, price: float) -> dict[str, object]:
    return {"ticker": symbol, "price": price, "size": 100, "sip_timestamp": 1}


class Feed(IdleFeed):
    def __init__(self) -> None:
        super().__init__()
        self.connected = True

    def up(self) -> bool:
        return self.connected


class Listener:
    def __init__(self) -> None:
        self.quotes: list[Quote] = []
        self.trades: list[StreamTrade] = []
        self.transport: list[bool] = []
        self.withdrawn: list[str] = []

    def on_quote_withdrawn(self, symbol: str) -> None:
        self.withdrawn.append(symbol)

    def on_quote(self, quote: Quote) -> None:
        self.quotes.append(quote)

    def on_notice(self, notice: StreamNotice) -> None:
        raise AssertionError("Massive sends no notices")

    def on_trade(self, trade: StreamTrade) -> None:
        self.trades.append(trade)

    def on_trade_refused(self, error: Exception) -> None:
        raise AssertionError(error)

    def on_transport(self, up: bool, at: datetime, detail: str) -> None:
        self.transport.append(up)


class Clock:
    def __init__(self) -> None:
        self.t = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds


def rig(on_sleep=None):
    cfg = config.load(ROOT / "config" / "bot.toml")
    feed, clock, errors = Feed(), Clock(), []

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        if on_sleep is not None:
            on_sleep(feed)

    market = MassiveMarket(cfg, None, None, None, feed, now=lambda: AT,  # type: ignore[arg-type]
                           on_error=lambda where, exc: errors.append((where, exc)),
                           sleep=sleep, monotonic=clock.monotonic)
    return cfg, feed, clock, errors, market


def test_snapshot_follows_and_waits_for_the_first_book():
    def first_book(feed: Feed) -> None:
        feed.ticks.subscribe(["A"], 0)
        feed.ticks.add("quotes", [quote_row("A", 1.0)], 1, "t")

    _, feed, clock, _, market = rig(first_book)
    quotes = market.snapshot(["A"])
    assert feed.followed == {"A"}
    assert [q.symbol for q in quotes] == ["A"] and len(clock.sleeps) == 1


def test_snapshot_gives_up_at_the_wait_and_returns_what_it_has():
    cfg, feed, clock, _, market = rig()
    feed.ticks.subscribe(["A"], 0)
    feed.ticks.add("quotes", [quote_row("A", 1.0)], 1, "t")
    assert [q.symbol for q in market.snapshot(["A", "B"])] == ["A"]
    assert clock.t >= float(cfg.market_data.discovery_first_book_wait_seconds)
    assert max(clock.sleeps) <= float(cfg.market_data.discovery_first_book_poll_seconds)
    clock.sleeps.clear()
    market.snapshot(["A", "B"])  # followed already: no second wait
    assert clock.sleeps == []


def test_quotes_reach_only_subscribed_symbols_and_trades_only_ticked_ones():
    _, feed, _, _, market = rig()
    listener = Listener()
    market.subscribe(["A", "B"], listener)
    assert feed.followed == {"A", "B"}
    assert market.set_ticks(["A", "C"], 0) == (["A"], [])  # C is not subscribed
    feed.ticks.subscribe(["A", "B", "C"], 0)
    feed.ticks.add("quotes", [quote_row(s, 1.0) for s in "ABC"], 1, "t")
    feed.ticks.add("trades", [trade_row(s, 1.0) for s in "ABC"], 1, "t")
    assert [q.symbol for q in listener.quotes] == ["A", "B"]
    assert [(t.symbol, t.price, t.volume) for t in listener.trades] == [("A", D("1.0"), D("100"))]
    assert market.held_ticks() == market.tick_slots() == frozenset({"A"})
    market.unsubscribe(["A"])
    assert market.held_ticks() == frozenset()
    feed.ticks.add("quotes", [quote_row("A", 2.0)], 2, "t")
    assert len(listener.quotes) == 2


def test_set_ticks_reports_added_and_removed():
    _, _, _, _, market = rig()
    market.subscribe(["A", "B"], Listener())
    assert market.set_ticks(["A"], 0) == (["A"], [])
    assert market.set_ticks(["B"], 0) == (["B"], ["A"])


def test_poll_reports_each_transport_change_once():
    _, feed, _, _, market = rig()
    listener = Listener()
    market.poll()  # no listener yet: nothing to tell
    market.subscribe(["A"], listener)
    market.poll()
    market.poll()
    feed.connected = False
    market.poll()
    feed.connected = True
    market.poll()
    assert listener.transport == [True, False, True]


def test_a_listener_error_goes_to_on_error_and_never_to_the_lane():
    _, feed, _, errors, market = rig()

    class Broken(Listener):
        def on_quote(self, quote: Quote) -> None:
            raise RuntimeError("boom")

    market.subscribe(["A"], Broken())
    feed.ticks.subscribe(["A"], 0)
    feed.ticks.add("quotes", [quote_row("A", 1.0)], 1, "t")
    assert [where for where, _ in errors] == ["quote"]


def test_chart_bars_are_refused():
    _, _, _, _, market = rig()
    with pytest.raises(SourceRefused):
        market.history_bars("A", BarSpan.D, AT, 1)


class Bars:
    def __init__(self) -> None:
        self.asked: list[list[str]] = []

    def bars(self, symbols, count, *, budget_reserve=0, session=None):
        self.asked.append(list(symbols))
        return []

    def bars_before(self, symbols, end, count, *, budget_reserve=0):
        self.asked.append(list(symbols))
        return []

    def last_arrival_ns(self):
        return 10**18


def test_bars_refuse_while_the_stream_cannot_vouch_for_them():
    cfg = config.load(ROOT / "config" / "bot.toml")
    cutoffs: list[int] = []

    class Refusing(Feed):
        cause: str | None = "bars_gap"

        def bars_refusal(self, cutoff_ns: int) -> str | None:
            cutoffs.append(cutoff_ns)
            return self.cause

    feed, bars = Refusing(), Bars()
    market = MassiveMarket(cfg, None, None, bars, feed, now=lambda: AT,  # type: ignore[arg-type]
                           on_error=lambda where, exc: None, clock_ns=lambda: 10**18)
    with pytest.raises(BarsRefused) as refused:
        market.bars(["A"], 5)
    assert refused.value.cause == "bars_gap" and bars.asked == []
    lag = int(cfg.massive.bars_lane_lag_seconds * 10**9)
    assert cutoffs == [10**18 - lag]
    feed.cause = None
    market.bars(["A"], 5)
    assert bars.asked == [["A"]]


def test_known_by_is_false_only_for_an_unknown_symbol():
    class Profiles:
        def profiles(self, symbols, *, budget_reserve=0):
            if symbols == ["X"]:
                raise UnknownSymbols(["X"])
            if symbols == ["DOWN"]:
                raise ProfilesUnavailable("download_failed", "test")
            return []

    known = known_by(Profiles())  # type: ignore[arg-type]
    assert known("A") and not known("X")
    with pytest.raises(ProfilesUnavailable):
        known("DOWN")


def test_subscribe_hands_the_book_the_stream_already_holds():
    _, feed, _, _, market = rig()
    market.snapshot(["A"])  # discovery followed A earlier
    feed.ticks.subscribe(["A"], 0)
    feed.ticks.add("quotes", [quote_row("A", 1.0)], 1, "t")
    listener = Listener()
    market.subscribe(["A", "B"], listener)  # B has no book yet
    assert [q.symbol for q in listener.quotes] == ["A"]
    market.subscribe(["A"], listener)  # already subscribed: not handed again
    assert len(listener.quotes) == 1


def test_a_book_that_is_not_firm_is_withdrawn_from_the_inbox():
    _, feed, _, _, market = rig()
    inbox = StreamInbox()
    market.subscribe(["A"], inbox)
    feed.ticks.subscribe(["A"], 0)
    feed.ticks.add("quotes", [quote_row("A", 1.0)], 1, "t")
    assert inbox.latest("A") is not None
    not_firm = dict(quote_row("A", 1.1), indicators=str(min(QUOTE_BAD_INDICATORS)))
    feed.ticks.add("quotes", [not_firm], 2, "t")
    assert inbox.latest("A") is None and feed.ticks.book("A") is None
    feed.ticks.add("quotes", [quote_row("A", 1.2)], 3, "t")
    assert inbox.latest("A") is not None


def test_bar_reads_through_a_start_a_drop_and_a_silent_stream():
    """The real StreamBars behind MassiveMarket: refused until the bar subscription is
    acknowledged, then until the start's hole has its first bar, served after it, refused
    again after a drop until the next bar, and refused when no bar arrives for
    `bars_stale_seconds`."""
    from runtime.test_massive_bars import CALENDAR, PRE_OPEN, Rest, am, ns

    cfg = config.load(ROOT / "config" / "bot.toml")
    s = 10**9
    t0 = PRE_OPEN + timedelta(hours=1)
    now = {"ns": ns(t0)}
    rest = Rest()
    bars = StreamBars(cfg, CALENDAR, lambda symbol: True, reference=rest,
                      clock=lambda: now["ns"])
    acked = {"ns": ns(t0) + s // 2}

    class Stream(Feed):
        def bars_refusal(self, cutoff_ns: int) -> str | None:
            if cutoff_ns < acked["ns"]:
                return "stream_not_acknowledged"
            return bars.refusal(cutoff_ns)

    market = MassiveMarket(cfg, None, None, bars, Stream(),  # type: ignore[arg-type]
                           now=lambda: AT, on_error=lambda where, exc: None,
                           clock_ns=lambda: now["ns"])

    def cause_at(at_ns: int) -> str | None:
        now["ns"] = at_ns
        try:
            market.bars(["AAA"], 5, session=ScreenerSession.PRE)
        except BarsRefused as exc:
            return exc.cause
        return None

    lag = int(cfg.massive.bars_lane_lag_seconds * s)
    assert cause_at(ns(t0) + s) == "stream_not_acknowledged"
    assert cause_at(ns(t0) + s // 2 + lag + s) == "bars_gap"  # acknowledged, no bar yet
    for minute in range(2):
        rest.put("AAA", t0 + timedelta(minutes=minute), 1.0)
    bars.add(am("AAA", t0, 1.0), ns(t0) + 2 * s)
    bars.add(am("AAA", t0 + timedelta(minutes=1), 1.0), ns(t0) + 62 * s)
    assert cause_at(ns(t0) + 100 * s) is None
    down, up = ns(t0) + 110 * s, ns(t0) + 145 * s
    bars.down(down, "test")
    bars.gap(down, up, "test")
    acked["ns"] = up
    assert cause_at(up + lag + s) == "bars_gap"  # back, but no bar since
    rest.put("AAA", t0 + timedelta(minutes=2), 1.0)
    bars.add(am("AAA", t0 + timedelta(minutes=2), 1.0), up + 5 * s)
    assert cause_at(up + 60 * s) is None
    stale = int(cfg.massive.bars_stale_seconds * s)
    assert cause_at(up + 5 * s + stale + s) == "bars_stale"


# --- the lists: one load per New York day, paced retries; two sinks in the bars slot ----------


class Screeners:
    """`MassiveScreeners` stand-in: records loads; `refuse` makes the next load refuse."""

    def __init__(self) -> None:
        self.day = None
        self.loads: list[tuple[object, dict[str, float]]] = []
        self.refuse: str | None = None
        self.refuse_list: str | None = None
        self.lists = 0
        self.rows = 1

    def load(self, today, previous) -> None:
        self.loads.append((today, dict(previous)))
        self.day = None
        if self.refuse is not None:
            raise ListsRefused(self.refuse)
        self.day = today

    def screener(self, kind, session=ScreenerSession.REGULAR):
        self.lists += 1
        if self.refuse_list is not None:
            raise ListsRefused(self.refuse_list)
        return [f"{kind.value}:{self.day}"] + [f"{kind.value}:{n}" for n in range(1, self.rows)]


class Closes:
    def __init__(self) -> None:
        self.calls: list[object] = []
        self.missing = False

    def __call__(self, cfg, day):
        self.calls.append(day)
        if self.missing:
            raise PreviousClosesRefused("previous_closes_missing", "no file")
        return {"AAA": 10.0}


def day_lists(at: list[datetime], clock: list[float]):
    cfg = config.load(ROOT / "config" / "bot.toml")
    screeners, closes = Screeners(), Closes()
    lists = DayLists(cfg, screeners, now=lambda: at[0], read_closes=closes,
                     monotonic=lambda: clock[0])
    return cfg, lists, screeners, closes


def test_day_lists_load_once_per_new_york_day_and_read_that_day_s_closes():
    at, clock = [AT], [0.0]
    _cfg, lists, screeners, closes = day_lists(at, clock)
    assert lists.provider == "massive"
    for kind in ScreenerKind:
        assert lists.screener(kind) == [f"{kind.value}:2026-12-07"]
    assert closes.calls == [date(2026, 12, 7)] and len(screeners.loads) == 1
    at[0] = datetime(2026, 12, 8, 4, 30, tzinfo=UTC)  # 23:30 New York: still the 7th
    lists.screener(ScreenerKind.GAINERS)
    assert len(screeners.loads) == 1
    at[0] = datetime(2026, 12, 8, 9, tzinfo=UTC)  # 04:00 New York of the 8th
    assert lists.screener(ScreenerKind.GAINERS) == ["GAINERS:2026-12-08"]
    assert closes.calls[-1] == date(2026, 12, 8) and len(screeners.loads) == 2


def test_day_lists_refuse_a_missing_closes_file_and_retry_only_after_the_pause():
    at, clock = [AT], [0.0]
    cfg, lists, screeners, closes = day_lists(at, clock)
    closes.missing = True
    with pytest.raises(ListsRefused) as first:
        lists.screener(ScreenerKind.GAINERS)
    assert first.value.cause == "previous_closes_missing"
    clock[0] = float(cfg.massive.lists_load_retry_seconds) - 1
    for kind in ScreenerKind:  # the rest of the pass: the same refusal, no read
        with pytest.raises(ListsRefused) as again:
            lists.screener(kind)
        assert again.value is first.value
    assert len(closes.calls) == 1 and not screeners.loads
    closes.missing = False
    clock[0] = float(cfg.massive.lists_load_retry_seconds)
    assert lists.screener(ScreenerKind.LOSERS) == ["LOSERS:2026-12-07"]
    assert len(closes.calls) == 2


def test_day_lists_retry_a_failed_universe_load_after_the_pause_and_on_a_new_day():
    at, clock = [AT], [0.0]
    _cfg, lists, screeners, closes = day_lists(at, clock)
    screeners.refuse = "reference_unreadable"
    with pytest.raises(ListsRefused, match="reference_unreadable"):
        lists.screener(ScreenerKind.GAINERS)
    with pytest.raises(ListsRefused, match="reference_unreadable"):
        lists.screener(ScreenerKind.GAINERS)
    assert len(screeners.loads) == 1
    screeners.refuse = None
    at[0] = datetime(2026, 12, 8, 9, tzinfo=UTC)  # a new day is loaded at once
    assert lists.screener(ScreenerKind.GAINERS) == ["GAINERS:2026-12-08"]
    assert len(screeners.loads) == 2


class Sink:
    def __init__(self, name: str, log: list[tuple[str, str]], refusal: str | None) -> None:
        self.name, self.log, self.answer = name, log, refusal

    def add(self, message, arrived) -> None:
        self.log.append((self.name, "add"))

    def down(self, down, cause) -> None:
        self.log.append((self.name, "down"))

    def gap(self, down, up, cause) -> None:
        self.log.append((self.name, "gap"))

    def refusal(self, cutoff):
        return self.answer


def test_bar_sinks_feed_both_and_refuse_only_by_the_minute_bars():
    log: list[tuple[str, str]] = []
    sinks = BarSinks(Sink("bars", log, None), Sink("totals", log, "totals_gap"))
    sinks.add({}, 0)
    sinks.down(0, "drop")
    sinks.gap(0, 1, "drop")
    assert log == [("bars", "add"), ("totals", "add"), ("bars", "down"), ("totals", "down"),
                   ("bars", "gap"), ("totals", "gap")]
    assert sinks.refusal(0) is None  # a totals gap refuses the lists, never the bars
    assert BarSinks(Sink("bars", log, "stream_gap"), Sink("totals", log, None)).refusal(0) \
        == "stream_gap"


def test_day_lists_give_discovery_its_rows_of_each_list():
    at, clock = [AT], [0.0]
    cfg, lists, screeners, _closes = day_lists(at, clock)
    screeners.rows = cfg.massive.lists_size
    rows = lists.screener(ScreenerKind.TOP_ACTIVES)
    assert len(rows) == cfg.massive.discovery_list_rows < cfg.massive.lists_size
    assert rows[0] == "TOP_ACTIVES:2026-12-07"


def test_a_refused_list_is_answered_again_without_a_read_until_the_pause_ends():
    at, clock = [AT], [0.0]
    cfg, lists, screeners, _closes = day_lists(at, clock)
    screeners.refuse_list = "totals_gap"  # e.g. a snapshot repair that failed
    for kind in ScreenerKind:
        with pytest.raises(ListsRefused, match="totals_gap"):
            lists.screener(kind)
    assert screeners.lists == 1
    screeners.refuse_list = None
    clock[0] = float(cfg.massive.lists_load_retry_seconds)
    assert lists.screener(ScreenerKind.GAINERS) == ["GAINERS:2026-12-07"]
    assert screeners.lists == 2


class FailingTotals(Sink):
    def add(self, message, arrived) -> None:
        raise OverflowError("volume")

    def totals(self):
        raise AssertionError("not read after a failure")


def test_a_failed_totals_sink_refuses_the_lists_and_never_the_bars():
    log: list[tuple[str, str]] = []
    errors: list[tuple[str, Exception]] = []
    totals = GuardedTotals(FailingTotals("totals", log, None),
                           lambda name, exc: errors.append((name, exc)))
    sinks = BarSinks(Sink("bars", log, None), totals)
    sinks.add({}, 0)  # does not raise: the bar lane goes on
    sinks.add({}, 1)
    sinks.gap(0, 1, "drop")
    assert log == [("bars", "add"), ("bars", "add"), ("bars", "gap")]
    assert [(name, type(exc)) for name, exc in errors] == [("massive-totals", OverflowError)]
    assert sinks.refusal(0) is None
    with pytest.raises(ListsRefused, match="totals_failed: OverflowError"):
        totals.totals()
