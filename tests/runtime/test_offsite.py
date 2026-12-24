"""The off-server alarm's file (runtime/offsite.py): the Telegram text and the ready pushes an
AWS function sends when the server's heartbeat stops.

Tokens and keys are made up in the test; the network is never reached."""

from __future__ import annotations

import base64
import json
import stat
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from tickr import config as config_module
from tickr.api.contract import PushTokenKind
from tickr.config import ConfigError
from tickr.runtime import offsite
from tickr.runtime.alerts import ApnsClient
from tickr.runtime.push_tokens import PushToken, PushTokenStore, short_hash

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


class Now:
    def __init__(self) -> None:
        self.at = NOW

    def __call__(self) -> datetime:
        return self.at


def writer(cfg, store, environ, journal, clock=None):  # noqa: F811
    client = ApnsClient(cfg.alerts, store, environ, Wire(), Clock())
    return offsite.Writer(cfg, client, lambda record, body: journal.append((record, body)),
                          clock or Now())


def live(cfg, active=True, content=CONTENT, **fields):
    path = cfg.root / cfg.run.data_dir / cfg.live_activity.state_file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 1, "active": active, "events": {},
                                "content": content, "sent_at": 1764687560, **fields}))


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
    assert doc["written_at"] == int(NOW.timestamp())
    assert doc["telegram_text"] == cfg.offsite_alarm.telegram_text
    pushes = doc["pushes"]
    assert sorted(p["token"] for p in pushes) == sorted([ALERT_TOKEN, MAC_ALERT_TOKEN])
    host = cfg.alerts.apns_hosts["development"]
    for push in pushes:
        assert (push["host"], push["push_type"], push["priority"]) == (host, "alert", "10")
        assert push["expires_at"] is None  # registered without an end of sign-in
        aps = body(push)["aps"]
        title, text = cfg.offsite_alarm.push_title, cfg.offsite_alarm.push_body
        # The apps translate it: the English texts are also their String Catalog keys.
        assert aps["alert"] == {"title": title, "body": text, "title-loc-key": title,
                                "loc-key": text}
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
    assert aps["timestamp"] == offsite.SEND_TIME  # the function's send time goes there
    state = aps["content-state"]
    # Sent at a time the file cannot know, and no push promised after it: no countdown.
    assert state == {**CONTENT, "state": "alarm", "reason_code": "bot_silent", "alarm_symbol": None,
                     "pushed_at": None, "refresh_at": None}


def test_a_card_on_a_channel_gets_the_silent_alarm_on_its_channel(cfg, store, environ):  # noqa: F811
    """A card started by push listens on its broadcast channel and has no update token: the
    alarm goes to the channel, kept apart from `pushes` (a reader of the earlier layout skips
    it), and the channel id never reaches the journal."""
    channel = "dHN0LXNyY2gtY2hubA=="
    live(cfg, channels={"development": channel, "staging": "b3RoZXI="})
    journal: list = []
    writer(cfg, store, environ, journal).step()
    doc = written(cfg)
    assert [p["channel"] for p in doc["channel_pushes"]] == [channel]
    push = doc["channel_pushes"][0]
    assert (push["host"], push["bundle"], push["push_type"], push["priority"]) == (
        cfg.alerts.apns_hosts["development"], "bot.tickr.ios", "liveactivity", "10")
    assert body(push)["aps"]["content-state"]["reason_code"] == "bot_silent"
    assert all("channel" not in p for p in doc["pushes"])
    assert channel not in json.dumps(journal) and "b3RoZXI=" not in json.dumps(journal)
    assert any("environment-unknown" in f for _, line in journal for f in line["failures"])


@pytest.mark.parametrize("channels", [[], 0, "", {"development": None}, {"development": 7}])
def test_a_malformed_channels_table_sends_no_channel_push_and_says_so(cfg, store, environ,  # noqa: F811
                                                                     channels):
    live(cfg, channels=channels)
    journal: list = []
    writer(cfg, store, environ, journal).step()
    doc = written(cfg)
    assert doc["channel_pushes"] == []
    assert "liveactivity" in {p["push_type"] for p in doc["pushes"]}  # the update tokens still
    assert any("state_file channels unreadable" in f for _, line in journal
               for f in line["failures"])


def test_an_ended_activity_and_a_disabled_one_push_no_activity(cfg, store, environ):  # noqa: F811
    live(cfg, active=False)
    writer(cfg, store, environ, []).step()
    assert {p["push_type"] for p in written(cfg)["pushes"]} == {"alert"}
    live(cfg)
    off = replace(cfg, live_activity=replace(cfg.live_activity, enabled=False))
    writer(off, store, environ, []).step()
    assert {p["push_type"] for p in written(off)["pushes"]} == {"alert"}


def test_the_file_is_private_and_written_on_change_or_after_refresh_seconds(cfg, store, environ):  # noqa: F811
    now = Now()
    live(cfg)
    w = writer(cfg, store, environ, [], now)
    assert w.step()
    path = cfg.root / cfg.run.data_dir / cfg.offsite_alarm.file
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    # A live activity and a moving clock: nothing changed, nothing written.
    now.at += timedelta(seconds=cfg.offsite_alarm.refresh_seconds - 1)
    assert not w.step()
    now.at += timedelta(seconds=1)
    assert w.step()  # refreshed: written_at shows the watchdog still looks
    assert written(cfg)["written_at"] == int(now.at.timestamp())
    live(cfg, active=False)
    now.at += timedelta(seconds=1)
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
    with pytest.raises(ConfigError, match="refresh_seconds"):
        config_module.check_offsite_alarm(replace(base.offsite_alarm, refresh_seconds=0))


def test_a_push_text_sent_as_a_catalog_key_holds_no_format_sign():
    base = config_module.load(BOT)
    for field in ("push_title", "push_body"):
        with pytest.raises(ConfigError, match="must not hold %"):
            config_module.check_offsite_alarm(replace(base.offsite_alarm,
                                                      **{field: "Down 5% today"}))



def test_a_token_with_an_end_of_sign_in_carries_its_expires_at(cfg, store, environ):  # noqa: F811
    # A day after the APNs client's clock: not yet past, so still pushed to.
    ends = datetime.fromtimestamp(Clock().now, UTC) + timedelta(days=1)
    store.register("phone", PushToken(PushTokenKind.ALERT, ALERT_TOKEN, "development",
                                      "bot.tickr.ios", IOS, AT, expires_at=ends))
    writer(cfg, store, environ, []).step()
    by_token = {p["token"]: p for p in written(cfg)["pushes"]}
    assert by_token[ALERT_TOKEN]["expires_at"] == int(ends.timestamp())
    assert by_token[MAC_ALERT_TOKEN]["expires_at"] is None


def test_a_device_left_out_is_journaled_once_by_its_hash(cfg, store, environ):  # noqa: F811
    store.register("tablet", PushToken(PushTokenKind.ALERT, "f6" * 32, "elsewhere",
                                       "bot.tickr.ios", IOS, AT))
    journal: list = []
    w = writer(cfg, store, environ, journal)
    w.step()
    w.step()
    assert journal == [(offsite.RECORD, {"failures": [
        f"device {short_hash('f6' * 32)} left out: environment-unknown"]})]
    assert "f6" * 32 not in json.dumps(written(cfg))


def test_a_device_of_a_refused_topic_is_journaled_once_and_left_out(cfg, store, environ):  # noqa: F811
    store.register("other", PushToken(PushTokenKind.ALERT, "e7" * 32, "development",
                                      "bot.tickr.other", IOS, AT))
    journal: list = []
    w = writer(cfg, store, environ, journal)
    w.step()
    w.step()
    assert journal == [(offsite.RECORD, {"failures": [
        f"device {short_hash('e7' * 32)} left out: topic-refused"]})]
    assert "e7" * 32 not in json.dumps(written(cfg))


def test_the_senders_notes_are_journaled_once_not_logged_each_look(cfg, store, environ, capsys):  # noqa: F811
    devices = cfg.root / cfg.run.data_dir / "devices.json"
    devices.write_text("{not json")
    store.devices_path = devices
    journal: list = []
    w = writer(cfg, store, environ, journal)
    w.step()
    w.step()
    assert capsys.readouterr().err == ""
    assert len(journal) == 1
    assert any("device list unreadable" in line for line in journal[0][1]["failures"])


def test_start_runs_the_writer_and_a_disabled_one_removes_the_old_file(cfg, store, environ):  # noqa: F811
    client = ApnsClient(cfg.alerts, store, environ, Wire(), Clock())
    path = cfg.root / cfg.run.data_dir / cfg.offsite_alarm.file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}")
    off = replace(cfg, offsite_alarm=replace(cfg.offsite_alarm, enabled=False))
    assert offsite.start(off, client, lambda record, body: None, Now()) is None
    assert not path.exists()
    assert offsite.start(off, client, lambda record, body: None, Now()) is None  # missing is fine
    stop = threading.Event()
    thread = offsite.start(cfg, client, lambda record, body: None, Now(), stop)
    assert thread is not None and thread.daemon
    for _ in range(500):  # the first look writes the file at once; up to 5 s on a slow worker
        if path.exists():
            break
        stop.wait(0.01)
    stop.set()
    thread.join(timeout=5)
    assert path.exists()
    assert not thread.is_alive()


def test_a_failed_look_is_journaled_by_its_type_and_the_next_one_goes_on(cfg, store, environ):  # noqa: F811
    journal: list = []
    w = writer(cfg, store, environ, journal)
    looks = []
    stop = threading.Event()

    def step():
        looks.append(1)
        if len(looks) == 1:
            raise OSError("disk")
        stop.set()
        return True

    w.step = step
    fast = replace(cfg, api=replace(cfg.api, poll_seconds=0))
    w._config = fast
    w.run(stop)
    assert len(looks) == 2
    assert journal == [(offsite.RECORD, {"error": "OSError"})]


def test_the_watchdog_starts_the_writer_also_without_the_live_activity(cfg, monkeypatch):
    from tickr.runtime import __main__ as runtime_main
    from tickr.runtime import live_activity
    started: list = []
    monkeypatch.setattr(live_activity, "start", lambda c, *a: started.append(
        ("live", c.live_activity.enabled)))
    monkeypatch.setattr(offsite, "start", lambda c, *a: started.append(
        ("offsite", c.offsite_alarm.enabled)))
    no_live = replace(cfg, live_activity=replace(cfg.live_activity, enabled=False))
    runtime_main._push_threads(no_live, lambda record, body: None)
    assert ("offsite", True) in started
    started.clear()
    path = cfg.root / cfg.run.data_dir / cfg.offsite_alarm.file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}")
    both_off = replace(no_live, offsite_alarm=replace(cfg.offsite_alarm, enabled=False))
    runtime_main._push_threads(both_off, lambda record, body: None)
    assert started == []  # no client, no thread
    assert not path.exists()
