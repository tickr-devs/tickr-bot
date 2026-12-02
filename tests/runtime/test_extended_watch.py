"""The books a bot-watched stop is checked against (runtime.extended_watch): one extended
snapshot read per pass, liveness per symbol, and no book at all from a read that failed or
an answer that cannot be trusted whole."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

from tickr import config
from tickr.broker.base import RateLimited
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
    regular_open,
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
    assert gap["covered_to"] == HANDED.isoformat()  # the previous edge, not the page's newest
    assert gap["oldest"] == (NOW - timedelta(milliseconds=count - 1)).isoformat()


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


def budget(rig: Rig, monkeypatch: pytest.MonkeyPatch, sends: int,
           failing: frozenset[str] = frozenset()) -> list[str]:
    """Let `sends` ticks reads go out, then refuse as our budget does; `failing` symbols' sent
    reads fail. Returns the symbols sent, in order."""
    sent: list[str] = []
    real = rig.market.regular_trades

    def read(symbol: str, count: int) -> list[TradePrint]:
        if len(sent) >= sends:
            raise BudgetExhausted("ticks", "window_full", 1.0)
        sent.append(symbol)
        if symbol in failing:
            raise RateLimited("HTTP 429")
        return real(symbol, count)

    monkeypatch.setattr(rig.market, "regular_trades", read)
    return sent


def test_never_tried_first_then_the_longest_since_the_last_attempt(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    for s in ("AAA", "BBB", "CCC"):
        rig.market.set_quote(quote(s, age=1))
    handed = {"AAA": HANDED, "BBB": HANDED, "CCC": HANDED}
    sent = budget(rig, monkeypatch, 2)
    rig.feed.refresh([], handed)  # AAA, BBB; CCC not sent
    rig.mono += 1
    sent.clear()
    rig.feed.refresh([], handed)
    assert sent == ["CCC", "AAA"]  # never tried, then the oldest attempt


def test_a_symbol_whose_reads_fail_goes_to_the_back(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    for s in ("AAA", "BBB", "CCC"):
        rig.market.set_quote(quote(s, age=1))
    handed = {"AAA": HANDED, "BBB": HANDED, "CCC": HANDED}
    sent = budget(rig, monkeypatch, 1, failing=frozenset({"AAA"}))
    order = []
    for _ in range(3):
        sent.clear()
        rig.feed.refresh([], handed)
        order += sent
        rig.mono += 1
    assert order == ["AAA", "BBB", "CCC"]  # AAA failed and waits its turn


def test_a_print_ahead_of_our_clock_refuses_the_answer(rig: Rig) -> None:
    rig.market.set_quote(quote(age=1))
    ahead = float(SKEW) + 5
    rig.market.set_prints("ABC", prints(("9.70", 20), ("9.90", -ahead)))
    rig.feed.refresh(["ABC"], {"ABC": HANDED})
    assert given(rig) == []
    [failed] = journal(rig, TICKS_READ_FAILED)
    assert "ahead of our clock" in failed["cause"]


def test_prints_sharing_a_millisecond_split_over_two_reads_are_given(rig: Rig) -> None:
    rig.market.set_quote(quote(age=1))
    edge = NOW - timedelta(seconds=5)
    rig.market.set_prints("ABC", [TradePrint(D("9.90"), edge)])
    rig.feed.refresh(["ABC"], {"ABC": HANDED})
    rig.market.set_prints("ABC", [TradePrint(D("9.90"), edge), TradePrint(D("9.70"), edge)])
    rig.feed.refresh(["ABC"], {"ABC": HANDED})
    assert "9.70" in given(rig)


def test_a_full_page_starting_at_the_covered_millisecond_is_a_gap(rig: Rig) -> None:
    rig.market.set_quote(quote(age=1))
    count = CFG.session.handed_watch_ticks_count
    rig.market.set_prints("ABC", [TradePrint(D("9.90"), HANDED)] * count)
    rig.feed.refresh(["ABC"], {"ABC": HANDED})
    assert len(journal(rig, TICKS_COVERAGE_GAP)) == 1


def test_a_print_under_the_stop_older_than_liveness_is_still_given(rig: Rig) -> None:
    rig.market.set_quote(quote(age=1))
    rig.market.set_prints("ABC", prints(("9.70", 25)))
    rig.feed.refresh(["ABC"], {"ABC": HANDED})
    seen = rig.feed.quote("ABC")
    assert seen is not None and not seen.feed_alive and given(rig) == ["9.70"]


def test_a_symbol_leaving_the_handed_watch_journals_its_measure(rig: Rig) -> None:
    rig.market.set_quote(quote(age=1))
    rig.feed.refresh(["ABC"], {"ABC": HANDED})
    rig.mono += 7
    rig.feed.refresh(["ABC"], {"ABC": HANDED})
    rig.feed.refresh(["ABC"])
    [summary] = journal(rig, TICKS_SUMMARY)
    assert summary == {"symbol": "ABC", "answered": 2, "failed": 0, "gaps": 0,
                       "longest_between_seconds": 7.0}


def test_an_empty_first_read_keeps_the_open_inclusive(tmp_path: Path) -> None:
    opened = NOW - timedelta(seconds=60)
    r = Rig(tmp_path)
    r.feed.regular_open = lambda _at: opened
    r.market.set_quote(quote(age=1))
    r.feed.refresh(["ABC"], {"ABC": HANDED})  # no regular print yet
    r.market.set_prints("ABC", [TradePrint(D("9.60"), opened)])
    r.feed.refresh(["ABC"], {"ABC": HANDED})
    assert given(r) == ["9.60"]
    r.store.close()


def test_an_open_after_the_hand_over_starts_from_the_hand_over(tmp_path: Path) -> None:
    r = Rig(tmp_path)
    r.feed.regular_open = lambda _at: HANDED + timedelta(seconds=5)
    r.market.set_quote(quote(age=1))
    r.market.set_prints("ABC", prints(("9.60", 29), ("9.70", 20)))  # 1 s after the hand-over
    r.feed.refresh(["ABC"], {"ABC": HANDED})
    assert given(r) == ["9.60", "9.70"]
    r.store.close()


def test_regular_open_comes_from_the_calendar_or_is_unknown() -> None:
    from tickr.runtime import service

    assert regular_open(None, NOW) is None
    calendar = service.load_calendar(CFG)
    day = calendar.day_at(NOW)
    assert regular_open(calendar, NOW) == day.regular_open
    far = NOW + timedelta(days=3650)  # outside the calendar's coverage: refused, unknown
    assert regular_open(calendar, far) is None


def newest(rig: Rig) -> tuple[str, datetime] | None:
    seen = rig.feed.quote("ABC")
    assert seen is not None
    return None if seen.newest_print is None else (str(seen.newest_print[0]),
                                                   seen.newest_print[1])


def test_the_newest_print_is_the_pages_newest_and_the_lowest_of_its_millisecond(
        rig: Rig) -> None:
    rig.market.set_quote(quote(age=1))
    rig.market.set_prints("ABC", prints(("9.80", 5), ("9.90", 2), ("9.85", 2)))
    rig.feed.refresh(["ABC"], {"ABC": HANDED})
    assert newest(rig) == ("9.85", NOW - timedelta(seconds=2))


def test_the_newest_print_is_kept_by_a_read_with_nothing_new_failed_or_not_sent(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    rig.market.set_quote(quote(age=1))
    rig.market.set_prints("ABC", prints(("9.70", 20)))
    rig.feed.refresh(["ABC"], {"ABC": HANDED})
    kept = ("9.70", NOW - timedelta(seconds=20))
    rig.feed.refresh(["ABC"], {"ABC": HANDED})  # answered, nothing new
    assert given(rig) == [] and newest(rig) == kept
    rig.market.set_prints("ABC", prints(("9.70", 20), ("9.95", -(float(SKEW) + 5))))
    rig.feed.refresh(["ABC"], {"ABC": HANDED})  # a print ahead of our clock: failed
    assert given(rig) == [] and newest(rig) == kept
    real = rig.market.regular_trades
    for error in (RateLimited("HTTP 429"), BudgetExhausted("ticks", "window_full", 1.0)):
        def refuse(symbol: str, count: int, error: Exception = error) -> list[TradePrint]:
            raise error
        monkeypatch.setattr(rig.market, "regular_trades", refuse)
        rig.feed.refresh(["ABC"], {"ABC": HANDED})  # failed, then not sent
        assert given(rig) == [] and newest(rig) == kept
    monkeypatch.setattr(rig.market, "regular_trades", real)
