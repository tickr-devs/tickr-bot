"""The backtest's Massive history source over a scripted wire: requests, parsing, refusals."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.parse
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import pytest

from tickr.backtest import fetch
from tickr.backtest.massive import ACTIVE, HistoryReadFailed, MassiveHistory
from tickr.backtest.settings import load_settings

from .helpers import NY, ROOT, calendar, cfg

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
    return MassiveHistory(cfg(), SETTINGS, calendar(), opener=wire, raw_dir=raw_dir)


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


def test_daily_bars_read_each_session_once_for_the_whole_market(creds):
    days = [date(2026, 11, 12), date(2026, 11, 13)]

    def grouped(day):
        label = ms(datetime.combine(day, time(0), NY))
        return {"status": "OK", "results": [
            {"T": "AAA", "o": 10, "h": 11.5, "l": 9.5, "c": 11, "v": 1000, "t": label},
            {"T": "ZZZ", "o": 1, "h": 1, "l": 1, "c": 1, "v": 1, "t": label}]}

    wire = Wire({f"/v2/aggs/grouped/locale/us/market/stocks/{d.isoformat()}": grouped(d)
                 for d in days})
    history = source(wire)
    end = datetime.combine(days[-1] + timedelta(days=1), time(0), NY)
    bars = history.daily_bars(["AAA"], end, 2)
    assert [(b.symbol, b.time.astimezone(NY).date()) for b in bars] == [
        ("AAA", days[0]), ("AAA", days[1])]
    assert bars[0].high == Decimal("11.5")
    history.daily_bars(["ZZZ"], end, 2)
    assert history.requests == 2  # the second chunk reuses the sessions already read
    query = urllib.parse.parse_qs(wire.requests[0].query)
    assert query["adjusted"] == ["true"]
    records = fetch.daily_records(bars, fetch.daily_window(calendar(), days[1], days[1], 14))
    assert [r["date"] for r in records] == ["2026-11-12", "2026-11-13"]


def test_daily_bars_of_an_older_window_are_not_kept(creds):
    days = [date(2026, 11, 11), date(2026, 11, 12), date(2026, 11, 13)]
    paths = [f"/v2/aggs/grouped/locale/us/market/stocks/{d.isoformat()}" for d in days]
    wire = Wire({path: {"status": "OK", "results": [
        {"T": "AAA", "o": 1, "h": 1, "l": 1, "c": 1, "v": 1,
         "t": ms(datetime.combine(d, time(0), NY))}]} for path, d in zip(paths, days, strict=True)})
    history = source(wire)
    for last in days[1:]:
        for symbols in (["AAA"], ["ZZZ"]):  # two chunks of symbols per window
            history.daily_bars(symbols, datetime.combine(last + timedelta(days=1), time(0), NY), 2)
    # The day both windows share is read once; only the newer window's days stay in memory.
    assert [r.path for r in wire.requests] == paths
    assert sorted(history._grouped) == days[1:]


def test_a_daily_bar_labelled_on_another_day_is_refused(creds):
    day = date(2026, 11, 13)
    wire = Wire({f"/v2/aggs/grouped/locale/us/market/stocks/{day.isoformat()}": {
        "status": "OK", "results": [{"T": "AAA", "o": 1, "h": 1, "l": 1, "c": 1, "v": 1,
                                     "t": ms(datetime.combine(day, time(0), NY)) - 1}]}})
    with pytest.raises(HistoryReadFailed, match="labelled"):
        source(wire).daily_bars(["AAA"], datetime.combine(day + timedelta(days=1), time(0), NY),
                                1)


def test_minute_bars_keep_the_newest_regular_session_bars_before_the_end(creds):
    day = date(2026, 11, 13)
    rows = [ny(day, 16, 30), ny(day, 15, 59), ny(day, 15, 58), ny(day, 9, 30), ny(day, 8, 0)]
    path = None

    def answer(parts):
        nonlocal path
        path = parts
        return {"status": "OK", "results": [
            {"o": 1.5, "h": 2, "l": 1, "c": 1.75, "v": 300, "t": ms(at)} for at in rows]}

    end = ny(day, 16, 0)
    start = end - timedelta(days=cfg().market_data.history_max_lookback_days)
    route = f"/v2/aggs/ticker/AAA/range/1/minute/{ms(start)}/{ms(end) - 1}"
    history = source(Wire({route: answer}))
    bars = history.minute_bars(["AAA"], end, 2)
    assert [b.start.astimezone(NY).time() for b in bars] == [time(15, 58), time(15, 59)]
    assert bars[0].close == Decimal("1.75") and bars[0].start.tzinfo is not None
    query = urllib.parse.parse_qs(path.query)
    assert query["adjusted"] == ["false"] and query["sort"] == ["desc"]
    assert query["limit"] == [str(SETTINGS.minute_page_limit)]
    # Asked for more than the session holds: only the regular-session bars come back.
    assert [b.start.astimezone(NY).time() for b in history.minute_bars(["AAA"], end, 10)] == [
        time(9, 30), time(15, 58), time(15, 59)]


def test_an_unknown_symbol_is_an_empty_answer(creds):
    end = ny(date(2026, 11, 13), 16, 0)
    start = end - timedelta(days=cfg().market_data.history_max_lookback_days)
    route = f"/v2/aggs/ticker/NONE/range/1/minute/{ms(start)}/{ms(end) - 1}"
    assert source(Wire({route: {"status": "OK", "resultsCount": 0}})).minute_bars(
        ["NONE"], end, 5) == []


@pytest.mark.parametrize(("status", "transient"), [(429, True), (503, True), (403, False)])
def test_http_failures_say_whether_a_repeat_may_succeed(creds, status, transient):
    day = date(2026, 11, 13)
    wire = Wire({f"/v2/aggs/grouped/locale/us/market/stocks/{day.isoformat()}": status})
    with pytest.raises(HistoryReadFailed) as caught:
        source(wire).daily_bars([], datetime.combine(day + timedelta(days=1), time(0), NY), 1)
    assert caught.value.transient is transient
    assert caught.value.limited is (status == 429)


def test_an_answer_that_is_not_ok_is_refused(creds, tmp_path):
    day = date(2026, 11, 13)
    wire = Wire({f"/v2/aggs/grouped/locale/us/market/stocks/{day.isoformat()}": {
        "status": "ERROR", "error": "x"}})
    with pytest.raises(HistoryReadFailed, match="ERROR"):
        source(wire, tmp_path).daily_bars(
            [], datetime.combine(day + timedelta(days=1), time(0), NY), 1)
    saved = list(tmp_path.glob("*-daily.json"))
    assert len(saved) == 1 and KEY not in saved[0].read_text()



def test_raw_answers_are_kept_as_received(creds, tmp_path):
    day = date(2026, 11, 13)
    label = ms(datetime.combine(day, time(0), NY))
    body = {"status": "OK", "results": [{"T": "AAA", "o": 1.25, "h": 1.5, "l": 1, "c": 1.5,
                                         "v": 10.5, "t": label}]}
    wire = Wire({f"/v2/aggs/grouped/locale/us/market/stocks/{day.isoformat()}": body})
    source(wire, tmp_path).daily_bars(
        ["AAA"], datetime.combine(day + timedelta(days=1), time(0), NY), 1)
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
