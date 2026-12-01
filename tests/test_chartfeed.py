"""The chart feed: the API's chart reads bars through files; only the feed holds a Webull client."""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal as D
from pathlib import Path

import pytest

from tickr import chartfeed, config
from tickr.api import contract
from tickr.broker.base import BrokerError
from tickr.broker.budget import BudgetExhausted
from tickr.data.base import BarSpan, FakeMarketData, SessionBar, SourceRefused
from tickr.types import Bar

ROOT = Path(__file__).resolve().parents[1]
END = datetime(2026, 11, 16, 15, 0, tzinfo=UTC)



def _paths(tmp_path: Path) -> chartfeed.FeedPaths:
    paths = chartfeed.FeedPaths(tmp_path / "feed")
    for folder in (paths.requests, paths.answers):
        folder.mkdir(parents=True)
    return paths


def _bar(symbol: str = "ABCD") -> SessionBar:
    return SessionBar(Bar(symbol, datetime(2026, 11, 16, 14, 30, tzinfo=UTC), D("10.1"),
                          D("10.5"), D("10"), D("10.2"), D("300")), "RTH")


def _request(paths: chartfeed.FeedPaths, body: object, name: str = "a" * 32) -> str:
    (paths.requests / f"{name}.json").write_text(json.dumps(body), "utf-8")
    return f"{name}.json"


GOOD = {"symbol": "ABCD", "span": "M1", "end": contract.format_time(END), "count": 10}


@pytest.mark.parametrize("body, cause", [
    ({**GOOD, "extra": 1}, "keys"),
    ({k: v for k, v in GOOD.items() if k != "count"}, "keys"),
    ({**GOOD, "symbol": "../etc"}, "symbol"),
    ({**GOOD, "symbol": "abcd"}, "symbol"),
    ({**GOOD, "span": "H1"}, "span"),
    ({**GOOD, "end": "yesterday"}, "end"),
    ({**GOOD, "count": 0}, "count"),
    ({**GOOD, "count": 1201}, "count"),
    ({**GOOD, "count": True}, "count"),
    ([1, 2], "keys"),
])
def test_a_request_the_feed_cannot_read_is_refused_and_reads_nothing(tmp_path, body, cause):
    paths = _paths(tmp_path)
    fake = FakeMarketData("fake")
    name = _request(paths, body)
    assert chartfeed.serve_one(paths, name, fake, 1200, 20).startswith("refused")
    assert cause in json.loads((paths.answers / name).read_text("utf-8"))["cause"]
    assert fake.calls == [] and not (paths.requests / name).exists()


def test_a_request_older_than_the_answer_timeout_is_dropped_unread(tmp_path):
    paths = _paths(tmp_path)
    fake = FakeMarketData("fake")
    name = _request(paths, GOOD)
    old = time.time() - 30
    os.utime(paths.requests / name, (old, old))
    assert chartfeed.serve_one(paths, name, fake, 1200, 20).startswith("dropped")
    assert fake.calls == [] and not list(paths.answers.iterdir())


def test_bars_go_through_and_come_back_exactly(tmp_path):
    paths = _paths(tmp_path)
    fake = FakeMarketData("fake")
    fake.add_history_bars(BarSpan.M1, [_bar(), _bar("OTHER")])
    chartfeed.write_state(paths, chartfeed.READY, "fake")
    stop = threading.Event()
    feeder = threading.Thread(target=chartfeed.serve,
                              args=(paths, fake, 1200, 0.01, 5.0, stop, lambda line: None))
    feeder.start()
    try:
        rows = chartfeed.FeedSource(paths, 0.01, 5.0).history_bars("ABCD", BarSpan.M1, END, 10)
    finally:
        stop.set()
        feeder.join(5)
    assert rows == [_bar()]
    assert chartfeed.FeedSource(paths, 0.01, 5.0).provider == "fake"


@pytest.mark.parametrize("error, kind, check", [
    (BudgetExhausted("bars", "route limit", 12.5), chartfeed.FeedRateLimited,
     lambda exc: exc.retry_after_seconds == 12.5),
    (BrokerError("HTTP 500"), SourceRefused,
     lambda exc: exc.cause == "market data read failed: BrokerError: BrokerError"),
    (RuntimeError("app-secret-ish"), SourceRefused,
     lambda exc: "app-secret-ish" not in exc.cause and "RuntimeError" in exc.cause),
])
def test_a_failed_read_comes_back_typed_and_without_sdk_text(tmp_path, error, kind, check):
    paths = _paths(tmp_path)

    class Failing(FakeMarketData):
        def history_bars(self, *args: object, **kwargs: object) -> list[SessionBar]:
            raise error

    name = _request(paths, GOOD)
    chartfeed.serve_one(paths, name, Failing("fake"), 1200, 20)
    with pytest.raises(kind) as raised:
        chartfeed.read_answer((paths.answers / name).read_text("utf-8"), "ABCD")
    assert check(raised.value)


def test_files_that_are_not_requests_are_ignored(tmp_path):
    paths = _paths(tmp_path)
    (paths.requests / "notes.txt").write_text("x", "utf-8")
    (paths.requests / ".tmp.json").write_text("x", "utf-8")
    name = _request(paths, GOOD)
    assert chartfeed.pending_requests(paths) == [name]


def test_an_answer_nobody_fetched_is_swept(tmp_path):
    paths = _paths(tmp_path)
    stale, fresh = paths.answers / f"{'b' * 32}.json", paths.answers / f"{'c' * 32}.json"
    for path in (stale, fresh):
        path.write_text("{}", "utf-8")
    old = time.time() - 30
    os.utime(stale, (old, old))
    chartfeed.sweep_answers(paths, 20)
    assert not stale.exists() and fresh.exists()


def test_an_unreadable_state_is_unavailable_and_reads_nothing(tmp_path):
    paths = _paths(tmp_path)
    paths.state.write_text("{", "utf-8")
    with pytest.raises(chartfeed.FeedUnavailable, match="state not readable"):
        chartfeed.FeedSource(paths, 0.01, 1.0).history_bars("ABCD", BarSpan.M1, END, 10)
    assert not list(paths.requests.iterdir())


def _cfg(tmp_path: Path, charts: bool) -> config.Config:
    cfg = config.load(ROOT / "config" / "bot.toml", root=tmp_path)
    return replace(cfg, chart=replace(cfg.chart, webull_enabled=charts))


def _run(cfg: config.Config, **kwargs: object) -> tuple[int, dict]:
    stop = threading.Event()
    stop.set()  # an off feed waits for its stop; a serving one stops at once
    code = chartfeed.run(cfg, stop, log=lambda line: None, **kwargs)
    state = chartfeed.FeedPaths.from_config(cfg).state
    return code, json.loads(state.read_text("utf-8")) if state.exists() else {}


def never(cfg: config.Config) -> FakeMarketData:
    raise AssertionError("a client was built")


def test_charts_off_build_no_client(tmp_path):
    code, state = _run(_cfg(tmp_path, False), build=never, gate=lambda cfg: None)
    assert code == 0 and state["state"] == "off"
    assert state["detail"] == "chart market data is off ([chart] webull_enabled = false)"


def test_no_client_is_built_until_probe_c1_has_passed(tmp_path):
    code, state = _run(_cfg(tmp_path, True), build=never)  # the real gate, empty data folder
    assert code == 0 and state["state"] == "off"
    assert "chart probe C1 is not recorded for sandbox" in state["detail"]


def test_a_gate_that_raises_is_a_gate_not_passed(tmp_path):
    def broken(cfg: config.Config) -> str | None:
        raise RecursionError("secret-ish")

    code, state = _run(_cfg(tmp_path, True), build=never, gate=broken)
    assert state["detail"] == ("chart market data is off: the chart probe C1 gate failed "
                               "(RecursionError)")


@pytest.mark.parametrize("error, shown, hidden", [
    (BrokerError("token not confirmed in time"), "BrokerError: token not confirmed in time", None),
    (RuntimeError("secret-ish"), "client build failed (RuntimeError)", "secret-ish"),
])
def test_a_failed_client_build_is_stated_without_sdk_text(tmp_path, error, shown, hidden):
    def failing(cfg: config.Config) -> FakeMarketData:
        raise error

    code, state = _run(_cfg(tmp_path, True), build=failing, gate=lambda cfg: None)
    assert code == 1 and state["state"] == "off" and shown in state["detail"]
    if hidden is not None:
        assert hidden not in json.dumps(state)


def test_a_stopped_feed_leaves_no_state(tmp_path):
    code, state = _run(_cfg(tmp_path, True), build=lambda cfg: FakeMarketData("fake"),
                       gate=lambda cfg: None)
    assert code == 0 and state == {}
