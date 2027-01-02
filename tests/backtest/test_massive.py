"""The backtest's Massive history source over a scripted wire: requests, parsing, refusals."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.parse
from dataclasses import replace
from datetime import date, datetime, time
from decimal import Decimal

import pytest

from tickr.backtest.massive import ACTIVE, HistoryReadFailed, MassiveHistory
from tickr.backtest.settings import load_settings

from .helpers import NY, ROOT, cfg

SETTINGS = load_settings(ROOT / "config" / "backtest.toml")
KEY = "api-canary-7"


@pytest.fixture
def creds(monkeypatch):
    monkeypatch.setenv(cfg().massive.api_key_variable, KEY)


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class Wire:
    """Stand-in for urlopen: path (without query) -> JSON body, or an HTTP status code."""

    def __init__(self, routes):
        self.routes = routes
        self.requests: list[urllib.parse.SplitResult] = []
        self.headers: list[dict] = []

    def __call__(self, request, timeout):
        parts = urllib.parse.urlsplit(request.full_url)
        self.requests.append(parts)
        self.headers.append(dict(request.header_items()))
        answer = self.routes.get(parts.path)
        if answer is None or isinstance(answer, int):
            raise urllib.error.HTTPError(request.full_url, answer or 404, "x", {}, None)
        if callable(answer):
            answer = answer(parts)
        return Response(json.dumps(answer).encode())


def source(wire, raw_dir=None) -> MassiveHistory:
    return MassiveHistory(cfg(), SETTINGS, opener=wire, raw_dir=raw_dir)


def ms(at: datetime) -> int:
    return int(at.timestamp() * 1000)


def ny(day: date, hour: int, minute: int) -> datetime:
    return datetime.combine(day, time(hour, minute), NY)


def test_instruments_page_by_cursor_and_map_massive_rows(creds):
    host = cfg().massive.api_host
    wire = Wire({"/v3/reference/tickers": lambda parts: {
        "status": "OK",
        "results": [{"ticker": "AAA", "primary_exchange": "XNAS", "currency_name": "usd",
                     "type": "CS", "active": True}],
        "next_url": None if "cursor=c2" in parts.query
        else f"https://{host}/v3/reference/tickers?cursor=c2"}})
    history = source(wire)
    first = history.instruments("CS", None)
    assert first.next_key == "c2"
    assert first.rows[0].symbol == "AAA" and first.rows[0].currency == "USD"
    assert first.rows[0].status == ACTIVE and first.rows[0].exchange_code == "XNAS"
    assert history.instruments("CS", "c2").next_key is None
    query = urllib.parse.parse_qs(wire.requests[0].query)
    assert query["type"] == ["CS"] and query["active"] == ["true"]
    assert wire.headers[0]["Authorization"] == f"Bearer {KEY}"
    assert history.requests == 2


def test_a_next_page_on_another_host_is_refused(creds):
    wire = Wire({"/v3/reference/tickers": {"status": "OK", "results": [],
                                           "next_url": "https://evil.example/x?cursor=c"}})
    with pytest.raises(HistoryReadFailed, match="cursor on the api host"):
        source(wire).instruments("CS", None)


DAY = date(2026, 11, 13)
GROUPED = f"/v2/aggs/grouped/locale/us/market/stocks/{DAY.isoformat()}"
LABEL = ms(datetime.combine(DAY, time(0), NY))


def grouped(**changed) -> dict:
    return {"T": "AAA", "o": 10, "h": 11.5, "l": 9.5, "c": 11, "v": 1000, "t": LABEL, **changed}


def test_one_request_reads_the_daily_bars_of_the_whole_market(creds):
    wire = Wire({GROUPED: {"status": "OK", "results": [grouped(), grouped(T="ZZZ", c=10)]}})
    history = source(wire)
    bars = history.market_day(DAY, adjusted=True)
    assert sorted(bars) == ["AAA", "ZZZ"] and history.requests == 1
    assert (bars["AAA"].high, bars["AAA"].close) == (Decimal("11.5"), Decimal(11))
    history.market_day(DAY, adjusted=False)
    asked = [urllib.parse.parse_qs(r.query) for r in wire.requests]
    assert [q["adjusted"] for q in asked] == [["true"], ["false"]]
    assert asked[0]["include_otc"] == ["false"]


@pytest.mark.parametrize(("rows", "cause"), [
    ([grouped(t=LABEL - 1)], "labelled"), ([grouped(), grouped()], "twice"),
    ([grouped(h=None)], "field h"), ([{"o": 1}], "without a ticker")])
def test_a_daily_answer_that_cannot_be_is_refused(creds, rows, cause):
    with pytest.raises(HistoryReadFailed, match=cause):
        source(Wire({GROUPED: {"status": "OK", "results": rows}})).market_day(DAY, False)


START, END = ny(DAY, 4, 0), ny(DAY, 20, 0)
MINUTES = f"/v2/aggs/ticker/AAA/range/1/minute/{ms(START)}/{ms(END) - 1}"


def minutes(*times: datetime) -> dict:
    return {"status": "OK", "results": [
        {"o": 1.5, "h": 2, "l": 1, "c": 1.75, "v": 300, "t": ms(at)} for at in times]}


def test_minute_bars_of_all_hours_come_back_as_traded_oldest_first(creds):
    wire = Wire({MINUTES: minutes(ny(DAY, 4, 0), ny(DAY, 9, 30), ny(DAY, 19, 59), END)})
    bars = source(wire).minute_bars("AAA", START, END)
    assert [b.start.astimezone(NY).time() for b in bars] == [time(4), time(9, 30), time(19, 59)]
    assert bars[0].close == Decimal("1.75") and bars[0].start.tzinfo is not None
    query = urllib.parse.parse_qs(wire.requests[0].query)
    assert query["adjusted"] == ["false"] and query["sort"] == ["asc"]
    assert query["limit"] == [str(SETTINGS.minute_page_limit)]


def test_minute_bars_out_of_order_or_cut_at_the_limit_are_refused(creds):
    for times in ((ny(DAY, 9, 31), ny(DAY, 9, 30)), (ny(DAY, 9, 30), ny(DAY, 9, 30))):
        with pytest.raises(HistoryReadFailed, match="out of order"):
            source(Wire({MINUTES: minutes(*times)})).minute_bars("AAA", START, END)
    wire = Wire({MINUTES: minutes(ny(DAY, 9, 30), ny(DAY, 9, 31))})
    small = MassiveHistory(cfg(), replace(SETTINGS, minute_page_limit=2), opener=wire)
    with pytest.raises(HistoryReadFailed, match="2 rows, the most one read may hold"):
        small.minute_bars("AAA", START, END)


def test_an_unknown_symbol_is_an_empty_answer(creds):
    wire = Wire({MINUTES: {"status": "OK", "resultsCount": 0}})
    assert source(wire).minute_bars("AAA", START, END) == []


@pytest.mark.parametrize(("status", "transient"), [(429, True), (503, True), (403, False)])
def test_http_failures_say_whether_a_repeat_may_succeed(creds, status, transient):
    with pytest.raises(HistoryReadFailed) as caught:
        source(Wire({GROUPED: status})).market_day(DAY, False)
    assert caught.value.transient is transient
    assert caught.value.limited is (status == 429)


def test_an_answer_that_is_not_ok_is_refused(creds, tmp_path):
    wire = Wire({GROUPED: {"status": "ERROR", "error": "x"}})
    with pytest.raises(HistoryReadFailed, match="ERROR"):
        source(wire, tmp_path).market_day(DAY, False)
    saved = list(tmp_path.glob("*-daily.json"))
    assert len(saved) == 1 and KEY not in saved[0].read_text()


def test_raw_answers_are_kept_as_received(creds, tmp_path):
    body = {"status": "OK", "results": [grouped(c=1.5, v=10.5)]}
    source(Wire({GROUPED: body}), tmp_path).market_day(DAY, False)
    (saved,) = tmp_path.glob("*-daily.json")
    assert json.loads(saved.read_text()) == body  # numbers stay numbers


def test_a_missing_key_is_named_never_valued(monkeypatch):
    monkeypatch.delenv(cfg().massive.api_key_variable, raising=False)
    with pytest.raises(HistoryReadFailed, match=cfg().massive.api_key_variable):
        source(Wire({})).instruments("CS", None)


def test_the_cli_builds_the_massive_source():
    from tickr.backtest import __main__ as cli

    built = cli._history(cfg(), SETTINGS, ROOT / "unused-raw")
    assert isinstance(built, MassiveHistory)
