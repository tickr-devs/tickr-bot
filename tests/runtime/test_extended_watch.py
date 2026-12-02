"""The books a bot-watched stop is checked against (runtime.extended_watch): one extended
snapshot read per pass, liveness per symbol, and no book at all from a read that failed or
an answer that cannot be trusted whole."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

from tickr import config
from tickr.broker.budget import BudgetExhausted
from tickr.data.base import FakeMarketData
from tickr.runtime.extended_watch import (
    TICKS_COVERAGE_GAP,
    TICKS_NOT_SENT,
    TICKS_READ_FAILED,
    TICKS_SUMMARY,
    WATCH_READ_ANSWERED,
    WATCH_READ_FAILED,
    ExtendedWatchFeed,
    answer_refusal,
)
from tickr.store import Store
from tickr.types import ExtendedQuote, Quote, TradePrint

ROOT = Path(__file__).resolve().parents[2]
CFG = config.load(ROOT / "config" / "bot.toml")
LIVE = float(CFG.session.extended_liveness_seconds)
GAP = float(CFG.session.extended_watch_max_gap_seconds)
SKEW = CFG.risk.max_clock_skew_seconds
NOW = datetime(2026, 11, 19, 23, 30, tzinfo=UTC)


def quote(symbol: str = "ABC", age: float = 60) -> Quote:
    at = NOW - timedelta(seconds=age)
    return Quote(symbol, D("9.90"), D("9.95"), D(100), D(100), at, NOW)


class Rig:
    def __init__(self, tmp_path: Path) -> None:
        self.market = FakeMarketData()
        self.mono = 100.0
        self.now = NOW
        self.store = Store.open(tmp_path / "db.sqlite3", busy_timeout_seconds=0)
        self.feed = ExtendedWatchFeed(CFG, self.market, self.store, "run1", lambda: self.now,
                                      lambda: self.mono)


@pytest.fixture
def rig(tmp_path: Path):
    r = Rig(tmp_path)
    yield r
    r.store.close()


def test_a_recent_trade_of_the_symbol_proves_it_live(rig: Rig) -> None:
    rig.market.set_quote(quote())
    rig.market.set_last_trade("ABC", D("9.91"), NOW - timedelta(seconds=LIVE))
    rig.feed.refresh(["ABC"])
    seen = rig.feed.quote("ABC")
    assert seen is not None and seen.feed_alive
    assert seen.quote.bid == D("9.90")


@pytest.mark.parametrize("last", [None, NOW - timedelta(seconds=LIVE + 1)])
def test_no_recent_trade_is_no_proof(rig: Rig, last: datetime | None) -> None:
    rig.market.set_quote(quote())
    if last is not None:
        rig.market.set_last_trade("ABC", D("9.91"), last)
    rig.feed.refresh(["ABC"])
    seen = rig.feed.quote("ABC")
    assert seen is not None and not seen.feed_alive


def test_one_read_for_every_watched_symbol_and_none_without_one(rig: Rig) -> None:
    for s in ("ABC", "XYZ"):
        rig.market.set_quote(quote(s))
    rig.feed.refresh(["XYZ", "ABC", "ABC"])
    assert rig.market.calls == [("extended_snapshot", ("ABC", "XYZ"))]
    rig.feed.refresh([])
    assert len(rig.market.calls) == 1
    assert rig.feed.quote("ABC") is None


def test_a_symbol_without_a_book_has_no_quote(rig: Rig) -> None:
    rig.feed.refresh(["ABC"])
    assert rig.feed.quote("ABC") is None


def test_a_failed_read_leaves_no_book_and_is_journaled_once(rig: Rig) -> None:
    rig.market.set_quote(quote())
    rig.feed.refresh(["ABC"])
    rig.market.limit("extended_snapshot", 1)
    rig.feed.refresh(["ABC"])
    rig.feed.refresh(["ABC"])
    assert rig.feed.quote("ABC") is None
    assert len(rig.store.journal(WATCH_READ_FAILED)) == 1
    rig.market.limit("extended_snapshot", 99)
    rig.feed.refresh(["ABC"])
    assert rig.feed.quote("ABC") is not None
    assert len(rig.store.journal(WATCH_READ_ANSWERED)) == 1


def test_a_result_older_than_the_watch_gap_is_not_given_out(rig: Rig) -> None:
    rig.market.set_quote(quote())
    rig.feed.refresh(["ABC"])
    rig.mono += GAP + 1
    assert rig.feed.quote("ABC") is None


def ext(symbol: str = "ABC", price: str | None = None,
        at: datetime | None = None) -> ExtendedQuote:
    return ExtendedQuote(quote(symbol), None if price is None else D(price), at)


@pytest.mark.parametrize(("found", "cause"), [
    ([ext(), ext()], "answered twice"),
    ([ext("XYZ")], "not asked for"),
    ([ext(price="0", at=NOW)], "not above 0"),
    ([ext(price="-1", at=NOW)], "not above 0"),
    ([ext(price="9.9", at=NOW + timedelta(seconds=float(SKEW) + 1))], "ahead of our clock"),
])
def test_an_answer_that_cannot_be_trusted_whole_is_refused(found, cause: str) -> None:
    assert cause in (answer_refusal(["ABC"], found, NOW, SKEW) or "")


def test_a_trusted_answer_passes() -> None:
    assert answer_refusal(["ABC"], [ext(price="9.9", at=NOW)], NOW, SKEW) is None


def test_a_refused_answer_leaves_no_book(rig: Rig) -> None:
    rig.market.set_quote(quote())
    rig.market.set_last_trade("ABC", D(0), NOW)
    rig.feed.refresh(["ABC"])
    assert rig.feed.quote("ABC") is None
    assert "not above 0" in rig.store.journal(WATCH_READ_FAILED)[0].body["cause"]


def test_any_failure_of_the_read_is_no_book(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    rig.market.set_quote(quote())
    rig.feed.refresh(["ABC"])

    def broken(_symbols: object) -> list[ExtendedQuote]:
        raise KeyError("odd adapter failure")

    monkeypatch.setattr(rig.market, "extended_snapshot", broken)
    rig.feed.refresh(["ABC"])
    assert rig.feed.quote("ABC") is None
    assert rig.store.journal(WATCH_READ_FAILED)[0].body["cause"] == "read failed: KeyError"


# --- a trade handed to the regular session: its trade comes from the ticks read -------------

HANDED = NOW - timedelta(seconds=30)  # the hand-over began


def prints(*pairs: tuple[str, float]) -> list[TradePrint]:
    """(price, seconds before NOW) -> prints."""
    return [TradePrint(D(p), NOW - timedelta(seconds=ago)) for p, ago in pairs]


def journal(rig: Rig, kind: str) -> list[dict]:
    return [r.body for r in rig.store.journal(kind)]


def given(rig: Rig, symbol: str = "ABC") -> list[str]:
    seen = rig.feed.quote(symbol)
    assert seen is not None  # the book is kept whatever the ticks read did
    return [str(price) for price, _ in seen.prints]


def test_a_handed_symbol_gets_the_prints_since_the_hand_over_never_the_snapshot_trade(
        rig: Rig) -> None:
    rig.market.set_quote(quote(age=1))
    rig.market.set_last_trade("ABC", D("9.99"), NOW - timedelta(seconds=40))  # pre-market
    rig.market.set_prints("ABC", prints(("9.80", 50), ("9.70", 20), ("9.92", 2)))
    rig.feed.refresh(["ABC"], {"ABC": HANDED})
    seen = rig.feed.quote("ABC")
    assert seen is not None and seen.last_price is None  # never the snapshot's trade
    assert given(rig) == ["9.70", "9.92"]  # 9.80 was before the hand-over
    assert seen.feed_alive  # the newest print, 2 s old


def test_the_first_read_covers_from_the_regular_open_inclusive(tmp_path: Path) -> None:
    opened = NOW - timedelta(seconds=60)
    r = Rig(tmp_path)
    r.feed.regular_open = lambda _at: opened
    r.market.set_quote(quote(age=1))
    r.market.set_prints("ABC", prints(("9.60", 60), ("9.65", 59), ("9.92", 2)))  # the cross
    r.feed.refresh(["ABC"], {"ABC": HANDED})
    assert given(r) == ["9.60", "9.65", "9.92"]
    r.store.close()


def test_the_next_read_gives_only_what_came_after_the_last_one(rig: Rig) -> None:
    rig.market.set_quote(quote(age=1))
    rig.market.set_prints("ABC", prints(("9.70", 20)))
    rig.feed.refresh(["ABC"], {"ABC": HANDED})
    rig.market.set_prints("ABC", prints(("9.70", 20), ("9.90", 5), ("9.85", 3)))
    rig.feed.refresh(["ABC"], {"ABC": HANDED})
    assert given(rig) == ["9.90", "9.85"]


def test_a_full_page_that_does_not_reach_back_still_gives_its_prints_and_is_journaled(
        rig: Rig) -> None:
    rig.market.set_quote(quote(age=1))
    count = CFG.session.handed_watch_ticks_count
    rig.market.set_prints("ABC", [TradePrint(D("9.90"), NOW - timedelta(milliseconds=i))
                                  for i in range(count)])
    rig.feed.refresh(["ABC"], {"ABC": HANDED})
    assert len(given(rig)) == count  # the book and the page's prints, not blind
    [gap] = journal(rig, TICKS_COVERAGE_GAP)
    assert gap["symbol"] == "ABC" and gap["prints"] == count


def test_a_sent_read_that_failed_gives_no_prints_keeps_the_book_journaled_once(
        rig: Rig) -> None:
    rig.market.set_quote(quote(age=1))
    rig.market.limit("regular_trades", 0)  # a 429 from the provider
    rig.feed.refresh(["ABC"], {"ABC": HANDED})
    rig.feed.refresh(["ABC"], {"ABC": HANDED})
    assert given(rig) == []
    assert journal(rig, TICKS_READ_FAILED) == [{"symbol": "ABC", "cause": "RateLimited"}]


def test_a_read_the_budget_did_not_send_keeps_the_last_answer_and_is_journaled_once(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    rig.market.set_quote(quote(age=1))
    rig.market.set_prints("ABC", prints(("9.70", 20)))
    rig.feed.refresh(["ABC"], {"ABC": HANDED})

    def refused(symbol: str, count: int) -> list[TradePrint]:
        raise BudgetExhausted("ticks", "window_full", 1.0)

    monkeypatch.setattr(rig.market, "regular_trades", refused)
    rig.feed.refresh(["ABC"], {"ABC": HANDED})
    rig.feed.refresh(["ABC"], {"ABC": HANDED})
    assert given(rig) == ["9.70"]  # counted by time once, whatever how often it is served
    assert len(journal(rig, TICKS_NOT_SENT)) == 1


def test_symbols_never_answered_go_first_then_the_oldest_answered(rig: Rig) -> None:
    for s in ("AAA", "BBB", "CCC"):
        rig.market.set_quote(quote(s, age=1))
    rig.feed.refresh([], {"BBB": HANDED, "CCC": HANDED})  # CCC answered at 100, BBB too
    rig.mono += 1
    rig.market.limit("regular_trades", 3)  # AAA (never answered) is read first; BBB, CCC fail
    rig.feed.refresh([], {"AAA": HANDED, "BBB": HANDED, "CCC": HANDED})
    rig.mono += 1
    rig.market.limit("regular_trades", 6)
    rig.market.calls.clear()
    rig.feed.refresh([], {"AAA": HANDED, "BBB": HANDED, "CCC": HANDED})
    # oldest answered first: BBB and CCC at 100, then AAA at 101
    assert [a for m, a in rig.market.calls if m == "regular_trades"] == [
        ("BBB",), ("CCC",), ("AAA",)]


def test_a_symbol_leaving_the_handed_watch_journals_its_measure(rig: Rig) -> None:
    rig.market.set_quote(quote(age=1))
    rig.feed.refresh(["ABC"], {"ABC": HANDED})
    rig.mono += 7
    rig.feed.refresh(["ABC"], {"ABC": HANDED})
    rig.feed.refresh(["ABC"])
    [summary] = journal(rig, TICKS_SUMMARY)
    assert summary == {"symbol": "ABC", "answered": 2, "failed": 0, "gaps": 0,
                       "longest_between_seconds": 7.0}
