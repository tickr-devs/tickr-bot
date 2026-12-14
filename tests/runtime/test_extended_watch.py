"""What a bot-watched stop is checked against (runtime.extended_watch): the Massive book while
the symbol's subscription is live, the price-setting prints of the trade's own session since the
last pass, liveness per symbol from its newest print, and no book at all while the stream is
down."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

from tickr import config
from tickr.calendar import CalendarCause, CalendarRefused
from tickr.risk.timers import WindowKind
from tickr.runtime.extended_watch import (
    WATCH_PRINTS_AHEAD,
    WATCH_PRINTS_LOST,
    WATCH_STREAM_DOWN,
    WATCH_STREAM_UP,
    ExtendedWatchFeed,
)
from tickr.runtime.massive_feed import IdleFeed
from tickr.store import Store
from tickr.types import Quote

ROOT = Path(__file__).resolve().parents[2]
CFG = config.load(ROOT / "config" / "bot.toml")
LIVE = float(CFG.session.extended_liveness_seconds)
SKEW = float(CFG.risk.max_clock_skew_seconds)
NOW = datetime(2026, 11, 19, 23, 30, tzinfo=UTC)  # 18:30 New York, post-market
CLOSE = datetime(2026, 11, 19, 21, 0, tzinfo=UTC)
NS = 10**9


def window_of(at: datetime) -> WindowKind:
    """The test day: regular until 16:00 New York, post-market after."""
    if at.date() != NOW.date():
        raise CalendarRefused(CalendarCause.OUT_OF_COVERAGE, "not the test day")
    return WindowKind.REGULAR if at < CLOSE else WindowKind.POST


class Feed(IdleFeed):
    def __init__(self) -> None:
        super().__init__()
        self.connected = True
        self.quiet = False
        self.trades_wanted: dict[str, frozenset[str]] = {}

    def want_trades(self, asker: str, symbols: frozenset[str]) -> None:
        self.trades_wanted[asker] = symbols

    def up(self) -> bool:
        return self.connected

    def silent(self) -> bool:
        return self.quiet


def ns(at: datetime) -> int:
    return int(at.timestamp() * NS)


class Rig:
    def __init__(self, tmp_path: Path) -> None:
        self.market = Feed()
        self.now = NOW
        self.store = Store.open(tmp_path / "db.sqlite3", busy_timeout_seconds=0)
        self.feed = ExtendedWatchFeed(CFG, self.market, self.store, "run1", lambda: self.now,
                                      window_of)

    def ack(self, *symbols: str) -> None:
        self.market.ticks.subscribe(list(symbols), ns(self.now))

    def quote(self, symbol: str = "ABC", bid: str = "9.90", ask: str = "9.95",
              received: datetime | None = None, **extra: object) -> None:
        at = self.now if received is None else received
        row = {"ticker": symbol, "bid_price": float(bid), "ask_price": float(ask),
               "bid_size": 100, "ask_size": 100, "sip_timestamp": ns(at), **extra}
        self.market.ticks.add("quotes", [row], ns(at), "test")

    def trade(self, price: str, at: datetime, symbol: str = "ABC",
              conditions: str = "") -> None:
        row = {"ticker": symbol, "price": float(price), "size": 100,
               "sip_timestamp": ns(at), "conditions": conditions}
        self.market.ticks.add("trades", [row], ns(self.now), "test")

    def kinds(self) -> list[str]:
        return [row.kind for row in self.store.journal()]


@pytest.fixture
def rig(tmp_path: Path):
    r = Rig(tmp_path)
    yield r
    r.store.close()


def test_the_stream_follows_trades_of_the_watched_symbols_and_quotes_of_the_rest(
        rig: Rig) -> None:
    rig.feed.refresh(["ABC"], books=["XYZ"])
    assert rig.market.followed == {"ABC", "XYZ"}
    assert rig.market.trades_wanted == {"watched-stops": frozenset({"ABC"})}
    rig.feed.refresh([])
    assert rig.market.trades_wanted == {"watched-stops": frozenset()}


def test_the_book_is_served_once_the_symbol_is_acknowledged(rig: Rig) -> None:
    rig.feed.refresh(["ABC"])
    assert rig.market.followed == {"ABC"}
    rig.quote()
    rig.feed.refresh(["ABC"])
    seen = rig.feed.quote("ABC")
    assert seen is not None and seen.quote is None  # not acknowledged yet
    rig.ack("ABC")
    rig.quote()
    rig.feed.refresh(["ABC"])
    seen = rig.feed.quote("ABC")
    assert seen is not None and seen.quote is not None and seen.quote.bid == D("9.90")
    assert not seen.stream_down
    assert rig.feed.quote("XYZ") is None


def test_a_dropped_key_forgets_its_book_until_acknowledged_again(rig: Rig) -> None:
    rig.ack("ABC")
    rig.quote()
    rig.market.ticks.down(["ABC"], ns(NOW), "test", 0)
    rig.feed.refresh(["ABC"])
    seen = rig.feed.quote("ABC")
    assert seen is not None and seen.quote is None
    rig.ack("ABC")
    rig.feed.refresh(["ABC"])
    seen = rig.feed.quote("ABC")
    assert seen is not None and seen.quote is None  # the old book is not the market now
    rig.quote(bid="9.80")
    rig.feed.refresh(["ABC"])
    seen = rig.feed.quote("ABC")
    assert seen is not None and seen.quote is not None and seen.quote.bid == D("9.80")


@pytest.mark.parametrize("extra", [{"indicators": "4"}, {"conditions": "20"}])
def test_a_quote_that_is_not_firm_removes_the_book(rig: Rig, extra: dict[str, str]) -> None:
    rig.ack("ABC")
    rig.quote()
    rig.quote(bid="1.00", **extra)
    rig.feed.refresh(["ABC"])
    seen = rig.feed.quote("ABC")
    assert seen is not None and seen.quote is None  # no firm book is the latest word
    assert rig.market.ticks.counts["quotes_not_firm"] == 1


def test_a_quote_of_the_dropped_connection_is_never_served_after_the_reconnect(
        rig: Rig) -> None:
    rig.ack("ABC")
    rig.quote()
    before = rig.now
    rig.market.ticks.down(["ABC"], ns(before), "test", 0)
    rig.quote(bid="9.95", received=before)  # still queued in the lane at the drop
    rig.now = NOW + timedelta(seconds=31)
    rig.quote(bid="9.96", received=before)  # handled only after the new acknowledgment
    rig.ack("ABC")
    rig.quote(bid="9.97", received=before)
    rig.feed.refresh(["ABC"])
    seen = rig.feed.quote("ABC")
    assert seen is not None and seen.quote is None
    rig.quote(bid="9.80")
    rig.feed.refresh(["ABC"])
    seen = rig.feed.quote("ABC")
    assert seen is not None and seen.quote is not None and seen.quote.bid == D("9.80")


def test_an_unchanged_book_is_served_whatever_its_age(rig: Rig) -> None:
    """Massive sends a quote only on an NBBO change: with the subscription live and the stream
    up, the last quote is the current book however long ago it came (a quiet post-market)."""
    rig.ack("ABC")
    rig.quote(bid="9.80")
    rig.now = NOW + timedelta(minutes=47)
    rig.feed.refresh(["ABC"])
    seen = rig.feed.quote("ABC")
    assert seen is not None and seen.quote is not None and seen.quote.bid == D("9.80")
    assert seen.quote.provider_time == NOW and not seen.stream_down
    rig.market.quiet = True  # an open connection that sends nothing counts as a drop
    rig.feed.refresh(["ABC"])
    seen = rig.feed.quote("ABC")
    assert seen is not None and seen.quote is None and seen.stream_down
    rig.market.quiet = False  # the silence ends with another symbol's quote
    rig.ack("XYZ")
    rig.quote(symbol="XYZ")
    assert rig.market.ticks.book("XYZ") is not None
    rig.feed.refresh(["ABC"])
    seen = rig.feed.quote("ABC")
    assert seen is not None and seen.quote is None and seen.stream_down  # the old book is gone
    rig.quote(bid="9.79")
    rig.feed.refresh(["ABC"])
    seen = rig.feed.quote("ABC")
    assert seen is not None and seen.quote is not None and seen.quote.bid == D("9.79")
    assert not seen.stream_down
    rig.market.connected = False  # a drop or a lag serves no book at all
    rig.feed.refresh(["ABC"])
    seen = rig.feed.quote("ABC")
    assert seen is not None and seen.quote is None and seen.stream_down


@pytest.mark.parametrize("age", [0, LIVE, LIVE + 1])
def test_the_newest_print_is_served(rig: Rig, age: float) -> None:
    rig.ack("ABC")
    rig.feed.refresh(["ABC"])
    rig.trade("9.91", NOW - timedelta(seconds=age))
    rig.feed.refresh(["ABC"])
    seen = rig.feed.quote("ABC")
    assert seen is not None
    assert seen.newest_print == (D("9.91"), NOW - timedelta(seconds=age))


def test_no_print_is_no_proof_and_the_newest_stays_across_passes(rig: Rig) -> None:
    rig.feed.refresh(["ABC"])
    seen = rig.feed.quote("ABC")
    assert seen is not None and seen.newest_print is None
    rig.trade("9.91", NOW)
    rig.feed.refresh(["ABC"])
    rig.now = NOW + timedelta(seconds=LIVE + 1)
    rig.feed.refresh(["ABC"])
    seen = rig.feed.quote("ABC")
    assert seen is not None and seen.prints == () and seen.newest_print == (D("9.91"), NOW)


def test_only_prints_of_the_trade_session_that_set_a_price(rig: Rig) -> None:
    rig.feed.refresh(["ABC", "HND"], handed={"HND": NOW})
    late = CLOSE - timedelta(seconds=5)  # a regular print reported after 16:00
    rig.trade("9.50", late)
    rig.trade("9.60", NOW, conditions="16")  # official close: no price
    rig.trade("9.70", NOW, conditions="37")  # odd lot: no high or low
    rig.trade("9.80", NOW, conditions="12")  # Form T: a price outside the regular session
    rig.trade("9.90", NOW)
    rig.trade("9.40", datetime(2026, 11, 20, 1, 0, tzinfo=UTC))  # a day the calendar refuses
    rig.trade("5.00", late, symbol="HND")
    rig.trade("5.10", late, symbol="HND", conditions="12")  # Form T in the regular session
    rig.trade("5.20", NOW, symbol="HND")  # the handed trade's session is the regular one
    rig.feed.refresh(["ABC"], handed={"HND": NOW})
    abc, hnd = rig.feed.quote("ABC"), rig.feed.quote("HND")
    assert abc is not None and abc.prints == ((D("9.80"), NOW), (D("9.90"), NOW))
    assert abc.newest_print == (D("9.80"), NOW)  # of several at one time, the lowest
    assert hnd is not None and hnd.prints == ((D("5.00"), late),)


def test_a_print_ahead_of_our_clock_is_left_out_once_journaled(rig: Rig) -> None:
    rig.feed.refresh(["ABC"])
    ahead = NOW + timedelta(seconds=SKEW + 1)
    for _ in range(2):
        rig.trade("9.91", ahead)
        rig.feed.refresh(["ABC"])
        seen = rig.feed.quote("ABC")
        assert seen is not None and seen.prints == ()
    assert rig.kinds().count(WATCH_PRINTS_AHEAD) == 1


def test_prints_over_the_bound_are_journaled_lost(rig: Rig) -> None:
    rig.feed.refresh(["ABC"])
    for _ in range(CFG.session.watch_prints_max + 1):
        rig.trade("9.91", NOW)
    rig.feed.refresh(["ABC"])
    seen = rig.feed.quote("ABC")
    assert seen is not None and len(seen.prints) == CFG.session.watch_prints_max
    assert rig.kinds().count(WATCH_PRINTS_LOST) == 1


def test_trades_of_a_symbol_not_watched_are_not_kept(rig: Rig) -> None:
    rig.feed.refresh(["ABC"])
    rig.trade("1.00", NOW, symbol="XYZ")
    rig.feed.refresh(["ABC", "XYZ"])
    seen = rig.feed.quote("XYZ")
    assert seen is not None and seen.prints == ()


def test_stream_down_serves_no_book_and_journals_once_per_streak(rig: Rig) -> None:
    rig.ack("ABC")
    rig.quote()
    rig.market.connected = False
    rig.feed.refresh(["ABC"])
    rig.feed.refresh(["ABC"])
    seen = rig.feed.quote("ABC")
    assert seen is not None and seen.quote is None and seen.stream_down
    rig.market.connected = True
    rig.feed.refresh(["ABC"])
    seen = rig.feed.quote("ABC")
    assert seen is not None and seen.quote is not None and not seen.stream_down
    assert rig.kinds() == [WATCH_STREAM_DOWN, WATCH_STREAM_UP]


def test_the_reconnect_limit_holds_until_the_first_book_after_it(rig: Rig) -> None:
    rig.ack("ABC")
    rig.quote()
    rig.market.connected = False
    rig.market.ticks.down(["ABC"], ns(rig.now), "test", 0)
    rig.feed.refresh(["ABC"])
    rig.now = NOW + timedelta(seconds=31)
    rig.market.connected = True
    rig.ack("ABC")
    rig.feed.refresh(["ABC"])
    seen = rig.feed.quote("ABC")
    assert seen is not None and seen.quote is None and seen.stream_down  # no quote yet
    rig.now = NOW + timedelta(seconds=34)
    rig.quote()
    rig.feed.refresh(["ABC"])
    seen = rig.feed.quote("ABC")
    assert seen is not None and seen.quote is not None and not seen.stream_down
    rig.feed.refresh(["ABC"])
    seen = rig.feed.quote("ABC")
    assert seen is not None and not seen.stream_down


def test_a_symbol_first_watched_while_up_has_the_normal_limit(rig: Rig) -> None:
    rig.feed.refresh(["ABC"])
    seen = rig.feed.quote("ABC")
    assert seen is not None and seen.quote is None and not seen.stream_down


def test_nothing_watched_journals_nothing(rig: Rig) -> None:
    rig.market.connected = False
    rig.feed.refresh([])
    assert rig.kinds() == []


def test_a_book_only_symbol_is_followed_and_its_prints_are_not_kept(rig: Rig) -> None:
    rig.feed.refresh([], books=["REG"])
    assert rig.market.followed == {"REG"}
    for _ in range(3):
        rig.trade("9.91", NOW, symbol="REG")
    assert rig.market.ticks.take("REG") == ([], False)
    rig.ack("REG")
    rig.quote(symbol="REG")
    assert rig.market.ticks.book("REG") is not None  # the book is on the stream
    rig.feed.refresh([], books=["REG"])
    seen = rig.feed.quote("REG")  # the book alone, for the regular stop trail
    assert seen is not None and seen.quote is not None and seen.quote.bid == D("9.90")
    assert seen.prints == () and seen.newest_print is None
    rig.market.connected = False
    rig.feed.refresh([], books=["REG"])
    seen = rig.feed.quote("REG")
    assert seen is not None and seen.quote is None and seen.stream_down
    rig.market.connected = True
    rig.feed.refresh(["REG"])  # 16:00: now watched, with the book already there
    seen = rig.feed.quote("REG")
    assert seen is not None and seen.quote is not None and seen.prints == ()


class RestRig(Rig):
    """A rig whose feed reads REST last NBBOs from `answers` (a symbol missing raises)."""

    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_path)
        self.answers: dict[str, Quote] = {}
        self.asked: list[str] = []
        self.feed = ExtendedWatchFeed(CFG, self.market, self.store, "run1", lambda: self.now,
                                      window_of, last_quote=self.read)

    def read(self, symbol: str) -> Quote:
        self.asked.append(symbol)
        return self.answers[symbol]

    def settle(self) -> None:
        for _ in range(500):
            with self.feed._rest_lock:
                if not self.feed._rest_pending:
                    return
            threading.Event().wait(0.01)
        raise AssertionError("REST reads still pending")


@pytest.fixture
def rest_rig(tmp_path: Path):
    r = RestRig(tmp_path)
    yield r
    r.store.close()


def test_a_quiet_symbol_without_a_stream_book_gets_the_rest_last_nbbo(rest_rig: RestRig) -> None:
    rig = rest_rig
    old = NOW - timedelta(minutes=47)
    rig.answers["ABC"] = Quote("ABC", D("28.36"), D("28.90"), D(1), D(1), old, NOW)
    rig.feed.refresh(["ABC"])  # not acknowledged yet: nothing read
    rig.settle()
    assert rig.asked == []
    rig.ack("ABC")
    rig.feed.refresh(["ABC"])
    rig.settle()
    assert rig.asked == ["ABC"]
    rig.feed.refresh(["ABC"])  # served from the next pass
    seen = rig.feed.quote("ABC")
    assert seen is not None and seen.quote is not None and seen.quote.bid == D("28.36")
    assert rig.asked == ["ABC"]  # a book is there: no further read
    rig.quote(bid="28.40")
    rig.feed.refresh(["ABC"])
    seen = rig.feed.quote("ABC")
    assert seen is not None and seen.quote is not None and seen.quote.bid == D("28.40")


def test_a_failed_rest_read_is_sent_again_only_after_the_retry_pause(rest_rig: RestRig) -> None:
    rig = rest_rig
    rig.ack("ABC")
    rig.feed.refresh(["ABC"])
    rig.settle()
    rig.feed.refresh(["ABC"])
    rig.settle()
    assert rig.asked == ["ABC"]  # failed (no answer), not sent again at once
    seen = rig.feed.quote("ABC")
    assert seen is not None and seen.quote is None
    rig.now = NOW + timedelta(seconds=float(CFG.massive.watch_rest_retry_seconds))
    rig.feed.refresh(["ABC"])
    rig.settle()
    assert rig.asked == ["ABC", "ABC"]


def test_no_rest_read_while_the_stream_is_down(rest_rig: RestRig) -> None:
    rig = rest_rig
    rig.ack("ABC")
    rig.market.connected = False
    rig.feed.refresh(["ABC"])
    rig.settle()
    assert rig.asked == []
