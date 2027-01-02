"""The day's model child as the bot sees it (runtime.model_process), with real processes: started
before the day opens, answering, ending, dying and stopped with its bot."""

from __future__ import annotations

import dataclasses
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from tickr import config
from tickr.calendar import NEW_YORK, SessionCalendar
from tickr.model.decide import Score
from tickr.model.relay import PIPE_CLOSED, FrameRelay
from tickr.model.stream import SharedStream
from tickr.runtime import model_process
from tickr.runtime.model_process import ModelProcess

ROOT = Path(__file__).resolve().parents[2]
CFG = config.load(ROOT / "config" / "bot.toml", root=ROOT)
CFG = dataclasses.replace(CFG, massive=dataclasses.replace(CFG.massive,
                                                           tick_subscription="symbols"))
CALENDAR = SessionCalendar.load((ROOT / CFG.session.calendar_file).parent)
OPEN = datetime(2026, 11, 17, 4, 0, tzinfo=NEW_YORK)
START = OPEN - timedelta(minutes=CFG.model.process_lead_minutes)
WAIT = 30.0  # seconds a test waits for a child before it fails (a spawned one imports first)
CANARY = CFG.alerts.bot_token_variable or CFG.advisor.api_key_variable
MASSIVE = CFG.massive.api_key_variable
CHILD = (sys.executable, str(Path(__file__).with_name("model_child.py")))


def until(check):
    deadline = time.monotonic() + WAIT
    while not (got := check()):
        assert time.monotonic() < deadline, "the child did not get there"
        time.sleep(0.005)
    return got


@pytest.fixture
def make(monkeypatch):
    monkeypatch.setenv(CANARY, "canary")
    monkeypatch.setenv(MASSIVE, "canary")
    made = []

    def build(what, at=START, cfg=CFG, command=CHILD):
        clock = [at]
        stream = SharedStream(cfg, None, None, lambda *a, **k: None)
        got = ModelProcess(cfg, stream, CALENDAR, lambda: clock[0],
                           (*command, what, f"{CANARY},{MASSIVE}"))
        made.append(got)
        return got, clock, stream

    yield build
    for got in made:
        got.close(5)


def test_the_day_s_child_starts_before_the_open_and_its_scores_reach_the_loop(make):
    model, clock, stream = make("ends", START - timedelta(seconds=1))
    assert model.take() is None and model._day is None and stream.tap is None
    model.hold(frozenset({"MSFT"}))
    clock[0] = START
    assert model.take() is None and stream.tap is not None
    until(lambda: model._day.ended)
    assert model.symbols == {"AAPL"}  # its last minutes still wait for the loop
    first = until(model.take)
    assert first.bar_start == OPEN and first.seconds == 0.25
    assert first.scores == {"MSFT": Score("MSFT", 0, {"in": 0.5})}  # the held symbols crossed
    # it reads Massive itself and was never given another credential, and it stands behind the bot
    assert list(until(model.take).scores) == [f"{ {CANARY: False, MASSIVE: True} } True"]
    process = model._day.process
    until(lambda: process.poll() is not None and stream.tap is None)
    clock[0] = OPEN + timedelta(hours=1)
    assert model.failed is None and model.take() is None  # the day ended as it should
    assert model.symbols == frozenset()  # nothing is followed until the next day
    clock[0] = START + timedelta(days=1)
    model.take()
    assert model._day.process is not process and model._day.process.poll() is None


def test_the_child_s_wishes_are_followed_on_the_bot_s_stream(make):
    model, _, stream = make("stays")
    model.take()
    until(lambda: stream.tapped == {"AAPL"})
    assert model.symbols == {"AAPL"}  # the loop follows their quotes too
    process = model._day.process
    model.close(5)
    until(lambda: process.poll() is not None and not stream.tapped and stream.tap is None)
    assert model.symbols == frozenset()


def test_after_a_failure_no_quote_is_followed_for_the_model(make):
    model, _, _ = make("stays")
    model.take()
    until(lambda: model.symbols == {"AAPL"})
    model._day.process.kill()
    until(lambda: model.failed)
    until(lambda: model._day.ended)
    while model.take() is not None:
        pass
    assert model.symbols == frozenset()


@pytest.mark.parametrize(("what", "cause"), [("dies", "process_ended"),
                                             ("refuses", "live_state_lost"),
                                             ("breaks", "process_failed"),
                                             ("deaf", "process_failed"),
                                             ("garbles", "answer_unreadable")])
def test_a_child_that_fails_costs_the_day_and_no_other_is_started(make, what, cause):
    model, clock, stream = make(what)
    model.hold(frozenset({"MSFT"}))
    model.take()
    process = model._day.process
    until(lambda: model.failed)
    assert model.failed == cause
    until(lambda: process.poll() is not None and stream.tap is None)
    clock[0] += timedelta(hours=3)
    assert model.take() is None and model._day.process is process


@pytest.mark.parametrize(("what", "cause"), [("refuses", "live_state_lost"), ("ends", None),
                                             ("dies", "process_ended")])
def test_the_pipe_that_breaks_when_the_child_leaves_is_no_cause_of_its_own(make, what, cause):
    """A frame is nearly always being sent when the child has said its last word and exits."""
    model, _, _ = make(what)
    model.hold(frozenset({"MSFT"}))
    model.take()
    day = model._day
    relay = day.relay
    day.process.wait(WAIT)
    with relay._cond:
        relay._fail(PIPE_CLOSED)  # as the sender does, also after a stop
    day._reader.join(WAIT)
    model.take()
    assert relay.failed == PIPE_CLOSED and model.failed == cause


def test_symbols_that_cannot_be_followed_end_the_day_with_their_cause(make):
    cfg = dataclasses.replace(CFG, massive=dataclasses.replace(CFG.massive,
                                                               tick_subscription="market"))
    model, _, stream = make("stays", cfg=cfg)
    model.take()
    process = model._day.process
    until(lambda: model.failed)
    assert model.failed == "tick_subscription"
    until(lambda: process.poll() is not None and stream.tap is None)


def test_a_child_that_cannot_be_started_costs_the_day_and_leaves_no_pipe(make,
                                                                                monkeypatch):
    ends = []  # its own pipes: what other tests' objects close meanwhile is not counted
    pipe = model_process.Pipe

    def opened(duplex):
        pair = pipe(duplex)
        ends.extend(pair)
        return pair

    monkeypatch.setattr(model_process, "Pipe", opened)
    model, clock, stream = make("ends", command=("/nonexistent/python",))
    assert model.take() is None and model.failed == "process_not_started"
    assert len(ends) == 4 and all(end.closed for end in ends) and stream.tap is None
    clock[0] += timedelta(minutes=5)
    assert model.take() is None and model.failed == "process_not_started"


def test_a_child_whose_relay_cannot_start_is_ended(make, monkeypatch):
    started = []
    real = subprocess.Popen

    def popen(*args, **kwargs):
        started.append(real(*args, **kwargs))
        return started[-1]

    def no_thread(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(model_process, "subprocess",
                        SimpleNamespace(Popen=popen, DEVNULL=subprocess.DEVNULL))
    monkeypatch.setattr(FrameRelay, "start", no_thread)
    model, _, _ = make("stays")
    assert model.take() is None and model.failed == "process_not_started"
    assert started[0].poll() is not None


def test_a_child_that_reads_too_slowly_is_ended(make):
    model, _, stream = make("stays")
    model.take()
    model._day.relay.max_bytes = 0
    model._day.relay.frame("x", 1)
    process = model._day.process
    until(lambda: model.take() is None and model.failed)
    assert model.failed == "feed_behind"
    until(lambda: process.poll() is not None)  # killed, then reaped by the reader's thread


@pytest.mark.parametrize("at", [OPEN, OPEN + timedelta(hours=6)])
def test_a_bot_started_after_the_open_has_no_model_that_day(make, at):
    model, clock, stream = make("ends", at)
    assert model.take() is None and model.failed == "started_after_open" and stream.tap is None
    clock[0] = START + timedelta(days=1)
    model.take()
    assert model.failed is None and model._day is not None


def test_no_child_on_a_day_without_a_session(make):
    model, _, _ = make("ends", datetime(2026, 11, 21, 3, 45, tzinfo=NEW_YORK))
    assert model.take() is None and model._day is None and model.failed is None
