"""The bot's side of a broker key change (runtime/key_change.py) and how the credentials
worker reads its report (broker/keyreport.py)."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

from tickr.broker import keyreport
from tickr.broker.keystate import KeyState
from tickr.runtime.key_change import (
    KEY_CHANGE_FAILED,
    KEY_RESTART,
    NOT_LOADED,
    RESTART_CAUSE,
    KeyChange,
)
from tickr.runtime.restartrequest import request_path

from .test_account_choice import CFG, Bot

NAME = CFG.environment_name
FRESH = timedelta(seconds=30)
STATE = "keys.json"
SINCE = datetime(2026, 11, 13, 15, 0, tzinfo=UTC)
SHOWN = ("8K2Q", "Margin · •••• 4821")


@pytest.fixture
def folder(tmp_path):
    made = tmp_path / "report"
    made.mkdir()
    return made


@pytest.fixture
def state(tmp_path):
    made = KeyState(tmp_path / CFG.run.data_dir / STATE, NAME)
    made._path.parent.mkdir(exist_ok=True)
    made.create()
    return made


@pytest.fixture
def bot(tmp_path, monkeypatch):
    monkeypatch.setenv(CFG.environment.generation_variable, "2")
    env = replace(CFG.environment, credential_state_file=str(
        tmp_path / CFG.run.data_dir / STATE))
    keys = replace(CFG.broker_keys, handover_dir=str(tmp_path))
    return Bot(tmp_path, cfg=replace(CFG, root=tmp_path, broker_keys=keys,
                                     environments={**CFG.environments, NAME: env}))


def _hand(bot, generation):
    """What the bot's next start would load."""
    folder = Path(bot.cfg.broker_keys.handover_dir)
    (folder / f"{NAME}.env").write_text(
        f"KEY='a'\n{CFG.environment.generation_variable}='{generation}'\n")


@pytest.fixture
def change(bot, folder, state):
    return KeyChange(bot.engine, folder, lambda: True, lambda: bot.now)


def _report(change, folder, bot):
    change.step()
    return keyreport.read(folder, NAME, bot.now, FRESH)


def test_the_report_names_the_key_this_process_was_started_with(change, folder, bot):
    report = _report(change, folder, bot)
    assert (report.generation, report.account_read, report.issued, report.flat) == (
        2, True, 0, False)


@pytest.mark.parametrize("value", ["", "x", "-1", "²"])
def test_a_start_without_a_generation_reports_none(bot, folder, tmp_path, monkeypatch, value):
    monkeypatch.setenv(CFG.environment.generation_variable, value)
    change = KeyChange(bot.engine, folder, lambda: False, lambda: bot.now)
    report = _report(change, folder, bot)
    assert (report.generation, report.account_read) == (0, False)


def test_flat_counts_only_a_broker_read_made_after_the_change_was_seen(change, folder, bot,
                                                                       state):
    assert bot.engine.reconcile()  # flat, but read while entries were open
    number = state.begin("connect", None, SINCE)
    first = _report(change, folder, bot)
    assert (first.issued, first.flat) == (number, False)
    assert not _report(change, folder, bot).flat  # still the same read
    assert bot.engine.reconcile()
    assert _report(change, folder, bot).flat
    state.settle()
    state.begin("connect", None, SINCE)  # another change starts over
    assert not _report(change, folder, bot).flat


def test_anything_at_the_broker_is_not_flat(change, folder, bot, state, monkeypatch):
    state.begin("connect", None, SINCE)
    change.step()
    bot.broker.add_foreign_position("AAA", D(5), D("3.10"))  # in no record of ours
    bot.engine.reconcile()
    assert not _report(change, folder, bot).flat
    bot.broker.holdings.clear()
    assert bot.engine.reconcile() and _report(change, folder, bot).flat
    monkeypatch.setattr(bot.engine, "live_orders", lambda: ["an order nobody can place"])
    assert not _report(change, folder, bot).flat
    monkeypatch.undo()
    bot.engine.broker_view = None  # the latest read failed
    assert not _report(change, folder, bot).flat


def test_a_lost_key_state_never_makes_a_report_flat(change, folder, bot, state, tmp_path):
    state.begin("connect", None, SINCE)
    change.step()
    assert bot.engine.reconcile()
    (tmp_path / CFG.run.data_dir / STATE).write_text("{")
    report = _report(change, folder, bot)
    assert (report.issued, report.flat) == (0, False)


def test_a_report_that_cannot_be_written_is_journaled_once(bot, tmp_path):
    change = KeyChange(bot.engine, tmp_path / "missing", lambda: True, lambda: bot.now)
    change.step()
    change.step()
    assert len(bot.store.journal(KEY_CHANGE_FAILED)) == 1


def test_without_keys_from_the_site_nothing_is_written(bot, tmp_path):
    assert not KeyChange(bot.engine, None, lambda: True, lambda: bot.now).step()
    assert bot.store.journal(KEY_CHANGE_FAILED) == []


def test_only_a_report_of_now_counts(change, folder, bot):
    change.step()
    assert keyreport.read(folder, NAME, bot.now + FRESH, FRESH) is not None
    assert keyreport.read(folder, NAME, bot.now + FRESH + timedelta(seconds=1), FRESH) is None
    assert keyreport.read(folder, NAME, bot.now - timedelta(seconds=1), FRESH) is None
    assert keyreport.read(folder, "other", bot.now, FRESH) is None


@pytest.mark.parametrize("damage", [
    {"format": "v2"}, {"environment": "other"}, {"generation": "2"}, {"generation": True},
    {"flat": 1}, {"account_read": "yes"}, {"issued": None}, {"written_at": "today"},
    {"written_at": "2026-11-16T11:00:00"}, {"written_at": 5}, {"extra": 1}, {"pad": "x" * 2000}])
def test_a_damaged_report_is_no_report(change, folder, bot, damage):
    change.step()
    file = keyreport.path(folder, NAME)
    file.write_text(json.dumps({**json.loads(file.read_text()), **damage}))
    assert keyreport.read(folder, NAME, bot.now, FRESH) is None


@pytest.mark.parametrize("raw", [b"", b"[]", b"\xff", b"{"])
def test_text_that_is_no_report(folder, bot, raw):
    keyreport.path(folder, NAME).write_bytes(raw)
    assert keyreport.read(folder, NAME, bot.now, FRESH) is None


def _commit(state, generation, bot):
    """The worker hands over and commits keys until this generation."""
    _hand(bot, generation)
    while state.read().generation < generation:
        state.begin("connect", state.read().generation or None, SINCE)
        state.install("1", "a" * 64, *SHOWN)
        if state.read().generation < generation:
            state.settle()


@pytest.fixture
def running(bot, folder, state):
    """A bot that was started with the committed key, generation 2."""
    _commit(state, 2, bot)
    return KeyChange(bot.engine, folder, lambda: True, lambda: bot.now)


def _requests(bot):
    file = request_path(bot.cfg)
    return json.loads(file.read_text())["cause"] if file.exists() else None


def test_a_new_key_restarts_the_bot_once(running, bot, state):
    assert not running.step() and _requests(bot) is None
    state.settle()
    _commit(state, 3, bot)
    assert not running.step() and _requests(bot) == RESTART_CAUSE
    request_path(bot.cfg).unlink()  # the host took it
    running.step()
    assert _requests(bot) is None
    assert [row.body for row in bot.store.journal(KEY_RESTART)] == [
        {"running": 2, "generation": 3}]


@pytest.mark.parametrize("held", ["trades", "live_orders"])
def test_a_bot_that_holds_something_finishes_it_on_the_old_key_first(running, bot, state,
                                                                    monkeypatch, held):
    state.settle()
    _commit(state, 3, bot)
    monkeypatch.setattr(bot.engine, held, lambda: ["one"])
    assert not running.step() and _requests(bot) is None
    monkeypatch.undo()
    running.step()
    assert _requests(bot) == RESTART_CAUSE


def test_a_start_that_never_gets_the_committed_key_restarts_once_in_all(bot, folder, state):
    _commit(state, 3, bot)  # committed while this process was starting with generation 2
    for start in range(3):
        late = KeyChange(bot.engine, folder, lambda: True, lambda: bot.now)
        assert not late.step() and not late.step()
        assert _requests(bot) == (RESTART_CAUSE if start == 0 else None)
        request_path(bot.cfg).unlink(missing_ok=True)
        assert [row.body for row in bot.store.journal(KEY_CHANGE_FAILED)] == [
            {"what": "restart", "error": NOT_LOADED}] * start
    state.settle()
    _commit(state, 4, bot)  # another key is tried again
    assert not late.step() and _requests(bot) == RESTART_CAUSE


def test_a_start_with_a_key_that_was_never_committed_gets_the_committed_one(bot, folder, state,
                                                                           monkeypatch):
    _commit(state, 2, bot)
    state.settle()
    number = state.begin("replace", 2, SINCE)
    _hand(bot, number)  # the worker stops here, before it names the new key
    monkeypatch.setenv(CFG.environment.generation_variable, str(number))
    early = KeyChange(bot.engine, folder, lambda: True, lambda: bot.now)
    assert not early.step() and _requests(bot) is None  # a restart would load the same key
    _hand(bot, 2)  # the worker is back and hands over the committed key
    assert not early.step() and _requests(bot) == RESTART_CAUSE


def test_a_bot_without_a_site_key_runs_on_and_takes_the_first_one(bot, folder, state,
                                                                 monkeypatch):
    monkeypatch.delenv(CFG.environment.generation_variable)
    first = KeyChange(bot.engine, folder, lambda: True, lambda: bot.now)
    assert not first.step() and not first.step() and _requests(bot) is None
    _commit(state, 1, bot)
    assert not first.step() and _requests(bot) == RESTART_CAUSE
    request_path(bot.cfg).unlink()
    assert not first.step() and _requests(bot) is None


def test_a_restart_that_could_not_be_asked_for_is_asked_for_again(running, bot, state):
    state.settle()
    _commit(state, 3, bot)
    control = request_path(bot.cfg).parent
    control.rmdir()
    running.step()
    running.step()
    [failed] = bot.store.journal(KEY_CHANGE_FAILED)
    assert failed.body == {"what": "restart request", "error": "RestartRequestRefused"}
    control.mkdir()
    running.step()
    assert _requests(bot) == RESTART_CAUSE


def test_the_bot_ends_when_its_key_is_taken_out(running, bot, state, tmp_path):
    state.settle()
    state.begin("remove_when_flat", 2, SINCE)
    assert not running.step()  # still the bot's to sell with
    state.clear()
    assert running.step() and _requests(bot) is None


def test_a_state_that_cannot_be_read_neither_ends_nor_restarts_the_bot(running, bot, state):
    state._path.write_text("{")
    assert not running.step() and _requests(bot) is None


def test_the_run_ends_by_itself_when_the_key_is_taken_out(bot, monkeypatch):
    monkeypatch.setattr(bot.service.key_change, "step", lambda: True)
    bot.service.run(should_stop=lambda: pytest.fail("a second pass") if bot.service.key_removed
                    else False, sleep=lambda _s: None, monotonic=lambda: 0.0)
    assert bot.service.key_removed and bot.service.stopped_by is None
