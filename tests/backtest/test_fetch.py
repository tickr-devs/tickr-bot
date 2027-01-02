"""What the nightly fetch reads: the list of stocks, and reads repeated after a failure."""

from __future__ import annotations

from datetime import datetime

import pytest

from tickr.backtest import fetch
from tickr.backtest.errors import BacktestError
from tickr.backtest.massive import HistoryReadFailed, InstrumentPage
from tickr.backtest.settings import load_settings

from .helpers import ROOT, UTC, FakeHistory, cfg, row

SETTINGS = load_settings(ROOT / "config" / "backtest.toml")


def quiet(_text: str) -> None:
    return None


def test_the_list_keeps_the_models_types_and_leaves_out_duplicates():
    pages = {
        None: InstrumentPage((row("AAA"), row("ETF1", sub="ETF"), row("OTC1", exchange="OTC"),
                              row("EUR1", currency="EUR")), "k2"),
        "k2": InstrumentPage((row("DUP", iid="1"), row("DUP", iid="2"), row("BBB"),
                              row("GONE", status=None)), None),
    }
    assert fetch.stocks(FakeHistory(pages, {}, {}), cfg(), SETTINGS, quiet) == {"AAA", "BBB"}
    causes = {r.symbol: fetch.universe_cause(r, cfg(), SETTINGS)
              for page in pages.values() for r in page.rows}
    assert causes == {"AAA": None, "BBB": None, "DUP": None, "ETF1": "SECURITY_TYPE_NOT_ALLOWED",
                      "OTC1": "EXCHANGE_NOT_ALLOWED", "EUR1": "CURRENCY_NOT_ALLOWED",
                      "GONE": "STATUS_NOT_ALLOWED"}


def test_a_repeated_pagination_key_is_refused():
    pages = {None: InstrumentPage((row("AAA"),), "k"), "k": InstrumentPage((), "k")}
    with pytest.raises(BacktestError, match="repeated"):
        fetch.stocks(FakeHistory(pages, {}, {}), cfg(), SETTINGS, quiet)


def test_the_list_is_paged_to_its_end_however_long():
    count = 150
    pages = {None if i == 0 else f"k{i}": InstrumentPage(
        (row(f"S{i:03d}"),), f"k{i + 1}" if i + 1 < count else None) for i in range(count)}
    source = FakeHistory(pages, {}, {})
    assert len(fetch.stocks(source, cfg(), SETTINGS, quiet)) == count
    assert source.requests == count * len(cfg().massive.stock_types)  # each type is listed


def test_a_list_that_brings_nothing_new_is_refused():
    pages = {None: InstrumentPage((row("AAA"),), "k1"), "k1": InstrumentPage((row("AAA"),), "k2"),
             "k2": InstrumentPage((row("BBB"),), None)}
    empty = {None: InstrumentPage((), "k1"), "k1": InstrumentPage((row("AAA"),), None)}
    for stuck in (pages, empty):
        with pytest.raises(BacktestError, match="not advancing"):
            fetch.stocks(FakeHistory(stuck, {}, {}), cfg(), SETTINGS, quiet)


class _Failing(FakeHistory):
    """Minute reads that fail with the given errors first, then answer."""

    def __init__(self, failures):
        super().__init__({}, {}, {})
        self.failures = list(failures)

    def minute_bars(self, symbol, start, end):
        if self.failures:
            failure = self.failures.pop(0)
            self.requests += 1
            raise failure
        self.requests += 1
        return []


START = datetime(2026, 11, 13, 14, 30, tzinfo=UTC)
END = datetime(2026, 11, 13, 21, 0, tzinfo=UTC)


def test_steady_reads_again_after_no_answer_a_429_or_a_server_error():
    source = _Failing([HistoryReadFailed("minutes", "no answer", True),
                       HistoryReadFailed("minutes", "HTTP 503", True)])
    waits: list[float] = []
    assert fetch.Steady(source, SETTINGS, waits.append, quiet).minute_bars("AAA", START, END) == []
    assert source.requests == 3
    assert waits == [SETTINGS.read_failure_wait_seconds] * 2


def _limited() -> HistoryReadFailed:
    return HistoryReadFailed("minutes", "HTTP 429", True, limited=True)


def test_steady_paces_every_read_after_the_first_429():
    source = _Failing([])
    waits: list[float] = []
    steady = fetch.Steady(source, SETTINGS, waits.append, quiet)
    for _ in range(3):
        steady.minute_bars("AAA", START, END)
    assert waits == []  # full speed while nothing is refused
    source.failures = [_limited()]
    for _ in range(3):
        steady.minute_bars("AAA", START, END)
    pace = 60 / SETTINGS.limited_reads_per_minute
    assert waits == [60, pace, pace]


def test_429s_are_failures_in_a_row():
    limit = SETTINGS.read_failures_in_a_row
    waits: list[float] = []
    with pytest.raises(HistoryReadFailed, match="429"):
        fetch.Steady(_Failing([_limited()] * limit), SETTINGS, waits.append,
                     quiet).minute_bars("AAA", START, END)
    assert waits == [60] * (limit - 1)


def test_steady_refuses_after_failures_in_a_row():
    limit = SETTINGS.read_failures_in_a_row
    source = _Failing([HistoryReadFailed("minutes", "no answer", True)] * limit)
    waits: list[float] = []
    with pytest.raises(HistoryReadFailed):
        fetch.Steady(source, SETTINGS, waits.append, quiet).minute_bars("AAA", START, END)
    assert source.requests == limit
    assert len(waits) == limit - 1


def test_steady_passes_a_request_error_through_at_once():
    source = _Failing([HistoryReadFailed("minutes", "HTTP 400", False)])
    waits: list[float] = []
    with pytest.raises(HistoryReadFailed):
        fetch.Steady(source, SETTINGS, waits.append, quiet).minute_bars("AAA", START, END)
    assert source.requests == 1 and waits == []

