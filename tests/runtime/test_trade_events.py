"""The trade-events thread (`runtime.trade_events.TradeEventWakes`) with a fake source."""

from __future__ import annotations

import json
import logging
import threading
from datetime import UTC, datetime, timedelta

import pytest

from tickr.runtime.trade_events import TradeEventWakes

JSON = "application/json"


def event(payload: object, name: str | None = None) -> dict:
    return {"kind": "event", "event_type": 1024 if name is None else 1, "event_name": name,
            "subscribe_type": 7, "content_type": JSON, "payload": json.dumps(payload),
            "request_id": "r", "timestamp": 0}


ENDED = {"kind": "ended", "code": "DEADLINE_EXCEEDED", "detail": "", "resubscribe": False}


class Source:
    """Yields one scripted subscription per connect; then blocks until closed."""

    def __init__(self, subscriptions: list[list[dict]]) -> None:
        self.subscriptions = list(subscriptions)
        self.connects: list[float] = []
        self.closed = threading.Event()
        self.drained = threading.Event()

    def connect(self, seconds: float):
        self.connects.append(seconds)
        if not self.subscriptions:
            self.drained.set()
            self.closed.wait(5)
            return
        script = self.subscriptions.pop(0)
        for record in script:
            if isinstance(record, Exception):
                raise record
            yield record

    def close(self) -> None:
        self.closed.set()


START = datetime(2026, 12, 7, 21, 0, tzinfo=UTC)
ACCEPTED = event({}, name="SubscribeSuccess")


def run_until_drained(source: Source) -> list[str]:
    woken: list[str] = []
    reports_of(source, woken.append)
    return woken


def reports_of(source: Source, wake=lambda cid: None, now=lambda: START) -> list[dict]:
    """The reports of a run through every scripted subscription, then stopped."""
    wakes = TradeEventWakes(lambda: source, wake, connect_seconds=60, reconnect_seconds=0,
                            now=now)
    wakes.start()
    assert source.drained.wait(5)
    wakes.stop(5)
    reports = wakes.take_reports()
    assert wakes.take_reports() == []  # each one is taken once
    return reports


def ended(code: str | None) -> dict:
    return {**ENDED, "code": code}


def test_every_order_id_an_event_names_wakes_its_read():
    source = Source([[event({"client_order_id": "ap-1", "orders": [{"client_order_id": "ap-2"}]}),
                      event({"client_order_id": "ap-3"}, name="Ping"),  # control: nothing
                      event({"symbol": "ABC"}),  # no order id: nothing
                      ENDED]])
    assert run_until_drained(source) == ["ap-1", "ap-2"]
    assert source.connects[0] == 60


def test_a_subscription_is_opened_again_after_it_ends_or_fails():
    source = Source([[ENDED], [RuntimeError("boom")], [event({"client_order_id": "ap-9"})]])
    assert run_until_drained(source) == ["ap-9"]
    assert len(source.connects) == 4


def test_a_source_that_cannot_be_built_leaves_polling_alone():
    def missing():
        raise KeyError("credential")

    woken: list[str] = []
    wakes = TradeEventWakes(missing, woken.append, connect_seconds=60, reconnect_seconds=0,
                            now=lambda: START)
    wakes.start()
    wakes.stop(5)
    assert woken == []
    assert [(r["state"], r["cause"]) for r in wakes.take_reports()] == [("off", "KeyError")]


def test_an_accepted_subscription_is_reported_with_its_time_and_the_last_end():
    first, second = reports_of(Source([[ACCEPTED, event({}, name="Ping"), ENDED], [ACCEPTED]]))
    assert first == {"state": "accepted", "cause": None, "at": START.isoformat(),
                     "accepted_at": START.isoformat(), "ended": None, "ends": 0, "events": 0}
    assert (second["state"], second["ended"], second["ends"]) == (
        "accepted", "DEADLINE_EXCEEDED", 1)


def test_an_event_counts_as_an_acceptance():
    (report,) = reports_of(Source([[event({"client_order_id": "ap-1"}),
                                    event({"client_order_id": "ap-2"})]]))
    assert (report["state"], report["events"]) == ("accepted", 1)


def test_a_refused_subscription_is_reported_and_warned_about(caplog):
    """Refused by a message, by an end before any answer, with and without a code, or by a
    failure of the source."""
    for script, causes in (
            ([event({}, name="AuthError")], ["AuthError"]),
            ([ended("UNAUTHENTICATED")], ["UNAUTHENTICATED"]),
            ([ended(None)], ["no answer"]),
            ([RuntimeError("boom")], ["RuntimeError"]),
            ([ACCEPTED, event({}, name="SubscribeExpired")], [None, "SubscribeExpired"])):
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            reports = reports_of(Source([script]))
        assert [r["cause"] for r in reports] == causes
        assert reports[-1]["state"] == "refused"
        assert f"trade events: subscription refused ({causes[-1]})" in caplog.messages


def test_a_refusal_keeps_the_last_accepted_time():
    times = iter(START + timedelta(seconds=n) for n in range(100))
    reports = reports_of(Source([[ACCEPTED, ENDED], [ended("UNAUTHENTICATED")]]),
                         now=lambda: next(times))
    assert reports[-1]["state"] == "refused"
    assert reports[-1]["accepted_at"] == START.isoformat()
    assert reports[-1]["ended"] == "UNAUTHENTICATED"


def test_the_same_refusal_is_told_once_per_subscription_length(caplog):
    """Subscriptions refused at once come every few seconds: one report and warning, and
    another after `connect_seconds`."""
    clock = [START]

    class Slow(Source):
        def connect(self, seconds: float):
            clock[0] += timedelta(seconds=25)
            return super().connect(seconds)

    with caplog.at_level(logging.WARNING):
        reports = reports_of(Slow([[ended("UNAUTHENTICATED")] for _ in range(6)]),
                             now=lambda: clock[0])
    assert [r["ends"] for r in reports] == [1, 4]  # 75 s apart, the first past 60 s
    assert len(caplog.messages) == 2


@pytest.mark.parametrize(("scripts", "told"), [
    ([[ACCEPTED, event({}, name="SubscribeExpired"), ended("UNAVAILABLE")]] * 20, [
        ("accepted", None, None), ("refused", "SubscribeExpired", None),
        ("accepted", None, "UNAVAILABLE"), ("refused", "SubscribeExpired", "UNAVAILABLE")]),
    ([[ended("UNAVAILABLE")], [ended("DEADLINE_EXCEEDED")]] * 20, [
        ("refused", "UNAVAILABLE", "UNAVAILABLE"),
        ("refused", "DEADLINE_EXCEEDED", "DEADLINE_EXCEEDED")]),
])
def test_answers_that_alternate_are_told_once_each(scripts, told, caplog):
    with caplog.at_level(logging.WARNING):
        reports = reports_of(Source(scripts))
    assert [(r["state"], r["cause"], r["ended"]) for r in reports] == told
    assert len(caplog.messages) == sum(state == "refused" for state, _, _ in told)


def test_the_end_a_stop_asks_for_is_no_refusal():
    class Cancelled(Source):
        def connect(self, seconds: float):
            yield from super().connect(seconds)
            yield ended("CANCELLED")

    assert reports_of(Cancelled([])) == []


def test_the_switch_turns_the_thread_off():
    from dataclasses import replace
    from pathlib import Path

    from tickr import cli, config

    cfg = config.load(Path(__file__).resolve().parents[2] / "config" / "bot.toml")
    engine = type("E", (), {"wake_detail": lambda self, cid: None})()
    assert isinstance(cli._trade_event_wakes(cfg, engine), TradeEventWakes)  # noqa: SLF001
    off = replace(cfg, orders=replace(cfg.orders, trade_event_wakes=False))
    assert cli._trade_event_wakes(off, engine) is None  # noqa: SLF001


def test_the_run_s_events_name_the_account_of_its_broker(monkeypatch):
    from pathlib import Path

    from tickr import cli, config

    cfg = config.load(Path(__file__).resolve().parents[2] / "config" / "bot.toml")
    broker = object()
    engine = type("E", (), {"wake_detail": lambda self, cid: None, "broker": broker})()
    received = []
    monkeypatch.setattr(cli, "TRADE_EVENTS_SOURCE",
                        lambda *args: received.append(args) or object())
    wakes = cli._trade_event_wakes(cfg, engine)  # noqa: SLF001
    assert wakes is not None
    wakes._make_source()  # noqa: SLF001
    assert received == [(cfg, broker)]
