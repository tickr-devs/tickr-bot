"""The bot's report on the broker key it runs (runtime/key_report.py) and how the credentials
worker reads it (broker/keyreport.py)."""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal as D

import pytest

from tickr.broker import keyreport
from tickr.broker.keystate import KeyState
from tickr.runtime.key_report import KEY_REPORT_FAILED, KeyReporter

from .test_account_choice import CFG, Bot

NAME = CFG.environment_name
FRESH = timedelta(seconds=30)


@pytest.fixture
def folder(tmp_path):
    made = tmp_path / "report"
    made.mkdir()
    return made


@pytest.fixture
def state(tmp_path):
    made = KeyState(tmp_path / "state.json", NAME)
    made.create()
    return made


@pytest.fixture
def bot(tmp_path, monkeypatch):
    monkeypatch.setenv(CFG.environment.generation_variable, "2")
    return Bot(tmp_path)


@pytest.fixture
def reporter(bot, folder, tmp_path):
    return KeyReporter(bot.engine, folder, tmp_path / "state.json", lambda: True,
                       lambda: bot.now)


def _report(reporter, folder, bot):
    reporter.write()
    return keyreport.read(folder, NAME, bot.now, FRESH)


def test_the_report_names_the_key_this_process_was_started_with(reporter, folder, bot):
    report = _report(reporter, folder, bot)
    assert (report.generation, report.account_read, report.issued, report.flat) == (
        2, True, 0, False)


@pytest.mark.parametrize("value", ["", "x", "-1", "²"])
def test_a_start_without_a_generation_reports_none(bot, folder, tmp_path, monkeypatch, value):
    monkeypatch.setenv(CFG.environment.generation_variable, value)
    reporter = KeyReporter(bot.engine, folder, tmp_path / "state.json", lambda: False,
                           lambda: bot.now)
    report = _report(reporter, folder, bot)
    assert (report.generation, report.account_read) == (0, False)


def test_flat_counts_only_a_broker_read_made_after_the_change_was_seen(reporter, folder, bot,
                                                                       state):
    assert bot.engine.reconcile()  # flat, but read while entries were open
    number = state.begin("connect", None)
    first = _report(reporter, folder, bot)
    assert (first.issued, first.flat) == (number, False)
    assert not _report(reporter, folder, bot).flat  # still the same read
    assert bot.engine.reconcile()
    assert _report(reporter, folder, bot).flat
    state.settle()
    state.begin("connect", None)  # another change starts over
    assert not _report(reporter, folder, bot).flat


def test_anything_at_the_broker_is_not_flat(reporter, folder, bot, state, monkeypatch):
    state.begin("connect", None)
    reporter.write()
    bot.broker.add_foreign_position("AAA", D(5), D("3.10"))  # in no record of ours
    bot.engine.reconcile()
    assert not _report(reporter, folder, bot).flat
    bot.broker.holdings.clear()
    assert bot.engine.reconcile() and _report(reporter, folder, bot).flat
    monkeypatch.setattr(bot.engine, "live_orders", lambda: ["an order nobody can place"])
    assert not _report(reporter, folder, bot).flat
    monkeypatch.undo()
    bot.engine.broker_view = None  # the latest read failed
    assert not _report(reporter, folder, bot).flat


def test_a_lost_key_state_never_makes_a_report_flat(reporter, folder, bot, state, tmp_path):
    state.begin("connect", None)
    reporter.write()
    assert bot.engine.reconcile()
    (tmp_path / "state.json").write_text("{")
    report = _report(reporter, folder, bot)
    assert (report.issued, report.flat) == (0, False)


def test_a_report_that_cannot_be_written_is_journaled_once(bot, tmp_path):
    reporter = KeyReporter(bot.engine, tmp_path / "missing", tmp_path / "state.json",
                           lambda: True, lambda: bot.now)
    reporter.write()
    reporter.write()
    assert len(bot.store.journal(KEY_REPORT_FAILED)) == 1


def test_without_keys_from_the_site_nothing_is_written(bot, tmp_path):
    KeyReporter(bot.engine, None, tmp_path / "state.json", lambda: True, lambda: bot.now).write()
    assert bot.store.journal(KEY_REPORT_FAILED) == []


def test_only_a_report_of_now_counts(reporter, folder, bot):
    reporter.write()
    assert keyreport.read(folder, NAME, bot.now + FRESH, FRESH) is not None
    assert keyreport.read(folder, NAME, bot.now + FRESH + timedelta(seconds=1), FRESH) is None
    assert keyreport.read(folder, NAME, bot.now - timedelta(seconds=1), FRESH) is None
    assert keyreport.read(folder, "other", bot.now, FRESH) is None


@pytest.mark.parametrize("change", [
    {"format": "v2"}, {"environment": "other"}, {"generation": "2"}, {"generation": True},
    {"flat": 1}, {"account_read": "yes"}, {"issued": None}, {"written_at": "today"},
    {"written_at": "2026-11-16T11:00:00"}, {"written_at": 5}, {"extra": 1}, {"pad": "x" * 2000}])
def test_a_damaged_report_is_no_report(reporter, folder, bot, change):
    reporter.write()
    file = keyreport.path(folder, NAME)
    file.write_text(json.dumps({**json.loads(file.read_text()), **change}))
    assert keyreport.read(folder, NAME, bot.now, FRESH) is None


@pytest.mark.parametrize("raw", [b"", b"[]", b"\xff", b"{"])
def test_text_that_is_no_report(folder, bot, raw):
    keyreport.path(folder, NAME).write_bytes(raw)
    assert keyreport.read(folder, NAME, bot.now, FRESH) is None
