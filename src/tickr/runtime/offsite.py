"""The off-server alarm's file (docs/deploy-server.md "Off-server alarm").

The server's heartbeat (tickr-infra `tickr-heartbeat`) sends a CloudWatch point a minute; when the
points stop, an AWS function outside this server tells the owner, since nothing on a server that
is down can. That function knows nothing of the bot: it sends what this file lists, as it is.

Runs in the watchdog process, in a daemon thread of its own, only while `[offsite_alarm]
enabled`. Every `[api] poll_seconds` it writes `[offsite_alarm] file` (relative to `[run]
data_dir`, mode 600: it holds device tokens) when its content changed: the Telegram text, and
one ready push per device of the iOS and macOS apps: the alert push to every `alert` token, and
while a Live Activity is live (`[live_activity] state_file`) its silent-bot alarm to every
`activity_update` token, built from the last content pushed, at priority 10. The heartbeat
copies the file off the server.

The function sets `aps.timestamp` of a Live Activity push to its own send time (iOS drops an
update older than the one it shows); nothing else in a push changes. No stale date: the alarm
stays until the server pushes again, which it does on its own once it answers (a keep-alive or a
change), so the card comes back without a step from anyone.

The tokens are personal data: never logged, written only to this file. A failure to read the
tokens or the state file writes the file without those pushes and journals the cause once per
change; the next look tries again.
"""

from __future__ import annotations

import base64
import json
import threading
from collections.abc import Callable
from datetime import datetime
from typing import Any

from tickr.api.contract import PushTokenKind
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
from tickr.runtime.push_tokens import PushToken, _write_private

FILE_VERSION = 1  # version of the file's layout, which the AWS function checks
RECORD = "offsite-alarm"  # the journal's record name

Journal = Callable[[str, dict[str, Any]], None]


def silent_activity(content: dict[str, Any], at: int) -> bytes:
    """The Live Activity's silent-bot alarm from the last content pushed: state alarm, reason
    bot_silent, the positions and the day as last pushed, `status_at` as last pushed. `at` is a
    placeholder the function replaces with its send time."""
    state = {**content, "state": ActivityState.ALARM.value, "reason_code": BOT_SILENT,
             "alarm_symbol": None}
    aps = {"timestamp": at, "event": Event.UPDATE.value, "content-state": state}
    return json.dumps({"aps": aps}, separators=(",", ":"), sort_keys=True).encode("utf-8")


def _push(device: PushToken, host: str, topic: str, push_type: str, priority: str,
          payload: bytes) -> dict[str, Any]:
    return {"host": host, "topic": topic, "push_type": push_type, "priority": priority,
            "token": device.token, "payload": base64.b64encode(payload).decode("ascii")}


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
        self._written: str | None = None
        # The causes last journaled (none: nothing went wrong), so each is journaled once.
        self._failures: tuple[str, ...] = ()

    def _devices(self, kind: PushTokenKind, failures: list[str]) -> list[PushToken]:
        try:
            recipients = self._client.devices(kind)
        except NotifyError as exc:
            failures.append(str(exc))
            return []
        failures.extend(recipients.failures)
        return recipients.tokens

    def _activity(self, failures: list[str]) -> dict[str, Any] | None:
        """The last content pushed while an activity is live; None when none is live."""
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
        return content

    def document(self, now: int) -> dict[str, Any]:
        """What the file holds: the Telegram text and the ready pushes."""
        offsite = self._config.offsite_alarm
        hosts = self._config.alerts.apns_hosts
        topics = self._config.alerts.apns_topics
        failures: list[str] = []
        pushes: list[dict[str, Any]] = []
        alert = apns_payload(None, offsite.push_title, offsite.push_body, True)
        for device in self._devices(PushTokenKind.ALERT, failures):
            host = hosts.get(device.environment)
            if host is not None and device.bundle_id in topics:
                pushes.append(_push(device, host, device.bundle_id, APNS_PUSH_TYPE,
                                    APNS_PRIORITY, alert))
        content = self._activity(failures) if self._config.live_activity.enabled else None
        if content is not None:
            data = silent_activity(content, now)
            bundle = self._config.live_activity.app_bundle_id
            for device in self._devices(PushTokenKind.ACTIVITY_UPDATE, failures):
                host = hosts.get(device.environment)
                if host is not None and device.bundle_id == bundle:
                    pushes.append(_push(device, host, bundle + TOPIC_SUFFIX, PUSH_TYPE,
                                        PRIORITY_NOW, data))
        if tuple(failures) != self._failures:
            self._failures = tuple(failures)
            # Causes only: a failure text never holds a token (`ApnsClient.devices`).
            self._journal(RECORD, {"failures": failures})
        return {"version": FILE_VERSION, "telegram_text": offsite.telegram_text,
                "pushes": pushes}

    def step(self) -> bool:
        """Write the file when its content changed; whether it was written."""
        text = json.dumps(self.document(int(self._clock().timestamp())), sort_keys=True)
        if text == self._written:
            return False
        _write_private(self._path, text)
        self._written = text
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
          clock: Callable[[], datetime]) -> threading.Thread | None:
    """The writer's daemon thread when `[offsite_alarm] enabled`; None otherwise."""
    if not config.offsite_alarm.enabled:
        return None
    writer = Writer(config, client, journal, clock)
    thread = threading.Thread(target=writer.run, args=(threading.Event(),),
                              name="offsite-alarm", daemon=True)
    thread.start()
    return thread
