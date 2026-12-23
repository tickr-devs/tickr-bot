"""The key state writer (broker/keystate.py), read back through the bot's own gate check."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tickr import config
from tickr.api.contract import parse_time
from tickr.broker.keystate import KeyState, KeyStateRefused

BOT = Path(__file__).resolve().parents[2] / "config" / "bot.toml"
DIGEST = "ab" * 32
OTHER = "cd" * 32
NOW = datetime(2026, 11, 13, 15, 0, tzinfo=UTC)
SHOWN = ("8K2Q", "••••4821")


@pytest.fixture
def bot(tmp_path):
    cfg = config.load(BOT)
    env = replace(cfg.environment, credential_state_file=str(
        tmp_path / cfg.run.data_dir / "keys.json"))
    (tmp_path / cfg.run.data_dir).mkdir(parents=True)
    return replace(cfg, root=tmp_path, environments={**cfg.environments,
                                                     cfg.environment_name: env})


@pytest.fixture
def state(bot):
    made = KeyState(bot.root / bot.run.data_dir / "keys.json", bot.environment_name)
    made.create()
    return made


def _seen(bot, monkeypatch, running: int):
    monkeypatch.setenv(bot.environment.generation_variable, str(running))
    found = config.credential_state(bot, bot.environment)
    return found.cause if isinstance(found, config.GateResult) else found.generation


def test_the_bot_sees_each_step_of_a_first_key(bot, state, monkeypatch):
    assert _seen(bot, monkeypatch, 1) == "no broker key is connected"
    state.begin("replace", None, NOW)
    assert "changing (replace)" in _seen(bot, monkeypatch, 1)
    assert state.install("1", DIGEST, *SHOWN) == 1
    assert "changing (replace)" in _seen(bot, monkeypatch, 1)
    state.settle()
    assert _seen(bot, monkeypatch, 1) == 1
    assert "restart pending" in _seen(bot, monkeypatch, 2)


def test_a_removed_keys_generation_is_never_used_again(bot, state, monkeypatch):
    state.begin("replace", None, NOW)
    state.install("1", DIGEST, *SHOWN)
    state.settle()
    state.begin("remove_now", 1, NOW)
    state.clear()
    state.settle()
    assert _seen(bot, monkeypatch, 1) == "no broker key is connected"
    state.begin("replace", None, NOW)
    assert state.install("1", OTHER, *SHOWN) == 3  # the removal took 2
    state.settle()
    assert "restart pending" in _seen(bot, monkeypatch, 1)


def test_a_change_given_up_before_the_key_moved_keeps_the_old_one(bot, state, monkeypatch):
    state.begin("replace", None, NOW)
    state.install("1", DIGEST, *SHOWN)
    state.settle()
    assert state.begin("replace", 1, NOW) == 2
    state.settle()
    assert _seen(bot, monkeypatch, 1) == 1
    assert state.begin("replace", 1, NOW) == 3  # the number of a change given up is not given again
    assert state.install("1", OTHER, *SHOWN) == 3


def test_steps_out_of_order_or_for_an_old_view_write_nothing(bot, state):
    path = bot.root / bot.run.data_dir / "keys.json"
    before = path.read_bytes()
    for step in (state.settle, state.clear, state.create,
                 lambda: state.install("1", DIGEST, *SHOWN),
                 lambda: state.begin("replace", 1, NOW), lambda: state.begin("a b", None, NOW)):
        with pytest.raises(KeyStateRefused):
            step()
    assert path.read_bytes() == before
    state.begin("replace", None, NOW)
    with pytest.raises(KeyStateRefused, match="under way"):
        state.begin("replace", None, NOW)
    with pytest.raises(KeyStateRefused, match="malformed"):
        state.install("1", "short", *SHOWN)
    assert [p.name for p in path.parent.iterdir()] == ["keys.json"]  # no temporary file left


@pytest.mark.parametrize("change", [
    {"format": 2}, {"environment": "elsewhere"}, {"issued": -1}, {"generation": 1},
    {"owner": "1"}, {"pending": 7}, {"extra": 1}])
def test_a_state_that_does_not_fit_is_not_built_on(bot, state, change):
    path = bot.root / bot.run.data_dir / "keys.json"
    path.write_text(json.dumps({**json.loads(path.read_text("utf-8")), **change}), "utf-8")
    with pytest.raises(KeyStateRefused):
        state.begin("replace", None, NOW)


def test_a_lost_state_is_not_replaced_by_a_new_count(bot, state):
    (bot.root / bot.run.data_dir / "keys.json").unlink()
    with pytest.raises(KeyStateRefused, match="missing"):
        state.begin("replace", None, NOW)


def test_other_users_can_read_it(bot, state):
    old = os.umask(0o077)
    try:
        state.begin("replace", None, NOW)
    finally:
        os.umask(old)
    assert (bot.root / bot.run.data_dir / "keys.json").stat().st_mode & 0o777 == 0o644


def test_a_state_that_cannot_be_written_is_a_typed_refusal(state, monkeypatch):
    def full(*_args):
        raise OSError("no space")

    before = state.read()
    monkeypatch.setattr(os, "replace", full)
    with pytest.raises(KeyStateRefused, match="could not be written"):
        state.begin("replace", None, NOW)
    assert state.read() == before


def test_only_a_waiting_removal_can_be_hastened(state):
    state.begin("replace", None, NOW)
    state.install("1", DIGEST, *SHOWN)
    state.settle()
    state.begin("remove_when_flat", 1, NOW)
    before = state.read()
    for change, seen in (("remove_when_flat", 1), ("replace", 1), ("remove_now", 2)):
        with pytest.raises(KeyStateRefused):
            state.begin(change, seen, NOW)
    assert state.read() == before
    state.begin("remove_now", 1, NOW)
    assert state.read() == replace(before, pending="remove_now", issued=before.issued + 1)


def test_a_replacement_is_not_turned_into_a_removal(state):
    state.begin("replace", None, NOW)
    state.install("1", DIGEST, *SHOWN)
    state.settle()
    state.begin("replace", 1, NOW)
    before = state.read()
    for change in ("remove_now", "remove_when_flat"):
        with pytest.raises(KeyStateRefused, match="under way"):
            state.begin(change, 1, NOW)
    assert state.read() == before


@pytest.mark.parametrize("change", [
    {"key_last4": None}, {"key_last4": ""}, {"account_label": None}, {"account_label": 4821},
    {"changing_since": "2026-11-13T15:00:00.000000Z"}, {"pending": "replace"},
    {"pending": "replace", "changing_since": "yesterday"},
    {"pending": "replace", "changing_since": 5}])
def test_what_is_shown_of_a_key_or_a_change_is_whole(bot, state, change):
    state.begin("replace", None, NOW)
    state.install("1", DIGEST, *SHOWN)
    state.settle()
    path = bot.root / bot.run.data_dir / "keys.json"
    path.write_text(json.dumps({**json.loads(path.read_text("utf-8")), **change}), "utf-8")
    with pytest.raises(KeyStateRefused):
        state.read()


@pytest.mark.parametrize("name", ["key_last4", "account_label"])
def test_without_a_key_nothing_of_one_is_shown(bot, state, name):
    path = bot.root / bot.run.data_dir / "keys.json"
    path.write_text(json.dumps({**json.loads(path.read_text("utf-8")), name: "8K2Q"}), "utf-8")
    with pytest.raises(KeyStateRefused):
        state.read()


def test_each_step_writes_what_get_broker_shows(state):
    def shown():
        record = state.read()
        since = record.changing_since
        return record.key_last4, record.account_label, None if since is None else parse_time(since)

    state.begin("replace", None, NOW)
    assert shown() == (None, None, NOW)
    state.install("1", DIGEST, *SHOWN)
    assert shown() == (*SHOWN, NOW)
    state.settle()
    assert shown() == (*SHOWN, None)
    state.begin("remove_now", 1, NOW)
    state.clear()
    assert shown() == (None, None, NOW)
    state.settle()
    assert shown() == (None, None, None)
