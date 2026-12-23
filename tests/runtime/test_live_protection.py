"""Protection tightened while the bot runs (backlog S5, runtime/liveprotection.py): a stricter
value in config/bot.toml takes effect on the next entry; a looser value, an invalid file or a
change of any other key is ignored for the run with a journal row and an alert; a file being
written is never read half old, half new."""

from __future__ import annotations

import json
import shutil
import threading
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

import pytest
from api.schema_check import errors  # tests/ is on the path: each test package sits in it
from baseline import write_baseline

from tickr import config, overrides, settings_version
from tickr.api import contract as api
from tickr.api.history import trade_strategy
from tickr.api.settingsapply import edited
from tickr.broker.base import Refused
from tickr.demo.world import cash_account
from tickr.engine.core import Leg
from tickr.live import control
from tickr.runtime import entries, service
from tickr.runtime.alerts import AlertKind
from tickr.runtime.live_switch import LiveSwitch
from tickr.runtime.liveprotection import (
    ADOPTED,
    IGNORED,
    Adoption,
    Ignored,
    IgnoredCause,
    LiveProtection,
    protection_specs,
    stricter,
)
from tickr.runtime.watch import Watch
from tickr.settings_schema import RECORDS, Applies, Loosens

from .test_entries import CALENDAR, CFG, NOW, ROOT
from .test_several_positions import Desk, quote

pytestmark = pytest.mark.skipif(not config.trading_gate(CFG).open,
                                reason="the configured trading gate is closed")

SLOTS = "risk.max_open_positions"
CEILING = "risk.max_daily_loss_usd"
STREAK = "risk.stop_out_streak_limit"
# status-v1 as the reader before derived `decider` keys shipped accepts it (tests/api).
BEFORE_DECIDER = (Path(__file__).resolve().parents[1] / "api" / "frozen"
                  / "status-v1.before-decider.schema.json")


class Alerts:
    def __init__(self) -> None:
        self.sent: list[tuple[AlertKind, str]] = []

    def alert(self, kind: AlertKind, text: str) -> None:
        self.sent.append((kind, text))


class Evaluator:
    no_scores, other_version_open = None, ()  # no model decides

    def __init__(self, desk) -> None:
        self.desk = desk


def write(path: Path, *changes: tuple[str, str]) -> None:
    text = path.read_text("utf-8")
    for key, value in changes:
        text = edited(text, key, value)
    api.write_atomic(path, text)


class Rig:
    """A bot that started on a config file with three position slots."""

    def __init__(self, tmp_path: Path) -> None:
        self.path = tmp_path / "config" / "bot.toml"
        self.path.parent.mkdir()
        write_baseline(self.path)
        write(self.path, (SLOTS, "3"))
        self.cfg = config.load(self.path, ROOT)
        self.desk = Desk(tmp_path, self.cfg)
        self.alerts = Alerts()
        self.protection = LiveProtection(self.cfg, self.path)
        self.facts = tmp_path / "run-facts.json"
        self.service = service.Service(
            self.desk.engine, now=lambda: NOW, calendar=CALENDAR,
            strategy=service.strategy_id(self.cfg),
            paths=service.ServicePaths(tmp_path / "status.json", tmp_path / "inbox",
                                       tmp_path / "processed", run_facts=self.facts),
            evaluator=Evaluator(self.desk.desk), watch=self.alerts, protection=self.protection)

    def pass_(self) -> None:
        """The loop's safe point, before strategy work."""
        self.service.check_protection()

    def rows(self, kind: str) -> list[dict]:
        return [r.body for r in self.desk.store.journal(kind)]

    def in_force(self) -> dict[str, str]:
        return {p.key: p.value for p in self.service.run_facts().protection_in_force}


def test_live_protection_is_the_at_once_risk_settings():
    keys = {s.key for s in protection_specs()}
    assert SLOTS in keys and CEILING in keys
    assert all(k.startswith("risk.") for k in keys)
    waits = {s.key for s in RECORDS if s.applies is not Applies.AT_ONCE}
    assert waits and not waits & keys


def test_a_tightening_mid_session_takes_effect_on_the_next_entry(tmp_path):
    rig = Rig(tmp_path)
    assert rig.desk.enter("AAA").admission == "taken"
    rig.desk.fill("AAA")
    (stop,) = rig.desk.stops("AAA")
    write(rig.path, (SLOTS, "1"))
    rig.pass_()
    (row,) = rig.rows(ADOPTED)
    assert row["changes"] == [{"key": SLOTS, "before": "3", "after": "1"}]
    assert row["digest_before"] == rig.cfg.digest != row["digest_after"]
    record = rig.desk.enter("BBB")
    assert record.admission == "refused"
    assert record.refusal_cause.startswith("POSITION_LIMIT_REACHED: 1 open position(s), limit 1")
    # The open trade keeps the protection it was opened with: its stop is untouched.
    assert rig.desk.stops("AAA") == [stop]
    facts = api.read_run_facts(rig.facts)  # written after the adoption
    assert facts.run_id == rig.desk.engine.run_id
    adopted = {p.key: p for p in facts.protection_in_force}[SLOTS]
    assert (adopted.value, adopted.adopted_at) == ("1", NOW)
    assert {p.key: p.adopted_at for p in facts.protection_in_force}[CEILING] is None
    assert rig.alerts.sent == []
    rig.pass_()  # the same file again: nothing new
    assert len(rig.rows(ADOPTED)) == 1


def test_a_loosening_mid_session_is_ignored_until_the_next_session(tmp_path):
    rig = Rig(tmp_path)
    write(rig.path, (SLOTS, "4"))
    rig.pass_()
    assert rig.rows(ADOPTED) == []
    (row,) = rig.rows(IGNORED)
    assert row["cause"] == "loosens" and f"{SLOTS} 3 -> 4" in row["detail"]
    assert [k for k, _ in rig.alerts.sent] == [AlertKind.PROTECTION_CHANGE_IGNORED]
    assert rig.in_force()[SLOTS] == "3"
    for symbol in ("AAA", "BBB", "CCC"):
        assert rig.desk.enter(symbol).admission == "taken"
    assert rig.desk.enter("DDD").refusal_cause.startswith("POSITION_LIMIT_REACHED")
    rig.pass_()  # ignored once, not alerted again every pass
    assert len(rig.alerts.sent) == 1
    # The next session starts from the file.
    assert LiveProtection(config.load(rig.path, ROOT), rig.path).risk.max_open_positions == 4


def test_an_adopted_limit_changes_the_fingerprint_of_the_limits_only(tmp_path):
    rig = Rig(tmp_path)
    before = config.config_digests(rig.protection.config)
    write(rig.path, (CEILING, "200"))
    rig.pass_()
    after = config.config_digests(rig.protection.config)
    assert (after.fixed == before.fixed, after.limits == before.limits) == (True, False)
    # The same as of a bot started with that limit.
    assert after == config.config_digests(config.load(rig.path, ROOT))


def test_a_tightening_beside_a_loosening_is_never_half_applied(tmp_path):
    rig = Rig(tmp_path)
    write(rig.path, (SLOTS, "2"), (CEILING, "301"))
    rig.pass_()
    assert rig.rows(ADOPTED) == [] and rig.rows(IGNORED)[0]["cause"] == "loosens"
    assert rig.in_force()[SLOTS] == "3" and rig.in_force()[CEILING] == "300"


STREAK = "risk.stop_out_streak_limit"
WEEKLY = "risk.max_weekly_loss_usd"
PERCENTS = ("risk.planned_loss_percent", "risk.position_notional_cap_percent",
            "risk.max_daily_loss_percent")


@pytest.mark.parametrize(("old", "new", "tighter"), [
    (0, 3, True),  # turned on
    (3, 2, True),  # lowered, still on
    (3, 4, False),  # raised
    (3, 0, False),  # turned off
    (0, 0, False), (3, 3, False)])  # unchanged
def test_a_limit_where_0_is_off_is_stricter_only_turned_on_or_lowered(old, new, tighter):
    specs = {s.key: s for s in protection_specs()}
    for key in (STREAK, WEEKLY, *PERCENTS):
        assert specs[key].loosens is Loosens.RAISE_OR_OFF
        assert stricter(specs[key], D(old), D(new)) is tighter


def test_a_loss_lock_turned_on_or_lowered_is_adopted_and_raised_or_off_is_ignored(tmp_path):
    rig = Rig(tmp_path)
    assert rig.in_force()[STREAK] == "0"  # shipped off
    write(rig.path, (STREAK, "3"))
    rig.pass_()
    (row,) = rig.rows(ADOPTED)
    assert row["changes"] == [{"key": STREAK, "before": "0", "after": "3"}]
    assert rig.desk.desk.limits.stop_out_streak_limit == 3
    for value in ("0", "4"):  # off, then raised: both loosen
        write(rig.path, (STREAK, value))
        rig.pass_()
        assert rig.rows(IGNORED)[-1]["cause"] == "loosens"
        assert rig.in_force()[STREAK] == "3"
    write(rig.path, (STREAK, "2"))
    rig.pass_()
    assert [r["changes"][0]["after"] for r in rig.rows(ADOPTED)] == ["3", "2"]
    assert rig.desk.desk.limits.stop_out_streak_limit == 2


def funded(rig: Rig, equity: str) -> None:
    rig.desk.broker.funds = cash_account(D(equity))


@pytest.mark.parametrize(("key", "usd"), [
    (PERCENTS[0], "planned_loss_usd"), (PERCENTS[1], "position_notional_cap_usd"),
    (PERCENTS[2], "max_daily_loss_usd")])
def test_a_percent_turned_on_or_lowered_sizes_and_admits_the_next_entry(tmp_path, key, usd):
    rig = Rig(tmp_path)
    desk = rig.desk.desk
    funded(rig, "20000")
    write(rig.path, (key, "0.2"))  # 40 USD
    rig.pass_()
    assert rig.rows(ADOPTED)[0]["changes"] == [{"key": key, "before": "0", "after": "0.2"}]
    assert getattr(desk.limits, key.removeprefix("risk.")) == D("0.2")
    desk.refresh_equity(NOW)
    assert getattr(desk.in_force.risk, usd) == D(40)
    for value in ("0", "0.3"):  # off, then raised: both loosen
        write(rig.path, (key, value))
        rig.pass_()
        assert rig.rows(IGNORED)[-1]["cause"] == "loosens" and rig.in_force()[key] == "0.2"
    write(rig.path, (key, "0.1"))
    rig.pass_()
    assert getattr(desk.in_force.risk, usd) == D(20)
    # 3.50 USD at risk and 101 USD of notional: refused by the cap alone.
    assert rig.desk.enter("AAA").admission == (
        "refused" if usd == "position_notional_cap_usd" else "taken")
    # 21 USD at risk, over the 20 USD of either loss limit.
    assert rig.desk.enter("BBB", quantity=D(60)).admission == "refused"


def ceiling_alerts(rig: Rig, monkeypatch, loss: str) -> list[str]:
    """What a watch wired by the service alerts with today's net loss at `loss`."""
    monkeypatch.setattr("tickr.runtime.watch.realized_loss_today", lambda engine, now: D(loss))
    rig.service.watch.check()
    return [text for kind, text in rig.alerts.sent if kind is AlertKind.DAILY_CEILING_REACHED]


def watched(tmp_path) -> Rig:
    rig = Rig(tmp_path)
    watch = Watch(rig.desk.engine, rig.cfg, SimpleNamespace(completed=list), lambda: NOW)
    watch.alert = rig.alerts.alert  # the text, before any channel
    rig.service = service.Service(
        rig.desk.engine, now=lambda: NOW, calendar=CALENDAR,
        strategy=service.strategy_id(rig.cfg), paths=rig.service.paths,
        evaluator=Evaluator(rig.desk.desk), watch=watch, protection=rig.protection)
    return rig


def test_the_ceiling_alert_follows_a_ceiling_tightened_while_running(tmp_path, monkeypatch):
    rig = watched(tmp_path)
    assert ceiling_alerts(rig, monkeypatch, "200") == []
    write(rig.path, (CEILING, "200"))
    rig.pass_()
    (text,) = ceiling_alerts(rig, monkeypatch, "200")
    assert "reached the 200 USD ceiling" in text


def test_the_ceiling_alert_follows_the_percent_once_the_equity_is_known(tmp_path, monkeypatch):
    rig = watched(tmp_path)
    funded(rig, "5000")
    write(rig.path, (PERCENTS[2], "1"))
    rig.pass_()
    assert ceiling_alerts(rig, monkeypatch, "299") == []  # no equity read: the 300 USD ceiling
    rig.desk.desk.refresh_equity(NOW)
    (text,) = ceiling_alerts(rig, monkeypatch, "50")
    assert "reached the 50.00 USD ceiling" in text


def test_a_working_entry_is_guarded_by_the_ceiling_it_was_admitted_under(tmp_path, monkeypatch):
    """The equity falling between two reads cancels nothing; a realized loss that puts the open
    reservations over that ceiling does. Before any entry the guard uses the USD ceiling."""
    rig = Rig(tmp_path)
    seen: list[D] = []
    guard = entries.guard_entries

    def spy(engine, config, *rest) -> None:
        seen.append(config.risk.max_daily_loss_usd)
        guard(engine, config, *rest)

    monkeypatch.setattr(entries, "guard_entries", spy)
    rig.service.market = SimpleNamespace(inbox=SimpleNamespace(latest=quote))
    funded(rig, "5000")
    write(rig.path, (PERCENTS[2], "0.2"))  # 10 USD
    rig.pass_()
    rig.service._guard_entries()
    assert rig.desk.enter("AAA").admission == "taken"  # reserves 3.50 of the 10
    funded(rig, "1500")  # 3 USD now: under the reservation
    later = NOW + timedelta(seconds=float(CFG.risk.buying_power_max_age_seconds))
    rig.desk.desk.refresh_equity(later)
    assert rig.desk.desk.in_force.risk.max_daily_loss_usd == D(3)
    rig.service._guard_entries()
    assert seen == [D(300), D(10)] and entry_kept(rig)
    monkeypatch.setattr(entries, "realized_loss_today", lambda engine, now: D(7))
    rig.service._guard_entries()
    assert not entry_kept(rig)


def entry_kept(rig: Rig) -> bool:
    (entry,) = [o for o in rig.desk.engine.orders(rig.desk.trade_of("AAA").trade_id)
                if o.leg is Leg.ENTRY]
    return entry.cancel_state is None


def test_an_invalid_file_is_ignored_with_an_alert_and_a_later_valid_one_is_adopted(tmp_path):
    rig = Rig(tmp_path)
    good = rig.path.read_text("utf-8")
    api.write_atomic(rig.path, edited(good, SLOTS, "0"))  # config.load refuses 0 slots
    rig.pass_()
    (row,) = rig.rows(IGNORED)
    assert row["cause"] == "invalid" and "max_open_positions" in row["detail"]
    assert [k for k, _ in rig.alerts.sent] == [AlertKind.PROTECTION_CHANGE_IGNORED]
    assert rig.in_force()[SLOTS] == "3"
    api.write_atomic(rig.path, good.replace("[risk]", "[risk", 1))  # does not parse
    rig.pass_()
    assert [r["cause"] for r in rig.rows(IGNORED)] == ["invalid", "invalid"]
    api.write_atomic(rig.path, edited(good, SLOTS, "2"))
    rig.pass_()
    assert rig.in_force()[SLOTS] == "2"


def outside(rig: Rig, key: str) -> str:
    """Take a [risk] key out of live protection, as a key that waits for the next start is."""
    rig.protection.specs = tuple(s for s in rig.protection.specs if s.key != key)
    return key


def test_a_change_outside_live_protection_is_ignored_whole(tmp_path):
    rig = Rig(tmp_path)
    write(rig.path, (SLOTS, "2"), (outside(rig, STREAK), "3"),
          ("orders.fees_unknown_alert_seconds", "601"))
    rig.pass_()
    (row,) = rig.rows(IGNORED)
    assert row["cause"] == "other_keys"
    assert STREAK in row["detail"] and "[orders]" in row["detail"]
    assert rig.in_force()[SLOTS] == "3"


def test_a_tightening_after_a_change_that_waits_for_a_restart_is_adopted(tmp_path):
    """The settings API answers restart_needed only for the first change; the tightening
    applied after it in the same run must then take effect without a restart."""
    rig = Rig(tmp_path)
    write(rig.path, (outside(rig, STREAK), "3"))
    rig.pass_()
    assert [r["cause"] for r in rig.rows(IGNORED)] == ["other_keys"]
    write(rig.path, (SLOTS, "1"))
    rig.pass_()
    (row,) = rig.rows(ADOPTED)
    assert row["changes"] == [{"key": SLOTS, "before": "3", "after": "1"}]
    assert len(rig.rows(IGNORED)) == 1 and len(rig.alerts.sent) == 1
    # The waiting change is still not in force: it applies at the next start.
    assert rig.protection.config.risk.stop_out_streak_limit == \
        rig.cfg.risk.stop_out_streak_limit
    assert rig.desk.enter("AAA").admission == "taken"
    assert rig.desk.enter("BBB").refusal_cause.startswith("POSITION_LIMIT_REACHED")


def test_an_unreadable_file_is_reported_once_per_stretch(tmp_path):
    rig = Rig(tmp_path)
    rig.path.unlink()
    rig.pass_()
    rig.pass_()
    assert [r["cause"] for r in rig.rows(IGNORED)] == ["unreadable"]
    assert len(rig.alerts.sent) == 1


def test_a_file_caught_half_written_is_invalid_never_a_torn_mix(tmp_path):
    rig = Rig(tmp_path)
    write(rig.path, (CEILING, "250"))
    full = rig.path.read_bytes()
    reads = iter((full[: len(full) // 2], full))
    protection = LiveProtection(rig.cfg, rig.path, read=lambda _: next(reads))
    first = protection.check(NOW)
    assert isinstance(first, Ignored) and first.cause is IgnoredCause.INVALID
    assert protection.risk == rig.cfg.risk
    second = protection.check(NOW + timedelta(seconds=1))
    assert isinstance(second, Adoption)
    assert second.changes == ((CEILING, D(300), D(250)),)


def test_an_apps_tightening_is_adopted_and_refused_owner_settings_are_reported_once(tmp_path):
    rig = Rig(tmp_path)
    before = rig.path.read_bytes()
    owner = overrides.location(before, tmp_path)
    owner.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(ROOT / "config" / "settings_schema.toml", tmp_path / "config")
    protection = LiveProtection(replace(rig.cfg, root=tmp_path), rig.path)
    owner.write_text(overrides.text_of({SLOTS: "2"}), "utf-8")
    assert isinstance(protection.check(NOW), Adoption)
    assert protection.risk.max_open_positions == 2 and rig.path.read_bytes() == before
    owner.write_text('[platform]\n"run.environment" = 1\n', "utf-8")
    found = protection.check(NOW)
    assert isinstance(found, Ignored)
    assert (found.digest, found.cause) == (None, IgnoredCause.INVALID)
    assert protection.check(NOW) is None
    assert protection.risk.max_open_positions == 2
    owner.write_text(overrides.text_of({SLOTS: "2"}), "utf-8")
    rig.path.write_bytes(before + b"# \xff\n")  # not UTF-8: invalid, never an error in the loop
    found = protection.check(NOW)
    assert isinstance(found, Ignored) and found.cause is IgnoredCause.INVALID
    assert protection.risk.max_open_positions == 2


def test_no_torn_read_while_the_settings_api_writes_the_file(tmp_path):
    """Each value the writer leaves is complete: the bot sees the old file or the new one."""
    rig = Rig(tmp_path)
    protection = LiveProtection(rig.cfg, rig.path)
    done = threading.Event()

    def writer() -> None:
        for ceiling in range(299, 199, -1):
            write(rig.path, (CEILING, str(ceiling)))
        done.set()

    thread = threading.Thread(target=writer)
    thread.start()
    found = []
    while not done.is_set():
        found.append(protection.check(NOW))
    thread.join()
    found.append(protection.check(NOW))
    assert not [f for f in found if isinstance(f, Ignored)]
    assert protection.risk.max_daily_loss_usd == D(200)


def test_the_loop_adopts_a_tightening_each_pass(tmp_path):
    rig = Rig(tmp_path)
    rig.service.watch = None  # the loop's watch upkeep is not under test
    write(rig.path, (SLOTS, "2"))
    left = [1]

    def should_stop() -> bool:
        left[0] -= 1
        return left[0] < 0

    assert rig.service.run(should_stop=should_stop, sleep=lambda _: None,
                           monotonic=lambda: 0.0)
    assert [r["changes"][0]["after"] for r in rig.rows(ADOPTED)] == ["2"]
    facts = api.read_run_facts(rig.facts)
    assert {p.key: p.value for p in facts.protection_in_force}[SLOTS] == "2"
    # A reader from before the run facts still reads status.json while a tightening is in
    # force: it carries none of them.
    raw = json.loads((tmp_path / "status.json").read_text("utf-8"))
    assert "protection_in_force" not in raw
    assert errors(json.loads(BEFORE_DECIDER.read_text("utf-8")), raw) == []


def test_the_live_fence_starts_before_recovery_and_follows_an_adopted_limit(tmp_path,
                                                                           monkeypatch):
    rig = Rig(tmp_path)
    rig.service.watch = None
    write(rig.path, (SLOTS, "2"))
    seen = []

    def no_key():
        raise Refused("authority_unknown")
    fence = SimpleNamespace(config=rig.cfg, begin=lambda: seen.append("begin"), authority=no_key)
    rig.service.live = LiveSwitch(rig.desk.engine, control.Store(tmp_path / "live.sqlite3"), fence,
                                  lambda: NOW)
    recover = rig.desk.engine.recover
    monkeypatch.setattr(rig.desk.engine, "recover", lambda: (seen.append("recover"), recover()))
    passes = iter([False, True])
    rig.service.run(should_stop=lambda: next(passes, True), sleep=lambda _: None,
                    monotonic=lambda: 0.0)
    assert seen == ["begin", "recover"]
    assert config.config_digests(fence.config).limits \
        == config.config_digests(rig.protection.config).limits \
        != config.config_digests(rig.cfg).limits


def test_the_run_facts_are_written_at_start_and_on_adoption_only(tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    rig.service.watch = None
    written: list[api.RunFactsV1] = []
    monkeypatch.setattr(api, "write_run_facts", lambda _path, facts: written.append(facts))
    left = [3]

    def should_stop() -> bool:
        left[0] -= 1
        return left[0] < 0

    assert rig.service.run(should_stop=should_stop, sleep=lambda _: None,
                           monotonic=lambda: 0.0)
    assert [{p.key: p.value for p in f.protection_in_force}[SLOTS] for f in written] == ["3"]
    write(rig.path, (SLOTS, "2"))
    rig.pass_()
    rig.pass_()  # the same file again: nothing new, nothing written
    assert [{p.key: p.value for p in f.protection_in_force}[SLOTS] for f in written] == ["3", "2"]


def test_the_run_facts_are_written_after_the_journal_row_and_the_adoption(tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    seen: list[tuple[int, int]] = []

    def record(_path, _facts) -> None:
        seen.append((len(rig.rows(ADOPTED)), rig.desk.desk.limits.max_open_positions))

    monkeypatch.setattr(api, "write_run_facts", record)
    write(rig.path, (SLOTS, "1"))
    rig.pass_()
    assert seen == [(1, 1)]


def test_a_failed_run_facts_write_keeps_trading_and_the_adoption(tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    calls = []

    def fail(_path, _facts) -> None:
        calls.append(1)
        raise OSError("disk full")

    monkeypatch.setattr(api, "write_run_facts", fail)
    write(rig.path, (SLOTS, "2"))
    rig.pass_()  # never raises
    write(rig.path, (SLOTS, "1"))
    rig.pass_()
    assert len(calls) == 2  # one try per adoption, never retried
    (row,) = rig.rows(service.RUN_FACTS_WRITE_FAILED)  # once per stretch of failures
    assert row == {"error": "OSError", "detail": "disk full"}
    assert [r["changes"][0]["after"] for r in rig.rows(ADOPTED)] == ["2", "1"]
    assert rig.in_force()[SLOTS] == "1"
    assert rig.desk.enter("AAA").admission == "taken"
    record = rig.desk.enter("BBB")
    assert record.admission == "refused"
    assert record.refusal_cause.startswith("POSITION_LIMIT_REACHED: 1 open position(s), limit 1")


# --- the settings version of an adoption (backlog S3 with S5) -----------------------------

VALUES = {"strategy": {"name": "price-action-v1", "version": "3"}}


def computed(cfg: config.Config) -> settings_version.SettingsVersion:
    return settings_version.compute(settings_version.platform_part(cfg), VALUES)


def versioned(rig: Rig, versions=computed) -> str:
    """The rig's desk computes settings versions as the bot does; returns the started one."""
    rig.desk.desk.versions = versions
    started = computed(rig.cfg)
    rig.desk.store.record_settings_version(started.value, started.contents)
    rig.desk.desk.settings_version = started.value
    rig.service.strategy = replace(rig.service.strategy, settings_version=started.value)
    return started.value


def opened_under(rig: Rig, symbol: str) -> str | None:
    return trade_strategy(rig.desk.store, rig.desk.trade_of(symbol).trade_id).settings_version


def test_a_trade_opened_after_an_adoption_carries_the_new_version(tmp_path):
    rig = Rig(tmp_path)
    started = versioned(rig)
    assert rig.desk.enter("AAA").admission == "taken"
    write(rig.path, (SLOTS, "2"))
    rig.pass_()
    assert rig.desk.enter("BBB").admission == "taken"
    new = opened_under(rig, "BBB")
    assert new not in (None, started)
    assert opened_under(rig, "AAA") == started  # opened before the adoption: keeps its version
    (row,) = rig.desk.store.query(
        "SELECT contents FROM settings_versions WHERE settings_version = ?", (new,))
    assert f'"{SLOTS}":2' in row[0]  # the new version holds the tightened value
    assert f'"{SLOTS}":3' not in row[0]
    assert api.read_run_facts(rig.facts).settings_version == new
    assert rig.rows(service.SETTINGS_VERSION_REFUSED) == []


def refuse(_cfg: config.Config) -> settings_version.SettingsVersion:
    raise settings_version.SettingsVersionRefused("no_canonical_form", "risk.x: no form")


@pytest.mark.parametrize("cause", ["no_canonical_form", settings_version.CONFLICT])
def test_a_refused_version_keeps_the_adoption_and_records_none(tmp_path, cause):
    rig = Rig(tmp_path)
    if cause == settings_version.CONFLICT:
        versioned(rig)
        tightened = replace(rig.cfg, risk=replace(rig.cfg.risk, max_open_positions=1))
        rig.desk.store.record_settings_version(computed(tightened).value, "other contents")
    else:
        versioned(rig, refuse)
    write(rig.path, (SLOTS, "1"))
    rig.pass_()
    assert len(rig.rows(ADOPTED)) == 1  # adopted, never undone
    (row,) = rig.rows(service.SETTINGS_VERSION_REFUSED)
    assert row["settings_version_refused"] == cause
    assert rig.desk.desk.settings_version is None  # the stale version is never kept
    assert api.read_run_facts(rig.facts).settings_version is None
    assert rig.desk.enter("AAA").admission == "taken"
    assert opened_under(rig, "AAA") is None
    record = rig.desk.enter("BBB")
    assert record.refusal_cause.startswith("POSITION_LIMIT_REACHED: 1 open position(s), limit 1")
