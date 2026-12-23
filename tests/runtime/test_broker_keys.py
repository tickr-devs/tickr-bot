"""broker-v1 as the running bot writes it: what clients may see of the broker keys."""

from __future__ import annotations

import os
import signal
from dataclasses import replace

import pytest

from tickr import cli, config
from tickr.api import contract as api
from tickr.broker.webull import app_key_endings
from tickr.config import GateResult
from tickr.data.base import FakeMarketData
from tickr.runtime import broker_keys, service
from tickr.runtime.broker_keys import BrokerKeys

from .test_account_choice import CFG, IN_USE, MONDAY_11, Bot, Chooser
from .test_service import copy_config

LOADED = CFG.environment_name
OTHER = next(n for n, e in CFG.environments.items() if e.requires_owner_authorization)
CHECKING, WORKING = api.BrokerKeyState.CHECKING, api.BrokerKeyState.WORKING


def _keys(bot: Bot, tmp_path, endings) -> BrokerKeys:
    return BrokerKeys(bot.engine, bot.reads, tmp_path / "broker.json", endings,
                      bot.service.account_choices.chosen_missing)


def _row(keys: BrokerKeys, tmp_path, name: str) -> api.BrokerEnvironmentV1:
    keys.write()
    document = api.read_broker(tmp_path / "broker.json")
    assert [e.environment for e in document.environments] == list(CFG.environments)
    return next(e for e in document.environments if e.environment == name)


def test_the_running_key_works_while_the_account_list_reads_succeed(tmp_path):
    bot = Bot(tmp_path)
    keys = _keys(bot, tmp_path, {LOADED: "8K2Q", OTHER: None})
    first = _row(keys, tmp_path, LOADED)
    assert (first.active.state, first.active.account_label, first.active.checked_at) == (
        CHECKING, api.ACCOUNT_MASK, None)
    bot.reads.read_once()
    row = _row(keys, tmp_path, LOADED)
    assert (row.active.key_last4, row.active.state, row.active.account_label) == (
        "8K2Q", WORKING, f"{api.ACCOUNT_MASK}4821")
    assert (row.active.checked_at, row.active.generation) == (bot.now, 0)
    assert (row.real_money, row.live_ready, row.live_on, row.change) == (False, None, None, None)
    bot.broker.list_fails = True
    bot.reads.read_once()
    failing = _row(keys, tmp_path, LOADED).active
    assert (failing.state, failing.checked_at) == (CHECKING, bot.now)


def test_another_environments_key_is_shown_unchecked_or_disconnected(tmp_path):
    bot = Bot(tmp_path)
    bot.reads.read_once()
    held = _row(_keys(bot, tmp_path, {LOADED: "8K2Q", OTHER: "M3V9"}), tmp_path, OTHER)
    assert (held.active.key_last4, held.active.state, held.active.account_label) == (
        "M3V9", CHECKING, api.ACCOUNT_MASK)
    assert (held.real_money, held.live_ready, held.live_on) == (True, False, False)
    none = _row(_keys(bot, tmp_path, {LOADED: "8K2Q", OTHER: None}), tmp_path, OTHER)
    assert (none.active, none.live_ready, none.live_on) == (None, False, False)


@pytest.mark.parametrize("open_", [True, False])
def test_live_is_on_only_when_the_running_environments_gate_is_open(tmp_path, monkeypatch, open_):
    monkeypatch.setattr(broker_keys, "trading_gate", lambda cfg: GateResult(open_, "t"))
    real = replace(CFG.environment, requires_owner_authorization=True)
    cfg = replace(CFG, root=tmp_path, environments={**CFG.environments, LOADED: real})
    bot = Bot(tmp_path, cfg=cfg)
    bot.reads.read_once()
    row = _row(_keys(bot, tmp_path, {LOADED: "8K2Q"}), tmp_path, LOADED)
    assert (row.real_money, row.live_ready, row.live_on) == (True, True, open_)


def _real_bot(tmp_path, broker: Chooser, **env) -> Bot:
    real = replace(CFG.environment, requires_owner_authorization=True, **env)
    return Bot(tmp_path, broker, replace(CFG, root=tmp_path,
                                         environments={**CFG.environments, LOADED: real}))


def test_live_is_not_ready_without_the_traded_account_in_the_list(tmp_path):
    broker = Chooser()
    bot = _real_bot(tmp_path, broker)
    others = [a for a in broker.account_choices() if a.handle != IN_USE]
    broker.account_choices = lambda: others
    bot.reads.read_once()
    row = _row(_keys(bot, tmp_path, {LOADED: "8K2Q"}), tmp_path, LOADED)
    assert (row.active.state, row.active.account_label, row.live_ready) == (
        WORKING, api.ACCOUNT_MASK, False)


def test_live_is_not_ready_while_the_chosen_account_is_missing(tmp_path):
    bot = _real_bot(tmp_path, Chooser(missing=True))
    bot.reads.read_once()
    row = _row(_keys(bot, tmp_path, {LOADED: "8K2Q"}), tmp_path, LOADED)
    assert (row.active.state, row.live_ready) == (WORKING, False)


def test_a_key_entered_on_the_site_is_shown_with_the_generation_the_bot_runs(
        tmp_path, monkeypatch):
    monkeypatch.setenv(CFG.environment.generation_variable, "3")
    bot = _real_bot(tmp_path, Chooser(), credential_state_file="credential-state.json")
    assert _row(_keys(bot, tmp_path, {LOADED: "8K2Q"}), tmp_path, LOADED).active.generation == 3
    bot.store.close()
    bot = Bot(tmp_path)  # a key of the env file has none, whatever the variable says
    assert _row(_keys(bot, tmp_path, {LOADED: "8K2Q"}), tmp_path, LOADED).active.generation == 0


def test_the_run_command_writes_the_file_the_api_serves(tmp_path, monkeypatch):
    bot_toml = copy_config(tmp_path)
    cfg = config.load(bot_toml)
    path = service.ServicePaths.from_config(cfg).broker
    assert path == cfg.root / cfg.run.data_dir / cfg.api.broker_file
    broker = Chooser()
    monkeypatch.setattr(cli, "RUN_ADAPTERS", lambda c, on_error, on_token: cli.RunAdapters(
        broker, FakeMarketData(), lambda: None, lambda: None,
        key_endings={LOADED: "8K2Q", OTHER: None}))
    monkeypatch.setattr(cli, "NOW", lambda: MONDAY_11)
    monkeypatch.setattr(cli, "SLEEP", lambda seconds: os.kill(os.getpid(), signal.SIGTERM))
    assert cli.main(["--config", str(bot_toml), "run"]) == 0
    rows = {e.environment: e.active for e in api.read_broker(path).environments}
    assert rows[LOADED].key_last4 == "8K2Q"
    assert rows[OTHER] is None


def test_an_unchanged_answer_is_not_written_again_and_a_failed_write_is_journaled_once(
        tmp_path, monkeypatch):
    bot = Bot(tmp_path)
    keys = _keys(bot, tmp_path, {LOADED: "8K2Q"})
    keys.write()
    (tmp_path / "broker.json").unlink()
    keys.write()
    assert not (tmp_path / "broker.json").exists()

    def full(path, document):
        raise OSError("disk full")

    monkeypatch.setattr(api, "write_broker", full)
    bot.reads.read_once()
    keys.write()
    keys.write()
    assert len(bot.store.journal(broker_keys.BROKER_WRITE_FAILED)) == 1


def test_without_a_real_broker_no_file_is_written(tmp_path):
    keys = _keys(Bot(tmp_path), tmp_path, None)
    keys.write()
    assert not (tmp_path / "broker.json").exists()


def test_only_the_end_of_a_complete_key_leaves_the_adapter(monkeypatch):
    cfg = config.load(CFG.root / "config" / "bot.toml")
    for env in cfg.webull_connections.values():
        for name in (env.app_key_variable, env.app_secret_variable, env.account_variable):
            monkeypatch.delenv(name, raising=False)
    assert app_key_endings(cfg) == dict.fromkeys(cfg.webull_connections)
    env = cfg.webull_connections[LOADED]
    monkeypatch.setenv(env.app_key_variable, "0123456789abcdef8K2Q")
    monkeypatch.setenv(env.app_secret_variable, "hidden")
    assert app_key_endings(cfg)[LOADED] is None  # the account is not set
    monkeypatch.setenv(env.account_variable, "ACCOUNT")
    assert app_key_endings(cfg)[LOADED] == "8K2Q"
