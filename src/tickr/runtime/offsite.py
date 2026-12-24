"""The off-server alarm's file (docs/deploy-server.md "Off-server alarm").

The server's heartbeat (tickr-infra `tickr-heartbeat`) sends a CloudWatch point every few seconds;
when the points stop, an AWS function outside this server tells the owner, since nothing on a
server that is down can. That function knows nothing of the bot: it sends what this file lists.

Runs in the watchdog process, in a daemon thread of its own, only while `[offsite_alarm]
enabled` (when off, the watchdog removes an earlier file at its start). Every `[api]
poll_seconds` it builds `[offsite_alarm] file` (relative to `[run] data_dir`, mode 600: it holds
device tokens) and writes it when its content changed, or `refresh_seconds` after the last write:
`written_at` (unix seconds), the Telegram text, and one ready push per device of the iOS and
macOS apps with its token's `expires_at` (unix seconds, null when it has none): the alert push to
every `alert` token, and while a Live Activity is live (`[live_activity] state_file`) its
silent-bot alarm to every `activity_update` token, built from the last content pushed, at
priority 10, and the same alarm once to each broadcast channel the activity listens on
(`channel_pushes`: the push host, the bundle id and the channel; a card started by push listens
on its channel and has no update token). The heartbeat copies the file off the server.

The function refuses the pushes of a file whose `written_at` is too old (a watchdog stopped long
before the server, so its tokens and content may be stale; Telegram still goes out), skips a
push whose `expires_at` has passed, and sets `aps.timestamp` of a Live Activity push to its own
send time (iOS drops an update older than the one it shows; the file holds 0 there). No stale
date: the alarm stays until the server pushes again, which it does on its own once it answers.

The tokens are personal data: never logged, written only to this file. A failure to read the
tokens or the state file, a device left out (an environment without an APNs host, a topic not
listed) and the push sender's own notes are journaled once per change, never a token.
"""

from __future__ import annotations

import base64
import json
import threading
from collections.abc import Callable
from datetime import datetime
from typing import Any

from tickr.api.contract import ContractError, PushTokenKind, live_activity_channels
from tickr.config import Config
from tickr.runtime.alerts import (
    APNS_PRIORITY,
    APNS_PUSH_TYPE,
    ApnsClient,
    NotifyError,
    apns_payload,
)
from tickr.runtime.live_activity import (
    BOT_SILENT,
    PRIORITY_NOW,
    PUSH_TYPE,
    STATE_VERSION,
    TOPIC_SUFFIX,
    ActivityState,
    Event,
)
from tickr.runtime.push_tokens import PushToken, _write_private, short_hash

FILE_VERSION = 1  # version of the file's layout, which the AWS function checks
RECORD = "offsite-alarm"  # the journal's record name
SEND_TIME = 0  # aps.timestamp of a Live Activity push: the function puts its send time there

Journal = Callable[[str, dict[str, Any]], None]


def silent_activity(content: dict[str, Any]) -> bytes:
    """The Live Activity's silent-bot alarm from the last content pushed: state alarm, reason
    bot_silent, the positions and the day as last pushed, `status_at` as last pushed. It is sent
    at a time this file cannot know and promises no next push: `pushed_at` and `refresh_at` are
    null."""
    state = {**content, "state": ActivityState.ALARM.value, "reason_code": BOT_SILENT,
             "alarm_symbol": None, "pushed_at": None, "refresh_at": None}
    aps = {"timestamp": SEND_TIME, "event": Event.UPDATE.value, "content-state": state}
    return json.dumps({"aps": aps}, separators=(",", ":"), sort_keys=True).encode("utf-8")


def _unix(at: datetime | None) -> int | None:
    return None if at is None else int(at.timestamp())


class Writer:
    def __init__(self, config: Config, client: ApnsClient, journal: Journal,
                 clock: Callable[[], datetime]) -> None:
        data = config.root / config.run.data_dir
        self._config = config
        self._client = client
        self._journal = journal
        self._clock = clock
        self._path = data / config.offsite_alarm.file
        self._state_path = data / config.live_activity.state_file
        # The content last written (without written_at) and when.
        self._written: str | None = None
        self._written_at = 0
        # The causes last journaled (none: nothing went wrong), so each is journaled once.
        self._failures: tuple[str, ...] = ()

    def _devices(self, kind: PushTokenKind, failures: list[str]) -> list[PushToken]:
        try:
            recipients = self._client.devices(kind, failures.append)
        except NotifyError as exc:
            failures.append(str(exc))
            return []
        failures.extend(recipients.failures)
        return recipients.tokens

    def _activity(self, failures: list[str]) -> tuple[dict[str, Any], dict[str, str]] | None:
        """The last content pushed while an activity is live, and the broadcast channels it
        listens on by APNs environment; None when none is live."""
        try:
            raw = json.loads(self._state_path.read_text("utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            failures.append(f"state_file unreadable ({type(exc).__name__})")
            return None
        if not isinstance(raw, dict) or raw.get("version") != STATE_VERSION:
            failures.append("state_file version unknown")
            return None
        content = raw.get("content")
        if raw.get("active") is not True or not isinstance(content, dict):
            return None
        try:
            channels = live_activity_channels(raw.get("channels"))
        except ContractError:
            # The device pushes still go; no channel push is guessed from a malformed table.
            failures.append("state_file channels unreadable")
            channels = {}
        return content, channels

    def _push(self, device: PushToken, topic: str, push_type: str, priority: str,
              payload: bytes, failures: list[str]) -> dict[str, Any] | None:
        host = self._config.alerts.apns_hosts.get(device.environment)
        if host is None:
            failures.append(f"device {short_hash(device.token)} left out: environment-unknown")
            return None
        return {"host": host, "topic": topic, "push_type": push_type, "priority": priority,
                "token": device.token, "expires_at": _unix(device.expires_at),
                "payload": base64.b64encode(payload).decode("ascii")}

    def document(self) -> dict[str, Any]:
        """What the file holds but `written_at`: the Telegram text and the ready pushes."""
        offsite = self._config.offsite_alarm
        failures: list[str] = []
        pushes: list[dict[str, Any] | None] = []
        alert = apns_payload(None, offsite.push_title, offsite.push_body, True, localized=True)
        for device in self._devices(PushTokenKind.ALERT, failures):
            if device.bundle_id not in self._config.alerts.apns_topics:
                failures.append(f"device {short_hash(device.token)} left out: topic-refused")
                continue
            pushes.append(self._push(device, device.bundle_id, APNS_PUSH_TYPE, APNS_PRIORITY,
                                     alert, failures))
        live = self._activity(failures) if self._config.live_activity.enabled else None
        channel_pushes: list[dict[str, Any]] = []
        if live is not None:
            content, channels = live
            data = silent_activity(content)
            bundle = self._config.live_activity.app_bundle_id
            for device in self._devices(PushTokenKind.ACTIVITY_UPDATE, failures):
                if device.bundle_id == bundle:
                    pushes.append(self._push(device, bundle + TOPIC_SUFFIX, PUSH_TYPE,
                                             PRIORITY_NOW, data, failures))
            for env, channel in sorted(channels.items()):
                host = self._config.alerts.apns_hosts.get(env)
                if host is None:
                    failures.append(f"channel {short_hash(channel)} left out: "
                                    "environment-unknown")
                    continue
                channel_pushes.append({
                    "host": host, "bundle": bundle, "channel": channel, "push_type": PUSH_TYPE,
                    "priority": PRIORITY_NOW,
                    "payload": base64.b64encode(data).decode("ascii")})
        if tuple(failures) != self._failures:
            self._failures = tuple(failures)
            # Causes only: no text here holds a token (`short_hash`, `ApnsClient.devices`).
            self._journal(RECORD, {"failures": failures})
        return {"version": FILE_VERSION, "telegram_text": offsite.telegram_text,
                "pushes": [push for push in pushes if push is not None],
                "channel_pushes": channel_pushes}

    def step(self) -> bool:
        """Write the file when its content changed or `refresh_seconds` after the last write;
        whether it was written."""
        now = int(self._clock().timestamp())
        text = json.dumps(self.document(), sort_keys=True)
        fresh = now - self._written_at < self._config.offsite_alarm.refresh_seconds
        if text == self._written and fresh:
            return False
        doc = {**json.loads(text), "written_at": now}
        _write_private(self._path, json.dumps(doc, sort_keys=True))
        self._written, self._written_at = text, now
        return True

    def run(self, stop: threading.Event) -> None:
        """Look every `[api] poll_seconds` until `stop` is set. A failed look is journaled by
        its type and the next one goes on."""
        while not stop.is_set():
            try:
                self.step()
            except Exception as exc:  # noqa: BLE001 - this thread never ends the watchdog
                self._journal(RECORD, {"error": type(exc).__name__})
            stop.wait(float(self._config.api.poll_seconds))


def start(config: Config, client: ApnsClient, journal: Journal,
          clock: Callable[[], datetime],
          stop: threading.Event | None = None) -> threading.Thread | None:
    """The writer's daemon thread when `[offsite_alarm] enabled`; None otherwise, after removing
    a file an earlier run left (the heartbeat would copy it on and the function send it). The
    thread runs until `stop` is set: the watchdog never sets it (the thread ends with the
    process), a test does."""
    if not config.offsite_alarm.enabled:
        remove(config, journal)
        return None
    writer = Writer(config, client, journal, clock)
    thread = threading.Thread(target=writer.run, args=(stop or threading.Event(),),
                              name="offsite-alarm", daemon=True)
    thread.start()
    return thread


def remove(config: Config, journal: Journal) -> None:
    """Remove `[offsite_alarm] file`; missing is fine, any other failure is journaled."""
    try:
        (config.root / config.run.data_dir / config.offsite_alarm.file).unlink(missing_ok=True)
    except OSError as exc:
        journal(RECORD, {"error": f"file not removed ({type(exc).__name__})"})
