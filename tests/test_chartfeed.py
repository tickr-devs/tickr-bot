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
    return replace(cfg, chart=replace(cfg.chart, webull_enabled=charts, massive_enabled=False))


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


@pytest.mark.parametrize("make", [
    lambda path: path.write_bytes(b"\xff\xfe not utf-8"),
    lambda path: path.mkdir(),
    lambda path: path.write_text("x" * (chartfeed.MAX_REQUEST_BYTES + 1), "utf-8"),
])
def test_a_request_the_feed_cannot_read_is_removed_and_refused_never_raised(tmp_path, make):
    paths = _paths(tmp_path)
    fake = FakeMarketData("fake")
    name = f"{'d' * 32}.json"
    make(paths.requests / name)
    assert chartfeed.serve_one(paths, name, fake, 1200, 20).startswith("refused")
    assert not (paths.requests / name).exists() and fake.calls == []
    with pytest.raises(chartfeed.FeedUnavailable, match="request refused"):
        chartfeed.read_answer((paths.answers / name).read_text("utf-8"), "ABCD")


def test_a_linked_request_is_not_followed(tmp_path):
    paths = _paths(tmp_path)
    secret = tmp_path / "token.txt"
    secret.write_text(json.dumps(GOOD), "utf-8")  # readable JSON: a followed link would serve it
    name = f"{'e' * 32}.json"
    (paths.requests / name).symlink_to(secret)
    fake = FakeMarketData("fake")
    assert chartfeed.serve_one(paths, name, fake, 1200, 20).startswith("refused")
    assert fake.calls == [] and secret.exists() and not (paths.requests / name).is_symlink()


def test_a_symbol_with_a_trailing_newline_is_refused(tmp_path):
    with pytest.raises(chartfeed.RequestRefused, match="symbol"):
        chartfeed.parse_request(json.dumps({**GOOD, "symbol": "ABCD\n"}), 1200)


@pytest.mark.parametrize("linked", ["answers", "requests"])
def test_a_linked_handoff_folder_stops_the_feed_and_touches_nothing_there(tmp_path, linked):
    paths = _paths(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    kept = elsewhere / f"{'f' * 32}.json"
    kept.write_text(json.dumps(GOOD), "utf-8")
    old = time.time() - 60
    os.utime(kept, (old, old))
    folder = getattr(paths, linked)
    folder.rmdir()
    folder.symlink_to(elsewhere)
    fake = FakeMarketData("fake")
    stop = threading.Event()
    stop.set()  # a refusing feed idles until its stop; set, it returns at once
    lines: list[str] = []
    chartfeed.serve(paths, fake, 1200, 0.01, 20.0, stop, lines.append)
    assert kept.exists() and fake.calls == []
    state = json.loads(paths.state.read_text("utf-8"))
    assert state["state"] == "off" and f"{linked} folder is a link" in state["detail"]


def test_a_linked_feed_folder_is_refused_before_any_client_is_built(tmp_path):
    cfg = _cfg(tmp_path, True)
    paths = chartfeed.FeedPaths.from_config(cfg)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    paths.root.parent.mkdir(parents=True, exist_ok=True)
    paths.root.symlink_to(elsewhere)
    code, _ = _run(cfg, build=never, gate=lambda cfg: None)
    assert code == 0 and not list(elsewhere.iterdir())  # nothing written through the link


def test_a_missing_requests_folder_never_ends_the_loop(tmp_path):
    paths = _paths(tmp_path)
    paths.requests.rmdir()
    assert chartfeed.pending_requests(paths) == []
    assert chartfeed.folder_problem(paths) is not None


def _stand_in_token_folder(tmp_path: Path) -> tuple[Path, list[Path]]:
    """A folder the API must never reach through the feed, with old entries of every kind."""
    elsewhere = tmp_path / "token"
    elsewhere.mkdir()
    kept = [elsewhere / "token.txt", elsewhere / f"{'1' * 32}.json",
            elsewhere / f".{'1' * 32}.json.{'2' * 32}.tmp", elsewhere / "sub"]
    for path in kept[:-1]:
        path.write_text("{}", "utf-8")
    kept[-1].mkdir()
    (kept[-1] / "inner.txt").write_text("x", "utf-8")
    old = time.time() - 60
    for path in kept:
        os.utime(path, (old, old))
    return elsewhere, kept


def test_answers_swapped_for_a_link_after_the_check_are_not_swept(tmp_path):
    paths = _paths(tmp_path)
    assert chartfeed.folder_problem(paths) is None
    elsewhere, kept = _stand_in_token_folder(tmp_path)
    paths.answers.rmdir()
    paths.answers.symlink_to(elsewhere)
    chartfeed.sweep_answers(paths, 20)
    assert all(path.exists() for path in kept) and (kept[-1] / "inner.txt").exists()


def test_answers_swapped_during_a_read_get_the_answer_in_the_real_folder(tmp_path):
    paths = _paths(tmp_path)
    elsewhere, kept = _stand_in_token_folder(tmp_path)
    real = tmp_path / "feed" / "answers-real"

    class Swapping(FakeMarketData):
        def history_bars(self, *args: object, **kwargs: object) -> list[SessionBar]:
            paths.answers.rename(real)
            paths.answers.symlink_to(elsewhere)
            return [_bar()]

    name = _request(paths, GOOD)
    assert chartfeed.serve_one(paths, name, Swapping("fake"), 1200, 20) == "ABCD M1 1 bars"
    assert json.loads((real / name).read_text("utf-8"))["kind"] == "bars"
    assert sorted(p.name for p in elsewhere.iterdir()) == sorted(p.name for p in kept)
    assert not (paths.requests / name).exists()


def test_the_sweep_deletes_only_old_answer_files(tmp_path):
    paths = _paths(tmp_path)
    old = time.time() - 60
    answer = paths.answers / f"{'b' * 32}.json"
    temp = paths.answers / f".{'b' * 32}.json.{'c' * 32}.tmp"
    other, folder = paths.answers / "notes.txt", paths.answers / f"{'d' * 32}.json"
    for path in (answer, temp, other):
        path.write_text("{}", "utf-8")
    folder.mkdir()
    for path in (answer, temp, other, folder):
        os.utime(path, (old, old))
    chartfeed.sweep_answers(paths, 20)
    assert not answer.exists() and not temp.exists() and other.exists() and folder.is_dir()


def test_a_folder_named_like_a_request_that_is_not_empty_is_left_and_reported_once(tmp_path):
    paths = _paths(tmp_path)
    name = f"{'e' * 32}.json"
    (paths.requests / name).mkdir()
    (paths.requests / name / "inner.txt").write_text("x", "utf-8")
    fake = FakeMarketData("fake")
    assert chartfeed.serve_one(paths, name, fake, 1200, 20).startswith(chartfeed.LEFT)
    assert (paths.requests / name / "inner.txt").exists()
    fake.add_history_bars(BarSpan.M1, [_bar()])
    stop = threading.Event()
    lines: list[str] = []

    def log(line: str) -> None:  # once the left folder is reported, a later pass serves a request
        lines.append(line)
        if chartfeed.LEFT in line:
            _request(paths, GOOD, "f" * 32)
        elif "bars" in line:
            stop.set()

    chartfeed.write_state(paths, chartfeed.READY, "fake")
    (paths.answers / name).unlink()
    feeder = threading.Thread(target=chartfeed.serve,
                              args=(paths, fake, 1200, 0.01, 20.0, stop, log))
    feeder.start()
    assert stop.wait(5)
    feeder.join(5)
    assert len([line for line in lines if chartfeed.LEFT in line]) == 1
    assert (paths.requests / name / "inner.txt").exists()


def test_a_ready_state_the_feed_stopped_touching_is_refused_at_once(tmp_path):
    paths = _paths(tmp_path)
    chartfeed.write_state(paths, chartfeed.READY, "fake")
    source = chartfeed.FeedSource(paths, 0.01, 20.0)
    assert source.state() == (chartfeed.READY, "fake")
    old = time.time() - 30
    os.utime(paths.state, (old, old))
    with pytest.raises(SourceRefused) as raised:
        source.history_bars("ABCD", BarSpan.M1, END, 10)
    assert raised.value.cause == chartfeed.FEED_SILENT
    assert not list(paths.requests.iterdir())  # nothing asked of a feed that is not there
    chartfeed.touch_state(paths)
    assert source.state() == (chartfeed.READY, "fake")


def test_a_serving_feed_keeps_its_state_fresh(tmp_path):
    paths = _paths(tmp_path)
    stop = threading.Event()
    feeder = threading.Thread(target=chartfeed.serve, args=(paths, FakeMarketData("fake"), 1200,
                                                            0.01, 5.0, stop, lambda line: None))
    feeder.start()
    try:
        deadline = time.monotonic() + 5
        while not paths.state.exists() and time.monotonic() < deadline:
            stop.wait(0.01)
        old = time.time() - 30
        os.utime(paths.state, (old, old))
        while paths.state.stat().st_mtime == old and time.monotonic() < deadline:
            stop.wait(0.01)
        assert time.time() - paths.state.stat().st_mtime < 5
    finally:
        stop.set()
        feeder.join(5)


def test_the_state_is_never_written_or_removed_through_a_linked_feed_folder(tmp_path):
    paths = _paths(tmp_path)
    real = tmp_path / "feed-real"
    paths.root.rename(real)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / chartfeed.STATE_FILE).write_text("kept", "utf-8")
    paths.root.symlink_to(elsewhere)
    with pytest.raises(OSError):
        chartfeed.write_state(paths, chartfeed.READY, "fake")
    chartfeed.touch_state(paths)
    chartfeed.remove_state(paths)
    chartfeed.refuse_folders(paths, "x", lambda line: None)
    assert sorted(p.name for p in elsewhere.iterdir()) == [chartfeed.STATE_FILE]
    assert (elsewhere / chartfeed.STATE_FILE).read_text("utf-8") == "kept"
