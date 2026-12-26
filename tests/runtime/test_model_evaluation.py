"""The model's scores through the real desk, admission and engine (runtime.model_evaluation): one
crossing a day, held positions first, and scores that come too late send nothing."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest
from baseline import load_baseline
from funded import FUNDS

from tickr.broker.fake import FakeBroker
from tickr.calendar import NEW_YORK, SessionCalendar
from tickr.config import GateResult
from tickr.engine.core import Engine, Leg
from tickr.model.decide import STRATEGY, ModelDecider, Score
from tickr.model.errors import ModelRefused
from tickr.model.rules import EntryRules, ExitRules
from tickr.observers.log import DecisionLog
from tickr.research.records import Admission, load_records
from tickr.risk.timers import WindowKind
from tickr.runtime.entries import EntryDesk
from tickr.runtime.evaluation import STRATEGY_ERROR
from tickr.runtime.market import StreamInbox
from tickr.runtime.model_evaluation import (
    MODEL_CROSSING,
    MODEL_MINUTE,
    SCORES_FAILED,
    SCORES_LATE,
    VERSION_HELD,
    ModelEvaluator,
    ScoredMinute,
)
from tickr.runtime.model_versions import ModelVersions
from tickr.store import Store
from tickr.strategy.base import Verdict
from tickr.types import Quote

ROOT = Path(__file__).resolve().parents[2]
BASE = load_baseline()
CFG = replace(BASE, risk=replace(BASE.risk, max_open_positions=3),
              model=replace(BASE.model, enabled=True))
ENTRY = EntryRules(("enthit", "entup"), D("0.25"), D("0.1"), frozenset({WindowKind.REGULAR}))
EXITS = ExitRules("exdn", D("0.2"))
CALENDAR = SessionCalendar.load((ROOT / CFG.session.calendar_file).parent)
NOW = datetime(2026, 11, 16, 10, 35, 20, tzinfo=NEW_YORK)
BAR = NOW.replace(minute=34, second=0)
M1 = timedelta(minutes=1)
RUNNING = "running"  # the settings version of the run


def record_version(store, version, bundle="e", platform="1"):
    """A settings version as `settings_version.compute` writes it, of the entry bundle `bundle`."""
    store.record_settings_version(version, json.dumps(
        {"model": {"bundle": {"bundle": bundle, "manifest_sha256": "aa"}},
         "platform": {"x": platform}}))


class Scores:
    def __init__(self):
        self.minutes = []
        self.failed = None
        self.held = frozenset()
        self.symbols = frozenset({"AAA"})

    def hold(self, symbols):
        self.held = symbols

    def take(self):
        return self.minutes.pop(0) if self.minutes else None


class Market:
    """The lists' side: only counted."""

    def __init__(self):
        self.discovered = self.collected = self.rounds = 0

    def record_screeners(self, day, now):
        self.rounds += 1

    def discover(self):
        self.discovered += 1

    def collect(self):
        self.collected += 1


class Rig:
    def __init__(self, tmp_path, store=None, cfg=CFG, entry=ENTRY, exits=EXITS):
        self.now = NOW
        self.broker = FakeBroker(funds=FUNDS)
        # On the rig's clock: a fill dated by the machine's has no session on a closed day.
        self.store = store or Store.open(tmp_path / "db.sqlite3", busy_timeout_seconds=0,
                                         now=lambda: self.now)
        self.engine = Engine(self.store, self.broker, cfg, "eval0001",
                             lambda: GateResult(True, "t"))
        self.engine.recover()
        self.dir = tmp_path / "decisions"
        self.alerts: list[str] = []
        self.scores, self.market, self.inbox = Scores(), Market(), StreamInbox()
        record_version(self.store, RUNNING)
        desk = EntryDesk(self.engine, cfg, calendar=CALENDAR, settings_version=RUNNING,
                         last_broker_read_at=lambda: self.now, log=DecisionLog(self.dir))
        self.make = lambda: ModelDecider(entry, exits, "e+x")
        self.evaluator = ModelEvaluator(
            self.engine, cfg, scores=self.scores,
            decider=lambda: self.make(),
            versions=ModelVersions.of(self.store, RUNNING), desk=desk, inbox=self.inbox,
            calendar=CALENDAR, now=lambda: self.now, alert=self.alerts.append)

    def minute(self, bar_start=BAR, **scores):
        """A scored minute: symbol=(ENT, exdn); each symbol gets a quote of now."""
        table = (bar_start - bar_start.replace(hour=4, minute=0)) // M1
        for symbol in scores:
            self.inbox.on_quote(Quote(symbol, D("9.99"), D("10.00"), D(100), D(100), self.now,
                                      self.now))
        self.scores.minutes.append(ScoredMinute(bar_start, {
            s: Score(s, table, {"enthit": ent, "entup": 1.0, "exdn": exdn})
            for s, (ent, exdn) in scores.items()}, 1.5))

    def tick(self):
        self.evaluator.tick(self.market)

    def step(self, n=3):
        for _ in range(n):
            self.engine.step()

    def fill(self, trade, price=D(10)):
        order = self.engine.orders(trade.trade_id)[0]
        self.broker.fill(order.client_order_id, trade.entry_quantity, price)
        self.step()

    def records(self):
        return list(load_records(sorted(self.dir.rglob("*.jsonl"))))


def test_the_first_crossing_enters_with_the_models_stop_and_the_platforms_size(tmp_path):
    rig = Rig(tmp_path)
    rig.minute(AAA=(0.3, 0.0), BBB=(0.2, 0.0))
    rig.tick()
    (trade,) = rig.engine.trades()
    assert str(trade.entry_quantity) == "50"  # plain digits, never 5E+1
    assert (trade.symbol, trade.entry_limit_price, trade.entry_quantity) == ("AAA", D("10.00"), 50)
    (record,) = rig.records()  # the symbol below the level is counted, not recorded
    assert record.decision.strategy == STRATEGY and record.admission is Admission.TAKEN
    assert [r.body for r in rig.store.journal(MODEL_CROSSING)] == [{"symbol": "AAA",
                                                                    "minute": 394}]


@pytest.mark.parametrize("key", ["planned_loss_percent", "max_daily_loss_percent"])
def test_the_model_is_sized_into_a_percent_limit(tmp_path, key):
    percent = D(20) / FUNDS.net_liquidation * 100  # 20 USD of the account
    rig = Rig(tmp_path, cfg=replace(CFG, risk=replace(CFG.risk, **{key: percent})))
    rig.minute(AAA=(0.3, 0.0))
    rig.tick()
    (trade,) = rig.engine.trades()
    assert trade.entry_quantity == 20 and rig.broker.balance_reads == 1  # 1 USD at risk a share


def test_the_best_crossing_goes_first_and_the_rest_wait_for_its_protection(tmp_path):
    rig = Rig(tmp_path)
    rig.minute(LOW=(0.3, 0.0), TOP=(0.9, 0.0), NO=(0.1, 0.0))
    rig.tick()
    (top,) = rig.engine.trades()
    assert top.symbol == "TOP" and rig.store.journal(MODEL_MINUTE) == []
    rig.fill(top)  # protected: the loop runs strategy work again, in the same minute
    rig.now += timedelta(seconds=2)
    rig.tick()
    assert [t.symbol for t in rig.engine.trades()] == ["TOP", "LOW"]
    rig.fill(rig.engine.trades()[1])
    rig.tick()
    (row,) = rig.store.journal(MODEL_MINUTE)
    assert row.body["symbols"] == {"ENTER": 2, "ent": 1} and row.body["seconds"] == 1.5


def test_a_queued_minute_waits_for_the_protection_of_the_last_entry_before_it(tmp_path):
    rig = Rig(tmp_path)
    rig.now = BAR + M1 + timedelta(seconds=40)
    rig.minute(BAR, AAA=(0.3, 0.0))
    rig.minute(BAR + M1, BBB=(0.9, 0.0))
    rig.tick()
    assert [t.symbol for t in rig.engine.trades()] == ["AAA"]
    assert len(rig.store.journal(MODEL_MINUTE)) == 1  # the first minute itself is closed
    rig.fill(rig.engine.trades()[0])
    rig.tick()
    assert [t.symbol for t in rig.engine.trades()] == ["AAA", "BBB"]


def test_a_held_position_exits_on_the_exit_head_before_any_entry(tmp_path):
    rig = Rig(tmp_path)
    rig.minute(AAA=(0.3, 0.0))
    rig.tick()
    assert rig.scores.held == frozenset()
    rig.fill(rig.engine.trades()[0])
    rig.now += M1
    rig.minute(BAR + M1, AAA=(0.9, 0.19), BBB=(0.1, 0.0))
    rig.tick()
    assert rig.scores.held == {"AAA"}  # exits are scored for what is held
    assert rig.engine.trades()[0].exit_requested is None
    assert rig.records()[-1].decision.verdict is Verdict.HOLD
    rig.now += M1
    rig.minute(BAR + 2 * M1, AAA=(0.0, 0.2), BBB=(0.9, 0.0))
    rig.tick()
    (trade,) = rig.engine.trades()  # the exit goes first: BBB waits for it
    assert trade.symbol == "AAA" and trade.exit_requested == "strategy-exit"


@pytest.mark.parametrize("premarket", [False, True])
def test_a_session_the_version_does_not_name_spends_no_crossing(tmp_path, premarket):
    """Whether or not the platform trades the pre-market."""
    rig = Rig(tmp_path, cfg=replace(CFG, session=replace(CFG.session,
                                                         premarket_enabled=premarket)))
    early = BAR.replace(hour=8)
    rig.now = early + M1 + timedelta(seconds=20)
    rig.minute(early, AAA=(0.9, 0.0))
    rig.tick()
    assert rig.engine.trades() == [] and rig.store.journal(MODEL_CROSSING) == []
    (row,) = rig.store.journal(MODEL_MINUTE)
    assert row.body["symbols"] == {"session_not_traded": 1}
    rig.now = NOW
    rig.minute(AAA=(0.3, 0.0))
    rig.tick()
    assert [t.symbol for t in rig.engine.trades()] == ["AAA"]


def test_an_old_quote_reaches_no_profit_target(tmp_path):
    rig = Rig(tmp_path, exits=replace(EXITS, profit_target=D("0.01")))
    rig.minute(AAA=(0.3, 0.0))
    rig.tick()
    rig.fill(rig.engine.trades()[0])
    for k, sold in ((1, None), (2, "strategy-exit")):
        rig.now += M1
        rig.minute(BAR + k * M1, AAA=(0.0, 0.0))
        at = rig.now if sold else NOW
        rig.inbox.on_quote_withdrawn("AAA")
        rig.inbox.on_quote(Quote("AAA", D("10.20"), D("10.21"), D(1), D(1), at, at))
        rig.tick()
        assert rig.engine.trades()[0].exit_requested == sold


@pytest.mark.parametrize("version, cause", [
    ("other", "model_version_changed"), (None, "model_version_unknown"),
    ("not-kept", "model_version_unknown")])
def test_a_trade_of_another_version_gets_no_exit_and_stops_new_entries_until_it_is_closed(
        tmp_path, version, cause):
    rig = Rig(tmp_path, exits=replace(EXITS, max_minutes=1))
    if version == "other":
        record_version(rig.store, version, bundle="e0")
    old = rig.engine.open_trade("OLD", D(5), D("10.00"), D("9.00"), D(5),
                                settings_version=version)
    rig.fill(rig.engine.trade(old))
    rig.minute(OLD=(0.0, 0.9), AAA=(0.9, 0.0))
    rig.tick()
    rig.tick()
    (trade,) = rig.engine.trades()
    assert trade.symbol == "OLD" and trade.exit_requested is None
    held, crossed = (r.decision for r in rig.records())
    assert (held.verdict, held.decisive.note) == (Verdict.HOLD, cause)
    assert (crossed.verdict, crossed.decisive.note) == (Verdict.IGNORE,
                                                        "other_model_version_open")
    assert [r.body for r in rig.store.journal(VERSION_HELD)] == [{"trades": {"OLD": cause}}]
    said = {"model_version_changed": "OLD (opened by another version or a strategy)",
            "model_version_unknown": "OLD (no version recorded, as for a manual trade)"}
    assert len(rig.alerts) == 1 and said[cause] in rig.alerts[0]
    assert rig.evaluator.other_version_open == ("OLD",)  # what the status names
    rig.engine.request_exit(old, "flatten")  # the platform's own exit goes on
    rig.step()
    sale = next(o for o in rig.engine.orders(old) if o.leg is Leg.EXIT)
    rig.broker.fill(sale.client_order_id, D(5), D(10))
    rig.step()
    assert rig.engine.trades() == []
    rig.now += M1
    rig.minute(BAR + M1, AAA=(0.9, 0.0), BBB=(0.9, 0.0))
    rig.tick()
    assert [t.symbol for t in rig.engine.trades()] == ["BBB"]  # AAA's crossing is spent
    assert rig.store.journal(VERSION_HELD)[-1].body == {"trades": {}} and len(rig.alerts) == 1


def test_an_entry_of_another_version_that_may_still_fill_stops_new_entries(tmp_path):
    rig = Rig(tmp_path)
    rig.engine.open_trade("OLD", D(5), D("10.00"), D("9.00"), D(5))
    rig.minute(AAA=(0.9, 0.0))
    rig.tick()
    assert [t.symbol for t in rig.engine.trades()] == ["OLD"]
    assert rig.records()[0].decision.decisive.note == "other_model_version_open"


def test_the_same_bundles_under_other_platform_settings_are_the_same_version(tmp_path):
    rig = Rig(tmp_path)
    record_version(rig.store, "before", platform="2")
    old = rig.engine.open_trade("OLD", D(5), D("10.00"), D("9.00"), D(5),
                                settings_version="before")
    rig.fill(rig.engine.trade(old))
    rig.minute(OLD=(0.0, 0.9))
    rig.tick()
    assert rig.engine.trade(old).exit_requested == "strategy-exit" and rig.alerts == []


def test_a_day_without_its_decider_is_told_once_and_tried_again(tmp_path):
    rig = Rig(tmp_path)
    good = rig.make

    def changed():
        raise ModelRefused("bundles_changed", "x")

    rig.make = changed
    for k in range(3):
        rig.minute(BAR + k * M1, AAA=(0.9, 0.0))
        rig.now = NOW + k * M1
        rig.tick()
    rig.tick()
    assert [r.body for r in rig.store.journal(SCORES_FAILED)] == [{"cause": "bundles_changed: x"}]
    assert rig.evaluator.no_scores == "bundles_changed: x"
    assert len(rig.alerts) == 1 and rig.engine.trades() == []
    rig.make = good
    rig.now += M1
    rig.minute(BAR + 3 * M1, AAA=(0.9, 0.0))
    rig.tick()
    assert [t.symbol for t in rig.engine.trades()] == ["AAA"]


def test_a_held_symbol_without_a_score_holds_with_its_cause(tmp_path):
    rig = Rig(tmp_path)
    rig.minute(AAA=(0.3, 0.0))
    rig.tick()
    rig.fill(rig.engine.trades()[0])
    rig.now += M1
    rig.minute(BAR + M1, BBB=(0.0, 0.0))
    rig.tick()
    last = rig.records()[-1].decision
    assert (last.symbol, last.verdict, last.decisive.note) == ("AAA", Verdict.HOLD, "no_row")
    assert rig.engine.trades()[0].exit_requested is None


@pytest.mark.parametrize("seconds, sent", [(99, 1), (100, 0)])
def test_scores_of_a_minute_that_is_over_send_nothing_and_spend_the_crossing(
        tmp_path, seconds, sent):
    """The minute 10:34 is current until 10:36:00."""
    rig = Rig(tmp_path)
    rig.now = BAR + timedelta(seconds=20 + seconds)
    rig.minute(AAA=(0.3, 0.0))
    rig.tick()
    assert len(rig.engine.trades()) == sent
    assert len(rig.store.journal(SCORES_LATE)) == 1 - sent
    if not sent:
        assert [r.admission for r in rig.records()] == [Admission.NOT_EVALUATED]
        rig.minute(BAR + M1, AAA=(0.9, 0.0))
        rig.tick()
        assert rig.engine.trades() == []


def test_a_late_exit_is_recorded_and_not_asked(tmp_path):
    rig = Rig(tmp_path)
    rig.minute(AAA=(0.3, 0.0))
    rig.tick()
    rig.fill(rig.engine.trades()[0])
    rig.now = BAR + 3 * M1
    rig.minute(BAR + M1, AAA=(0.0, 0.9))
    rig.tick()
    assert rig.engine.trades()[0].exit_requested is None
    assert rig.records()[-1].decision.verdict is Verdict.EXIT


def test_a_restart_remembers_the_days_crossings_and_a_new_day_forgets_them(tmp_path):
    rig = Rig(tmp_path)
    rig.inbox.on_quote(Quote("AAA", D("9.99"), D("10.00"), D(1), D(1), NOW - M1, NOW - M1))
    rig.minute(AAA=(0.3, 0.0))
    rig.now = BAR + 2 * M1  # late: spent without a trade
    rig.tick()
    again = Rig(tmp_path, store=rig.store)
    again.now = NOW + 2 * M1
    again.minute(BAR + 2 * M1, AAA=(0.9, 0.0))
    again.tick()
    assert again.engine.trades() == []
    again.now = NOW + timedelta(days=1)
    again.minute(BAR + timedelta(days=1), AAA=(0.3, 0.0))
    again.tick()
    assert [t.symbol for t in again.engine.trades()] == ["AAA"]


def test_a_failed_read_of_the_days_crossings_decides_nothing_and_is_tried_again(
        tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    rig.minute(AAA=(0.3, 0.0))
    rig.now = BAR + 2 * M1  # late: spent without a trade
    rig.tick()
    again = Rig(tmp_path, store=rig.store)
    again.now = NOW + 2 * M1
    with monkeypatch.context() as patch:
        def broken(*a, **k):
            raise OSError("disk")
        patch.setattr(again.store, "journal", broken)
        again.minute(BAR + 2 * M1, AAA=(0.9, 0.0))
        with pytest.raises(OSError):
            again.tick()
    again.minute(BAR + 2 * M1, AAA=(0.9, 0.0))
    again.tick()
    assert again.engine.trades() == []


def test_a_version_of_another_session_enters_nothing(tmp_path):
    rig = Rig(tmp_path, entry=replace(ENTRY, sessions=frozenset({WindowKind.PRE})))
    rig.minute(AAA=(1.0, 0.0))
    rig.tick()
    assert rig.engine.trades() == [] and rig.records() == []
    assert rig.store.journal(MODEL_MINUTE)[0].body["symbols"] == {"session_not_traded": 1}
    assert rig.store.journal(MODEL_CROSSING) == []


def test_the_longest_hold_counts_from_the_entry_s_minute(tmp_path):
    rig = Rig(tmp_path, exits=replace(EXITS, max_minutes=2))
    rig.minute(AAA=(0.3, 0.0))
    rig.tick()
    rig.fill(rig.engine.trades()[0])  # seen at 10:35
    for k, asked in ((1, None), (2, None), (3, "strategy-exit")):
        rig.now += M1
        rig.minute(BAR + k * M1, AAA=(0.0, 0.0))
        rig.tick()
        assert rig.engine.trades()[0].exit_requested == asked


def test_admission_takes_the_model_only_while_it_is_enabled(tmp_path):
    rig = Rig(tmp_path, cfg=replace(CFG, model=replace(CFG.model, enabled=False)))
    rig.minute(AAA=(0.3, 0.0))
    rig.tick()
    (record,) = rig.records()
    assert record.admission is Admission.REFUSED and "active is" in record.refusal_cause


def test_outside_the_regular_session_admission_refuses_the_model_until_it_is_listed(tmp_path):
    cfg = replace(CFG, session=replace(CFG.session, premarket_enabled=True))
    rig = Rig(tmp_path, cfg=cfg, entry=replace(ENTRY, sessions=frozenset(WindowKind)))
    bar = BAR.replace(hour=8)
    rig.now = bar + timedelta(seconds=80)
    rig.minute(bar, AAA=(0.3, 0.0))
    rig.tick()
    (record,) = rig.records()
    assert record.admission is Admission.REFUSED and "pre-market" in record.refusal_cause


def test_one_symbols_error_and_a_failed_source_are_journaled_and_the_loop_goes_on(
        tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    real = ModelDecider.decide

    def decide(self, score, *a, **k):
        if score.symbol == "BAD":
            raise ValueError("bug")
        return real(self, score, *a, **k)

    monkeypatch.setattr(ModelDecider, "decide", decide)
    rig.minute(BAD=(0.9, 0.0), AAA=(0.3, 0.0))
    rig.scores.failed = "live_state_lost"
    rig.tick()
    rig.tick()
    assert [r.body["symbol"] for r in rig.store.journal(STRATEGY_ERROR)] == ["BAD"]
    assert [t.symbol for t in rig.engine.trades()] == ["AAA"]
    assert [r.body for r in rig.store.journal(SCORES_FAILED)] == [{"cause": "live_state_lost"}]
    assert rig.evaluator.no_scores == "live_state_lost"  # what the status says
    rig.scores.failed = None  # the next day works, then fails with a cause of its own
    rig.tick()
    rig.scores.failed = "live_state_lost"
    rig.tick()
    assert len(rig.store.journal(SCORES_FAILED)) == 2
    assert len(rig.alerts) == 2 and "live_state_lost" in rig.alerts[0]
    assert rig.market.model_symbols == {"AAA"}


def test_the_last_minute_keeps_its_quotes_until_it_is_decided(tmp_path):
    rig = Rig(tmp_path)
    rig.minute(LOW=(0.3, 0.0), TOP=(0.9, 0.0))
    rig.tick()  # TOP's order goes first; LOW waits for it
    followed = rig.market.model_symbols
    assert followed
    rig.scores.symbols = frozenset()  # the day has ended
    rig.tick()
    assert rig.market.model_symbols == followed
    rig.fill(rig.engine.trades()[0])
    rig.tick()
    rig.tick()
    assert [t.symbol for t in rig.engine.trades()] == ["TOP", "LOW"]
    assert rig.market.model_symbols == frozenset()


def test_the_lists_go_on_once_a_minute(tmp_path):
    rig = Rig(tmp_path)
    rig.tick()
    rig.tick()
    assert (rig.market.discovered, rig.market.collected, rig.market.rounds) == (1, 2, 0)
    rig.now = NOW.replace(hour=3)
    rig.tick()
    assert (rig.market.discovered, rig.market.rounds) == (1, 1)
