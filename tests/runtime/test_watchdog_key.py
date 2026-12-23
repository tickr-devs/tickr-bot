"""The watchdog on a changed broker key: it ends to be started again with the key handed over,
never in a loop, and is silent about an account no key is connected for."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from tickr import config as config_module
from tickr.broker.enrollment import Candidate
from tickr.broker.keyhandover import Handover, Names
from tickr.broker.keystate import KeyState
from tickr.broker.keystore import StoredKey
from tickr.runtime import __main__ as runtime_main
from tickr.runtime import key_change, watchdog

from .test_watchdog import (
    FIRST,
    Clock,
    _open_trade,
    data_paths,
    make,
    records,
    run_marker,
    run_weekend_watchdog,
)

STATE = "keys.json"


@pytest.fixture
def cfg(config_path, tmp_path, monkeypatch):
    """The test config with keys entered on the site and an own handover folder."""
    shipped = config_module.load(config_path)
    folder = tmp_path / "handover"
    folder.mkdir(mode=0o750)
    name = shipped.environment_name
    env = replace(shipped.environment, credential_state_file=STATE)
    cfg = replace(shipped, environments={**shipped.environments, name: env},
                  broker_keys=replace(shipped.broker_keys, handover_dir=str(folder)))
    monkeypatch.setattr(runtime_main.config_module, "load", lambda _path: cfg)
    (cfg.root / cfg.run.data_dir).mkdir(parents=True, exist_ok=True)
    KeyState(cfg.root / cfg.run.data_dir / STATE, name).create()
    return cfg


@pytest.fixture
def handover(cfg, tmp_path):
    names = Names("APP_KEY", "APP_SECRET", "ACCOUNT", "TOKEN",
                  cfg.environment.generation_variable)
    return Handover(tmp_path / "handover", cfg.environment_name, names,
                    (tmp_path / "handover").stat().st_gid)


def _started_with(monkeypatch, cfg, generation: int) -> None:
    monkeypatch.setenv(cfg.environment.generation_variable, str(generation) if generation else "")


def _give(handover, generation: int) -> None:
    handover.give(generation, StoredKey(Candidate("k", "s"), "A1", "t"))


@pytest.mark.parametrize(("holds", "handed", "moved"), [
    (0, None, False), (2, 2, False), (2, 3, True), (3, 2, True), (0, 2, True), (2, None, True)])
def test_a_key_moved_when_a_start_would_load_another(cfg, handover, monkeypatch, holds, handed,
                                                     moved):
    _started_with(monkeypatch, cfg, holds)
    if handed is not None:
        _give(handover, handed)
    assert key_change.key_moved(cfg) is moved


def test_an_unreadable_handover_restarts_nothing(cfg, tmp_path, monkeypatch):
    _started_with(monkeypatch, cfg, 2)
    path = tmp_path / "handover" / f"{cfg.environment_name}.env"
    for text in ("", "ACCOUNT='1'\n", f"{cfg.environment.generation_variable}='x'\n",
                 f"{cfg.environment.generation_variable}='²'\n"):
        path.write_text(text, "utf-8")
        assert not key_change.key_moved(cfg), text
    path.unlink()
    path.mkdir()
    assert not key_change.key_moved(cfg)


def test_keys_from_the_env_file_never_move(cfg, handover, monkeypatch):
    _give(handover, 3)
    _started_with(monkeypatch, cfg, 0)
    env = replace(cfg.environment, credential_state_file="")
    plain = replace(cfg, environments={**cfg.environments, cfg.environment_name: env})
    assert not key_change.key_moved(plain) and not key_change.no_key(plain)


def test_the_watchdog_ends_cleanly_on_another_key(cfg, config_path, handover, monkeypatch,
                                                  capsys):
    _started_with(monkeypatch, cfg, 2)
    _give(handover, 2)
    _, lines = run_weekend_watchdog(config_path, monkeypatch, capsys,
                                    on_sleep=lambda _now: _give(handover, 3))
    assert lines[-1]["record"] == watchdog.KEY_MOVED
    assert not run_marker(cfg).exists()
    assert "'s'" not in json.dumps(lines)
    # Started again it holds the new key: it stays, and reports nothing.
    _started_with(monkeypatch, cfg, 3)
    _, lines = run_weekend_watchdog(config_path, monkeypatch, capsys)
    assert not [x for x in lines if x["record"] in (
        watchdog.KEY_MOVED, watchdog.UNCLEAN_END, watchdog.ALERT)]


def _checks(cfg, tmp_path):
    def refuse():
        raise RuntimeError("no key")
    guard, recorder = make(cfg, Clock(FIRST), refuse, tmp_path)
    guard.broker_check(FIRST)
    return recorder, [r for r in records(tmp_path / "watchdog.jsonl")
                      if r["record"] == watchdog.CHECK]


def test_without_a_key_only_an_open_trade_is_an_alarm(cfg, tmp_path, monkeypatch):
    _started_with(monkeypatch, cfg, 0)
    recorder, (check,) = _checks(cfg, tmp_path)
    assert recorder.shown == [] and check["cause"] == "no broker key is connected"
    database, _ = data_paths(cfg)
    _open_trade(database)
    recorder, _ = _checks(cfg, tmp_path)
    assert len(recorder.shown) == 1


def test_a_connected_key_that_was_not_handed_over_is_an_alarm(cfg, tmp_path, monkeypatch):
    _started_with(monkeypatch, cfg, 0)
    state = KeyState(cfg.root / cfg.run.data_dir / STATE, cfg.environment_name)
    path = state._path
    path.write_text(json.dumps({**json.loads(path.read_text()), "generation": 3, "issued": 3}))
    recorder, _ = _checks(cfg, tmp_path)
    assert len(recorder.shown) == 1
