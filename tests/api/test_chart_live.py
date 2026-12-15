"""GET /chart/live: the bot's newest minutes of a symbol, the charted symbols' wants file."""

from __future__ import annotations

import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from tickr import config
from tickr.api import contract
from tickr.api.chart import ChartRefused
from tickr.api.chart_live import LiveCharts
from tickr.api.contract import ChartSession
from tickr.api.server import make_server, settings_from_config

from .schema_check import errors
from .test_server import ROOT, Clock, doc, request, schema

CALENDAR_DIR = ROOT / "config" / "calendar"
NOW = datetime(2026, 11, 16, 14, 31, 40, tzinfo=UTC)  # 09:31:40 New York, a Monday


def minute(start: datetime, close: str, final: bool) -> contract.LiveMinute:
    return contract.LiveMinute(start, D("10"), D("11"), D("9"), D(close), D(500), final)


MINUTES = (minute(datetime(2026, 11, 16, 14, 29, tzinfo=UTC), "10.1", True),
           minute(datetime(2026, 11, 16, 14, 30, tzinfo=UTC), "10.2", False),
           minute(datetime(2026, 11, 16, 14, 31, tzinfo=UTC), "10.3", False))


@pytest.fixture
def charts(tmp_path):
    cfg = config.load(ROOT / "config" / "bot.toml", root=tmp_path)
    settings = settings_from_config(cfg).chart_live
    return LiveCharts(replace(settings, calendar_dir=CALENDAR_DIR))


def write_minutes(charts: LiveCharts, at: datetime = NOW - timedelta(seconds=1),
                  minutes: tuple[contract.LiveMinute, ...] = MINUTES) -> None:
    path = charts.settings.minutes_path
    path.parent.mkdir(parents=True, exist_ok=True)
    contract.write_chart_live(path, contract.ChartLiveV1(
        at, (contract.LiveSymbolMinutes("ABCD", minutes),)))


def test_the_minutes_are_placed_in_their_sessions_and_the_forming_one_is_apart(charts):
    write_minutes(charts)
    answer = charts.answer("ABCD", NOW)
    assert [(c.start.minute, c.close, c.extended, c.session) for c in answer.closed] == [
        (29, D("10.1"), True, ChartSession.PRE), (30, D("10.2"), False, ChartSession.REGULAR)]
    assert answer.forming is not None and answer.forming.close == D("10.3")
    assert answer.forming_ends_at == datetime(2026, 11, 16, 14, 32, tzinfo=UTC)
    assert answer.written_at == NOW - timedelta(seconds=1)


def test_a_symbol_the_bot_does_not_hold_yet_has_no_minutes(charts):
    write_minutes(charts)
    answer = charts.answer("WXYZ", NOW)
    assert (answer.closed, answer.forming) == ((), None)


def test_each_ask_is_in_the_wants_file_and_rewritten_at_most_every_write_interval(charts):
    write_minutes(charts)
    charts.answer("ABCD", NOW)
    wants = contract.read_chart_wants(charts.settings.wants_path)
    assert wants.wants == (contract.ChartWant("ABCD", NOW),)
    charts.answer("ABCD", NOW + timedelta(milliseconds=500))  # within the interval: kept
    assert contract.read_chart_wants(charts.settings.wants_path) == wants
    charts.answer("EFGH", NOW + timedelta(milliseconds=600))  # a new symbol: written at once
    assert [w.symbol for w in contract.read_chart_wants(
        charts.settings.wants_path).wants] == ["ABCD", "EFGH"]


def test_a_new_symbol_past_the_most_charted_is_refused_until_one_lapses(charts):
    write_minutes(charts)
    charts.settings = replace(charts.settings, most=1)
    charts.answer("ABCD", NOW)
    with pytest.raises(ChartRefused, match="charted live at once") as refused:
        charts.answer("EFGH", NOW)
    assert refused.value.error == "unavailable"
    charts.answer("ABCD", NOW)  # the charted one is still served
    lapsed = NOW + charts.settings.want_for + timedelta(seconds=1)
    write_minutes(charts, at=lapsed)
    charts.answer("EFGH", lapsed)
    assert [w.symbol for w in contract.read_chart_wants(
        charts.settings.wants_path).wants] == ["EFGH"]


def test_a_missing_old_or_bad_minutes_file_is_unavailable(charts):
    with pytest.raises(ChartRefused, match="has not written"):
        charts.answer("ABCD", NOW)
    write_minutes(charts, at=NOW - charts.settings.stale - timedelta(seconds=1))
    with pytest.raises(ChartRefused, match="not current"):
        charts.answer("ABCD", NOW)
    charts.settings.minutes_path.write_text("{", "utf-8")
    with pytest.raises(ChartRefused, match="invalid"):
        charts.answer("ABCD", NOW)
    with pytest.raises(ChartRefused, match="upper-case") as bad:
        charts.answer("abcd", NOW)
    assert bad.value.error == "bad_request"


def test_a_minute_outside_the_sessions_is_left_out(charts):
    late = minute(datetime(2026, 11, 17, 1, 30, tzinfo=UTC), "10.4", True)  # 20:30 New York
    write_minutes(charts, minutes=(late,))
    assert charts.answer("ABCD", NOW).closed == ()


@pytest.fixture
def served(tmp_path):
    cfg = config.load(ROOT / "config" / "bot.toml", root=tmp_path)
    settings = settings_from_config(cfg)
    settings = replace(settings, port=0,
                       chart_live=replace(settings.chart_live, calendar_dir=CALENDAR_DIR))
    server = make_server(settings, Clock(NOW))
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def test_the_route_serves_the_schema_and_refuses_with_its_cause(served):
    resp, payload = request(served, "GET", "/chart/live?symbol=ABCD")
    assert resp.status == 503
    assert "has not written" in doc(payload)["cause"]
    write_minutes(served.chart_live)
    resp, payload = request(served, "GET", "/chart/live?symbol=ABCD")
    assert resp.status == 200
    body = doc(payload)
    assert errors(schema("chart-live-response-v1"), body) == []
    assert body["forming"]["close"] == "10.3"
    resp, _ = request(served, "GET", "/chart/live?symbol=ABCD&interval=1m")
    assert resp.status == 400


def test_the_first_ask_after_an_idle_stretch_is_served_while_the_bot_runs(charts):
    path = charts.settings.minutes_path
    path.parent.mkdir(parents=True, exist_ok=True)
    # Nothing was charted: the bot still rewrites an empty file every pass.
    contract.write_chart_live(path, contract.ChartLiveV1(NOW - timedelta(seconds=1), ()))
    answer = charts.answer("ABCD", NOW)
    assert (answer.closed, answer.forming) == ((), None)
