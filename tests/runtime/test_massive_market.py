"""MassiveMarket (runtime/massive_market.py): the bot's quotes and trades from Massive."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal as D
from pathlib import Path

import pytest

from tickr import config
from tickr.data.base import BarSpan, SourceRefused, StreamNotice, StreamTrade
from tickr.runtime.market import StreamInbox
from tickr.runtime.massive_feed import QUOTE_BAD_INDICATORS, IdleFeed
from tickr.runtime.massive_market import MassiveMarket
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
