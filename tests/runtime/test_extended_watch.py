"""The books a bot-watched stop is checked against (runtime.extended_watch): one extended
snapshot read per pass, liveness per symbol, and no book at all from a read that failed or
an answer that cannot be trusted whole."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

from tickr import config
from tickr.data.base import FakeMarketData
from tickr.runtime.extended_watch import (
    WATCH_READ_ANSWERED,
    WATCH_READ_FAILED,
    ExtendedWatchFeed,
    answer_refusal,
)
from tickr.store import Store
from tickr.types import ExtendedQuote, Quote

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
