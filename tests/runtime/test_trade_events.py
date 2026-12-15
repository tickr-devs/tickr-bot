"""The trade-events thread (`runtime.trade_events.TradeEventWakes`) with a fake source."""

from __future__ import annotations

import json
import threading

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


def run_until_drained(source: Source) -> list[str]:
    woken: list[str] = []
    wakes = TradeEventWakes(lambda: source, woken.append, connect_seconds=60,
                            reconnect_seconds=0)
    wakes.start()
    assert source.drained.wait(5)
    wakes.stop(5)
    return woken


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
    wakes = TradeEventWakes(missing, woken.append, connect_seconds=60, reconnect_seconds=0)
    wakes.start()
    wakes.stop(5)
    assert woken == []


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
