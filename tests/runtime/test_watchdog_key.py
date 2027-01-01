"""The watchdog on a changed broker key: it ends to be started again with the key handed over,
never in a loop, and is silent about an account no key is connected for."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from tickr import config as config_module
from tickr.broker import keyreport
from tickr.broker.base import BrokerError
from tickr.broker.enrollment import Candidate
from tickr.broker.keyhandover import Handover, Names
from tickr.broker.keystate import KeyState
from tickr.broker.keystore import StoredKey
from tickr.runtime import __main__ as runtime_main
from tickr.runtime import key_change, watchdog
from tickr.store import Store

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
    report = tmp_path / "report"
    report.mkdir()
    name = shipped.environment_name
    env = replace(shipped.environment, credential_state_file=str(
        shipped.root / shipped.run.data_dir / STATE))
    cfg = replace(shipped, environments={**shipped.environments, name: env},
                  broker_keys=replace(shipped.broker_keys, handover_dir=str(folder),
                                      report_dir=str(report)))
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
    assert _stopped(lines) == [watchdog.KEY_MOVED]
    assert not run_marker(cfg).exists()
    assert "'s'" not in json.dumps(lines)
    # Started again it holds the new key: it stays, and reports nothing.
    _started_with(monkeypatch, cfg, 3)
    _, lines = run_weekend_watchdog(config_path, monkeypatch, capsys)
    assert not [x for x in lines if x["record"] in (
        watchdog.KEY_MOVED, watchdog.UNCLEAN_END, watchdog.ALERT)]


def test_the_watchdog_ends_cleanly_when_the_bot_moved_to_another_environment(
        cfg, config_path, monkeypatch, capsys):
    _started_with(monkeypatch, cfg, 0)
    other = next(n for n, e in cfg.environments.items() if e.requires_owner_authorization)
    path = cfg.root / cfg.run.data_dir / cfg.live.environment_file
    _, lines = run_weekend_watchdog(config_path, monkeypatch, capsys,
                                    on_sleep=lambda _now: path.write_text(other))
    kinds = [x["record"] for x in lines]
    assert kinds.count(watchdog.ENVIRONMENT_MOVED) == 1 and watchdog.ALERT not in kinds
    assert not run_marker(cfg).exists()


def _stopped(lines) -> list[str]:
    return [x["record"] for x in lines if x["record"] in (watchdog.KEY_MOVED, watchdog.ALERT)]


def test_a_start_that_did_not_load_the_key_ends_once_then_alerts_and_stays(
        cfg, config_path, handover, monkeypatch, capsys):
    _started_with(monkeypatch, cfg, 0)
    _give(handover, 3)
    _, lines = run_weekend_watchdog(config_path, monkeypatch, capsys)
    assert _stopped(lines) == [watchdog.KEY_MOVED]
    sleeps = []
    _, lines = run_weekend_watchdog(config_path, monkeypatch, capsys, on_sleep=sleeps.append)
    assert _stopped(lines) == [watchdog.ALERT] and len(sleeps) > 1  # it keeps running
    (alert,) = [x for x in lines if x["record"] == watchdog.ALERT]
    assert alert["kind"] == "watchdog-cannot-check"
    _, lines = run_weekend_watchdog(config_path, monkeypatch, capsys)
    assert _stopped(lines) == []  # alerted already
    # A later key is another one: it ends for that.
    _give(handover, 4)
    _, lines = run_weekend_watchdog(config_path, monkeypatch, capsys)
    assert _stopped(lines) == [watchdog.KEY_MOVED]


def test_a_state_file_that_cannot_be_written_never_makes_a_loop(cfg, config_path, handover,
                                                                monkeypatch, capsys):
    _started_with(monkeypatch, cfg, 2)
    _give(handover, 3)
    (cfg.root / cfg.run.data_dir / cfg.runtime.watchdog_state_file).mkdir()
    _, lines = run_weekend_watchdog(config_path, monkeypatch, capsys)
    assert watchdog.KEY_MOVED not in _stopped(lines)
    assert watchdog.ALERT in _stopped(lines)


def _live_order(database) -> None:
    store = Store.open(database, busy_timeout_seconds=Decimal(5))
    store._db.execute("UPDATE trades SET state = 'closed'")
    store._db.execute(
        "INSERT INTO orders (client_order_id, trade_id, leg, symbol, side, order_type, quantity,"
        " limit_price, send_state, updated_at) VALUES ('o1', 't1', 'exit', 'ABCD', 'SELL',"
        " 'LIMIT', '10', '9.9', 'unknown', '2026-11-16T15:00:00+00:00')")
    store.close()


def test_it_keeps_its_key_while_the_bot_holds_something_on_it(cfg, config_path, handover,
                                                             monkeypatch, capsys):
    _started_with(monkeypatch, cfg, 2)
    _give(handover, 3)
    database, _ = data_paths(cfg)
    _open_trade(database)
    _, lines = run_weekend_watchdog(config_path, monkeypatch, capsys)
    assert watchdog.KEY_MOVED not in _stopped(lines)
    _live_order(database)  # the trade is closed, an exit's outcome is unknown
    _, lines = run_weekend_watchdog(config_path, monkeypatch, capsys)
    assert watchdog.KEY_MOVED not in _stopped(lines)
    # Taken out, the key stays in no process.
    handover.withdraw()
    _, lines = run_weekend_watchdog(config_path, monkeypatch, capsys)
    assert _stopped(lines)[-1] == watchdog.KEY_MOVED


def test_an_unreadable_database_keeps_the_key(cfg, config_path, handover, monkeypatch, capsys):
    _started_with(monkeypatch, cfg, 2)
    _give(handover, 3)
    data_paths(cfg)[0].write_bytes(b"not a database" * 100)
    _, lines = run_weekend_watchdog(config_path, monkeypatch, capsys)
    assert watchdog.KEY_MOVED not in _stopped(lines)


class _FlatAccount:
    def positions(self):
        return []

    def open_orders(self):
        return []


@pytest.mark.parametrize("age", [  # the bot may be down since, or report during the broker read
    timedelta(hours=5), timedelta(seconds=-2)])
@pytest.mark.parametrize(("bot", "trade", "alarm"), [
    (3, False, False), (3, True, False), (2, True, True), (2, False, True),
    (None, True, True), (None, False, False)])
def test_a_flat_account_counts_only_when_the_bot_ran_with_the_same_key(
        cfg, tmp_path, monkeypatch, bot, trade, alarm, age):
    _started_with(monkeypatch, cfg, 3)
    if bot is not None:
        keyreport.write(tmp_path / "report", keyreport.KeyReport(
            cfg.environment_name, bot, True, 3, False, FIRST - age))
    if trade:
        _open_trade(data_paths(cfg)[0])
    recorder, (check,) = _checks(cfg, tmp_path, _FlatAccount)
    assert check["broker_read"] is not alarm
    assert [("watchdog-cannot-check" in s) for s in recorder.shown] == [True] * alarm


def _no_broker():
    raise RuntimeError("no key")


def _checks(cfg, tmp_path, connect=_no_broker):
    guard, recorder = make(cfg, Clock(FIRST), connect, tmp_path)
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


def _require_flat(capsys) -> tuple[int, dict]:
    code = runtime_main.main(["require-flat"])
    return code, json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def test_a_deploy_goes_on_without_a_key_only_while_nothing_is_held(cfg, monkeypatch, capsys):
    """The API that takes the first key is installed by this deploy; after a removal it is the same
    state again."""
    _started_with(monkeypatch, cfg, 0)
    monkeypatch.setattr(runtime_main, "FLAT_BROKER",
                        lambda *_: pytest.fail("there is no key to read the broker with"))
    code, row = _require_flat(capsys)
    assert code == 0
    assert (row["flat"], row["cause"], row["broker_read"]) == (True, None, False)
    monkeypatch.setattr(runtime_main.watchdog, "held", lambda _database: True)
    code, row = _require_flat(capsys)
    assert code == 1 and row["flat"] is False and "no broker key is connected" in row["cause"]
    assert row["broker_read"] is False


@pytest.mark.parametrize("lost", [True, False])
def test_a_deploy_without_the_key_that_is_committed_still_needs_a_broker_read(
        cfg, monkeypatch, capsys, lost):
    _started_with(monkeypatch, cfg, 0)
    state = cfg.root / cfg.run.data_dir / STATE
    if lost:
        state.unlink()
    else:
        keys = KeyState(state, cfg.environment_name)
        keys.begin("replace", None, FIRST)
        keys.install("1", "a" * 64, "8K2Q", "••••4821")

    def no_key(*_args):
        raise BrokerError("credentials are missing")

    monkeypatch.setattr(runtime_main, "FLAT_BROKER", no_key)
    code, row = _require_flat(capsys)
    assert code == 1 and "broker read failed" in row["cause"] and row["broker_read"] is True
