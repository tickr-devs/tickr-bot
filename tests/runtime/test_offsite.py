"""The off-server alarm's file (runtime/offsite.py): the Telegram text and the ready pushes an
AWS function sends when the server's heartbeat stops.

Tokens and keys are made up in the test; the network is never reached."""

from __future__ import annotations

import base64
import json
import stat
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from tickr import config as config_module
from tickr.api.contract import PushTokenKind
from tickr.config import ConfigError
from tickr.runtime import offsite
from tickr.runtime.alerts import ApnsClient
from tickr.runtime.push_tokens import PushToken, PushTokenStore

from .test_apns import APNS, AT, IOS, MACOS, Clock, Wire, environ, key  # noqa: F401
from .test_live_activity import BOT

ALERT_TOKEN = "a1" * 32
MAC_ALERT_TOKEN = "b2" * 32
UPDATE_TOKEN = "d4" * 32
MAC_UPDATE_TOKEN = "e5" * 32
NOW = datetime(2026, 12, 2, 15, 0, tzinfo=UTC)
CONTENT = {"state": "open", "day_pnl_cents": 1540, "positions": [
    {"symbol": "ABCD", "last": "12.48", "stop": "11.90", "target": None, "unrealized_cents": 210,
     "stop_verified": True}],
    "stops_confirmed_at": 1764687540, "reason_code": None, "alarm_symbol": None,
    "status_at": 1764687560}


@pytest.fixture
def cfg(tmp_path):
    base = config_module.load(BOT)
    alerts = replace(base.alerts, apns_key_id_variable=APNS.apns_key_id_variable,
                     apns_team_id_variable=APNS.apns_team_id_variable,
                     apns_key_variable=APNS.apns_key_variable)
    return replace(base, root=tmp_path, alerts=alerts,
                   live_activity=replace(base.live_activity, enabled=True))


@pytest.fixture
def store(cfg):
    store = PushTokenStore(cfg.root / cfg.run.data_dir / cfg.alerts.push_tokens_file)
    for device, kind, token, bundle, platform in (
            ("phone", PushTokenKind.ALERT, ALERT_TOKEN, "bot.tickr.ios", IOS),
            ("phone", PushTokenKind.ACTIVITY_UPDATE, UPDATE_TOKEN, "bot.tickr.ios", IOS),
            ("mac", PushTokenKind.ALERT, MAC_ALERT_TOKEN, "bot.tickr.mac", MACOS),
            ("mac", PushTokenKind.ACTIVITY_UPDATE, MAC_UPDATE_TOKEN, "bot.tickr.mac", MACOS)):
        store.register(device, PushToken(kind, token, "development", bundle, platform, AT))
    return store


def writer(cfg, store, environ, journal):  # noqa: F811
    client = ApnsClient(cfg.alerts, store, environ, Wire(), Clock())
    return offsite.Writer(cfg, client, lambda record, body: journal.append((record, body)),
                          lambda: NOW)


def live(cfg, active=True, content=CONTENT):
    path = cfg.root / cfg.run.data_dir / cfg.live_activity.state_file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 1, "active": active, "events": {},
                                "content": content, "sent_at": 1764687560}))


def written(cfg) -> dict:
    return json.loads((cfg.root / cfg.run.data_dir / cfg.offsite_alarm.file).read_text("utf-8"))


def body(push) -> dict:
    return json.loads(base64.b64decode(push["payload"]))


def test_no_live_activity_lists_the_alert_push_to_every_app_and_the_telegram_text(
        cfg, store, environ):  # noqa: F811
    journal: list = []
    assert writer(cfg, store, environ, journal).step()
    doc = written(cfg)
    assert doc["version"] == offsite.FILE_VERSION
    assert doc["telegram_text"] == cfg.offsite_alarm.telegram_text
    pushes = doc["pushes"]
    assert sorted(p["token"] for p in pushes) == sorted([ALERT_TOKEN, MAC_ALERT_TOKEN])
    host = cfg.alerts.apns_hosts["development"]
    for push in pushes:
        assert (push["host"], push["push_type"], push["priority"]) == (host, "alert", "10")
        aps = body(push)["aps"]
        assert aps["alert"] == {"title": cfg.offsite_alarm.push_title,
                                "body": cfg.offsite_alarm.push_body}
        assert aps["interruption-level"] == "time-sensitive"
    assert {p["topic"] for p in pushes} == {"bot.tickr.ios", "bot.tickr.mac"}
    assert journal == []


def test_a_live_activity_adds_its_silent_alarm_from_the_last_content(cfg, store, environ):  # noqa: F811
    live(cfg)
    writer(cfg, store, environ, []).step()
    activity = [p for p in written(cfg)["pushes"] if p["push_type"] == "liveactivity"]
    # Only the iOS app's activity: the Mac's update token is not the activity's bundle.
    assert [p["token"] for p in activity] == [UPDATE_TOKEN]
    push = activity[0]
    assert push["topic"] == "bot.tickr.ios.push-type.liveactivity"
    assert push["priority"] == "10"
    aps = body(push)["aps"]
    assert aps["event"] == "update"
    assert "stale-date" not in aps  # the alarm stays until the server pushes again
    assert aps["timestamp"] == int(NOW.timestamp())
    state = aps["content-state"]
    assert state == {**CONTENT, "state": "alarm", "reason_code": "bot_silent", "alarm_symbol": None}


def test_an_ended_activity_and_a_disabled_one_push_no_activity(cfg, store, environ):  # noqa: F811
    live(cfg, active=False)
    writer(cfg, store, environ, []).step()
    assert {p["push_type"] for p in written(cfg)["pushes"]} == {"alert"}
    live(cfg)
    off = replace(cfg, live_activity=replace(cfg.live_activity, enabled=False))
    writer(off, store, environ, []).step()
    assert {p["push_type"] for p in written(off)["pushes"]} == {"alert"}


def test_the_file_is_private_and_written_only_when_it_changes(cfg, store, environ):  # noqa: F811
    w = writer(cfg, store, environ, [])
    assert w.step()
    path = cfg.root / cfg.run.data_dir / cfg.offsite_alarm.file
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not w.step()
    live(cfg)
    assert w.step()


def test_an_unreadable_state_file_is_journaled_once_and_the_alert_pushes_stay(cfg, store, environ):  # noqa: F811
    path = cfg.root / cfg.run.data_dir / cfg.live_activity.state_file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json")
    journal: list = []
    w = writer(cfg, store, environ, journal)
    w.step()
    w.step()
    assert journal == [(offsite.RECORD, {"failures": ["state_file unreadable (JSONDecodeError)"]})]
    assert {p["push_type"] for p in written(cfg)["pushes"]} == {"alert"}
    for token in (ALERT_TOKEN, UPDATE_TOKEN):
        assert token not in json.dumps(journal)


def test_without_apns_the_file_holds_the_telegram_text_only(cfg, store):
    journal: list = []
    w = writer(cfg, store, {}, journal)
    w.step()
    assert written(cfg)["pushes"] == []
    assert written(cfg)["telegram_text"] == cfg.offsite_alarm.telegram_text
    assert len(journal) == 1 and journal[0][1]["failures"][0].startswith("apns-missing")


def test_every_text_must_be_named():
    base = config_module.load(BOT)
    for field in ("file", "push_title", "push_body", "telegram_text"):
        with pytest.raises(ConfigError, match="offsite_alarm"):
            config_module.check_offsite_alarm(replace(base.offsite_alarm, **{field: " "}))

