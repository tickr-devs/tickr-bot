"""`tickr run` with `[model] enabled`: the model decides in the strategy's place, or the bot runs
without entries and says why (runtime.model_start)."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import signal
from decimal import Decimal as D

import pytest

from runtime.test_service import CFG, MONDAY_11, ROOT, copy_config
from tickr import cli, config
from tickr.api import contract as api
from tickr.broker.fake import FakeBroker
from tickr.data.base import FakeMarketData
from tickr.engine.core import Engine
from tickr.model import bundle, features
from tickr.model.decide import STRATEGY
from tickr.model.errors import ModelRefused
from tickr.model.stream import SharedStream
from tickr.runtime import service
from tickr.runtime.alerts import AlertKind
from tickr.runtime.market import StreamInbox
from tickr.runtime.massive_feed import IdleFeed
from tickr.runtime.model_evaluation import SCORES_FAILED
from tickr.runtime.model_start import model_evaluator
from tickr.runtime.watch import ALERT
from tickr.store import Store

ON = {"enabled = false\n# Folder of model bundles": "enabled = true\n# Folder of model bundles",
      '\nbundle = ""': '\nbundle = "entry-1"', 'exit_bundle = ""': 'exit_bundle = "exit-1"',
      'live_wait_after_minute_seconds = ""': 'live_wait_after_minute_seconds = "2"',
      "live_marker_quote = false": "live_marker_quote = true"}


def switch_on(tmp_path, but: str = ""):
    """The baseline config with everything the model needs, except the line that has `but`."""
    path = copy_config(tmp_path)
    text = path.read_text()
    for old, new in ON.items():
        assert text.count(old) == 1, old
        if not but or but not in old:
            text = text.replace(old, new)
    path.write_text(text)
    return path


ENTRY = {"heads": ["enthit"], "level": "0.3", "stop_fraction": "0.1", "sessions": ["regular"],
         "evaluation": "report"}
EXIT = {"head": "exdn", "level": "0.2", "profit_target": None, "max_minutes": None,
        "entry": "entry-1", "evaluation": "report"}


def write_bundle(tmp_path, name: str, head: str, **more) -> None:
    folder = tmp_path / CFG.run.data_dir / CFG.model.bundles_dir / f"{name}-1"
    folder.mkdir(parents=True)
    (folder / f"{head}.txt").write_text("trees")
    (folder / bundle.MANIFEST).write_text(json.dumps({
        "schema": 1, "name": name, "version": "1", "lightgbm": "4.7.0",
        "feature_code": dict(features.PINS), "features": ["ret1"],
        "feature_list_md5": bundle.feature_list_md5(["ret1"]),
        "heads": {head: {"file": f"{head}.txt", "trees": 1,
                         "sha256": hashlib.sha256(b"trees").hexdigest()}},
        "training": {"labels": "l1/v16"}, **more}))


class Feed(IdleFeed):
    """The idle feed with the shared stream the model's process would tap."""

    def __init__(self, cfg=None, bars=None):
        super().__init__(cfg, bars)
        self.stream = SharedStream(CFG, None, None, lambda *a, **k: None)


@pytest.fixture
def run(monkeypatch):
    """`tickr run` for two passes at Monday 11:00 New York; its database and service files."""
    monkeypatch.setattr(cli, "MARKET_FEED", Feed)
    monkeypatch.setattr(cli, "RUN_ADAPTERS", lambda cfg, on_error, on_token: cli.RunAdapters(
        FakeBroker(), FakeMarketData(), lambda: None, lambda: None))
    monkeypatch.setattr(cli, "NOW", lambda: MONDAY_11)

    def go(bot_toml):
        passes = [0]

        def sleep(seconds):
            passes[0] += 1
            if passes[0] == 2:
                os.kill(os.getpid(), signal.SIGTERM)

        monkeypatch.setattr(cli, "SLEEP", sleep)
        assert cli.main(["--config", str(bot_toml), "run"]) == 0
        cfg = config.load(bot_toml)
        return (Store.open(cli.data_paths(cfg)[0], busy_timeout_seconds=0),
                service.ServicePaths.from_config(cfg))

    return go


@pytest.mark.parametrize("missing", ["\nbundle", "exit_bundle", "live_wait",
                                     "live_marker"])
def test_the_switch_is_refused_until_everything_the_model_decides_by_is_there(tmp_path, missing):
    with pytest.raises(config.ConfigError, match=rf"enabled cannot be true: {missing.strip()}"):
        config.load(switch_on(tmp_path, but=missing))


def test_the_shipped_config_names_all_that_is_missing(tmp_path):
    text = (ROOT / "config" / "bot.toml").read_text()
    (tmp_path / "bot.toml").write_text(text.replace(*next(iter(ON.items()))))
    with pytest.raises(config.ConfigError) as exc:
        config.load(tmp_path / "bot.toml", root=ROOT)
    assert all(key in str(exc.value) for key in (*config.MODEL_NEEDS, "live_marker_quote"))


def test_the_model_decides_in_the_strategy_s_place(tmp_path, run):
    bot_toml = switch_on(tmp_path)
    write_bundle(tmp_path, "entry", "enthit", decision=ENTRY)
    write_bundle(tmp_path, "exit", "exdn", decision=EXIT)
    store, paths = run(bot_toml)
    status = api.read_status(paths.status)
    assert (status.strategy.name, status.strategy.version) == (STRATEGY, "entry-1+exit-1")
    assert api.read_run_facts(paths.run_facts).settings_version is not None
    assert store.journal(service.STRATEGY_NOT_LOADED) == []
    # Its first bars were at 04:00: a bot that starts at 11:00 has no scores that day.
    (row,) = store.journal(SCORES_FAILED)
    assert row.body == {"cause": "started_after_open"}
    told = [r.body for r in store.journal(ALERT) if r.body["kind"] == AlertKind.STRATEGY_NOT_LOADED]
    assert len(told) == 1 and "started_after_open" in told[0]["text"]
    store.close()


def test_a_bundle_that_does_not_verify_leaves_the_bot_without_entries(tmp_path, run):
    bot_toml = switch_on(tmp_path)
    write_bundle(tmp_path, "entry", "enthit", decision=ENTRY)
    store, _ = run(bot_toml)
    (row,) = store.journal(service.STRATEGY_NOT_LOADED)
    assert "model_bundle" in row.body["cause"]
    store.close()


def test_a_bundle_without_its_rules_leaves_the_bot_without_entries(tmp_path, run):
    bot_toml = switch_on(tmp_path)
    write_bundle(tmp_path, "entry", "enthit", decision=ENTRY)
    write_bundle(tmp_path, "exit", "exdn")
    store, _ = run(bot_toml)
    (row,) = store.journal(service.STRATEGY_NOT_LOADED)
    assert "decision_missing: exit-1" in row.body["cause"]
    store.close()


def test_exits_evaluated_with_another_entry_version_leave_the_bot_without_entries(tmp_path, run):
    bot_toml = switch_on(tmp_path)
    write_bundle(tmp_path, "entry", "enthit", decision=ENTRY)
    write_bundle(tmp_path, "exit", "exdn", decision={**EXIT, "entry": "entry-0"})
    store, _ = run(bot_toml)
    (row,) = store.journal(service.STRATEGY_NOT_LOADED)
    assert "bundles_not_a_pair" in row.body["cause"]
    store.close()


def test_a_run_decides_by_the_bundles_it_started_with(tmp_path):
    """New files under the same names give no decider until a restart, and a restart then takes the
    trades of the run before for another version's."""
    cfg = config.load(switch_on(tmp_path))
    cfg = dataclasses.replace(cfg, risk=dataclasses.replace(cfg.risk, max_open_positions=2))
    write_bundle(tmp_path, "entry", "enthit", decision=ENTRY)
    write_bundle(tmp_path, "exit", "exdn", decision=EXIT)
    store = Store.open(tmp_path / "db.sqlite3", busy_timeout_seconds=0)
    engine = Engine(store, FakeBroker(), cfg, "start0001", lambda: config.GateResult(True, "t"))
    engine.recover()

    def start():
        return model_evaluator(cfg, engine, StreamInbox(), None, Feed().stream,
                               last_broker_read_at=lambda: None, now=lambda: MONDAY_11,
                               alert=lambda text: None)[0]

    first = start()
    assert first._make().exits.level == D("0.2")
    engine.open_trade("ABC", D(2), D(10), D("9.80"), D(1),
                      settings_version=first.desk.settings_version)
    assert first.versions.others() == {} == start().versions.others()
    manifest = bundle.bundle_folder(cfg, bundle.EXIT_BUNDLE) / bundle.MANIFEST
    manifest.write_text(manifest.read_text().replace('"level": "0.2"', '"level": "0.3"'))
    with pytest.raises(ModelRefused, match="bundles_changed"):
        first._make()
    # a protection adopted now: the desk's new version names the bundles that still decide
    tight = dataclasses.replace(cfg, risk=dataclasses.replace(
        cfg.risk, planned_loss_usd=cfg.risk.planned_loss_usd - 1))
    adopted = first.desk.versions(tight)
    assert adopted.value != first.desk.settings_version
    store.record_settings_version(adopted.value, adopted.contents)
    engine.open_trade("DEF", D(2), D(10), D("9.80"), D(1), settings_version=adopted.value)
    assert first.versions.others() == {}
    again = start()
    assert again._make().exits.level == D("0.3")
    assert again.versions.others() == dict.fromkeys(("ABC", "DEF"), "model_version_changed")
    store.close()
