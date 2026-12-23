from __future__ import annotations

import threading
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path

from baseline import load_baseline

from tickr.observers.loader import LoadedStrategy
from tickr.observers.log import DecisionLog
from tickr.observers.runner import ObserverFeed, ObserverSet
from tickr.runtime import service
from tickr.runtime.alerts import Alerter, AlertKind
from tickr.runtime.watch import ALERT, Watch
from tickr.strategy.base import Decision, SymbolContext, Verdict
from tickr.types import Bar

from .test_service import Bot

ROOT = Path(__file__).resolve().parents[2]
CFG = load_baseline()


class Observer:
    name, version = "obs", "1"

    def __init__(self, raises: Exception | None = None,
                 gate: threading.Event | None = None) -> None:
        self.raises = raises
        self.gate = gate
        self.seen: list[str] = []
        self.entered = threading.Event()

    def evaluate(self, context: SymbolContext) -> Decision:
        self.entered.set()
        if self.gate is not None:
            self.gate.wait(5)
        self.seen.append(context.symbol)
        if self.raises is not None:
            raise self.raises
        return Decision(self.name, self.version, context.symbol, Verdict.WATCH, ())


class Evaluator:
    """Hands the service one context per symbol per tick, like runtime.evaluation."""

    no_scores, other_version_open = None, ()  # no model decides

    def __init__(self, bot: Bot, symbols: list[str]) -> None:
        self.bot = bot
        self.symbols = symbols
        self.watch: set[str] = set()
        self.contexts: list[ObserverFeed] = []
        self.fed: set[str] = set()
        self.evaluated_at = None

    def tick(self, candidates) -> None:
        now = self.bot.now
        start = now.replace(second=0, microsecond=0) - timedelta(minutes=1)
        self.evaluated_at = now
        self.contexts = [self.feed(SymbolContext(s, (Bar(s, start, D(1), D(1), D(1), D(1),
                                                         D(1)),)))
                         for s in self.symbols]

    def feed(self, context: SymbolContext) -> ObserverFeed:
        """The one bar, read new the first time a symbol is fed; nothing new after that."""
        bars = tuple(context.bars)
        first = len(bars) if context.symbol in self.fed else 0
        self.fed.add(context.symbol)
        return ObserverFeed(context, first, len(bars), bars[first:], 1,
                            lambda: (bars, (), len(bars)))


class Market:
    watch: set[str] = set()
    observer_watch: set[str] = set()
    discovery = None

    def tick(self, *, discover: bool = True) -> None:
        pass

    def freshness(self, last_broker_read_at):
        from tickr.api import contract as api
        return api.Freshness(last_broker_read_at, None, api.StreamHealth.OFF)


def wire(tmp_path: Path, observer: Observer, symbols: list[str], queue_size: int = 8):
    bot = Bot(tmp_path)
    observers = ObserverSet([LoadedStrategy("obs", observer)],
                            DecisionLog(tmp_path / "decisions"),
                            CFG.observers.max_evaluation_seconds, queue_size,
                            CFG.risk.max_quote_age_seconds, CFG.risk.max_clock_skew_seconds)
    bot.service.market = Market()  # type: ignore[assignment]
    bot.service.evaluator = Evaluator(bot, symbols)  # type: ignore[assignment]
    bot.service.observers = observers
    bot.service.watch = Watch(bot.engine, CFG, Alerter(CFG.alerts, "t", None), lambda: bot.now)
    return bot, observers


def test_observers_get_the_contexts_and_failures_are_journaled(tmp_path):
    observer = Observer(raises=ValueError("observer bug"))
    bot, observers = wire(tmp_path, observer, ["ABC"])
    bot.service._evaluate()
    assert observers.wait_idle(5)
    bot.service._evaluate()  # failures are taken on the next pass
    assert observer.seen == ["ABC"]
    (row,) = bot.store.journal(service.OBSERVER_FAILURE)
    assert row.body["identity"] == "obs v1" and "ValueError" in row.body["cause"]
    assert bot.service.observers is observers  # one bad observer: the set stays
    observers.close(5)


def test_queue_overflow_drops_the_rest_of_the_pass_and_observers_go_on(tmp_path):
    gate = threading.Event()
    observer = Observer(gate=gate)
    bot, observers = wire(tmp_path, observer, ["A"], queue_size=1)
    try:
        bot.service._evaluate()
        assert observer.entered.wait(5)  # the worker is inside A's evaluation, held
        bot.service.evaluator.symbols = ["A", "B", "C", "D"]
        bot.service._evaluate()  # A waits in the queue; B, C and D are dropped
        assert bot.service.observers is observers
        (dropped,) = bot.store.journal(service.OBSERVERS_DROPPED)
        assert dropped.body["dropped"] == 3
        assert bot.store.journal(service.OBSERVERS_STOPPED) == []
        assert bot.store.journal(service.OBSERVER_FAILURE) == []
        assert bot.store.journal(ALERT) == []
        gate.set()
        assert observers.wait_idle(5)
        bot.service._evaluate()  # the next pass is fed again (the small queue drops some)
        assert observers.wait_idle(5)
        assert observer.seen[:3] == ["A", "A", "A"]
        assert bot.service.observers is observers  # drops never stop them
    finally:
        gate.set()
        observers.close(5)


def test_an_ended_observer_process_switches_observers_off_with_one_alert(tmp_path):
    bot, observers = wire(tmp_path, Observer(), ["ABC"])
    observers._process = type("Ended", (), {"is_alive": lambda self: False,
                                            "exitcode": -9})()  # what a killed child looks like
    bot.service._evaluate()
    assert bot.service.observers is None
    (stopped,) = bot.store.journal(service.OBSERVERS_STOPPED)
    assert stopped.body["error"] == "process-ended"
    assert [a.body["kind"] for a in bot.store.journal(ALERT)] == [
        AlertKind.OBSERVERS_STOPPED.value]


def test_an_error_in_the_hook_switches_observers_off_and_the_loop_goes_on(tmp_path):
    bot, observers = wire(tmp_path, Observer(), ["ABC"])

    def broken(context, at):
        raise RuntimeError("hook bug")

    observers.on_evaluation = broken  # type: ignore[method-assign]
    bot.service._evaluate()
    assert bot.service.observers is None
    (stopped,) = bot.store.journal(service.OBSERVERS_STOPPED)
    assert stopped.body["error"] == "RuntimeError"
    assert [a.body["kind"] for a in bot.store.journal(ALERT)] == [
        AlertKind.OBSERVERS_STOPPED.value]


def test_observer_watch_symbols_reach_the_market_and_go_when_observers_stop(tmp_path):
    bot, observers = wire(tmp_path, Observer(), ["ABC"])
    bot.service._evaluate()
    assert observers.wait_idle(5)
    bot.service._evaluate()
    assert bot.service.market.observer_watch == {"ABC"}

    def broken(context, at):
        raise RuntimeError("hook bug")

    observers.on_evaluation = broken  # type: ignore[method-assign]
    bot.service._evaluate()
    assert bot.service.observers is None and bot.service.market.observer_watch == set()
