"""MassiveMarket (runtime/massive_market.py): the bot's quotes and trades from Massive."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import Decimal as D
from pathlib import Path

import pytest

from tickr import config
from tickr.data.base import BarSpan, SourceRefused, StreamNotice, StreamTrade
from tickr.runtime.market import StreamInbox
from tickr.runtime.massive_feed import QUOTE_BAD_INDICATORS, IdleFeed, MassiveFeed
from tickr.runtime.massive_market import NS_PER_SECOND, MassiveMarket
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

    def stats(self):
        return {name: {"depth": 0 if at is None else 1, "max_depth": 1, "handed": 0,
                       "last_lag_ns": 0, "max_lag_ns": 0, "oldest_waiting_ns": at,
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

    market = MassiveMarket(cfg, None, feed, now=lambda: AT,  # type: ignore[arg-type]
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
