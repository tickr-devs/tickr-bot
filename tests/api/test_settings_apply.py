"""Settings API writes (backlog S4 apply, history, rollback; S5 apply rules)."""

from __future__ import annotations

import fcntl
import json
import re
import shutil
import threading
import tomllib
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from tickr import config, overrides
from tickr import settings_schema as schema
from tickr.api import contract
from tickr.api.contract import BotState
from tickr.api.server import (
    make_remote_server,
    make_server,
    pair_simulator,
    settings_from_config,
)
from tickr.api.settingsapply import (
    SettingsPaths,
    edited,
    promote,
    promote_at_start,
    read_history,
)
from tickr.api.settingsview import SettingsUnavailable
from tickr.calendar import NEW_YORK

from .samples import T0, status
from .schema_check import errors
from .test_live import ask, frames, open_live
from .test_remote import NOW, REMOTE, paired
from .test_server import Clock, doc, request
from .test_server import schema as contract_schema

ROOT = Path(__file__).resolve().parents[2]
PA3 = schema.PA3
STRATEGY = Path("strategies") / PA3 / "strategy.toml"
SLOTS = "risk.max_open_positions"  # 20 in config/bot.toml; lower tightens (applies at once)
QUOTE_AGE = "risk.max_quote_age_seconds"  # 5; raise loosens (next session, Face ID)
STREAK = "risk.stop_out_streak_limit"  # 0 = off
ATR = "indicators.atr_period"  # 14; a strategy setting, applies when flat


@pytest.fixture
def served(tmp_path):
    (tmp_path / "config").mkdir()
    shutil.copytree(ROOT / "config" / "calendar", tmp_path / "config" / "calendar")
    for name in ("bot.toml", "settings_schema.toml"):
        (tmp_path / "config" / name).write_bytes((ROOT / "config" / name).read_bytes())
    (tmp_path / STRATEGY).parent.mkdir(parents=True)
    (tmp_path / STRATEGY).write_bytes((ROOT / STRATEGY).read_bytes())
    path = tmp_path / "config" / "bot.toml"
    cfg = config.load(path)
    settings = replace(settings_from_config(cfg, path), port=0)
    server = make_server(settings, Clock(T0 + timedelta(seconds=2)))
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    yield server, tmp_path
    server.shutdown()
    server.server_close()


def _flat(server, **overrides) -> None:
    contract.write_status(server.settings.status_path, status(
        position=None, positions=(), open_reservations_usd=Decimal("0"), **overrides))


def _value(root: Path, owner: str, key: str):
    raw = (config.effective(root / "config/bot.toml") if owner == schema.PLATFORM
           else (root / STRATEGY).read_bytes())
    return schema.flatten(tomllib.loads(raw.decode("utf-8"), parse_float=Decimal))[key]


def _owner_file(server) -> Path:
    s = server.settings
    path = overrides.location(s.config_file.read_bytes(), s.config_root)
    assert path is not None
    return path


def _base(server) -> list[dict]:
    resp, payload = request(server, "GET", "/settings/values")
    assert resp.status == 200
    return [{"owner": f["owner"], "digest": f["digest"]} for f in doc(payload)["files"]]


def _apply(server, *changes, biometric=False, base=None):
    resp, payload = request(server, "POST", "/settings/apply", {
        "changes": [{"owner": o, "key": k, "value": v} for o, k, v in changes],
        "base": _base(server) if base is None else base, "biometric_confirmed": biometric})
    body = doc(payload)
    if resp.status == 200:
        assert errors(contract_schema("settings-applied-v1"), body) == []
    return resp, body


def _rollback(server, version, biometric=False):
    resp, payload = request(server, "POST", "/settings/rollback", {
        "version": version, "base": _base(server), "biometric_confirmed": biometric})
    return resp, doc(payload)


def _history(server) -> list[dict]:
    resp, payload = request(server, "GET", "/settings/history")
    body = doc(payload)
    assert resp.status == 200 and errors(contract_schema("settings-history-v1"), body) == []
    return body["versions"]


def _paths(server) -> SettingsPaths:
    s = server.settings
    return SettingsPaths(s.settings_schema_file, s.config_file, s.config_root, s.settings_history)


def test_tightening_is_written_at_once_and_journaled_with_time_and_device(served):
    server, root = served
    before = (root / "config/bot.toml").read_text("utf-8")
    resp, body = _apply(server, ("platform", SLOTS, "5"))
    # The release's file is never written: the value stands over it, in the owner's own file.
    assert (root / "config/bot.toml").read_text("utf-8") == before
    assert overrides.parse(_owner_file(server).read_bytes(), "f", schema.RECORDS) == {SLOTS: "5"}
    assert resp.status == 200
    version = body["version"]
    assert (version["version"], version["kind"], version["device"], version["state"]) == (
        1, "apply", "local", "done")
    assert version["at"] == contract.format_time(T0 + timedelta(seconds=2))
    assert version["changes"] == [{
        "owner": "platform", "key": SLOTS, "before": "20", "after": "5", "applies": "at_once",
        "state": "written", "effective_after": None, "settled_by": None}]
    # A tightening needs no restart: the running bot adopts it at its next loop pass.
    assert body["restart_needed"] is False
    assert _value(root, "platform", SLOTS) == 5
    after = config.effective(root / "config/bot.toml").decode("utf-8")
    changed = [(a, b) for a, b in zip(before.splitlines(), after.splitlines(), strict=True)
               if a != b]
    assert changed == [("max_open_positions = 20", "max_open_positions = 5")]
    assert _history(server) == [version]
    assert version["files"][0]["digest_after"] == _base(server)[0]["digest"]


def test_loosening_without_the_biometric_flag_is_refused_and_nothing_changes(served):
    server, root = served
    before = (root / "config/bot.toml").read_bytes()
    resp, body = _apply(server, ("platform", QUOTE_AGE, "6"))
    assert resp.status == 403 and body["error"] == "biometric_required"
    assert QUOTE_AGE in body["cause"]
    assert (root / "config/bot.toml").read_bytes() == before
    assert _history(server) == []


def test_loosening_waits_for_the_bots_first_start_on_a_later_date(served):
    server, root = served
    resp, body = _apply(server, ("platform", QUOTE_AGE, "6"), biometric=True)
    assert resp.status == 200 and body["restart_needed"] is False
    change = body["version"]["changes"][0]
    assert (change["state"], change["applies"], change["effective_after"]) == (
        "pending", "next_session", T0.date().isoformat())
    assert body["version"]["files"] == [] and body["version"]["biometric_confirmed"] is True
    assert _value(root, "platform", QUOTE_AGE) == 5
    path = root / "config/bot.toml"
    cfg = config.load(path)
    # A restart the same New York day keeps the tighter value.
    assert promote_at_start(cfg, path, T0 + timedelta(hours=3)) == (None, False)
    assert _value(root, "platform", QUOTE_AGE) == 5
    note, written = promote_at_start(cfg, path, T0 + timedelta(days=1))
    assert written and "risk.max_quote_age_seconds 5 -> 6" in note
    assert _value(root, "platform", QUOTE_AGE) == 6
    first, second = _history(server)
    assert (first["changes"][0]["state"], first["changes"][0]["settled_by"]) == ("promoted", 2)
    assert (second["kind"], second["device"], second["state"]) == ("promote", "bot", "done")
    assert promote(_paths(server), T0 + timedelta(days=2)) is None


def test_turning_a_trading_window_off_waits_for_the_next_day_without_face_id(served):
    server, root = served
    key = "session.postmarket_enabled"
    resp, body = _apply(server, ("platform", key, "false"))
    assert resp.status == 200 and body["restart_needed"] is False
    assert body["version"]["changes"][0]["state"] == "pending"
    path = root / "config/bot.toml"
    assert config.load(path).session.postmarket_enabled is True
    assert promote(_paths(server), T0 + timedelta(days=1)) is not None
    assert config.load(path).session.postmarket_enabled is False
    resp, body = _apply(server, ("platform", key, "true"))
    assert resp.status == 403 and body["error"] == "biometric_required"


def test_a_later_change_supersedes_a_pending_loosening(served):
    server, root = served
    assert _apply(server, ("platform", QUOTE_AGE, "6"), biometric=True)[0].status == 200
    resp, body = _apply(server, ("platform", QUOTE_AGE, "4"))  # tightens: at once, no Face ID
    assert resp.status == 200
    first, _ = _history(server)
    assert (first["changes"][0]["state"], first["changes"][0]["settled_by"]) == ("superseded", 2)
    assert promote(_paths(server), T0 + timedelta(days=1)) is None
    assert _value(root, "platform", QUOTE_AGE) == 4


def test_a_strategy_setting_applies_only_while_the_bot_is_flat(served):
    server, root = served
    contract.write_status(server.settings.status_path, status())  # a position is open
    resp, body = _apply(server, (PA3, ATR, "15"))
    assert resp.status == 409 and "flat" in body["cause"]
    assert _value(root, PA3, ATR) == 14
    _flat(server)
    resp, body = _apply(server, (PA3, ATR, "15"))
    assert resp.status == 200 and body["version"]["changes"][0]["applies"] == "when_flat"
    assert body["restart_needed"] is True  # stop-bot then start-bot: a safe restart
    assert _value(root, PA3, ATR) == 15
    _flat(server, bot_state=BotState.STOPPED)
    resp, body = _apply(server, (PA3, ATR, "16"))
    assert resp.status == 200 and body["restart_needed"] is False


def test_rollback_restores_the_values_of_an_earlier_version(served):
    server, root = served
    original = (root / "config/bot.toml").read_bytes()
    assert _apply(server, ("platform", SLOTS, "5"))[0].status == 200
    assert _apply(server, ("platform", SLOTS, "4"))[0].status == 200
    assert _apply(server, ("platform", QUOTE_AGE, "6"), biometric=True)[0].status == 200
    # Back to version 1: slots 4 -> 5 loosens, so it needs Face ID and waits like any loosening;
    # the pending quote age is dropped (its value at version 1 is the file's).
    resp, body = _rollback(server, 1)
    assert resp.status == 403 and body["error"] == "biometric_required"
    resp, body = _rollback(server, 1, biometric=True)
    assert resp.status == 200
    version = body["version"]
    assert (version["version"], version["kind"], version["rollback_to"]) == (4, "rollback", 1)
    assert [(c["key"], c["before"], c["after"], c["state"]) for c in version["changes"]] == [
        (SLOTS, "4", "5", "pending")]
    assert _value(root, "platform", SLOTS) == 4
    # Back to before any change: slots 20 replaces the pending 5.
    resp, body = _rollback(server, 0, biometric=True)
    assert resp.status == 200
    assert [(c["key"], c["after"]) for c in body["version"]["changes"]] == [(SLOTS, "20")]
    versions = _history(server)
    assert [(c["state"], c["settled_by"]) for v in versions[2:4] for c in v["changes"]] == [
        ("superseded", 4), ("superseded", 5)]
    assert promote(_paths(server), T0 + timedelta(days=1)) is not None
    assert config.effective(root / "config/bot.toml") == original


def _retire(server, key: str) -> None:
    """Rename `key` to a setting the bot no longer has, as files of an older version hold it."""
    gone = min(schema.RETIRED)
    for path in (_paths(server).history, _owner_file(server)):
        if path.exists():
            path.write_text(path.read_text("utf-8").replace(key, gone), "utf-8")


def test_rollback_leaves_out_a_setting_the_bot_no_longer_has(served):
    server, root = served
    assert _apply(server, ("platform", SLOTS, "5"), ("platform", STREAK, "3"))[0].status == 200
    _retire(server, STREAK)
    resp, body = _rollback(server, 0, biometric=True)
    assert resp.status == 200
    assert [c["key"] for c in body["version"]["changes"]] == [SLOTS]
    assert promote(_paths(server), T0 + timedelta(days=1)) is not None
    assert _value(root, "platform", SLOTS) == 20


def test_promote_leaves_out_a_setting_the_bot_no_longer_has(served):
    server, root = served
    assert _apply(server, ("platform", SLOTS, "5"))[0].status == 200
    assert _apply(server, ("platform", SLOTS, "6"), ("platform", QUOTE_AGE, "6"),
                  biometric=True)[0].status == 200
    _retire(server, QUOTE_AGE)
    version = promote(_paths(server), T0 + timedelta(days=1))
    assert version is not None and [c.key for c in version.changes] == [SLOTS]
    assert _value(root, "platform", SLOTS) == 6


def test_rollback_that_loosens_needs_the_biometric_flag(served):
    server, _ = served
    assert _apply(server, ("platform", SLOTS, "5"))[0].status == 200
    resp, body = _rollback(server, 0)
    assert resp.status == 403 and body["error"] == "biometric_required"
    resp, body = _rollback(server, 7)
    assert resp.status == 404
    resp, body = _rollback(server, 1)
    assert resp.status == 409 and "latest" in body["cause"]


def test_a_draft_made_against_an_older_file_is_refused(served):
    server, root = served
    stale = _base(server)
    assert _apply(server, ("platform", SLOTS, "5"))[0].status == 200
    resp, body = _apply(server, ("platform", SLOTS, "4"), base=stale)
    assert resp.status == 409 and "changed since it was read" in body["cause"]
    assert _value(root, "platform", SLOTS) == 5
    resp, body = _apply(server, ("platform", SLOTS, "4"), base=[])
    assert resp.status == 409 and "no base digest" in body["cause"]


def test_a_concurrent_writer_holding_the_lock_is_refused(served):
    server, root = served
    paths = _paths(server)
    paths.lock.parent.mkdir(parents=True, exist_ok=True)
    with open(paths.lock, "a") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX)
        resp, body = _apply(server, ("platform", SLOTS, "5"))
        fcntl.flock(held.fileno(), fcntl.LOCK_UN)
    assert resp.status == 409 and "being written now" in body["cause"]
    assert _value(root, "platform", SLOTS) == 20


def test_refusals_change_nothing(served):
    server, root = served
    before = (root / "config/bot.toml").read_bytes()
    resp, body = _apply(server, ("platform", SLOTS, "20"))
    assert resp.status == 409 and "nothing to change" in body["cause"]
    resp, body = _apply(server, ("platform", SLOTS, "0"))
    assert resp.status == 400 and "BELOW_MINIMUM" in body["cause"]
    resp, body = _apply(server, ("platform", "run.data_dir", "x"))
    assert resp.status == 400 and "ENGINEERING_KEY" in body["cause"]  # S2 classes
    resp, body = _apply(server, ("platform", "run.environment", "\"production\""))
    assert resp.status == 400 and "CLOSED_KEY" in body["cause"]
    resp, body = _apply(server, ("platform", "risk.no_such_key", "1"))
    assert resp.status == 400 and "UNKNOWN_KEY" in body["cause"]
    resp, payload = request(server, "POST", "/settings/apply", {"changes": []})
    assert resp.status == 400
    assert (root / "config/bot.toml").read_bytes() == before
    assert _history(server) == []


def test_a_writer_that_stopped_after_journaling_is_settled_from_the_digests(served):
    server, root = served
    assert _apply(server, ("platform", SLOTS, "5"))[0].status == 200
    paths = _paths(server)
    (version,) = read_history(paths.history)
    left = replace(version, state=contract.SettingsVersionState.WRITING)
    contract.write_atomic(paths.history, contract.dumps(contract.SettingsHistoryV1((left,))))
    _owner_file(server).unlink()  # as if the writer had stopped before its rename
    assert _apply(server, ("platform", SLOTS, "4"))[0].status == 200
    first, second = _history(server)
    assert first["state"] == "not_written" and second["changes"][0]["before"] == "20"


@pytest.mark.parametrize("earlier", [False, True], ids=["first", "later"])
def test_a_writer_that_stopped_after_its_rename_is_settled_done(served, earlier):
    server, _ = served
    if earlier:
        assert _apply(server, ("platform", QUOTE_AGE, "3"))[0].status == 200
    assert _apply(server, ("platform", SLOTS, "5"))[0].status == 200
    paths = _paths(server)
    *before, version = read_history(paths.history)
    left = replace(version, state=contract.SettingsVersionState.WRITING)
    contract.write_atomic(paths.history,
                          contract.dumps(contract.SettingsHistoryV1((*before, left))))
    assert _apply(server, ("platform", SLOTS, "4"))[0].status == 200
    assert [v["state"] for v in _history(server)] == ["done"] * (3 if earlier else 2)


def test_the_journaled_digest_is_the_readers_whatever_the_spelling(served):
    server, _ = served
    resp, body = _apply(server, ("platform", STREAK, "-0"), ("platform", SLOTS, "5"))
    assert resp.status == 200
    after = {f["owner"]: f["digest_after"] for f in _history(server)[-1]["files"]}
    assert after == {b["owner"]: b["digest"] for b in _base(server) if b["owner"] == "platform"}


def test_a_deploy_that_replaces_the_config_file_keeps_the_owners_settings(served):
    server, root = served
    path = root / "config/bot.toml"
    assert _apply(server, ("platform", SLOTS, "5"))[0].status == 200
    path.write_text(path.read_text("utf-8").replace("max_quote_age_seconds = 5",
                                                    "max_quote_age_seconds = 4"), "utf-8")
    cfg = config.load(path)
    assert (cfg.risk.max_open_positions, cfg.risk.max_quote_age_seconds) == (5, 4)
    assert overrides.current(cfg) == {SLOTS: "5"}
    assert _apply(server, ("platform", QUOTE_AGE, "3"))[0].status == 200
    assert overrides.current(cfg) == {SLOTS: "5", QUOTE_AGE: "3"}


def test_apply_works_with_a_config_folder_nobody_may_write(served, monkeypatch):
    server, root = served
    written = []
    write = contract.write_atomic

    def record(path, text):
        written.append(Path(path).parent)
        write(path, text)

    monkeypatch.setattr(contract, "write_atomic", record)
    assert _apply(server, ("platform", SLOTS, "5"))[0].status == 200
    assert written and root / "config" not in written


def test_unusable_owner_settings_are_reported_and_never_overwritten(served):
    server, _ = served
    base = _base(server)
    path = _owner_file(server)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('[platform]\n"run.environment" = 1\n', "utf-8")
    resp, payload = request(server, "GET", "/settings/values")
    assert resp.status == 503 and "run.environment" in doc(payload)["cause"]
    resp, body = _apply(server, ("platform", SLOTS, "5"), base=base)
    assert resp.status == 503 and "run.environment" in body["cause"]
    resp, payload = request(server, "GET", "/config")
    shown = doc(payload)
    assert resp.status == 200 and not shown["valid"] and "run.environment" in shown["error"]
    assert "run.environment" in path.read_text("utf-8")


def test_edit_keeps_comments_and_refuses_an_ambiguous_key():
    text = "# head\n[risk]\n# what\nmax = 5  # inline\n[other]\nmax = 7\n"
    assert edited(text, "risk.max", "4") == text.replace("max = 5  #", "max = 4  #")
    with pytest.raises(SettingsUnavailable):
        edited(text, "risk.missing", "4")
    with pytest.raises(SettingsUnavailable):
        edited("[risk]\nmax = [\n  5]\n", "risk.max", "4")


# A value the schema passes but the bot's loader refuses: each test drops one schema rule that
# mirrors a loader check, so only the loader can catch it.

ROOM = "risk.min_daily_room_usd"  # 10; raise tightens; must stay below the daily loss ceiling
LOSS = "risk.max_daily_loss_usd"  # 5000; raise loosens


def _without_rule(monkeypatch, name: str) -> None:
    monkeypatch.setattr(schema, "RULES", tuple(r for r in schema.RULES if r.name != name))


def _untouched(server, root):
    return (config.effective(root / "config/bot.toml"),
            (root / "config/bot.toml").read_bytes(), (root / STRATEGY).read_bytes(),
            _history(server), sorted(p.name for p in (root / "config").iterdir()),
            sorted(p.name for p in (root / "strategies").iterdir()))


def test_apply_refuses_a_value_the_config_loader_rejects(served, monkeypatch):
    server, root = served
    _without_rule(monkeypatch, "daily_room_below_ceiling")
    before = _untouched(server, root)
    resp, body = _apply(server, ("platform", ROOM, "5000"))
    assert resp.status == 400 and body["cause"].startswith("config/bot.toml would not load: ")
    assert "min_daily_room_usd must be >= 0 and below max_daily_loss_usd" in body["cause"]
    assert _untouched(server, root) == before


def test_apply_refuses_a_strategy_value_its_loader_rejects(served, monkeypatch):
    server, root = served
    _without_rule(monkeypatch, "fast_below_slow_ema")
    _flat(server)
    before = _untouched(server, root)
    resp, body = _apply(server, (PA3, "indicators.fast_ema_period", "20"))
    assert resp.status == 400 and "strategy.toml would not load: " in body["cause"]
    assert "fast_ema_period must be below slow_ema_period" in body["cause"]
    assert _untouched(server, root) == before


def test_rollback_refuses_values_the_config_loader_rejects(served, monkeypatch):
    server, root = served
    _without_rule(monkeypatch, "daily_room_below_ceiling")
    assert _apply(server, ("platform", LOSS, "6000"), biometric=True)[0].status == 200
    assert promote(_paths(server), T0 + timedelta(days=1)) is not None
    assert _apply(server, ("platform", ROOM, "5500"))[0].status == 200
    before = _untouched(server, root)
    # Back to 0: the ceiling 5000 is written at once, under the room of 5500 still in force.
    resp, body = _rollback(server, 0, biometric=True)
    assert resp.status == 400 and "would not load" in body["cause"]
    assert _untouched(server, root) == before


def test_apply_refuses_a_pending_raise_the_bot_could_never_start_on(served):
    server, root = served
    assert _apply(server, ("platform", SLOTS, "10"))[0].status == 200  # tightens: at once
    path = root / "config/bot.toml"
    # The flatten of 20 slots no longer fits a slower poll; 10 still does.
    path.write_text(re.sub(r"(?m)^detail_poll_seconds = \d+", "detail_poll_seconds = 4",
                           path.read_text("utf-8")), "utf-8")
    before = _untouched(server, root)
    resp, body = _apply(server, ("platform", SLOTS, "20"), biometric=True)
    assert resp.status == 400 and "would not load" in body["cause"]
    assert "detail_poll_seconds (640 s)" in body["cause"]
    assert _untouched(server, root) == before


def test_apply_refuses_more_open_positions_than_the_schema_allows(served):
    server, root = served
    before = _untouched(server, root)
    resp, body = _apply(server, ("platform", SLOTS, "21"), biometric=True)
    assert resp.status == 400 and "ABOVE_MAXIMUM" in body["cause"]
    assert _untouched(server, root) == before


def test_apply_checks_a_pending_raise_together_with_the_earlier_pending_ones(served):
    server, root = served
    assert _apply(server, ("platform", SLOTS, "10"))[0].status == 200  # tightens: at once
    assert _apply(server, ("platform", SLOTS, "20"), biometric=True)[0].status == 200  # pending
    path = root / "config/bot.toml"
    # The flatten of 20 slots no longer fits a slower poll; 10 still does.
    path.write_text(re.sub(r"(?m)^detail_poll_seconds = \d+", "detail_poll_seconds = 4",
                           path.read_text("utf-8")), "utf-8")
    config.load(path)
    resp, body = _apply(server, ("platform", QUOTE_AGE, "6"), biometric=True)  # pending too
    assert resp.status == 400, body
    assert "detail_poll_seconds (640 s)" in body["cause"]


def test_promote_refuses_a_pending_value_the_config_loader_rejects(served):
    server, root = served
    assert _apply(server, ("platform", SLOTS, "10"))[0].status == 200  # tightens: at once
    assert _apply(server, ("platform", SLOTS, "20"), biometric=True)[0].status == 200  # pending
    path = root / "config/bot.toml"
    # Edited by hand after the apply: the flatten of 20 slots no longer fits; 10 still does.
    path.write_text(re.sub(r"(?m)^detail_poll_seconds = \d+", "detail_poll_seconds = 4",
                           path.read_text("utf-8")), "utf-8")
    before = _untouched(server, root)
    note, written = promote_at_start(config.load(path), path, T0 + timedelta(days=1))
    assert not written and "would not load" in note and "detail_poll_seconds (640 s)" in note
    assert _untouched(server, root) == before
    assert _history(server)[-1]["changes"][0]["state"] == "pending"


@pytest.mark.parametrize("key", [
    "environments.production.trading_enabled", 'environments."production".trading_enabled',
    "Environments.Production.x", "run.environment", "no_such_table.key"])
def test_apply_refuses_a_closed_or_unclassified_key_and_writes_nothing(served, key):
    # S2: apply checks through draft_document, so a closed key (any depth or spelling) and a key
    # with no class are refused before anything is journaled or written.
    server, root = served
    before = (root / "config/bot.toml").read_bytes()
    resp, body = _apply(server, ("platform", key, "true"), biometric=True)
    assert resp.status == 400
    assert ("CLOSED_KEY" if key != "no_such_table.key" else "UNKNOWN_KEY") in body["cause"]
    assert (root / "config/bot.toml").read_bytes() == before
    assert _history(server) == []


def test_a_change_over_the_remote_port_keeps_the_signed_in_devices_name(served):
    local, _ = served
    settings = replace(local.settings, remote_hosts=(REMOTE,), remote_port=0)
    first = make_server(settings, Clock(NOW))
    server = make_remote_server(first)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    try:
        def body(**asked):
            return {**asked, "base": _base(local), "biometric_confirmed": True}

        # A paired phone sends its changes over the live socket; the Simulator over plain HTTP.
        with open_live(server, paired(server, settings, "iPhone")) as ws:
            frames(ws, "hello")
            for n, (path, asked) in enumerate((("apply", {"changes": [_change(SLOTS, "5")]}),
                                               ("rollback", {"version": 0}))):
                answer = ask(ws, f"s{n}", "POST", f"/settings/{path}", body=body(**asked))
                assert answer["status"] == 200, answer
        token = json.loads(pair_simulator(settings).read_text("ascii"))["token"]
        resp, payload = request(server, "POST", "/settings/apply",
                                body(changes=[_change(SLOTS, "4")]),
                                host=f"{settings.host}:{server.server_port}",
                                headers={"Authorization": f"Bearer {token}"})
        assert resp.status == 200, payload
    finally:
        server.shutdown()
        server.server_close()
        first.server_close()
    assert _apply(local, ("platform", SLOTS, "3"))[0].status == 200
    assert [(v["kind"], v["device"], v["device_name"]) for v in _history(local)] == [
        ("apply", "phone", "iPhone"), ("rollback", "phone", "iPhone"),
        ("apply", "simulator", None), ("apply", "local", None)]


def _change(key: str, value: str) -> dict[str, str]:
    return {"owner": "platform", "key": key, "value": value}


def test_a_history_written_before_device_names_reads_them_as_null_and_goes_on(served):
    server, _ = served
    assert _apply(server, ("platform", SLOTS, "5"))[0].status == 200
    path = server.settings.settings_history
    old = json.loads(path.read_text("utf-8"))
    for version in old["versions"]:
        del version["device_name"]
    path.write_text(json.dumps(old), "utf-8")
    (first,) = _history(server)
    assert first["device_name"] is None
    assert _apply(server, ("platform", SLOTS, "4"))[0].status == 200
    before, after = _history(server)
    assert before == first and after["version"] == 2


def _next_day_opens(server) -> str | None:
    resp, payload = request(server, "GET", "/settings/values")
    assert resp.status == 200
    return doc(payload)["next_day_opens_at"]


def test_the_next_days_opening_counts_the_windows_that_wait_for_it(served):
    server, root = served
    key = "session.premarket_enabled"
    early, regular = (contract.format_time(datetime(2026, 11, 17, hour, minute, tzinfo=NEW_YORK))
                      for hour, minute in ((4, 0), (9, 30)))
    assert _next_day_opens(server) == early
    # Turned off today: tomorrow opens at 09:30, although today's config still has the window.
    assert _apply(server, ("platform", key, "false"))[0].status == 200
    assert config.load(root / "config/bot.toml").session.premarket_enabled is True
    assert _next_day_opens(server) == regular
    # Written by a start while this API runs: the file is read, not the config it started with.
    assert promote(_paths(server), T0 + timedelta(days=1)) is not None
    assert _next_day_opens(server) == regular
    assert _apply(server, ("platform", key, "true"), biometric=True)[0].status == 200
    assert config.load(root / "config/bot.toml").session.premarket_enabled is False
    assert _next_day_opens(server) == early


def test_a_config_that_does_not_load_gives_no_next_opening(served):
    server, root = served
    path = root / "config/bot.toml"
    path.write_text(re.sub(r"(?m)^flatten_minutes_before_close = \d+",
                           "flatten_minutes_before_close = -1", path.read_text("utf-8")), "utf-8")
    assert _next_day_opens(server) is None


def test_an_unreadable_history_gives_no_next_opening_and_keeps_the_values(served):
    server, _ = served
    assert _apply(server, ("platform", SLOTS, "5"))[0].status == 200
    before = doc(request(server, "GET", "/settings/values")[1])
    server.settings.settings_history.write_text("{", "utf-8")
    resp, payload = request(server, "GET", "/settings/values")
    assert resp.status == 200
    assert doc(payload) == {**before, "next_day_opens_at": None}


def test_a_history_left_writing_gives_no_next_opening_until_it_is_settled(served):
    server, _ = served
    key = "session.premarket_enabled"
    assert _apply(server, ("platform", key, "false"))[0].status == 200
    waiting = _next_day_opens(server)
    # A start that journaled the promotion and stopped before its rename.
    paths = _paths(server)
    assert promote(paths, T0 + timedelta(days=1)) is not None
    *before, version = read_history(paths.history)
    left = replace(version, state=contract.SettingsVersionState.WRITING)
    contract.write_atomic(paths.history,
                          contract.dumps(contract.SettingsHistoryV1((*before, left))))
    _owner_file(server).unlink()
    assert _next_day_opens(server) is None
    # The next writer settles it, and the change waits again.
    assert _apply(server, ("platform", SLOTS, "5"))[0].status == 200
    assert _next_day_opens(server) == waiting
