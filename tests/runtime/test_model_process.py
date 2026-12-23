"""The day's model child as the bot sees it (runtime.model_process), with real processes: started
before the day opens, answering, ending, dying and stopped with its bot."""

from __future__ import annotations

import dataclasses
import functools
import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from tickr import config
from tickr.calendar import NEW_YORK, SessionCalendar
from tickr.model import serve
from tickr.model.decide import Score
from tickr.model.errors import ModelRefused
from tickr.model.stream import SharedStream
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


def until(check):
    deadline = time.monotonic() + WAIT
    while not (got := check()):
        assert time.monotonic() < deadline, "the child did not get there"
        time.sleep(0.005)
    return got


class Day:
    """A day built in the child: scripted by the date's bot, never the features."""

    def __init__(self, what, stream, held):
        self.what, self.stream, self.held = what, stream, held

    def run(self, send):
        if self.what == "dies":
            os._exit(1)
        if self.what == "refuses":
            raise ModelRefused("live_state_lost", "x")
        if self.what == "breaks":
            raise OSError("disk")
        self.stream.add("AAPL")
        self.stream.wait_mark(1, WAIT)
        until(self.held)
        given = {name: os.environ.get(name) is not None for name in (CANARY, MASSIVE)}
        niced = os.nice(0) >= CFG.model.process_nice
        send(START.timestamp() * 10**9, {s: Score(s, 0, {"in": 0.5}) for s in self.held()}, 0.25)
        send(0, {f"{given} {niced}": Score("x", 0)}, 0.0)
        if self.what == "stays":
            threading.Event().wait()


def day(what, cfg, calendar, market_day, stream, tape, store, held):
    return Day(what, stream, held)


def child(what):
    return functools.partial(serve.main, build_day=functools.partial(day, what))


@pytest.fixture
def make(monkeypatch):
    monkeypatch.setenv(CANARY, "canary")
    monkeypatch.setenv(MASSIVE, "canary")
    made = []

    def build(what, at=START):
        clock = [at]
        stream = SharedStream(CFG, None, None, lambda *a, **k: None)
        got = ModelProcess(CFG, stream, CALENDAR, lambda: clock[0], child(what))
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
    first = until(model.take)
    assert first.bar_start == START and first.seconds == 0.25
    assert first.scores == {"MSFT": Score("MSFT", 0, {"in": 0.5})}  # the held symbols crossed
    # it reads Massive itself and has no other credential, and it stands behind the bot
    assert list(until(model.take).scores) == [f"{ {CANARY: False, MASSIVE: True} } True"]
    process = model._day.process
    until(lambda: not process.is_alive() and stream.tap is None)
    clock[0] = OPEN + timedelta(hours=1)
    assert model.failed is None and model.take() is None  # the day ended as it should
    clock[0] = START + timedelta(days=1)
    model.take()
    assert model._day.process is not process and model._day.process.is_alive()


def test_the_child_s_wishes_are_followed_on_the_bot_s_stream(make):
    model, _, stream = make("stays")
    model.take()
    until(lambda: stream.tapped == {"AAPL"})
    assert model.symbols == {"AAPL"}  # the loop follows their quotes too
    process = model._day.process
    model.close(5)
    until(lambda: not process.is_alive() and not stream.tapped and stream.tap is None)
    assert model.symbols == frozenset()


@pytest.mark.parametrize(("what", "cause"), [("dies", "process_ended"),
                                             ("refuses", "live_state_lost"),
                                             ("breaks", "process_failed")])
def test_a_child_that_fails_costs_the_day_and_no_other_is_started(make, what, cause):
    model, clock, stream = make(what)
    model.take()
    assert model.failed is None
    process = model._day.process
    until(lambda: model.failed)
    assert model.failed == cause
    until(lambda: not process.is_alive() and stream.tap is None)
    clock[0] += timedelta(hours=3)
    assert model.take() is None and model._day.process is process


def test_a_child_that_reads_too_slowly_is_ended(make):
    model, _, stream = make("stays")
    model.take()
    model._day.relay.max_bytes = 0
    model._day.relay.frame("x", 1)
    process = model._day.process
    until(lambda: model.take() is None and not process.is_alive())
    assert model.failed == "feed_behind"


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
