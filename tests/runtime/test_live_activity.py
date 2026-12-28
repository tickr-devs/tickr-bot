"""The Live Activity publisher (runtime/live_activity.py): events from a sequence of status
snapshots, the push's shape and headers, token routing, and that the bot never loads it.

The network is the fake transport of test_apns (`Wire`); every key is generated in the test."""

from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from api.samples import POSITION, T0, account, status

from tickr import config as config_module
from tickr.api import contract
from tickr.api.contract import EntryBlock, Fence, Freshness, PushTokenKind, StopState
from tickr.runtime import live_activity
from tickr.runtime.alerts import APNS_PATH, ApnsClient, NotifyError
from tickr.runtime.live_activity import ActivityState, Event, Publisher
from tickr.runtime.push_tokens import PushToken, PushTokenStore, short_hash

from .test_apns import APNS, AT, IOS, MACOS, Clock, Wire, environ, key  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
BOT = ROOT / "config" / "bot.toml"
# The APNs priority of the shipped routine pushes (price refreshes, keep-alives).
ROUTINE = str(config_module.load(BOT).live_activity.routine_priority)
ALERT_TOKEN = "a1" * 32
START_TOKEN = "c3" * 32
UPDATE_TOKEN = "d4" * 32
MAC_UPDATE_TOKEN = "e5" * 32
SECOND_UPDATE_TOKEN = "f6" * 32
TOPIC = "bot.tickr.ios.push-type.liveactivity"
PENDING = replace(POSITION, stop=replace(POSITION.stop, state=StopState.PENDING))
OTHER = replace(POSITION, symbol="EFGH", stop=replace(POSITION.stop, price=Decimal("7.5")))
CALM = EntryBlock("own_trade_open", "The bot already has a trade open.", attention=False)


class Now:
    def __init__(self) -> None:
        self.at = T0

    def __call__(self):
        return self.at


@pytest.fixture
def cfg(tmp_path):
    base = config_module.load(BOT)
    alerts = replace(base.alerts, apns_key_id_variable=APNS.apns_key_id_variable,
                     apns_team_id_variable=APNS.apns_team_id_variable,
                     apns_key_variable=APNS.apns_key_variable)
    # Events only unless a test sets the price refresh: the keep-alive and event tests count
    # every push, and the shipped refresh is tested on its own below. The card lives only while
    # a position is open and is never renewed, unless a test turns on the day's card (below).
    calendar = base.root / base.session.calendar_file
    shutil.copytree(calendar.parent, tmp_path / Path(base.session.calendar_file).parent)
    return replace(base, root=tmp_path, alerts=alerts,
                   live_activity=replace(base.live_activity, enabled=True, pnl_refresh_seconds=0,
                                         all_day=False, renew_after_seconds=0, channels=False))


@pytest.fixture
def store(cfg):
    store = PushTokenStore(cfg.root / cfg.run.data_dir / cfg.alerts.push_tokens_file)
    for device, kind, token, bundle, platform in (
            ("phone", PushTokenKind.ALERT, ALERT_TOKEN, "bot.tickr.ios", IOS),
            ("phone", PushTokenKind.ACTIVITY_START, START_TOKEN, "bot.tickr.ios", IOS),
            ("phone", PushTokenKind.ACTIVITY_UPDATE, UPDATE_TOKEN, "bot.tickr.ios", IOS),
            ("local", PushTokenKind.ACTIVITY_UPDATE, MAC_UPDATE_TOKEN, "bot.tickr.mac", MACOS)):
        store.register(device, PushToken(kind, token, "development", bundle, platform, AT))
    return store


class World:
    """The bot's files as the publisher reads them, a clock, the wire and a journal."""

    def __init__(self, cfg, store, environ, wire=None) -> None:  # noqa: F811
        self.cfg = cfg
        self.store = store
        self.environ = environ
        self.now = Now()
        self.wire = wire or Wire()
        self.journal: list[dict] = []
        self.records: list[str] = []  # each journal line's record name, in step with `journal`
        self.data = cfg.root / cfg.run.data_dir
        self.publisher = self.new_publisher()

    def log(self, record: str, body: dict) -> None:
        self.records.append(record)
        self.journal.append(body)

    def new_publisher(self) -> Publisher:
        client = ApnsClient(self.cfg.alerts, self.store, self.environ, self.wire, Clock())
        return Publisher(self.cfg, client, self.log,
                         self.now)

    def look(self, after: float = 1, account_doc=None, **overrides):
        """Advance the clock, write the bot's files, take one look; the event and the pushes."""
        self.now.at += timedelta(seconds=after)
        overrides.setdefault("freshness", Freshness(self.now.at, None,
                                                    contract.StreamHealth.FRESH))
        positions = overrides.setdefault("positions", ())
        overrides.setdefault("position", positions[0] if positions else None)
        overrides.setdefault("entry_block", CALM)
        overrides.setdefault("fences", ())
        contract.write_status(self.data / self.cfg.api.status_file,
                              status(self.now.at, **overrides))
        contract.write_account(self.data / self.cfg.api.account_file,
                               account_doc or account(self.now.at))
        before = len(self.wire.calls)
        event = self.publisher.step()
        return event, self.wire.calls[before:]


@pytest.fixture
def world(cfg, store, environ):  # noqa: F811
    return World(cfg, store, environ)


def _aps(call) -> dict:
    return call[3]["aps"]


def _token(call) -> str:
    return call[1].removeprefix(APNS_PATH)


# ---------------------------------------------------------------- events


def test_start_at_the_first_fill_then_updates_only_on_change(world):
    assert world.look() == (None, [])  # flat: nothing to show
    event, calls = world.look(positions=(PENDING,))
    assert event is Event.START
    assert [_token(c) for c in calls] == [START_TOKEN]  # only the start token
    host, _, headers, body = calls[0]
    assert headers["apns-topic"] == TOPIC
    assert headers["apns-push-type"] == "liveactivity"
    assert headers["apns-priority"] == "10"  # a new card is shown at once
    aps = body["aps"]
    assert aps["event"] == "start"
    assert aps["timestamp"] == int(world.now.at.timestamp())
    assert aps["attributes-type"] == world.cfg.live_activity.attributes_type
    assert aps["attributes"] == {}
    live = world.cfg.live_activity
    assert aps["alert"] == {"title": {"loc-key": live.start_alert_title},
                            "body": {"loc-key": live.start_alert_body}}
    assert "dismissal-date" not in aps
    assert aps["content-state"] == {
        "state": "open", "day_pnl_cents": -107, "stops_confirmed_at": None,
        "reason_code": None, "alarm_symbol": None, "status_at": int(world.now.at.timestamp()),
        "silent_stops": None,
        "pushed_at": aps["timestamp"], "refresh_at": aps["timestamp"] + live.keepalive_seconds,
        "positions": [{"symbol": "ABCD", "last": "12.40", "stop": "11.90", "target": None,
                       "unrealized_cents": 60, "stop_verified": False, "stop_watched": False}]}
    # Nothing changed: no push, however often it looks.
    assert world.look(positions=(PENDING,)) == (None, [])
    assert world.look(positions=(PENDING,)) == (None, [])


def test_a_row_says_whether_the_broker_shows_its_stop_working(world):
    _, calls = world.look(positions=(PENDING,))
    assert _aps(calls[0])["content-state"]["positions"][0]["stop_verified"] is False
    _, calls = world.look(positions=(POSITION,))
    assert _aps(calls[0])["content-state"]["positions"][0]["stop_verified"] is True


def test_the_stop_confirmed_is_an_update_and_its_time_rides_along(world):
    world.look(positions=(PENDING,))
    event, calls = world.look(positions=(POSITION,))
    assert event is Event.UPDATE
    assert [_token(c) for c in calls] == [UPDATE_TOKEN]  # the iOS app's update token only
    assert calls[0][2]["apns-priority"] == ROUTINE
    assert "attributes" not in _aps(calls[0])
    confirmed = int(world.now.at.timestamp())
    assert _aps(calls[0])["content-state"]["stops_confirmed_at"] == confirmed
    # A later broker read only moves stops_confirmed_at: not an event.
    assert world.look(positions=(POSITION,)) == (None, [])


def test_a_pause_and_the_resume_are_updates_with_the_entry_block_code_at_priority_10(world):
    world.look(positions=(POSITION,))
    block = EntryBlock("entry_stop", "Entries stopped by the operator.")
    event, calls = world.look(positions=(POSITION,), entry_block=block)
    assert event is Event.UPDATE
    state = _aps(calls[0])["content-state"]
    assert (state["state"], state["reason_code"]) == ("paused", "entry_stop")
    assert calls[0][2]["apns-priority"] == "10"
    event, calls = world.look(positions=(POSITION,))
    assert (event, _aps(calls[0])["content-state"]["state"]) == (Event.UPDATE, "open")
    assert _aps(calls[0])["content-state"]["reason_code"] is None
    # The resume is shown at once too: a cleared pause never lingers behind priority 5.
    assert calls[0][2]["apns-priority"] == "10"


def test_a_card_started_paused_shows_the_resume_at_priority_10(world):
    block = EntryBlock("entry_stop", "Entries stopped by the operator.")
    event, calls = world.look(positions=(PENDING,), entry_block=block)
    assert (event, _aps(calls[0])["content-state"]["state"]) == (Event.START, "paused")
    event, calls = world.look(positions=(POSITION,))
    assert (event, _aps(calls[0])["content-state"]["state"]) == (Event.UPDATE, "open")
    assert calls[0][2]["apns-priority"] == "10"


def test_an_unconfirmed_stop_alarms_once_the_bot_alerts_it_at_priority_10(world):
    world.look(positions=(PENDING,))
    after = world.cfg.alerts.fence_alert_after_seconds
    since = world.now.at
    fence = Fence("unprotected:t1", since, "verified stop covers 0 of 10", "unprotected")
    # Set, but younger than [alerts] fence_alert_after_seconds: the bot does not alert yet.
    assert world.look(positions=(PENDING,), fences=(fence,)) == (None, [])
    event, calls = world.look(float(after), positions=(PENDING,), fences=(fence,))
    assert event is Event.UPDATE
    assert calls[0][2]["apns-priority"] == "10"
    state = _aps(calls[0])["content-state"]
    assert (state["state"], state["reason_code"], state["alarm_symbol"]) == (
        "alarm", "unprotected", "ABCD")
    # An operator fence (unprotected-timeout) alarms at once.
    world.look(positions=(POSITION,))
    timeout = Fence("unprotected-timeout:t1", world.now.at, "no verified stop for 30 s; exiting",
                    "unprotected_exiting")
    event, calls = world.look(positions=(PENDING,), fences=(timeout,))
    assert _aps(calls[0])["content-state"]["reason_code"] == "unprotected_exiting"


def test_a_fill_and_a_close_with_a_position_left_are_updates(world):
    world.look(positions=(POSITION,))
    event, calls = world.look(positions=(POSITION, OTHER))
    assert event is Event.UPDATE
    shown = _aps(calls[0])["content-state"]["positions"]
    assert [(p["symbol"], p["stop"], p["last"]) for p in shown] == [
        ("ABCD", "11.90", "12.40"), ("EFGH", "7.5", None)]  # no broker row: null, not a guess
    event, _ = world.look(positions=(OTHER,), result_today_net_usd=Decimal("3.005"))
    assert event is Event.UPDATE


def test_flat_ends_at_priority_10_and_a_later_fill_starts_again(world):
    world.look(positions=(POSITION,))
    event, calls = world.look()
    assert event is Event.END
    aps = _aps(calls[0])
    assert [_token(c) for c in calls] == [UPDATE_TOKEN]
    assert calls[0][2]["apns-priority"] == "10"
    assert aps["event"] == "end"
    assert aps["content-state"]["state"] == "flat"
    assert aps["content-state"]["positions"] == []
    assert aps["dismissal-date"] == int(world.now.at.timestamp())  # linger 0: gone at once
    assert world.look() == (None, [])
    event, calls = world.look(positions=(POSITION,))
    assert (event, [_token(c) for c in calls]) == (Event.START, [START_TOKEN])


def test_end_lingers_for_the_configured_seconds(cfg, store, environ):  # noqa: F811
    linger = replace(cfg, live_activity=replace(cfg.live_activity, end_linger_seconds=900))
    world = World(linger, store, environ)
    world.look(positions=(POSITION,))
    _, calls = world.look()
    assert _aps(calls[0])["dismissal-date"] == int(world.now.at.timestamp()) + 900


def test_a_periodic_refresh_only_when_configured_and_due(cfg, store, environ):  # noqa: F811
    cfg = replace(cfg, live_activity=replace(cfg.live_activity, keepalive_seconds=0))
    world = World(cfg, store, environ)
    world.look(positions=(POSITION,))
    moved = account(world.now.at, positions=(contract.AccountPosition(
        "ABCD", Decimal("10"), Decimal("12.34"), Decimal("12.50"), None, Decimal("1.60")),))
    # Off (0): a price change alone is never pushed.
    assert world.look(3600, account_doc=replace(moved, read_at=world.now.at + timedelta(
        seconds=3600)), positions=(POSITION,)) == (None, [])
    refresh = replace(cfg, live_activity=replace(cfg.live_activity, pnl_refresh_seconds=60))
    world = World(refresh, store, environ)
    world.now.at = T0 + timedelta(days=1)
    world.look(positions=(POSITION,))
    late = world.now.at + timedelta(seconds=59)
    assert world.look(59, account_doc=replace(moved, read_at=late),
                      positions=(POSITION,)) == (None, [])
    late += timedelta(seconds=1)
    event, calls = world.look(1, account_doc=replace(moved, read_at=late), positions=(POSITION,))
    assert event is Event.UPDATE
    assert _aps(calls[0])["content-state"]["positions"][0]["last"] == "12.50"
    assert _aps(calls[0])["content-state"]["positions"][0]["unrealized_cents"] == 160


def test_every_start_and_update_carries_the_stale_date_and_end_none(world):
    live = world.cfg.live_activity
    _, calls = world.look(positions=(PENDING,))
    start = int(world.now.at.timestamp())
    assert _aps(calls[0])["stale-date"] == start + live.stale_after_seconds
    _, calls = world.look(positions=(POSITION,))
    assert _aps(calls[0])["stale-date"] == int(world.now.at.timestamp()) + live.stale_after_seconds
    _, calls = world.look()
    assert "stale-date" not in _aps(calls[0])  # the end


def test_a_calm_day_is_kept_alive_with_the_same_content_at_the_routine_priority(world):
    live = world.cfg.live_activity
    world.look(positions=(POSITION,))
    shown = json.loads((world.data / live.state_file).read_text())["content"]
    early = live.keepalive_seconds - int(world.cfg.api.poll_seconds)
    assert world.look(early - 1, positions=(POSITION,)) == (None, [])
    event, calls = world.look(1, positions=(POSITION,))  # one look early: sent by refresh_at
    assert event is Event.UPDATE
    aps = _aps(calls[0])
    assert calls[0][2]["apns-priority"] == ROUTINE
    now = int(world.now.at.timestamp())
    assert now <= shown["refresh_at"]  # the countdown never runs out before the push is sent
    # Nothing new: only the stale date and the push's own times move on.
    assert aps["content-state"] == {**shown, "pushed_at": now,
                                    "refresh_at": now + live.keepalive_seconds}
    kept = json.loads((world.data / live.state_file).read_text())["content"]
    assert kept["pushed_at"] == now  # GET /live-activity serves the keep-alive's times
    assert aps["stale-date"] == int(world.now.at.timestamp()) + live.stale_after_seconds
    assert world.look(positions=(POSITION,)) == (None, [])  # the next one a keep-alive later


def test_a_price_refresh_waits_the_least_gap_after_any_push(cfg, store, environ):  # noqa: F811
    live = replace(cfg.live_activity, keepalive_seconds=15, stale_after_seconds=120,
                   pnl_refresh_seconds=5)
    world = World(replace(cfg, live_activity=live), store, environ)
    world.look(positions=(POSITION,))
    _, calls = world.look(15, positions=(POSITION,))
    assert calls[0][2]["apns-priority"] == ROUTINE  # the keep-alive
    moved = account(world.now.at, positions=(contract.AccountPosition(
        "ABCD", Decimal("10"), Decimal("12.34"), Decimal("12.50"), None, Decimal("1.60")),))
    soon = replace(moved, read_at=world.now.at + timedelta(seconds=4))
    assert world.look(4, account_doc=soon, positions=(POSITION,)) == (None, [])
    later = replace(moved, read_at=world.now.at + timedelta(seconds=1))
    event, calls = world.look(1, account_doc=later, positions=(POSITION,))
    assert event is Event.UPDATE  # 5 s after the keep-alive, the least gap after any push
    assert _aps(calls[0])["content-state"]["positions"][0]["last"] == "12.50"


def test_a_keep_alive_is_journaled_only_when_its_outcome_changes(world):
    keep = world.cfg.live_activity.keepalive_seconds
    world.look(positions=(POSITION,))
    journaled = len(world.journal)
    world.look(keep, positions=(POSITION,))
    assert world.journal[-1]["keepalive"] is True and world.journal[-1]["sent"] == 1
    world.look(keep, positions=(POSITION,))
    assert len(world.journal) == journaled + 1  # sent again, same outcome: no new line
    world.store.remove("phone", PushTokenKind.ACTIVITY_UPDATE)
    world.look(keep, positions=(POSITION,))
    assert world.journal[-1]["sent"] == 0
    assert world.journal[-1]["failures"] == [live_activity.NO_UPDATE_TOKEN]
    world.look(keep, positions=(POSITION,))
    assert len(world.journal) == journaled + 2  # once per empty spell, not per keep-alive


def _kept(world) -> list[dict]:
    lines = [b for r, b in zip(world.records, world.journal, strict=True)
             if r == live_activity.KEPT_RECORD]
    assert lines == [line for line in world.journal if "hour" in line]  # under that name only
    return lines


def _counts(hour, **counts) -> dict:
    return {"hour": hour, **dict.fromkeys(live_activity.KEPT_KEYS, 0), **counts}


def test_keep_alives_are_counted_per_utc_hour_and_journaled_when_it_is_over(world):
    keep = world.cfg.live_activity.keepalive_seconds
    world.now.at = world.now.at.replace(minute=59, second=0, microsecond=0)
    hour = world.now.at.strftime("%Y-%m-%dT%H")
    world.look(positions=(POSITION,))  # the start
    world.look(keep, positions=(POSITION,))  # taken
    world.wire.answers[UPDATE_TOKEN] = (429, b'{"reason":"TooManyRequests"}')
    world.look(keep, positions=(POSITION,))  # throttled
    world.wire.answers[UPDATE_TOKEN] = (500, b'{"reason":"InternalServerError"}')
    world.look(keep, positions=(POSITION,))  # failed otherwise
    assert _kept(world) == []  # the hour is not over yet
    world.wire.answers.pop(UPDATE_TOKEN)
    world.now.at = world.now.at.replace(minute=59, second=59)
    world.look(keep, positions=(POSITION,))  # the next hour's first: the last one is journaled
    assert _kept(world) == [_counts(hour, device_taken=1, device_throttled=1, device_other=1)]


def test_an_end_journals_the_keep_alives_of_its_last_hour(world):
    keep = world.cfg.live_activity.keepalive_seconds
    world.now.at = world.now.at.replace(minute=0, second=0, microsecond=0)
    hour = world.now.at.strftime("%Y-%m-%dT%H")
    world.look(positions=(POSITION,))
    world.look(keep, positions=(POSITION,))
    event, _ = world.look()
    assert event is Event.END
    assert _kept(world) == [_counts(hour, device_taken=1)]


def test_a_clean_stop_end_journals_the_hour_being_counted(cfg, store, environ):  # noqa: F811
    world = _day_world(cfg, store, environ)
    keep = world.cfg.live_activity.keepalive_seconds
    world.now.at = world.now.at.replace(minute=0, second=0, microsecond=0)
    hour = world.now.at.strftime("%Y-%m-%dT%H")
    assert world.look()[0] is Event.START
    world.look(keep)
    # The bot writes `stopped` once and nothing more; the end comes once that status is old.
    contract.write_status(world.data / world.cfg.api.status_file,
                          status(world.now.at, bot_state=contract.BotState.STOPPED,
                                 freshness=Freshness(world.now.at, None,
                                                     contract.StreamHealth.FRESH),
                                 position=None, positions=(), entry_block=CALM, fences=()))
    _silence(world, world.cfg.runtime.watchdog_status_stale_seconds + 1)
    assert world.publisher.step() is Event.END  # `_ended`
    assert _kept(world) == [_counts(hour, device_taken=1)]


def test_a_channel_and_a_token_are_counted_apart(cfg, store, environ):  # noqa: F811
    world = ChannelWorld(cfg, store, environ)
    keep = world.cfg.live_activity.keepalive_seconds
    world.now.at = world.now.at.replace(minute=0, second=0, microsecond=0)
    hour = world.now.at.strftime("%Y-%m-%dT%H")
    world.look(positions=(PENDING,))  # the start opens the channel
    world.look(positions=(POSITION,))
    throttle = Throttling(taken=0)
    throttle.answers = {UPDATE_TOKEN: (410, b'{"reason":"Unregistered"}')}
    world.wire = throttle
    world.publisher = world.new_publisher()
    world.look(keep, positions=(POSITION,))
    event, _ = world.look(positions=())
    assert event is Event.END
    assert _kept(world) == [_counts(hour, channel_throttled=1, device_other=1)]


def test_no_keep_alive_means_no_stale_date(cfg, store, environ):  # noqa: F811
    off = replace(cfg, live_activity=replace(cfg.live_activity, keepalive_seconds=0))
    world = World(off, store, environ)
    _, calls = world.look(positions=(PENDING,))
    assert "stale-date" not in _aps(calls[0])
    assert world.look(3600, positions=(PENDING,)) == (None, [])


def test_a_stale_or_missing_status_pushes_nothing(world):
    world.look(positions=(POSITION,))
    (world.data / world.cfg.api.status_file).unlink()
    assert world.publisher.step() is None
    world.look(positions=())
    world.now.at += timedelta(seconds=float(world.cfg.api.status_stale_seconds) + 1)
    assert world.publisher.step() is None  # flat, but too old to end on


def _silence(world, seconds: float) -> None:
    """The bot writes nothing for `seconds`: the clock moves on, the files stay."""
    world.now.at += timedelta(seconds=seconds)


def test_a_silent_bot_alarms_once_after_the_watchdogs_measure_and_keeps_the_positions(world):
    world.look(positions=(POSITION,))
    last = int(world.now.at.timestamp())
    shown = json.loads((world.data / world.cfg.live_activity.state_file).read_text())["content"]
    silent_after = world.cfg.runtime.watchdog_status_stale_seconds
    _silence(world, silent_after)
    assert world.publisher.step() is None  # not yet longer than the watchdog's measure
    before = len(world.wire.calls)
    _silence(world, 1)
    assert world.publisher.step() is Event.UPDATE
    (call,) = world.wire.calls[before:]
    assert call[2]["apns-priority"] == "10"
    assert _token(call) == UPDATE_TOKEN
    state = _aps(call)["content-state"]
    assert (state["state"], state["reason_code"], state["alarm_symbol"], state["status_at"]) == (
        "alarm", live_activity.BOT_SILENT, None, last)
    assert state["positions"] == shown["positions"]
    assert state["day_pnl_cents"] == shown["day_pnl_cents"]
    # Once per silence, also across a restart, and never an end while silent.
    _silence(world, silent_after * 10)
    assert world.publisher.step() is None
    world.publisher = world.new_publisher()
    assert world.publisher.step() is None
    assert len(world.wire.calls) == before + 1


def test_a_silent_alarm_is_pushed_again_after_each_regular_open_or_close(world):
    # Monday 2026-11-16 (a full trading day in the calendar), 15:50 ET.
    world.now.at = datetime(2026, 11, 16, 20, 50, tzinfo=UTC)
    world.look(positions=(POSITION,))
    _silence(world, world.cfg.runtime.watchdog_status_stale_seconds + 1)
    assert world.publisher.step() is Event.UPDATE  # the silent alarm, still in the session
    alarm = _aps(world.wire.calls[-1])["content-state"]
    assert alarm["silent_stops"] == "broker"  # a verified broker stop, in the session
    before = len(world.wire.calls)
    world.now.at = datetime(2026, 11, 16, 20, 59, 59, tzinfo=UTC)
    assert world.publisher.step() is None  # 15:59:59 ET: still the same session
    world.now.at = datetime(2026, 11, 16, 21, 0, 1, tzinfo=UTC)
    assert world.publisher.step() is Event.UPDATE  # 16:00:01 ET: closed since the last push
    (call,) = world.wire.calls[before:]
    assert call[2]["apns-priority"] == "10"
    assert _token(call) == UPDATE_TOKEN
    # The same alarm, drawn again: the broker stop no longer acts after the close.
    assert _aps(call)["content-state"] == {**alarm, "silent_stops": "none",
                                           "pushed_at": _aps(call)["timestamp"]}
    assert alarm["refresh_at"] is None  # no keep-alive follows a silent alarm
    # Once per boundary, also across a restart: nothing more until the next open.
    _silence(world, 3600)
    assert world.publisher.step() is None
    world.publisher = world.new_publisher()
    assert world.publisher.step() is None
    world.now.at = datetime(2026, 11, 17, 14, 30, 1, tzinfo=UTC)  # 09:30:01 ET next day
    assert world.publisher.step() is Event.UPDATE
    assert len(world.wire.calls) == before + 2


def test_a_silent_alarm_is_not_pushed_again_over_a_weekend(world):
    # Friday 2026-11-20, 16:30 ET, then Saturday and Sunday: no session opens or closes.
    world.now.at = datetime(2026, 11, 20, 21, 30, tzinfo=UTC)
    world.look(positions=(POSITION,))
    _silence(world, world.cfg.runtime.watchdog_status_stale_seconds + 1)
    assert world.publisher.step() is Event.UPDATE
    before = len(world.wire.calls)
    for day in (21, 22):
        world.now.at = datetime(2026, 11, day, 15, 0, tzinfo=UTC)
        assert world.publisher.step() is None
    assert len(world.wire.calls) == before


def test_a_missing_status_file_counts_from_the_last_fresh_one(world):
    world.look(positions=(POSITION,))
    last = int(world.now.at.timestamp())
    (world.data / world.cfg.api.status_file).unlink()
    assert world.publisher.step() is None  # gone, but not silent for long yet
    _silence(world, world.cfg.runtime.watchdog_status_stale_seconds + 1)
    assert world.publisher.step() is Event.UPDATE
    assert _aps(world.wire.calls[-1])["content-state"]["status_at"] == last


def test_a_silent_alarm_with_no_update_token_is_not_marked_and_tried_again(world):
    world.look(positions=(POSITION,))
    world.store.remove("phone", PushTokenKind.ACTIVITY_UPDATE)
    before = len(world.wire.calls)
    _silence(world, world.cfg.runtime.watchdog_status_stale_seconds + 1)
    assert world.publisher.step() is None
    assert not world.publisher._sent.events.get(live_activity.SILENT)
    assert world.journal[-1] == {"event": "update", "state": "alarm", "sent": 0,
                                 "failures": [live_activity.NO_UPDATE_TOKEN]}
    journaled = len(world.journal)
    assert world.publisher.step() is None
    assert len(world.journal) == journaled  # once per empty spell, not per look
    world.store.register("phone", PushToken(PushTokenKind.ACTIVITY_UPDATE, UPDATE_TOKEN,
                                            "development", "bot.tickr.ios", IOS, AT))
    assert world.publisher.step() is Event.UPDATE
    (call,) = world.wire.calls[before:]
    assert _aps(call)["content-state"]["reason_code"] == live_activity.BOT_SILENT
    assert world.publisher.step() is None  # sent once it reached a device


def test_a_state_file_without_status_at_counts_from_the_last_push(world):
    world.look(positions=(POSITION,))
    path = world.data / world.cfg.live_activity.state_file
    raw = json.loads(path.read_text())
    del raw["content"]["status_at"]  # written before the key existed
    path.write_text(json.dumps(raw))
    (world.data / world.cfg.api.status_file).unlink()  # and no status reads after the start
    world.publisher = world.new_publisher()
    _silence(world, world.cfg.runtime.watchdog_status_stale_seconds)
    assert world.publisher.step() is None
    _silence(world, 1)
    assert world.publisher.step() is Event.UPDATE
    state = _aps(world.wire.calls[-1])["content-state"]
    assert (state["reason_code"], state["status_at"]) == (live_activity.BOT_SILENT, None)


def test_the_first_answer_after_a_silence_says_so_then_the_normal_content(world):
    world.look(positions=(POSITION,))
    silent_after = world.cfg.runtime.watchdog_status_stale_seconds
    _silence(world, silent_after + 1)
    world.publisher.step()
    event, calls = world.look(positions=(POSITION,))
    assert event is Event.UPDATE
    assert calls[0][2]["apns-priority"] == "10"  # it replaces an alarm
    state = _aps(calls[0])["content-state"]
    assert (state["state"], state["reason_code"]) == ("open", live_activity.BOT_ANSWERING)
    assert state["status_at"] == int(world.now.at.timestamp())
    assert world.look(positions=(POSITION,)) == (None, [])
    # Answering for the watchdog's measure again: back to the normal content.
    event, calls = world.look(float(silent_after), positions=(POSITION,))
    assert event is Event.UPDATE
    assert _aps(calls[0])["content-state"]["reason_code"] is None
    assert world.look(positions=(POSITION,)) == (None, [])


def test_a_change_after_a_silence_ends_the_answering_line_at_once(world):
    world.look(positions=(POSITION,))
    _silence(world, world.cfg.runtime.watchdog_status_stale_seconds + 1)
    world.publisher.step()
    world.look(positions=(POSITION,))
    event, calls = world.look(positions=(POSITION, OTHER))
    assert event is Event.UPDATE
    assert _aps(calls[0])["content-state"]["reason_code"] is None


def test_an_alarm_of_the_bot_wins_over_the_answering_line(world):
    world.look(positions=(POSITION,))
    _silence(world, world.cfg.runtime.watchdog_status_stale_seconds + 1)
    world.publisher.step()
    timeout = Fence("unprotected-timeout:t1", world.now.at, "no verified stop for 30 s; exiting",
                    "unprotected_exiting")
    event, calls = world.look(positions=(PENDING,), fences=(timeout,))
    state = _aps(calls[0])["content-state"]
    assert (state["state"], state["reason_code"]) == ("alarm", "unprotected_exiting")


def test_flat_after_a_silence_ends(world):
    world.look(positions=(POSITION,))
    _silence(world, world.cfg.runtime.watchdog_status_stale_seconds + 1)
    world.publisher.step()
    event, _ = world.look(positions=())
    assert event is Event.END


def test_no_activity_live_means_no_silent_alarm(world):
    world.look(positions=())
    _silence(world, world.cfg.runtime.watchdog_status_stale_seconds * 10)
    assert world.publisher.step() is None
    assert world.wire.calls == []


def test_a_restarted_publisher_neither_starts_again_nor_repeats(world):
    world.look(positions=(POSITION,))
    world.publisher = world.new_publisher()
    assert world.look(positions=(POSITION,)) == (None, [])
    event, _ = world.look()
    assert event is Event.END


def _register(world, kind, token, at) -> None:
    world.store.register("phone", PushToken(kind, token, "development", "bot.tickr.ios", IOS, at))


def _started(world, *positions):
    """A live activity started now, with its update token registered just after the start, as the
    app does: the tokens' times follow the test clock."""
    _register(world, PushTokenKind.ACTIVITY_START, START_TOKEN, world.now.at)
    _register(world, PushTokenKind.ACTIVITY_UPDATE, UPDATE_TOKEN, world.now.at)
    event, _ = world.look(positions=positions)
    assert event is Event.START
    _register(world, PushTokenKind.ACTIVITY_UPDATE, UPDATE_TOKEN, world.now.at)


def test_a_card_swiped_away_gets_one_start_again_on_its_start_token(world):
    """The app sends the push-to-start token a start went to again at a launch with no activity
    showing. Once it has stood `restart_after_seconds` with no update token after it, one start
    goes to that token only, at priority 10, and never again for that registration."""
    _started(world, POSITION)
    wait = world.cfg.live_activity.restart_after_seconds
    world.now.at += timedelta(minutes=5)
    _register(world, PushTokenKind.ACTIVITY_START, START_TOKEN, world.now.at)
    assert world.look(wait - 1, positions=(POSITION,))[0] is not Event.START  # not long enough
    event, calls = world.look(1, positions=(POSITION,))
    assert event is Event.START
    assert [_token(c) for c in calls] == [START_TOKEN]
    assert calls[0][2]["apns-priority"] == "10"
    assert _aps(calls[0])["event"] == "start"
    state = json.loads((world.data / world.cfg.live_activity.state_file).read_text())
    assert state["started_at"] == int(world.now.at.timestamp())
    # By hash, never the token, with the registration the start again went to.
    assert state["start_tokens"] == {short_hash(START_TOKEN): int(world.now.at.timestamp()) - wait}
    world.publisher = world.new_publisher()  # also across a restart of the watchdog
    for _ in range(3):
        assert world.look(wait, positions=(POSITION,))[0] is not Event.START


def test_the_new_start_token_ios_gives_after_a_start_starts_nothing(cfg, store, environ):  # noqa: F811
    """iOS gives a new push-to-start token after a start, which the app sends at once. A card
    on a broadcast channel has no update token to tell that it shows: the new token alone is no
    sign of a card swiped away, so nothing starts again, and the renewal keeps its time."""
    world = ChannelWorld(cfg, store, environ)
    _register(world, PushTokenKind.ACTIVITY_START, START_TOKEN, world.now.at)
    world.store.remove("phone", PushTokenKind.ACTIVITY_UPDATE)
    world.store.remove("local", PushTokenKind.ACTIVITY_UPDATE)
    assert world.look(positions=(PENDING,))[0] is Event.START
    started = json.loads((world.data / cfg.live_activity.state_file).read_text())["started_at"]
    _register(world, PushTokenKind.ACTIVITY_START, "a7" * 32, world.now.at + timedelta(seconds=4))
    for _ in range(3):
        event, _ = world.look(cfg.live_activity.restart_after_seconds, positions=(POSITION,))
        assert event is not Event.START
    assert json.loads((world.data / cfg.live_activity.state_file).read_text())["started_at"] == (
        started)


def test_a_card_swiped_after_ios_gave_a_new_start_token_is_started_again_on_it(cfg, store,
                                                                              environ):  # noqa: F811
    """A channel card: the new token iOS gives after the start is made known on its first
    registration and starts nothing; the app sending it again at a later launch with no card
    starts the activity on it."""
    world = ChannelWorld(cfg, store, environ)
    wait = cfg.live_activity.restart_after_seconds
    _register(world, PushTokenKind.ACTIVITY_START, START_TOKEN, world.now.at)
    world.store.remove("phone", PushTokenKind.ACTIVITY_UPDATE)
    world.store.remove("local", PushTokenKind.ACTIVITY_UPDATE)
    assert world.look(positions=(PENDING,))[0] is Event.START
    rotated = "a7" * 32
    _register(world, PushTokenKind.ACTIVITY_START, rotated, world.now.at + timedelta(seconds=4))
    assert world.look(wait + 4, positions=(PENDING,))[0] is not Event.START
    state = json.loads((world.data / cfg.live_activity.state_file).read_text())
    assert short_hash(rotated) in state["start_tokens"]
    world.publisher = world.new_publisher()  # known across a restart of the watchdog
    for _ in range(3):  # the registration it was learned by never starts it, also after that
        assert world.look(wait, positions=(PENDING,))[0] is not Event.START
    world.now.at += timedelta(hours=1)
    _register(world, PushTokenKind.ACTIVITY_START, rotated, world.now.at)  # swiped, launched
    event, calls = world.look(wait, positions=(PENDING,))
    assert event is Event.START
    assert [_token(c) for c in calls] == [rotated]


def test_a_start_again_keeps_the_other_devices_known_and_a_new_activity_has_its_own(world):
    """A start again on one device adds to the tokens known to the live activity; a new
    activity after an end knows only the tokens its own start went to."""
    second = "e5" * 32
    world.store.register("second", PushToken(PushTokenKind.ACTIVITY_START, second,
                                             "development", "bot.tickr.ios", IOS, world.now.at))
    _started(world, POSITION)
    path = world.data / world.cfg.live_activity.state_file
    both = {short_hash(START_TOKEN), short_hash(second)}
    assert set(json.loads(path.read_text())["start_tokens"]) == both
    wait = world.cfg.live_activity.restart_after_seconds
    world.now.at += timedelta(minutes=5)
    _register(world, PushTokenKind.ACTIVITY_START, START_TOKEN, world.now.at)
    event, calls = world.look(wait, positions=(POSITION,))
    assert event is Event.START and [_token(c) for c in calls] == [START_TOKEN]
    assert set(json.loads(path.read_text())["start_tokens"]) == both  # the second still known
    assert world.look(positions=())[0] is Event.END
    world.store.remove("second", PushTokenKind.ACTIVITY_START)
    rotated = "a7" * 32
    _register(world, PushTokenKind.ACTIVITY_START, rotated, world.now.at)
    assert world.look(positions=(POSITION,))[0] is Event.START  # a new activity
    assert set(json.loads(path.read_text())["start_tokens"]) == {short_hash(rotated)}


def test_a_token_learned_in_one_look_is_not_started_when_another_device_registers(world):
    """Two devices' new tokens are learned in different looks: the later one starts neither."""
    _started(world, POSITION)
    wait = world.cfg.live_activity.restart_after_seconds
    _register(world, PushTokenKind.ACTIVITY_START, "a7" * 32, world.now.at + timedelta(seconds=4))
    assert world.look(wait + 4, positions=(POSITION,))[0] is not Event.START
    world.store.register("second", PushToken(PushTokenKind.ACTIVITY_START, "e5" * 32,
                                             "development", "bot.tickr.ios", IOS, world.now.at))
    for _ in range(3):
        assert world.look(wait, positions=(POSITION,))[0] is not Event.START


def test_on_the_update_token_way_a_new_start_token_is_learned_before_its_update_token(world):
    """Channels off: the app sends iOS's new push-to-start token and then the card's update
    token. The new token is still learned, so the card swiped away comes back at the first
    launch that sends it again."""
    _started(world, POSITION)
    wait = world.cfg.live_activity.restart_after_seconds
    rotated = "a7" * 32
    _register(world, PushTokenKind.ACTIVITY_START, rotated, world.now.at + timedelta(seconds=2))
    world.look(3, positions=(POSITION,))
    _register(world, PushTokenKind.ACTIVITY_UPDATE, UPDATE_TOKEN, world.now.at)
    assert world.look(wait, positions=(POSITION,))[0] is not Event.START
    world.now.at += timedelta(hours=1)
    _register(world, PushTokenKind.ACTIVITY_START, rotated, world.now.at)  # swiped, launched
    event, calls = world.look(wait, positions=(POSITION,))
    assert event is Event.START and [_token(c) for c in calls] == [rotated]


def test_a_state_file_without_start_tokens_reads_as_none_known(world):
    """A state file written before the known tokens were kept: the activity is still live, and
    the token sent again is made known first, so the next such launch starts it again."""
    _started(world, POSITION)
    path = world.data / world.cfg.live_activity.state_file
    state = json.loads(path.read_text())
    del state["start_tokens"]
    path.write_text(json.dumps(state))
    world.publisher = world.new_publisher()
    assert world.publisher.live
    world.now.at += timedelta(minutes=5)
    _register(world, PushTokenKind.ACTIVITY_START, START_TOKEN, world.now.at)
    wait = world.cfg.live_activity.restart_after_seconds
    assert world.look(wait, positions=(POSITION,))[0] is not Event.START


def test_a_malformed_start_tokens_value_reads_as_an_unreadable_state_file(world):
    _started(world, POSITION)
    path = world.data / world.cfg.live_activity.state_file
    state = json.loads(path.read_text())
    state["start_tokens"] = {short_hash(START_TOKEN): "1"}
    path.write_text(json.dumps(state))
    world.publisher = world.new_publisher()
    assert not world.publisher.live
    assert world.journal[-1] == {"state_file": "unreadable (ValueError)"}


def test_an_app_that_registers_its_activitys_update_token_is_not_started_again(world):
    """A device that signs in again sends its push-to-start token and then its running activity's
    update token, seconds apart: the activity still shows, so no second start."""
    _started(world, POSITION)
    world.now.at += timedelta(minutes=5)
    _register(world, PushTokenKind.ACTIVITY_START, START_TOKEN, world.now.at)
    world.look(positions=(POSITION,))
    _register(world, PushTokenKind.ACTIVITY_UPDATE, "b8" * 32, world.now.at)
    for _ in range(3):
        event, _ = world.look(world.cfg.live_activity.restart_after_seconds, positions=(POSITION,))
        assert event is not Event.START


def test_a_push_to_start_waiting_for_its_update_token_is_not_started_again(world):
    """Right after a start the new activity's update token may take minutes to arrive: the start
    token is not newer than the start, so the wait goes on as before."""
    _register(world, PushTokenKind.ACTIVITY_START, START_TOKEN, world.now.at)
    world.store.remove("phone", PushTokenKind.ACTIVITY_UPDATE)
    world.store.remove("local", PushTokenKind.ACTIVITY_UPDATE)
    world.look(1, positions=(PENDING,))
    for _ in range(3):
        event, _ = world.look(world.cfg.live_activity.restart_after_seconds, positions=(POSITION,))
        assert event is not Event.START


@pytest.mark.parametrize("why", ["no start time", "off"])
def test_no_start_again_without_a_start_time_or_with_the_wait_at_0(cfg, store, environ, why):  # noqa: F811
    if why == "off":
        cfg = replace(cfg, live_activity=replace(cfg.live_activity, restart_after_seconds=0))
    world = World(cfg, store, environ)
    _started(world, POSITION)
    if why == "no start time":  # a state file written before the start time was kept
        path = world.data / cfg.live_activity.state_file
        state = json.loads(path.read_text())
        del state["started_at"]
        path.write_text(json.dumps(state))
        world.publisher = world.new_publisher()
    world.now.at += timedelta(minutes=5)
    _register(world, PushTokenKind.ACTIVITY_START, START_TOKEN, world.now.at)
    for _ in range(3):
        event, _ = world.look(world.cfg.live_activity.restart_after_seconds, positions=(POSITION,))
        assert event is not Event.START


def _restart_waiting(world) -> str:
    """A live activity shown on the phone and on a second iPhone, then the phone's push-to-start
    token sent again with no update token after it (the app launched with no activity showing);
    the token is returned."""
    _started(world, POSITION)
    world.store.register("second", PushToken(PushTokenKind.ACTIVITY_UPDATE, SECOND_UPDATE_TOKEN,
                                             "development", "bot.tickr.ios", IOS, world.now.at))
    world.now.at += timedelta(minutes=5)
    token = START_TOKEN  # the token the start went to, sent again
    _register(world, PushTokenKind.ACTIVITY_START, token, world.now.at)
    return token


def test_a_card_swiped_away_is_started_again_after_each_launch(world):
    """The app sends its push-to-start token again at each launch with no activity showing: each
    such registration gets one start."""
    token = _restart_waiting(world)
    wait = world.cfg.live_activity.restart_after_seconds
    assert world.look(wait, positions=(POSITION,))[0] is Event.START
    assert world.look(wait, positions=(POSITION,))[0] is not Event.START
    world.now.at += timedelta(minutes=5)
    _register(world, PushTokenKind.ACTIVITY_START, token, world.now.at)  # swiped away, launched
    event, calls = world.look(wait, positions=(POSITION,))
    assert event is Event.START
    assert [_token(c) for c in calls] == [token]


def test_an_update_due_goes_to_every_device_before_the_start_again(world):
    """A change in the look where a restart stands goes to the update tokens of the devices that
    still show the activity; the start follows on the next look."""
    token = _restart_waiting(world)
    wait = world.cfg.live_activity.restart_after_seconds
    event, calls = world.look(wait, positions=(POSITION, OTHER))
    assert event is Event.UPDATE
    assert sorted(_token(c) for c in calls) == sorted([UPDATE_TOKEN, SECOND_UPDATE_TOKEN])
    event, calls = world.look(1, positions=(POSITION, OTHER))
    assert event is Event.START
    assert [_token(c) for c in calls] == [token]


def test_the_bot_answering_again_goes_to_every_device_before_the_start_again(world):
    """A restart that stood out its wait while the bot was silent waits for the priority 10
    `bot_answering` update to the devices still showing the alarm."""
    token = _restart_waiting(world)
    _silence(world, world.cfg.runtime.watchdog_status_stale_seconds + 1)
    assert world.publisher.step() is Event.UPDATE  # the silent alarm
    event, calls = world.look(1, positions=(POSITION,))
    assert event is Event.UPDATE
    assert sorted(_token(c) for c in calls) == sorted([UPDATE_TOKEN, SECOND_UPDATE_TOKEN])
    assert _aps(calls[0])["content-state"]["reason_code"] == live_activity.BOT_ANSWERING
    assert world.look(1, positions=(POSITION,)) == (None, [])  # the answering window: no start
    event, calls = world.look(world.cfg.runtime.watchdog_status_stale_seconds,
                              positions=(POSITION,))
    assert event is Event.UPDATE  # the update that clears the reason, to every device
    assert sorted(_token(c) for c in calls) == sorted([UPDATE_TOKEN, SECOND_UPDATE_TOKEN])
    assert _aps(calls[0])["content-state"]["reason_code"] is None
    event, calls = world.look(1, positions=(POSITION,))
    assert event is Event.START
    assert [_token(c) for c in calls] == [token]


def test_no_start_again_while_the_device_list_cannot_be_read(world):
    """While the device list is unreadable nothing is started (`devices` would push to the local
    app's tokens alone, and an update token left out is never taken as none), and the
    registration is not marked checked: once the list reads again, the start goes out."""
    token = _restart_waiting(world)
    unreadable = world.data / "devices-unreadable.json"
    unreadable.write_text("not json", "ascii")
    world.store.devices_path = unreadable
    wait = world.cfg.live_activity.restart_after_seconds
    for _ in range(3):
        assert world.look(wait, positions=(POSITION,))[0] is not Event.START
    world.store.devices_path = None
    event, calls = world.look(1, positions=(POSITION,))
    assert event is Event.START
    assert [_token(c) for c in calls] == [token]


def test_the_device_list_is_read_only_for_a_start_token_not_yet_checked(
        cfg, store, environ, monkeypatch):  # noqa: F811
    """Between pushes only the stored tokens are read, quietly; the device list only for a new
    start registration, once for one that is no recipient. No keep-alive here, which reads its
    recipients as every push does."""
    world = World(replace(cfg, live_activity=replace(cfg.live_activity, keepalive_seconds=0)),
                  store, environ)
    _started(world, POSITION)
    client = world.publisher._client
    held = client.held
    reads: list[int] = []
    not_current = START_TOKEN  # the started token, sent again

    def counted(tokens):
        reads.append(len(tokens))
        return [t for t in held(tokens) if t.token != not_current]

    monkeypatch.setattr(client, "held", counted)
    monkeypatch.setattr(client, "devices", lambda kind: pytest.fail("devices read"))
    wait = world.cfg.live_activity.restart_after_seconds
    for _ in range(3):
        world.look(wait, positions=(POSITION,))
    assert reads == []
    _register(world, PushTokenKind.ACTIVITY_START, not_current, world.now.at)
    for _ in range(3):
        assert world.look(wait, positions=(POSITION,))[0] is not Event.START
    assert len(reads) == 1


def test_a_restart_goes_only_to_a_current_unexpired_sign_in(cfg, store, environ, monkeypatch):  # noqa: F811
    """With a real device list: of three start registrations that stood out the wait, only the
    one whose name its device still holds gets the start; one whose name another sign-in now
    holds, and one whose sign-in expired, get none. The list is read once for them."""
    held, taken = "1" * 32, "2" * 32
    devices = cfg.root / cfg.run.data_dir / "devices-list.json"
    devices.parent.mkdir(parents=True, exist_ok=True)
    devices.write_text(json.dumps({"devices": [
        {"name": "phone", "session": None},
        {"name": "other", "session": {"family": taken}},
        {"name": "late", "session": {"family": held}}]}), "ascii")
    store.devices_path = devices
    world = World(replace(cfg, live_activity=replace(cfg.live_activity, keepalive_seconds=0)),
                  store, environ)
    token = _restart_waiting(world)
    other, late = "b1" * 32, "b2" * 32
    store.register("other", PushToken(PushTokenKind.ACTIVITY_START, other, "development",
                                      "bot.tickr.ios", IOS, world.now.at, family=held))
    store.register("late", PushToken(PushTokenKind.ACTIVITY_START, late, "development",
                                     "bot.tickr.ios", IOS, world.now.at,
                                     expires_at=datetime(2000, 1, 1, tzinfo=UTC), family=held))
    # Both known to the live activity, so only the device list keeps them from the start again.
    path = world.data / cfg.live_activity.state_file
    state = json.loads(path.read_text())
    state["start_tokens"] = {**state["start_tokens"], short_hash(other): state["started_at"],
                             short_hash(late): state["started_at"]}
    path.write_text(json.dumps(state))
    world.publisher = world.new_publisher()
    holders = store.holders
    reads: list[int] = []

    def counted():
        reads.append(1)
        return holders()

    monkeypatch.setattr(store, "holders", counted)
    wait = world.cfg.live_activity.restart_after_seconds
    event, calls = world.look(wait, positions=(POSITION,))
    assert event is Event.START
    assert [_token(c) for c in calls] == [token]
    for _ in range(2):
        assert world.look(wait, positions=(POSITION,))[0] is not Event.START
    assert len(reads) == 1


def test_the_quiet_reads_refuse_while_apns_is_not_set_up(cfg, store):
    client = ApnsClient(cfg.alerts, store, {}, Wire(), Clock())
    with pytest.raises(NotifyError, match="apns-missing"):
        client.held(store.read())


def test_what_the_publisher_writes_reads_back_as_the_content_it_pushed(world):
    """GET /live-activity reads the publisher's own state file (`contract.read_live_activity`):
    after a start and after the silent alarm, whose content is built as a plain mapping, it
    reads back as the content-state just pushed."""
    path = world.data / world.cfg.live_activity.state_file
    _, calls = world.look(positions=(POSITION, OTHER))
    read = contract.read_live_activity(path)
    assert read.active and read.content is not None
    assert read.content.jsonable() == _aps(calls[-1])["content-state"]
    _silence(world, world.cfg.runtime.watchdog_status_stale_seconds + 1)
    before = len(world.wire.calls)
    assert world.publisher.step() is Event.UPDATE
    read = contract.read_live_activity(path)
    assert read.content is not None
    assert read.content.jsonable() == _aps(world.wire.calls[before])["content-state"]
    assert read.content.reason_code == live_activity.BOT_SILENT


def test_a_negative_restart_wait_is_refused(tmp_path):
    text = re.sub(r"(?m)^restart_after_seconds = \d+$", "restart_after_seconds = -1",
                  BOT.read_text("utf-8"), count=1)
    with pytest.raises(config_module.ConfigError, match="restart_after_seconds must be 0"):
        config_module.load(_copy(tmp_path, text))


def test_a_gone_token_is_dropped_and_never_retried(cfg, store, environ):  # noqa: F811
    wire = Wire({UPDATE_TOKEN: (410, b'{"reason":"Unregistered"}')})
    world = World(cfg, store, environ, wire)
    world.look(positions=(POSITION,))
    _, calls = world.look(positions=(POSITION, OTHER))
    assert [_token(c) for c in calls] == [UPDATE_TOKEN]  # one attempt
    assert "HTTP 410 Unregistered (token removed)" in world.journal[-1]["failures"][0]
    assert UPDATE_TOKEN not in {t.token for t in store.read().values()}
    # The gone token is never tried again: with no update token left, nothing is pushed.
    assert world.look(positions=(POSITION, OTHER)) == (None, [])
    assert world.journal[-1]["failures"] == [live_activity.NO_UPDATE_TOKEN]


def test_an_update_refused_for_another_reason_is_never_pushed_again(cfg, store, environ):  # noqa: F811
    """A failure that keeps the token (an outage, 429, a bad key) is no gone activity: the update
    stays marked sent, so no later look repeats it."""
    wire = Wire({UPDATE_TOKEN: (429, b'{"reason":"TooManyRequests"}')})
    world = World(cfg, store, environ, wire)
    world.look(positions=(POSITION,))
    _, calls = world.look(positions=(POSITION, OTHER))
    assert [_token(c) for c in calls] == [UPDATE_TOKEN]
    assert UPDATE_TOKEN in {t.token for t in store.read().values()}
    assert world.look(positions=(POSITION, OTHER)) == (None, [])
    assert world.look(positions=(POSITION, OTHER)) == (None, [])


def test_an_update_no_device_took_waits_for_the_new_activitys_token(cfg, store, environ):  # noqa: F811
    """A push-to-start made a new activity: the old update token answers 410 and the new one is
    not registered yet. The change (here the pause cleared) is not marked sent, so the first look
    after the app registers the new token pushes it, at priority 10, since the phone still shows
    the start's pause."""
    wire = Wire({UPDATE_TOKEN: (410, b'{"reason":"Unregistered"}')})
    world = World(cfg, store, environ, wire)
    block = EntryBlock("entry_stop", "Entries stopped by the operator.")
    event, calls = world.look(positions=(PENDING,), entry_block=block)
    assert (event, _aps(calls[0])["content-state"]["state"]) == (Event.START, "paused")
    _, calls = world.look(positions=(POSITION,))  # the old activity's token: 410, dropped
    assert [_token(c) for c in calls] == [UPDATE_TOKEN]
    assert world.look(positions=(POSITION,)) == (None, [])  # no token yet: nothing marked sent
    assert world.look(positions=(POSITION,)) == (None, [])
    journaled = [r for r in world.journal if r.get("failures") == [live_activity.NO_UPDATE_TOKEN]]
    assert len(journaled) == 1  # once per wait, not per look
    new_token = "f6" * 32
    store.register("phone", PushToken(PushTokenKind.ACTIVITY_UPDATE, new_token, "development",
                                      "bot.tickr.ios", IOS, AT))
    event, calls = world.look(positions=(POSITION,))
    assert event is Event.UPDATE and [_token(c) for c in calls] == [new_token]
    assert _aps(calls[0])["content-state"]["state"] == "open"
    assert calls[0][2]["apns-priority"] == "10"
    assert world.look(positions=(POSITION,)) == (None, [])  # delivered: nothing more to push


def test_a_signed_out_devices_activity_tokens_are_never_pushed_and_are_dropped(
        cfg, store, environ):  # noqa: F811
    """A signed-in device that stopped refreshing: its Live Activity tokens are no recipients
    either, from the same `ApnsClient.devices` the alert push reads."""
    ended = datetime.fromtimestamp(Clock().now, UTC)
    for kind, token in ((PushTokenKind.ACTIVITY_START, "c7" * 32),
                        (PushTokenKind.ACTIVITY_UPDATE, "d8" * 32)):
        store.register("tablet", PushToken(kind, token, "development", "bot.tickr.ios", IOS,
                                           AT, ended))
    world = World(cfg, store, environ)
    _, calls = world.look(positions=(PENDING,))
    assert [_token(c) for c in calls] == [START_TOKEN]
    _, calls = world.look(positions=(POSITION,))
    assert [_token(c) for c in calls] == [UPDATE_TOKEN]
    assert "tablet" not in {device for device, _ in store.read()}
    assert world.journal[-1]["failures"] == []


def test_a_start_with_no_start_token_is_not_sent_journaled_once_and_tried_again(world):
    world.store.remove("phone", PushTokenKind.ACTIVITY_START)
    assert world.look(positions=(PENDING,)) == (None, [])
    assert not world.publisher._sent  # never marked live: a later start is not lost
    assert not (world.data / world.cfg.live_activity.state_file).exists()
    assert world.journal == [{"event": "start", "state": "open", "sent": 0,
                              "failures": [live_activity.NO_START_TOKEN]}]
    assert world.look(positions=(PENDING,)) == (None, [])
    assert len(world.journal) == 1  # once per empty spell, not per look
    world.store.register("phone", PushToken(PushTokenKind.ACTIVITY_START, START_TOKEN,
                                            "development", "bot.tickr.ios", IOS, AT))
    event, calls = world.look(positions=(PENDING,))
    assert event is Event.START
    assert [_token(c) for c in calls] == [START_TOKEN]
    assert world.look(positions=(OTHER,))[0] is Event.UPDATE  # live from here on


def test_a_start_token_of_another_app_only_is_no_start_token(cfg, store, environ):  # noqa: F811
    store.remove("phone", PushTokenKind.ACTIVITY_START)
    store.register("mac", PushToken(PushTokenKind.ACTIVITY_START, START_TOKEN, "development",
                                    "bot.tickr.mac", MACOS, AT))
    world = World(cfg, store, environ)
    assert world.look(positions=(PENDING,)) == (None, [])
    assert world.journal[-1]["failures"] == [live_activity.NO_START_TOKEN]


def test_the_content_state_has_exactly_the_agreed_fields():
    content = live_activity.ContentState(ActivityState.OPEN, 0, (), None, None, None)
    assert set(content.jsonable()) == {"state", "day_pnl_cents", "positions",
                                       "stops_confirmed_at", "reason_code", "alarm_symbol",
                                       "status_at", "silent_stops", "pushed_at", "refresh_at"}
    position = live_activity.ActivityPosition("A", Decimal("1E+1"), None, None, None)
    assert contract.to_jsonable(position)["last"] == "10"  # a decimal string, never a float


def test_cents_round_half_even():
    assert [live_activity.cents(Decimal(v)) for v in ("1.005", "1.015", "-1.67")] == [
        100, 102, -167]


# ---------------------------------------------------------------- config and isolation


def test_shipped_on_with_the_refresh_within_the_keepalive():
    live = config_module.load(BOT).live_activity
    assert (live.enabled, live.end_linger_seconds) == (True, 0)
    assert 0 < live.pnl_refresh_seconds < live.keepalive_seconds < live.stale_after_seconds


def _copy(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config" / "bot.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, "utf-8")
    return path


@pytest.mark.parametrize(("extra", "match"), [
    ([(r'(?m)^apns_key_id_variable = "\S+"', 'apns_key_id_variable = ""'),
      (r'(?m)^apns_team_id_variable = "\S+"', 'apns_team_id_variable = ""'),
      (r'(?m)^apns_key_variable = "\S+"', 'apns_key_variable = ""')],
     "enabled needs APNs"),
    ([(r'(?m)^app_bundle_id = "\S+"', 'app_bundle_id = "bot.tickr.widget"')],
     "app_bundle_id must be one of"),
])
def test_enabled_is_refused_without_apns_for_its_app(tmp_path, extra, match):
    text = re.sub(r"(?m)^enabled = false$", "enabled = true",
                  BOT.read_text("utf-8").split("[live_activity]", 1)[1], count=1)
    text = BOT.read_text("utf-8").split("[live_activity]", 1)[0] + "[live_activity]" + text
    assert config_module.load(_copy(tmp_path / "on", text)).live_activity.enabled
    for pattern, value in extra:
        text = re.sub(pattern, value, text, count=1)
    with pytest.raises(config_module.ConfigError, match=match):
        config_module.load(_copy(tmp_path, text))


def test_only_the_watchdog_and_the_test_commands_import_the_publisher():
    importers = []
    for path in (ROOT / "src" / "tickr").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            names = ([a.name for a in node.names] if isinstance(node, ast.Import) else
                     [f"{node.module}.{a.name}" for a in node.names]
                     if isinstance(node, ast.ImportFrom) and node.module else [])
            if any("live_activity" in name for name in names):
                importers.append(path.relative_to(ROOT / "src" / "tickr").as_posix())
    # The off-server alarm's writer reads the silent alarm's codes; the watchdog alone loads it.
    assert sorted(set(importers)) == ["runtime/__main__.py", "runtime/offsite.py"]
    source = (ROOT / "src" / "tickr" / "runtime" / "__main__.py").read_text("utf-8")
    functions = {n.name: n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.FunctionDef)}
    importing = {name for name, node in functions.items()
                 if any(isinstance(i, ast.ImportFrom) and any("live_activity" in a.name
                                                              for a in i.names)
                        for i in ast.walk(node))}
    assert importing == {"_push_threads", "_live_activity_test",
                         "_live_activity_channel_probe"}  # imported inside these only


def test_the_bot_never_loads_the_publisher():
    code = ("import sys, tickr.engine.core, tickr.runtime.service, tickr.runtime.__main__; "
            "print('tickr.runtime.live_activity' in sys.modules)")
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                            check=True, cwd=ROOT)
    assert json.loads(result.stdout.strip().lower()) is False


# ---------------------------------------------------------------- the test activity


def _test_run(world):
    client = ApnsClient(world.cfg.alerts, world.store, world.environ, world.wire, Clock())
    waited: list[float] = []
    ok = live_activity.test_activity(world.cfg, client, world.now, waited.append,
                                     lambda record, body: world.journal.append(body))
    return ok, waited


def test_the_test_activity_starts_updates_and_ends_without_the_state_file(world):
    ok, waited = _test_run(world)
    live = world.cfg.live_activity
    assert ok and waited == [float(live.test_seconds)] * (live.test_updates + 1)
    start, *updates, end = world.wire.calls
    assert len(updates) == live.test_updates
    for n, update in enumerate(updates, start=1):
        assert _token(update) == UPDATE_TOKEN and _aps(update)["event"] == "update"
        assert _aps(update)["content-state"]["day_pnl_cents"] == n
        assert update[2]["apns-priority"] == "5" and "alert" not in _aps(update)
    now = int(world.now().timestamp())
    update_lines = [{"event": "update", "sent": 1, "failures": [], "update": n, "sent_at": now}
                    for n in range(1, live.test_updates + 1)]
    assert _token(start) == START_TOKEN and _aps(start)["event"] == "start"
    assert _aps(start)["content-state"]["state"] == "open"
    assert _aps(start)["content-state"]["positions"] == []
    assert _aps(start)["alert"] == {"title": {"loc-key": live.start_alert_title},
                                    "body": {"loc-key": live.start_alert_body}}
    assert "alert" not in _aps(end)
    assert _token(end) == UPDATE_TOKEN and _aps(end)["event"] == "end"
    assert _aps(end)["content-state"]["state"] == "flat"
    assert start[2]["apns-priority"] == end[2]["apns-priority"] == "10"
    assert world.journal == [{"event": "start", "sent": 1, "failures": []}, *update_lines,
                             {"event": "end", "sent": 1, "failures": []}]
    assert not (world.data / world.cfg.live_activity.state_file).exists()


def test_the_test_activity_refuses_while_a_real_activity_is_live(world):
    assert world.look(positions=(PENDING,))[0] is Event.START
    sent = len(world.wire.calls)
    ok, waited = _test_run(world)
    assert not ok and waited == [] and len(world.wire.calls) == sent
    assert world.journal[-1]["failures"] == [live_activity.ACTIVE_REFUSED]


def test_the_test_activity_without_a_start_token_sends_nothing_and_fails(world):
    world.store.remove("phone", PushTokenKind.ACTIVITY_START)
    ok, waited = _test_run(world)
    assert not ok and waited == [] and world.wire.calls == []
    assert world.journal == [{"event": "start", "sent": 0,
                              "failures": [live_activity.NO_START_TOKEN]}]


# ---------------------------------------------------------------- live bids, as the apps value them


def _quotes(world, bid: str, *, delivered_ago: float = 1, connected_after: bool = False):
    at = world.now.at
    quote = contract.LiveQuote("ABCD", Decimal(bid), Decimal(bid) + Decimal("0.01"),
                               at, at)
    connected = at + timedelta(seconds=1) if connected_after else at - timedelta(minutes=5)
    contract.write_quotes(world.data / world.cfg.api.quotes_file, contract.QuotesV1(
        at, (quote,), stream_received_at=at - timedelta(seconds=delivered_ago),
        stream_connected_at=connected))


def _row(call) -> dict:
    return _aps(call)["content-state"]["positions"][0]


def test_a_live_bid_prices_the_position_as_the_apps_do(world):
    world.now.at += timedelta(seconds=1)
    _quotes(world, "12.10")
    event, calls = world.look(after=0, positions=(POSITION,))
    assert event is Event.START
    # (12.10 - 12.34) x 10, not the broker's +$0.60 at its last price 12.40.
    assert _row(calls[0])["last"] == "12.10" and _row(calls[0])["unrealized_cents"] == -240


def test_without_a_live_bid_the_broker_row_stands(world):
    event, calls = world.look(positions=(POSITION,))
    assert event is Event.START
    assert _row(calls[0])["last"] == "12.40" and _row(calls[0])["unrealized_cents"] == 60


@pytest.mark.parametrize("why", ["stream_quiet", "before_reconnect"])
def test_a_bid_the_apps_would_not_show_live_is_not_used(world, why):
    world.now.at += timedelta(seconds=1)
    max_age = float(world.cfg.api.live_quote_max_age_seconds)
    _quotes(world, "12.10", delivered_ago=max_age + 1 if why == "stream_quiet" else 1,
            connected_after=why == "before_reconnect")
    event, calls = world.look(after=0, positions=(POSITION,))
    assert _row(calls[0])["unrealized_cents"] == 60


def test_the_refresh_pushes_the_moved_bid(cfg, store, environ):  # noqa: F811
    shipped = config_module.load(BOT).live_activity.pnl_refresh_seconds
    world = World(replace(cfg, live_activity=replace(
        cfg.live_activity, pnl_refresh_seconds=shipped)), store, environ)
    world.now.at += timedelta(seconds=1)
    _quotes(world, "12.10")
    assert world.look(after=0, positions=(POSITION,))[0] is Event.START
    refresh = world.cfg.live_activity.pnl_refresh_seconds
    world.now.at += timedelta(seconds=refresh)
    _quotes(world, "12.50")
    event, calls = world.look(after=0, positions=(POSITION,))
    assert event is Event.UPDATE and calls[0][2]["apns-priority"] == ROUTINE
    assert _row(calls[0])["unrealized_cents"] == 160


def test_the_day_counts_open_positions_at_their_row_price(world):
    world.now.at += timedelta(seconds=1)
    _quotes(world, "12.10")
    _, calls = world.look(after=0, positions=(POSITION,), result_today_net_usd=Decimal("5"))
    # $5 closed + (12.10 - 12.34) x 10 open.
    assert _aps(calls[0])["content-state"]["day_pnl_cents"] == 260


def test_the_day_is_the_closed_trades_while_an_open_position_has_no_price(world):
    unread = account(world.now.at, positions=())
    _, calls = world.look(positions=(POSITION,), account_doc=unread,
                          result_today_net_usd=Decimal("5"))
    content = _aps(calls[0])["content-state"]
    assert content["positions"][0]["unrealized_cents"] is None
    assert content["day_pnl_cents"] == 500


def test_a_price_move_alone_waits_for_the_refresh(world):
    world.now.at += timedelta(seconds=1)
    _quotes(world, "12.10")
    assert world.look(after=0, positions=(POSITION,))[0] is Event.START
    world.now.at += timedelta(seconds=1)
    _quotes(world, "12.50")
    # The day moved with the price, but with the refresh off nothing is pushed for it.
    assert world.look(after=0, positions=(POSITION,)) == (None, [])


# ---------------------------------------------------------------- the day's card


def _day_world(cfg, store, environ, renew=0):  # noqa: F811
    day = replace(cfg, live_activity=replace(cfg.live_activity, all_day=True,
                                             renew_after_seconds=renew))
    return World(day, store, environ)


def test_the_day_card_starts_flat_in_the_bot_day_and_ends_at_its_close(cfg, store,
                                                                       environ):  # noqa: F811
    world = _day_world(cfg, store, environ)  # T0: 10:00 ET on a full trading day
    event, calls = world.look()
    assert (event, [_token(c) for c in calls]) == (Event.START, [START_TOKEN])
    assert _aps(calls[0])["content-state"]["state"] == "flat"
    # A close with the day on keeps the card: an update, never an end.
    world.look(positions=(POSITION,))
    event, _ = world.look()
    assert event is Event.UPDATE
    # 20:00 ET, the extended close: flat ends the card, gone at once.
    world.now.at = datetime(2026, 11, 17, 0, 59, 59, tzinfo=UTC)
    event, calls = world.look()
    assert event is Event.END
    assert _aps(calls[0])["dismissal-date"] == int(world.now.at.timestamp())
    assert world.look(3600) == (None, [])


def test_a_position_open_after_the_close_keeps_the_card(cfg, store, environ):  # noqa: F811
    world = _day_world(cfg, store, environ)
    world.now.at = datetime(2026, 11, 17, 1, 30, tzinfo=UTC)  # 20:30 ET
    assert world.look() == (None, [])
    assert world.look(positions=(POSITION,))[0] is Event.START
    assert world.look(positions=(POSITION,)) == (None, [])
    assert world.look()[0] is Event.END


@pytest.mark.parametrize("at", [
    datetime(2026, 11, 16, 8, 59, tzinfo=UTC),   # 03:59 ET, before the pre-market open
    datetime(2026, 11, 21, 15, 0, tzinfo=UTC),   # a Saturday
    datetime(2026, 11, 26, 15, 0, tzinfo=UTC),   # Thanksgiving, a closure
    datetime(2026, 11, 27, 15, 0, tzinfo=UTC),   # a half day: the bot does not trade
    datetime(2040, 1, 3, 15, 0, tzinfo=UTC),     # past the calendar: never a guess
])
def test_no_flat_card_outside_the_bot_day(cfg, store, environ, at):  # noqa: F811
    world = _day_world(cfg, store, environ)
    world.now.at = at
    assert world.look() == (None, [])


def test_the_card_is_renewed_before_the_eight_hour_limit(cfg, store, environ):  # noqa: F811
    renew = 27000
    world = _day_world(cfg, store, environ, renew=renew)
    world.now.at = datetime(2026, 11, 16, 9, 0, tzinfo=UTC)  # 04:00 ET
    assert world.look(positions=(POSITION,))[0] is Event.START
    started = world.now.at
    assert world.look(renew - 2, positions=(POSITION,))[0] is not Event.END
    event, calls = world.look(1, positions=(POSITION,))
    assert world.now.at - started == timedelta(seconds=renew - 1)
    assert event is not Event.END
    event, calls = world.look(1, positions=(POSITION,))
    assert event is Event.END
    assert _aps(calls[0])["dismissal-date"] == int(world.now.at.timestamp())
    event, calls = world.look(positions=(POSITION,))
    assert (event, [_token(c) for c in calls]) == (Event.START, [START_TOKEN])
    assert _aps(calls[0])["content-state"]["positions"]


def test_an_ended_cards_update_token_takes_no_push_after_the_end(cfg, store, environ):  # noqa: F811
    """A renewal ends the card and starts a new one seconds later; the new activity's update token
    reaches the bot only when the app registers it. Meanwhile no update goes to the ended card's
    token (it is dropped from the store with the end), so no update can win over the end on the
    phone; the change waits and goes to the new token once registered."""
    renew = 27000
    world = _day_world(cfg, store, environ, renew=renew)
    world.now.at = datetime(2026, 11, 16, 9, 0, tzinfo=UTC)  # 04:00 ET
    assert world.look(positions=(POSITION,))[0] is Event.START
    event, calls = world.look(renew, positions=(POSITION,))
    assert (event, [_token(c) for c in calls]) == (Event.END, [UPDATE_TOKEN])
    held = {t.token for t in world.store.read().values()}
    assert UPDATE_TOKEN not in held and START_TOKEN in held
    assert world.look(positions=(POSITION,))[0] is Event.START
    for _ in range(3):  # a change, and the keep-alive's time: nothing reaches the old token
        _, calls = world.look(world.cfg.live_activity.keepalive_seconds, positions=(POSITION, ),
                              result_today_net_usd=Decimal(len(world.wire.calls)))
        assert UPDATE_TOKEN not in [_token(c) for c in calls]
    new_update = "c9" * 32
    _register(world, PushTokenKind.ACTIVITY_UPDATE, new_update, world.now.at)
    event, calls = world.look(positions=(POSITION,), result_today_net_usd=Decimal("99"))
    assert (event, [_token(c) for c in calls]) == (Event.UPDATE, [new_update])


def test_an_end_still_goes_once_when_the_store_cannot_drop_its_token(cfg, store, environ,  # noqa: F811
                                                                    monkeypatch):
    """A token store that cannot be written at an end: the end is pushed once and marked sent,
    and the journal names the failure by device hash and exception type only."""
    world = _day_world(cfg, store, environ, renew=27000)
    world.now.at = datetime(2026, 11, 16, 9, 0, tzinfo=UTC)  # 04:00 ET
    assert world.look(positions=(POSITION,))[0] is Event.START

    def refuse(_token):
        raise OSError("read-only")

    monkeypatch.setattr(world.store, "remove_token", refuse)
    event, calls = world.look(27000, positions=(POSITION,))
    assert (event, [_token(c) for c in calls]) == (Event.END, [UPDATE_TOKEN])
    line = world.journal[-1]
    assert line["event"] == "end" and line["sent"] == 1
    unwritable = f"device {short_hash(UPDATE_TOKEN)}: apns-store-unwritable: OSError"
    assert line["failures"] == [unwritable]
    assert UPDATE_TOKEN not in json.dumps(world.journal)
    state = json.loads((world.data / world.cfg.live_activity.state_file).read_text())
    assert state["active"] is False


def test_renewal_off_never_ends_a_live_card(cfg, store, environ):  # noqa: F811
    world = _day_world(cfg, store, environ, renew=0)
    world.look(positions=(POSITION,))
    assert world.look(40000, positions=(POSITION,))[0] is not Event.END


def test_a_half_day_card_only_with_half_days_enabled(cfg, store, environ):  # noqa: F811
    half = replace(cfg, session=replace(cfg.session, half_days_enabled=True))
    world = _day_world(half, store, environ)
    world.now.at = datetime(2026, 11, 27, 15, 0, tzinfo=UTC)  # a half day, the bot runs
    assert world.look()[0] is Event.START
    world.now.at = datetime(2026, 11, 27, 22, 0, tzinfo=UTC)  # 17:00 ET, its extended close
    assert world.look()[0] is Event.END


def test_a_flat_bot_that_stops_cleanly_ends_the_card(cfg, store, environ):  # noqa: F811
    world = _day_world(cfg, store, environ)
    assert world.look()[0] is Event.START
    event, calls = world.look(bot_state=contract.BotState.STOPPED)
    assert event is Event.END
    assert _aps(calls[0])["dismissal-date"] == int(world.now.at.timestamp())
    # Never the silent alarm afterwards, while the stopped bot writes nothing.
    _silence(world, 3600)
    assert world.publisher.step() is None


def test_a_flat_card_whose_bot_stopped_ends_once_its_status_is_old(cfg, store,
                                                                   environ):  # noqa: F811
    world = _day_world(cfg, store, environ)
    world.look()
    # The bot writes `stopped` once and nothing more; the publisher first sees it stale.
    contract.write_status(world.data / world.cfg.api.status_file,
                          status(world.now.at, bot_state=contract.BotState.STOPPED,
                                 freshness=Freshness(world.now.at, None,
                                                     contract.StreamHealth.FRESH),
                                 position=None, positions=(), entry_block=CALM, fences=()))
    before = len(world.wire.calls)
    _silence(world, world.cfg.runtime.watchdog_status_stale_seconds + 1)
    assert world.publisher.step() is Event.END
    (call,) = world.wire.calls[before:]
    assert _aps(call)["event"] == "end"
    assert _aps(call)["content-state"]["state"] == "flat"
    assert world.publisher.step() is None


def test_a_bot_that_stops_with_a_position_open_is_still_the_silent_alarm(cfg, store,
                                                                         environ):  # noqa: F811
    world = _day_world(cfg, store, environ)
    world.look(positions=(POSITION,))
    contract.write_status(world.data / world.cfg.api.status_file,
                          status(world.now.at, bot_state=contract.BotState.STOPPED,
                                 freshness=Freshness(world.now.at, None,
                                                     contract.StreamHealth.FRESH),
                                 position=POSITION, positions=(POSITION,), entry_block=CALM,
                                 fences=()))
    _silence(world, world.cfg.runtime.watchdog_status_stale_seconds + 1)
    assert world.publisher.step() is Event.UPDATE
    assert json.loads((world.data / world.cfg.live_activity.state_file).read_text())[
        "content"]["reason_code"] == "bot_silent"


def test_a_negative_renewal_is_refused(tmp_path):
    text = re.sub(r"(?m)^renew_after_seconds = \d+$", "renew_after_seconds = -1",
                  BOT.read_text("utf-8"), count=1)
    with pytest.raises(config_module.ConfigError, match="renew_after_seconds must be 0"):
        config_module.load(_copy(tmp_path, text))


def test_a_stale_stopped_status_with_a_position_is_the_silent_alarm_on_a_flat_card(
        cfg, store, environ):  # noqa: F811
    world = _day_world(cfg, store, environ)
    world.look()  # a flat card
    # The bot filled and was stopped while the publisher was not looking.
    contract.write_status(world.data / world.cfg.api.status_file,
                          status(world.now.at, bot_state=contract.BotState.STOPPED,
                                 freshness=Freshness(world.now.at, None,
                                                     contract.StreamHealth.FRESH),
                                 position=POSITION, positions=(POSITION,), entry_block=CALM,
                                 fences=()))
    before = len(world.wire.calls)
    _silence(world, world.cfg.runtime.watchdog_status_stale_seconds + 1)
    assert world.publisher.step() is Event.UPDATE
    (call,) = world.wire.calls[before:]
    assert _aps(call)["event"] == "update"
    assert _aps(call)["content-state"]["reason_code"] == "bot_silent"


def test_a_position_under_the_stop_the_bot_watches_is_never_promised_broker_stops(world):
    watched = replace(POSITION, stop=replace(POSITION.stop, state=StopState.WATCHED,
                                             client_order_id=None))
    # Monday 2026-11-16, 09:40 ET: a pre-market trade handed over, its broker stop not out yet.
    world.now.at = datetime(2026, 11, 16, 14, 40, tzinfo=UTC)
    event, calls = world.look(positions=(watched,))
    assert event is Event.START
    [row] = _aps(calls[0])["content-state"]["positions"]
    assert (row["stop_verified"], row["stop_watched"]) == (False, True)
    assert _aps(calls[0])["content-state"]["silent_stops"] is None  # the bot answers
    _silence(world, world.cfg.runtime.watchdog_status_stale_seconds + 1)
    assert world.publisher.step() is Event.UPDATE
    # In the regular session, but only the silent bot watched that stop: nothing protects it.
    assert _aps(world.wire.calls[-1])["content-state"]["silent_stops"] == "none"


# ---------------------------------------------------------------- broadcast channels

CHANNEL = "dHN0LXNyY2gtY2hubA=="
BROADCAST_PATH = "/4/broadcasts/apps/bot.tickr.ios"


class Manage:
    """A fake channel management host: makes channels with the ids in `made` in turn (or answers
    `refuse`), deletes any; records each request."""

    def __init__(self, made=(CHANNEL, "c2Vjb25kLWNoYW5uZWw="), refuse=None) -> None:
        self.calls: list[tuple[str, str, str, dict[str, str], bytes]] = []
        self.made = list(made)
        self.refuse = refuse

    def __call__(self, method, host, path, headers, body, timeout):
        self.calls.append((method, host, path, dict(headers), body))
        if method == "POST":
            if self.refuse is not None:
                return self.refuse
            return 201, {"apns-channel-id": self.made.pop(0)}, b""
        return 204, {}, b""


class ChannelWorld(World):
    def __init__(self, cfg, store, environ, manage=None) -> None:  # noqa: F811
        self.manage = manage or Manage()
        super().__init__(replace(cfg, live_activity=replace(cfg.live_activity, channels=True)),
                         store, environ)

    def new_publisher(self) -> Publisher:
        client = ApnsClient(self.cfg.alerts, self.store, self.environ, self.wire, Clock(),
                            request=self.manage)
        return Publisher(self.cfg, client, self.log,
                         self.now)


def _broadcasts(calls) -> list[str]:
    return [c[2]["apns-channel-id"] for c in calls if c[1] == BROADCAST_PATH]


def test_a_start_names_a_new_channel_and_every_later_push_goes_to_it(cfg, store,
                                                                    environ):  # noqa: F811
    world = ChannelWorld(cfg, store, environ)
    event, calls = world.look(positions=(PENDING,))
    assert event is Event.START
    assert [(m, h, p, json.loads(b)) for m, h, p, _hd, b in world.manage.calls] == [
        ("POST", world.cfg.alerts.apns_channel_hosts["development"],
         "/1/apps/bot.tickr.ios/channels",
         {"message-storage-policy": 0, "push-type": "LiveActivity"})]
    assert [_token(c) for c in calls] == [START_TOKEN]
    assert _aps(calls[0])["input-push-channel"] == CHANNEL
    event, calls = world.look(positions=(POSITION,))
    assert event is Event.UPDATE
    assert _broadcasts(calls) == [CHANNEL]
    host, _, headers, body = next(c for c in calls if c[1] == BROADCAST_PATH)
    assert host == world.cfg.alerts.apns_hosts["development"]
    assert headers["apns-push-type"] == "liveactivity" and headers["apns-expiration"] == "0"
    assert "apns-topic" not in headers
    assert body["aps"]["event"] == "update" and "input-push-channel" not in body["aps"]
    # The iPhone app's update token (an app that started the card itself) takes it too.
    assert UPDATE_TOKEN in [_token(c) for c in calls if c[1] != BROADCAST_PATH]
    assert world.journal[-1]["sent"] == 2
    read = contract.read_live_activity(world.data / world.cfg.live_activity.state_file)
    assert read.channels == {"development": CHANNEL}


def test_a_card_on_a_channel_takes_updates_with_no_update_token(cfg, store, environ):  # noqa: F811
    """The renewal's new card, started by push while the app was closed: no update token ever
    comes, and every change and keep-alive still reaches it through its channel."""
    store.remove_token(UPDATE_TOKEN)
    world = ChannelWorld(cfg, store, environ)
    assert world.look(positions=(PENDING,))[0] is Event.START
    event, calls = world.look(positions=(POSITION,))
    assert (event, _broadcasts(calls)) == (Event.UPDATE, [CHANNEL])
    assert [c for c in calls if c[1] != BROADCAST_PATH] == []
    event, calls = world.look(world.cfg.live_activity.keepalive_seconds, positions=(POSITION,))
    assert (event, _broadcasts(calls)) == (Event.UPDATE, [CHANNEL])
    assert not any(live_activity.NO_UPDATE_TOKEN in f for line in world.journal
                   for f in line.get("failures", []))


def test_a_renewal_gets_a_new_channel_and_the_old_one_is_deleted_after_the_wait(
        cfg, store, environ):  # noqa: F811
    world = ChannelWorld(replace(cfg, live_activity=replace(
        cfg.live_activity, all_day=True, renew_after_seconds=27000)), store, environ)
    second = "c2Vjb25kLWNoYW5uZWw="
    world.now.at = datetime(2026, 11, 16, 9, 0, tzinfo=UTC)  # 04:00 ET
    assert world.look(positions=(POSITION,))[0] is Event.START
    event, calls = world.look(27000, positions=(POSITION,))
    assert (event, _broadcasts(calls)) == (Event.END, [CHANNEL])  # the end reaches the old card
    event, calls = world.look(positions=(POSITION,))
    assert event is Event.START and _aps(calls[0])["input-push-channel"] == second
    assert [m for m, *_ in world.manage.calls] == ["POST", "POST"]  # the old one waits
    event, calls = world.look(positions=(POSITION,), result_today_net_usd=Decimal("5"))
    assert _broadcasts(calls) == [second]  # never the ended card's channel
    state = json.loads((world.data / world.cfg.live_activity.state_file).read_text())
    assert state["retired"] == [["development", CHANNEL, state["retired"][0][2]]]
    # 20:00 ET ends the day's card; the next day's start deletes both ended channels.
    world.manage.made.append("dGhpcmQtY2hhbm5lbA==")
    world.now.at = datetime(2026, 11, 17, 0, 59, 59, tzinfo=UTC)
    assert world.look()[0] is Event.END
    world.now.at = datetime(2026, 11, 17, 9, 0, tzinfo=UTC)
    assert world.look(positions=(POSITION,))[0] is Event.START
    deleted = [h["apns-channel-id"] for m, _, _, h, _ in world.manage.calls if m == "DELETE"]
    assert sorted(deleted) == sorted([CHANNEL, second])
    state = json.loads((world.data / world.cfg.live_activity.state_file).read_text())
    assert state["retired"] == [] and state["channels"] == {"development": "dGhpcmQtY2hhbm5lbA=="}


def test_a_channel_not_made_leaves_the_start_on_the_update_token_way(cfg, store,
                                                                    environ):  # noqa: F811
    refuse = (403, {}, b'{"reason":"Forbidden"}')
    world = ChannelWorld(cfg, store, environ, Manage(refuse=refuse))
    event, calls = world.look(positions=(PENDING,))
    assert event is Event.START and "input-push-channel" not in _aps(calls[0])
    assert world.journal[-1]["failures"] == [
        "channel of development: channel not made: HTTP 403 Forbidden"]
    _, calls = world.look(positions=(POSITION,))
    assert _broadcasts(calls) == [] and [_token(c) for c in calls] == [UPDATE_TOKEN]


def test_a_start_again_keeps_the_live_cards_channel(world):
    """`_restarts` starts the live card again on its push-to-start token sent again: the same
    card, so the same channel, never a second one."""
    channel_world = ChannelWorld(world.cfg, world.store, world.environ)
    _restart_waiting(channel_world)
    wait = channel_world.cfg.live_activity.restart_after_seconds
    event, calls = channel_world.look(wait, positions=(POSITION,))
    assert event is Event.START and _aps(calls[0])["input-push-channel"] == CHANNEL
    assert len(channel_world.manage.calls) == 1


def test_a_channel_id_never_reaches_the_journal(cfg, store, environ):  # noqa: F811
    world = ChannelWorld(cfg, store, environ)
    world.wire.answers[BROADCAST_PATH] = (400, b'{"reason":"BadChannelId"}')
    world.look(positions=(PENDING,))
    world.look(positions=(POSITION,))
    assert f"channel {short_hash(CHANNEL)}: HTTP 400 BadChannelId" in world.journal[-1]["failures"]
    assert CHANNEL not in json.dumps(world.journal)


def test_a_negative_channel_wait_is_refused(tmp_path):
    text = re.sub(r"(?m)^channel_delete_after_seconds = \d+$",
                  "channel_delete_after_seconds = -1", BOT.read_text("utf-8"), count=1)
    with pytest.raises(config_module.ConfigError,
                       match="channel_delete_after_seconds must be 0"):
        config_module.load(_copy(tmp_path, text))


def test_channels_need_a_management_host_for_each_environment(tmp_path):
    text = re.sub(r'(?m)^apns_channel_hosts = \{.*\}$',
                  'apns_channel_hosts = { development = "a.example:2195" }',
                  BOT.read_text("utf-8"), count=1)
    with pytest.raises(config_module.ConfigError, match="channels needs"):
        config_module.load(_copy(tmp_path, text))


@pytest.mark.parametrize("host", ["a.example:21 95", "a.example:port", "a.example:", "",
                                  "a.example:0", "a.example:99999"])
def test_a_management_host_that_is_not_host_or_host_port_is_refused(tmp_path, host):
    text = re.sub(r'(?m)^apns_channel_hosts = \{.*\}$',
                  f'apns_channel_hosts = {{ development = "{host}", production = "b.example" }}',
                  BOT.read_text("utf-8"), count=1)
    with pytest.raises(config_module.ConfigError, match="host or host:port"):
        config_module.load(_copy(tmp_path, text))


def test_a_refused_delete_keeps_the_channel_for_the_next_start(cfg, store, environ):  # noqa: F811
    class Refusing(Manage):
        def __init__(self) -> None:
            super().__init__(made=(CHANNEL, "c2Vjb25kLWNoYW5uZWw=", "dGhpcmQtY2hhbm5lbA=="))
            self.deletes = [(500, {}, b'{"reason":"InternalServerError"}')]

        def __call__(self, method, host, path, headers, body, timeout):
            if method == "DELETE" and self.deletes:
                self.calls.append((method, host, path, dict(headers), body))
                return self.deletes.pop(0)
            return super().__call__(method, host, path, headers, body, timeout)

    world = ChannelWorld(replace(cfg, live_activity=replace(
        cfg.live_activity, all_day=True, channel_delete_after_seconds=0)), store, environ,
        Refusing())
    world.now.at = datetime(2026, 11, 16, 9, 0, tzinfo=UTC)  # 04:00 ET
    assert world.look(positions=(POSITION,))[0] is Event.START
    world.now.at = datetime(2026, 11, 17, 0, 59, 59, tzinfo=UTC)
    assert world.look()[0] is Event.END
    world.now.at = datetime(2026, 11, 17, 9, 0, tzinfo=UTC)
    assert world.look(positions=(POSITION,))[0] is Event.START
    assert (f"channel {short_hash(CHANNEL)} of development: channel not deleted: HTTP 500 "
            "InternalServerError") in world.journal[-1]["failures"]
    assert CHANNEL not in json.dumps(world.journal)
    state = json.loads((world.data / world.cfg.live_activity.state_file).read_text())
    assert [r[1] for r in state["retired"]] == [CHANNEL]
    world.now.at = datetime(2026, 11, 18, 0, 59, 59, tzinfo=UTC)
    assert world.look()[0] is Event.END
    world.now.at = datetime(2026, 11, 18, 9, 0, tzinfo=UTC)
    assert world.look(positions=(POSITION,))[0] is Event.START
    deleted = [h["apns-channel-id"] for m, _, _, h, _ in world.manage.calls if m == "DELETE"]
    assert deleted == [CHANNEL, CHANNEL, "c2Vjb25kLWNoYW5uZWw="]
    state = json.loads((world.data / world.cfg.live_activity.state_file).read_text())
    assert state["retired"] == []


def test_channels_off_keeps_the_live_cards_channel_and_still_deletes_ended_ones(world):
    """Switching channels off makes no new channel, but a card that listens on one still gets
    its pushes there, and an ended card's channel is still deleted."""
    on = ChannelWorld(replace(world.cfg, live_activity=replace(
        world.cfg.live_activity, channel_delete_after_seconds=0)), world.store, world.environ)
    _restart_waiting(on)
    on.cfg = replace(on.cfg, live_activity=replace(on.cfg.live_activity, channels=False))
    on.publisher = on.new_publisher()
    wait = on.cfg.live_activity.restart_after_seconds
    event, calls = on.look(wait, positions=(POSITION,))
    assert event is Event.START and _aps(calls[0])["input-push-channel"] == CHANNEL
    event, calls = on.look(positions=(POSITION,), result_today_net_usd=Decimal("5"))
    assert (event, _broadcasts(calls)) == (Event.UPDATE, [CHANNEL])
    assert on.look(positions=())[0] is Event.END
    event, calls = on.look(positions=(POSITION,))
    assert event is Event.START and "input-push-channel" not in _aps(calls[0])
    assert [(m, h["apns-channel-id"]) for m, _, _, h, _ in on.manage.calls if m == "DELETE"] == [
        ("DELETE", CHANNEL)]
    assert [m for m, *_ in on.manage.calls].count("POST") == 1
    state = json.loads((on.data / on.cfg.live_activity.state_file).read_text())
    assert state["channels"] == {} and state["retired"] == []


@pytest.mark.parametrize("channels", [[], "", 0, False, {"development": None},
                                      {"development": ""}])
def test_a_malformed_channels_table_makes_the_state_file_unreadable(world, channels):
    _started(world, POSITION)
    path = world.data / world.cfg.live_activity.state_file
    state = json.loads(path.read_text())
    state["channels"] = channels
    path.write_text(json.dumps(state))
    world.publisher = world.new_publisher()
    assert {"state_file": "unreadable (ContractError)"} in world.journal


@pytest.mark.parametrize("retired", [0, "", [["development", None, 1]],
                                     [["development", "x", "1"]], [["development", "x"]],
                                     [["development", "x", True]], [["", "x", 1]]])
def test_a_malformed_retired_list_makes_the_state_file_unreadable(world, retired):
    _started(world, POSITION)
    path = world.data / world.cfg.live_activity.state_file
    state = json.loads(path.read_text())
    state["retired"] = retired
    path.write_text(json.dumps(state))
    world.publisher = world.new_publisher()
    assert {"state_file": "unreadable (ValueError)"} in world.journal


def test_a_start_alert_text_sent_as_a_catalog_key_holds_no_format_sign():
    base = config_module.load(BOT)
    for field in ("start_alert_title", "start_alert_body"):
        with pytest.raises(config_module.ConfigError, match="must not hold %"):
            config_module.check_live_activity(replace(base.live_activity, **{field: "Up 5%"}),
                                              base.alerts)


class Throttling(Wire):
    """APNs answering every broadcast after the first `taken` on a channel with 429."""

    def __init__(self, taken: int) -> None:
        super().__init__()
        self.taken = taken
        self.seen: dict[str, int] = {}

    def __call__(self, host, path, headers, body, timeout):
        answer = super().__call__(host, path, headers, body, timeout)
        if path != BROADCAST_PATH:
            return answer
        channel = dict(headers)["apns-channel-id"]
        self.seen[channel] = self.seen.get(channel, 0) + 1
        if self.seen[channel] > self.taken:
            return 429, b'{"reason":"TooManyRequests"}'
        return 200, b""


def test_the_channel_probe_counts_what_apns_takes_on_one_channel(cfg, store, environ):  # noqa: F811
    live = replace(cfg.live_activity, probe_intervals_seconds=(30, 10), probe_pushes=4)
    cfg = replace(cfg, live_activity=live)
    made = [f"Y2hhbm5lbC{n}=" for n in range(4)]
    manage = Manage(made=made)
    wire = Throttling(taken=2)
    world = World(cfg, store, environ, wire)
    _register(world, PushTokenKind.ACTIVITY_START, START_TOKEN, world.now.at)
    client = ApnsClient(cfg.alerts, store, environ, wire, Clock(), request=manage)
    waited: list[float] = []
    lines: list[dict] = []
    ok = live_activity.probe_channels(cfg, client, world.now, waited.append,
                                      lambda record, body: lines.append(body))
    assert ok and waited == [30.0] * 3 + [10.0] * 3 + [30.0] * 3 + [10.0] * 3
    assert [(line["priority"], line["interval_seconds"]) for line in lines] == [
        ("10", 30), ("10", 10), ("5", 30), ("5", 10)]
    assert all((line["taken"], line["throttled"], line["first_throttled"], line["other"])
               == (2, 2, 3, []) for line in lines)
    deleted = [h["apns-channel-id"] for m, _, _, h, _ in manage.calls if m == "DELETE"]
    assert deleted == made
    assert {c[2]["apns-priority"] for c in wire.calls} == {"10", "5"}
    assert not any(channel in json.dumps(lines) for channel in made)


def test_the_channel_probe_needs_a_start_token(world):
    lines: list[dict] = []
    world.store.remove_token(START_TOKEN)
    client = ApnsClient(world.cfg.alerts, world.store, world.environ, world.wire, Clock(),
                        request=Manage())
    assert not live_activity.probe_channels(world.cfg, client, world.now, lambda _s: None,
                                            lambda record, body: lines.append(body))
    assert lines == [{"failures": [live_activity.NO_START_TOKEN]}]


def _probe(world, manage, wire=None, wait=lambda _s: None, lines=None):
    live = replace(world.cfg.live_activity, probe_intervals_seconds=(10,), probe_pushes=2)
    cfg = replace(world.cfg, live_activity=live)
    client = ApnsClient(cfg.alerts, world.store, world.environ, wire or world.wire, Clock(),
                        request=manage)
    lines = [] if lines is None else lines
    ok = live_activity.probe_channels(cfg, client, world.now, wait,
                                      lambda record, body: lines.append(body))
    return ok, lines


def test_the_channel_probe_refuses_while_a_card_is_live(world):
    _started(world, POSITION)
    manage = Manage()
    ok, lines = _probe(world, manage)
    assert not ok and lines == [{"failures": [live_activity.PROBE_ACTIVE_REFUSED]}]
    assert manage.calls == []


def test_a_probe_channel_not_made_is_named_and_the_next_step_runs(world):
    ok, lines = _probe(world, Manage(refuse=(403, {}, b'{"reason":"Forbidden"}')))
    assert not ok and len(lines) == 2  # both priorities
    assert all(line["other"] == ["channel not made: HTTP 403 Forbidden"] for line in lines)


def test_a_probe_channel_not_deleted_is_named_by_hash(world):
    class Undeletable(Manage):
        def __call__(self, method, host, path, headers, body, timeout):
            if method == "DELETE":
                self.calls.append((method, host, path, dict(headers), body))
                return 500, {}, b'{"reason":"InternalServerError"}'
            return super().__call__(method, host, path, headers, body, timeout)

    ok, lines = _probe(world, Undeletable())
    assert not ok
    assert lines[0]["other"] == [f"channel {short_hash(CHANNEL)} not deleted: channel not "
                                 "deleted: HTTP 500 InternalServerError"]
    assert CHANNEL not in json.dumps(lines)


def test_a_probe_answer_other_than_429_is_named_and_not_counted_throttled(world):
    world.wire.answers[BROADCAST_PATH] = (400, b'{"reason":"BadChannelId"}')
    ok, lines = _probe(world, Manage())
    assert ok and (lines[0]["taken"], lines[0]["throttled"]) == (0, 0)
    assert lines[0]["other"] == ["push 1: HTTP 400 BadChannelId", "push 2: HTTP 400 BadChannelId"]


def test_a_probe_stopped_midway_still_deletes_its_channel_and_prints_its_counts(world):
    manage = Manage()

    def stop(_seconds):
        raise KeyboardInterrupt

    lines: list[dict] = []
    with pytest.raises(KeyboardInterrupt):
        _probe(world, manage, wait=stop, lines=lines)
    assert [h["apns-channel-id"] for m, _, _, h, _ in manage.calls if m == "DELETE"] == [CHANNEL]
    assert [(line["taken"], line["throttled"], line["other"]) for line in lines] == [(1, 0, [])]


def test_a_card_going_live_mid_probe_stops_it_and_deletes_its_channel(world):
    manage = Manage()

    def card_starts(_seconds):
        _started(world, POSITION)

    ok, lines = _probe(world, manage, wait=card_starts)
    assert not ok
    assert [m for m, *_ in manage.calls] == ["POST", "DELETE"]  # no second channel made
    assert lines[0]["taken"] == 1
    assert lines[-1] == {"failures": [live_activity.PROBE_ACTIVE_REFUSED]}


def test_a_card_going_live_between_probe_steps_stops_the_next_step(world):
    class StartsOnDelete(Manage):
        def __call__(self, method, host, path, headers, body, timeout):
            answer = super().__call__(method, host, path, headers, body, timeout)
            if method == "DELETE":
                _started(world, POSITION)
            return answer

    manage, wire = StartsOnDelete(), Wire()
    ok, lines = _probe(world, manage, wire=wire)
    assert not ok
    assert [m for m, *_ in manage.calls] == ["POST", "DELETE"]  # no second channel made
    assert len(_broadcasts(wire.calls)) == 2  # the first step's pushes only
    assert lines == [{"environment": "development", "priority": live_activity.PROBE_PRIORITIES[0],
                      "interval_seconds": 10, "pushes": 2, "taken": 2, "throttled": 0,
                      "first_throttled": None, "other": []},
                     {"failures": [live_activity.PROBE_ACTIVE_REFUSED]}]


def test_a_stop_signal_takes_the_probes_cleanup_path(monkeypatch):
    import os
    import signal

    from tickr.runtime import __main__ as main
    before = signal.getsignal(signal.SIGTERM)

    def probe(cfg, client, clock, wait, out):
        os.kill(os.getpid(), signal.SIGTERM)
        raise AssertionError("the stop signal did not raise")

    monkeypatch.setattr(live_activity, "probe_channels", probe)
    assert main._live_activity_channel_probe(BOT) == int(main.ExitCode.FAILED)
    assert signal.getsignal(signal.SIGTERM) is before


def test_a_negative_or_empty_probe_setting_is_refused(tmp_path):
    for old, new, cause in (
            (r"(?m)^probe_intervals_seconds = .*$", "probe_intervals_seconds = []",
             "probe_intervals_seconds must list"),
            (r"(?m)^probe_intervals_seconds = .*$", "probe_intervals_seconds = [10, 0]",
             "probe_intervals_seconds must list"),
            (r"(?m)^probe_pushes = \d+$", "probe_pushes = 0", "probe_pushes must be above 0")):
        text = re.sub(old, new, BOT.read_text("utf-8"), count=1)
        with pytest.raises(config_module.ConfigError, match=cause):
            config_module.load(_copy(tmp_path, text))


def test_the_probe_command_tells_the_feed_of_an_expired_sign_in(monkeypatch):
    from tickr.runtime import __main__ as main
    from tickr.runtime import alerts
    seen = {}
    monkeypatch.setattr(live_activity, "probe_channels",
                        lambda cfg, client, *rest: seen.setdefault("client", client) is None)
    main._live_activity_channel_probe(BOT)
    assert seen["client"]._ended is not alerts._ignore_ended
