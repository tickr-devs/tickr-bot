"""MassiveMarket (runtime/massive_market.py): the bot's quotes and trades from Massive."""

from __future__ import annotations

import logging
import threading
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
    StreamTrade,
)
from tickr.data.massive_lists import ListsRefused
from tickr.data.massive_profiles import ProfilesUnavailable, UnknownSymbols
from tickr.data.previous_closes import PreviousClosesRefused
from tickr.runtime.market import StreamInbox
from tickr.runtime.massive_bars import BarsRefused, StreamBars
from tickr.runtime.massive_feed import QUOTE_BAD_INDICATORS, IdleFeed, MassiveFeed
from tickr.runtime.massive_market import (
    NS_PER_SECOND,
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
        self.waiting_since: dict[str, int | None] = {}  # lane -> oldest waiting receipt ns
        self.trades_wanted: dict[str, frozenset[str]] = {}

    def want_trades(self, asker: str, symbols: frozenset[str]) -> None:
        self.trades_wanted[asker] = symbols

    def stats(self):
        return {name: {"depth": 0 if at is None else 1, "max_depth": 1, "handed": 0,
                       "replaced": 0, "last_lag_ns": 0, "max_lag_ns": 0, "oldest_waiting_ns": at,
                       "failed": None} for name, at in self.waiting_since.items()}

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
    assert market.set_ticks(["A", "C"]) == (["A"], [])  # C is not subscribed
    feed.ticks.subscribe(["A", "B", "C"], 0)
    feed.ticks.add("quotes", [quote_row(s, 1.0) for s in "ABC"], 1, "t")
    feed.ticks.add("trades", [trade_row(s, 1.0) for s in "ABC"], 1, "t")
    assert [q.symbol for q in listener.quotes] == ["A", "B"]
    assert [(t.symbol, t.price, t.volume) for t in listener.trades] == [("A", D("1.0"), D("100"))]
    assert market.held_ticks() == frozenset({"A"})
    market.unsubscribe(["A"])
    assert market.held_ticks() == frozenset()
    feed.ticks.add("quotes", [quote_row("A", 2.0)], 2, "t")
    assert len(listener.quotes) == 2


def test_set_ticks_reports_added_and_removed():
    _, _, _, _, market = rig()
    market.subscribe(["A", "B"], Listener())
    assert market.set_ticks(["A"]) == (["A"], [])
    assert market.set_ticks(["B"]) == (["B"], ["A"])


def test_the_stream_follows_trades_only_of_the_ticked_symbols():
    _, feed, _, _, market = rig()
    market.subscribe(["A", "B"], Listener())
    market.set_ticks(["A", "C"])  # C is not subscribed
    assert feed.trades_wanted == {"loop-ticks": frozenset({"A"})}
    market.unsubscribe(["A"])
    assert feed.trades_wanted == {"loop-ticks": frozenset()}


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

    def bars(self, symbols, count, *, session=None):
        self.asked.append(list(symbols))
        return []

    def bars_before(self, symbols, end, count):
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
        def profiles(self, symbols):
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


# --- the stream's load: lanes logged, discovery follows nothing new while they lag -----------

NOW_NS = 1_000 * NS_PER_SECOND


def lagging_rig():
    cfg, feed, clock, errors, market = rig()
    market._clock_ns = lambda: NOW_NS
    return cfg, feed, clock, market


def test_a_lagging_stream_follows_no_new_discovery_symbol_and_keeps_the_followed_books():
    cfg, feed, _clock, market = lagging_rig()
    feed.ticks.subscribe(["A"], 0)
    feed.ticks.add("quotes", [quote_row("A", 1.0)], 1, "t")
    market.snapshot(["A"])
    limit = float(cfg.massive.discovery_follow_max_lag_seconds)
    feed.waiting_since = {"Q": NOW_NS - int((limit + 1) * NS_PER_SECOND), "AM": None}
    quotes = market.snapshot(["A", "B"])
    assert [q.symbol for q in quotes] == ["A"]
    assert feed.followed == {"A"}  # B is not followed while the lanes lag
    feed.waiting_since = {"Q": NOW_NS - int(limit * NS_PER_SECOND)}  # at the bound: follows
    market.snapshot(["A", "B"])
    assert feed.followed == {"A", "B"}


def test_a_lagging_bar_lane_alone_does_not_stop_following():
    _cfg, feed, _clock, market = lagging_rig()
    feed.waiting_since = {"AM": NOW_NS - 3_600 * NS_PER_SECOND, "T": None}
    market.snapshot(["B"])
    assert feed.followed == {"B"}


def test_the_lanes_are_logged_once_per_interval(caplog):
    cfg, feed, clock, market = lagging_rig()
    feed.waiting_since = {"router": None, "Q": NOW_NS - 2 * NS_PER_SECOND}
    with caplog.at_level(logging.WARNING, logger="tickr.runtime.massive_market"):
        market.poll()
        market.poll()
        clock.t += float(cfg.massive.stream_stats_log_seconds)
        market.poll()
    lines = [r.getMessage() for r in caplog.records if "stream lanes" in r.getMessage()]
    assert len(lines) == 2
    assert "Q depth=1 max_depth=1 waited=2.0s" in lines[0] and "router depth=0" in lines[0]
    assert "replaced=0" in lines[0]


class StatsStream:
    def __init__(self, lanes):
        self.lanes = lanes

    def stats(self):
        return self.lanes


def test_feed_tick_lag_is_the_oldest_wait_of_the_router_and_tick_lanes():
    feed = MassiveFeed.__new__(MassiveFeed)
    lane = {"oldest_waiting_ns": None}
    feed.stream = StatsStream({"router": dict(lane), "AM": {"oldest_waiting_ns": 0},
                               "T": {"oldest_waiting_ns": NOW_NS - 3 * NS_PER_SECOND},
                               "Q": {"oldest_waiting_ns": NOW_NS - NS_PER_SECOND}})
    assert feed.tick_lag_seconds(NOW_NS) == 3.0
    feed.stream = StatsStream({"router": dict(lane), "AM": {"oldest_waiting_ns": 0}})
    assert feed.tick_lag_seconds(NOW_NS) == 0.0


class LaggingStream(StatsStream):
    def __init__(self):
        super().__init__({"router": {"oldest_waiting_ns": None}, "Q": {"oldest_waiting_ns": None}})

    def clock(self):
        return NOW_NS

    def connected(self):
        return True

    def ticks_failed(self):
        return None


def test_a_feed_whose_ticks_lag_past_the_bound_is_down_until_it_catches_up(caplog):
    cfg = config.load(ROOT / "config" / "bot.toml")
    bound = float(cfg.massive.stream_lag_down_seconds)
    assert bound > float(cfg.massive.discovery_follow_max_lag_seconds)
    assert bound < float(cfg.session.extended_blind_seconds)
    feed = MassiveFeed.__new__(MassiveFeed)
    feed.run_failed, feed._failure_logged = None, False
    feed._lag_down, feed._lagging = bound, False
    feed.stream = stream = LaggingStream()
    assert feed.up()
    stream.lanes["Q"]["oldest_waiting_ns"] = NOW_NS - int(bound * NS_PER_SECOND)
    assert feed.up()  # at the bound: up
    stream.lanes["Q"]["oldest_waiting_ns"] = NOW_NS - int((bound + 1) * NS_PER_SECOND)
    with caplog.at_level(logging.WARNING, logger="tickr.runtime.massive_feed"):
        assert not feed.up()
        assert not feed.up()
        stream.lanes["Q"]["oldest_waiting_ns"] = None
        assert feed.up()
    assert [r.getMessage() for r in caplog.records] == [
        f"massive feed: trades/quotes {bound + 1:.1f} s behind, treated as down",
        "massive feed: trades/quotes caught up"]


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


class FollowStream:
    def __init__(self):
        self.added: list[str] = []
        self.removed: list[str] = []

    def add(self, symbol: str) -> bool:
        self.added.append(symbol)
        return True

    def remove(self, symbol: str) -> bool:
        self.removed.append(symbol)
        return True


def test_a_followed_symbol_no_read_asked_for_is_unfollowed_unless_kept():
    cfg = config.load(ROOT / "config" / "bot.toml")
    after = float(cfg.massive.unfollow_after_seconds)
    clock = Clock()
    feed = MassiveFeed.__new__(MassiveFeed)
    feed._unfollow_after, feed._monotonic, feed._asked = after, clock.monotonic, {}
    feed._follow_lock = threading.Lock()
    feed.stream = stream = FollowStream()
    feed.follow(frozenset({"AAPL", "MSFT", "SPY"}))
    clock.t = after - 1
    feed.follow(frozenset({"MSFT"}))  # asked for again: its time starts over
    assert feed.unfollow_idle(frozenset()) == []
    clock.t = after + 1
    assert feed.unfollow_idle(frozenset({"SPY"})) == ["AAPL"]  # SPY is a loop subscription
    assert stream.removed == ["AAPL"]
    clock.t = 2 * after
    assert feed.unfollow_idle(frozenset({"SPY"})) == ["MSFT"]
    feed.follow(frozenset({"AAPL"}))  # followed again later: subscribed anew
    assert stream.added.count("AAPL") == 2


def test_poll_unfollows_what_the_feed_drops_and_keeps_the_loop_subscriptions():
    cfg, feed, _, _, market = rig()
    kept: list[frozenset[str]] = []

    def unfollow_idle(keep: frozenset[str]) -> list[str]:
        kept.append(keep)
        return ["OLD"]
    feed.unfollow_idle = unfollow_idle  # type: ignore[method-assign]
    market.snapshot(["OLD", "NEW"])
    market.subscribe(["NEW"], Listener())
    market.poll()
    assert kept == [frozenset({"NEW"})]
    assert "OLD" not in market._followed and "NEW" in market._followed
