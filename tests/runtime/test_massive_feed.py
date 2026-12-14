"""The bot's Massive feed (runtime.massive_feed): which trades may set a price, the books a drop
forgets, the trade bound, and the connection's start and refusals."""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from decimal import Decimal as D
from pathlib import Path

import pytest

from tickr import config
from tickr.model.errors import ModelRefused
from tickr.model.ticks import MARKET
from tickr.runtime.massive_feed import BotTicks, MassiveFeed, Print, price_setting
from tickr.types import Quote

ROOT = Path(__file__).resolve().parents[2]
CFG = config.load(ROOT / "config" / "bot.toml")
AT = datetime(2026, 11, 19, 23, 30, tzinfo=UTC)


@pytest.mark.parametrize("conditions, regular, sets", [
    (frozenset(), True, True),
    (frozenset({15}), False, False),  # official open: no price
    (frozenset({37}), False, False),  # odd lot: no high or low
    (frozenset({12}), False, True),  # Form T outside the regular session
    (frozenset({12}), True, False),  # Form T in it
    (frozenset({14, 41}), True, True),  # intermarket sweep, trade through exempt
])
def test_price_setting(conditions: frozenset[int], regular: bool, sets: bool) -> None:
    assert price_setting(Print(D("1"), AT, conditions), regular) is sets


def quote_row(symbol: str, bid: float) -> dict[str, object]:
    return {"ticker": symbol, "bid_price": bid, "ask_price": bid + 0.01, "bid_size": 1,
            "ask_size": 1, "sip_timestamp": 1}


def test_a_market_drop_forgets_every_book() -> None:
    ticks = BotTicks()
    ticks.subscribe(["A", "B"], 0)
    ticks.add("quotes", [quote_row("A", 1.0), quote_row("B", 2.0)], 1, "t")
    assert ticks.book("A") is not None and ticks.live("B")
    ticks.down([MARKET], 0, "test", 0)
    ticks.subscribe(["A", "B"], 0)
    assert ticks.book("A") is None and ticks.book("B") is None


def rest(symbol: str, bid: str) -> Quote:
    at = datetime(2026, 12, 11, 21, 1, tzinfo=UTC)
    return Quote(symbol, D(bid), D(bid) + D("0.5"), D(1), D(1), at, at)


def test_a_rest_book_is_taken_only_after_the_acknowledgment_and_before_any_stream_quote(
        ) -> None:
    ticks = BotTicks()
    assert not ticks.seed(rest("A", "28.36"), 10)  # not subscribed
    ticks.subscribe(["A"], 10)
    assert not ticks.seed(rest("A", "28.36"), 9)  # sent before the acknowledgment
    assert ticks.seed(rest("A", "28.36"), 10)
    assert ticks.book("A") == rest("A", "28.36")
    assert not ticks.seed(rest("A", "1.00"), 11)  # a book is there already
    ticks.add("quotes", [quote_row("A", 28.40)], 12, "t")
    book = ticks.book("A")
    assert book is not None and book.bid == D("28.4")  # a stream quote always wins
    ticks.add("quotes", [{**quote_row("A", 28.4), "indicators": "4"}], 13, "t")  # withdrawn
    assert ticks.book("A") is None
    assert not ticks.seed(rest("A", "28.36"), 12)  # read sent before the stream's newest word
    assert not ticks.seed(rest("A", "28.36"), 14)  # the stream's newest word is a withdrawal
    ticks.subscribe(["A"], 15)  # a new subscription starts with no word
    assert ticks.seed(rest("A", "28.36"), 15)
    ticks.clear_books(20)
    assert ticks.book("A") is None and ticks.live("A")
    assert not ticks.seed(rest("A", "28.36"), 19)  # in flight through the clear
    assert ticks.seed(rest("A", "28.36"), 20)


def test_a_market_acknowledgment_serves_every_symbol_and_its_drop_none() -> None:
    ticks = BotTicks()
    ticks.subscribe([MARKET], 5)
    ticks.add("quotes", [quote_row("A", 1.0)], 4, "t")  # before the acknowledgment
    assert ticks.book("A") is None
    ticks.add("quotes", [quote_row("A", 1.0)], 5, "t")
    assert ticks.book("A") is not None
    ticks.down([MARKET], 6, "test", 0)
    assert ticks.book("A") is None and not ticks.live("A")


def test_unwatched_symbols_lose_what_was_kept() -> None:
    ticks = BotTicks()
    ticks.watch(frozenset({"A"}), 5)
    ticks.add("trades", [{"ticker": "A", "price": 1.0, "sip_timestamp": 1, "conditions": "37,12"}],
              1, "t")
    ticks.watch(frozenset({"B"}), 5)
    assert ticks.take("A") == ([], False)


def test_the_bound_marks_lost_once_per_take() -> None:
    ticks = BotTicks()
    ticks.watch(frozenset({"A"}), 1)
    row = {"ticker": "A", "price": 1.0, "sip_timestamp": 1}
    ticks.add("trades", [row, row], 1, "t")
    kept, lost = ticks.take("A")
    assert len(kept) == 1 and lost and kept[0].conditions == frozenset()
    assert ticks.take("A") == ([], False)


class FakeStream:
    def __init__(self, refuse: ModelRefused | None = None) -> None:
        self.refuse = refuse
        self.added: list[str] = []
        self.open = False
        self.ran = threading.Event()
        self.failed: ModelRefused | None = None
        self.quiet: float | None = None

    def silent_seconds(self) -> float | None:
        return self.quiet

    def run(self, stop: threading.Event) -> None:
        self.ran.set()
        if self.refuse is not None:
            raise self.refuse
        self.open = True
        stop.wait()
        self.open = False

    def add(self, symbol: str) -> bool:
        self.added.append(symbol)
        return True

    def set_trades(self, symbols: object) -> None:
        self.trades = set(symbols)  # type: ignore[call-overload]

    def connected(self) -> bool:
        return self.open

    def ticks_failed(self) -> ModelRefused | None:
        return self.failed

    def clock(self) -> int:
        return 0

    def stats(self) -> dict[str, dict[str, object]]:
        return {"router": {"oldest_waiting_ns": None}}  # nothing waits


def test_trades_are_followed_for_the_union_of_what_each_asker_uses(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CFG.massive.api_key_variable, "x")
    stream = FakeStream()
    feed = MassiveFeed(CFG, make_stream=lambda cfg, bars, ticks: stream)  # type: ignore[arg-type,return-value]
    feed.want_trades("stops", frozenset({"A"}))
    feed.want_trades("loop", frozenset({"B", "A"}))
    assert stream.trades == {"A", "B"}
    feed.want_trades("loop", frozenset())
    assert stream.trades == {"A"}


def test_the_bot_feed_asks_its_stream_for_trades_only_where_used(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CFG.massive.api_key_variable, "x")
    assert MassiveFeed(CFG).stream.trades == set()


def test_the_key_is_required_at_construction(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CFG.massive.api_key_variable, raising=False)
    with pytest.raises(ModelRefused) as refused:
        MassiveFeed(CFG, make_stream=lambda cfg, bars, ticks: FakeStream())  # type: ignore[arg-type,return-value]
    assert CFG.massive.api_key_variable in str(refused.value)


def test_up_follows_the_connection_and_a_refusal_ends_it(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CFG.massive.api_key_variable, "x")
    stream = FakeStream()
    feed = MassiveFeed(CFG, make_stream=lambda cfg, bars, ticks: stream)  # type: ignore[arg-type,return-value]
    assert not feed.up()
    feed.start()
    assert stream.ran.wait(5)
    feed.follow(frozenset({"B", "A"}))
    assert stream.added == ["A", "B"]
    for _ in range(500):
        if feed.up():
            break
        threading.Event().wait(0.01)
    assert feed.up()
    feed.stop(5)
    assert not feed.up()

    refused = FakeStream(ModelRefused("auth", "rejected"))
    failed = MassiveFeed(CFG, make_stream=lambda cfg, bars, ticks: refused)  # type: ignore[arg-type,return-value]
    failed.start()
    failed.stop(5)
    assert failed.run_failed is not None and not failed.up()


def test_a_failed_trades_or_quotes_consumer_takes_the_feed_down(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CFG.massive.api_key_variable, "x")
    stream = FakeStream()
    stream.open = True
    feed = MassiveFeed(CFG, make_stream=lambda cfg, bars, ticks: stream)  # type: ignore[arg-type,return-value]
    assert feed.up()
    stream.failed = ModelRefused("stream_row", "unreadable condition")
    assert not feed.up() and not feed.up()


def test_one_unreadable_row_fails_its_lane_in_the_real_stream(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from tickr.model.stream import SharedStream
    monkeypatch.setenv(CFG.massive.api_key_variable, "x")
    feed = MassiveFeed(CFG)
    stream = feed.stream
    assert stream.ticks_failed() is None
    lane = stream.lanes["T"]
    lane.thread.start()
    lane.put({"ev": "T", "sym": "ABC", "p": 1.0, "s": 1, "t": 1, "c": ["x"]}, 1, 1)
    lane.thread.join(5)  # a failed lane's thread ends
    assert isinstance(stream, SharedStream) and stream.ticks_failed() is not None
    stream.connected = lambda: True  # type: ignore[method-assign]
    assert not feed.up()


def test_an_open_connection_that_sends_nothing_is_silent(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CFG.massive.api_key_variable, "x")
    stream = FakeStream()
    stream.open = True
    feed = MassiveFeed(CFG, make_stream=lambda cfg, bars, ticks: stream)  # type: ignore[arg-type,return-value]
    limit = float(CFG.massive.stream_silent_seconds)
    assert not feed.silent()  # no connection open: no silence to measure
    stream.quiet = limit
    assert not feed.silent()
    stream.quiet = limit + 1
    assert feed.silent() and feed.up()  # silence is the watch's own test, not a drop
    stream.quiet = 0.0
    assert not feed.silent()


def test_the_real_stream_measures_silence_from_its_newest_message(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CFG.massive.api_key_variable, "x")
    stream = MassiveFeed(CFG).stream
    assert stream.silent_seconds() is None  # no connection
    stream.clock = lambda: 7 * 10**9  # type: ignore[method-assign]
    stream.last_message_ns = 2 * 10**9
    assert stream.silent_seconds() == 5.0
