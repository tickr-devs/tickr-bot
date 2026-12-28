"""The iPhone Live Activity of a trading day, pushed over APNs (docs/api.md "Live Activity").

Runs in the watchdog process (`python -m tickr.runtime watchdog`), in a daemon thread of its
own, only while `[live_activity] enabled`. It never touches the bot: every `[api] poll_seconds`
it reads the status file the bot already writes for the API (status-v1), the quotes file (for
each position's live bid, valued as the apps value it: (bid - entry) x quantity) and the account
file (account-v1, the broker's last price and unrealized P&L, for a position with no live bid),
derives the activity's content-state, and compares what makes an event with what it last pushed:

- start (to the `activity_start` tokens) when no activity is live and a position is open, or, with
  `[live_activity] all_day`, the bot runs flat within its day (`_workday`): the day's first look,
  the first fill, or the first look after an end (also a renewal's);
- update (to the activity's broadcast channels and the `activity_update` tokens) when the state
  (open, paused, alarm), the day's result, the positions, a stop price or a stop's confirmation
  changed, and, with `[live_activity] pnl_refresh_seconds` above 0, at most that often for the
  prices and unrealized P&L alone;
- end when flat outside the bot's day (with `all_day` off: when flat), when a flat bot stopped
  cleanly (its last status `stopped`), and when the activity has stood `renew_after_seconds` (iOS
  ends one 8 hours after its start; the next look starts a fresh one); every end carries
  `dismissal-date` = now + `end_linger_seconds`, so 0 takes the card away at once. The update tokens
  an end went to are dropped from the store (`ApnsClient.retire`), and its channels are retired: no
  later update reaches the ended card.

Broadcast channels (iOS 18 and later), while `[live_activity] channels` is on: a new activity's
start makes one channel per APNs environment of its start tokens (`ApnsClient.create_channel`,
no-storage policy) and names it in `aps.input-push-channel`; every later push of that activity
(update, keep-alive, silent alarm, end) goes once to each of its channels as well as to any
update token (a card the app started itself). So a card that push-to-start made while the app
was closed takes updates without waiting for the app to register its update token. A start
again of the live activity (`_restarts`) keeps its channels. An ended activity's channels are
deleted at the first later start `channel_delete_after_seconds` past its end (a refused delete
is kept and tried again at the next start). A channel APNs does not make leaves that start on
the update-token way below, its cause on the start's journal line. Switched off, no new channel
is made, but a live card keeps its channels and ended ones are still deleted. Channel ids reach
the journal only as `short_hash`. Channels are made and deleted at APNs before the state file
is written; a crash between the two leaves an orphan channel at APNs (one of 10,000 per
environment), never a second card.

A start with no `activity_start` token of the app (or no way to read the tokens) is not sent: the
activity stays not live, the journal names the cause once (again only when the cause changes, or
after a start was sent), and the next look tries again. For an activity with no channel, an update
that no device took (no `activity_update` token yet, as right after a push-to-start made a new
activity before the app registered its token, or every token answered gone: 410 or BadDeviceToken)
is not marked sent either: the next look pushes the change once a token is there, compared with what
the phone last received. Any other failure keeps it marked sent, never pushed again.

Swiping the activity away ends it on the phone while the state file still says one is live. The
app's next launch with no activity showing registers its push-to-start token again. Once that
registration has stood for `[live_activity] restart_after_seconds` with no activity_update token
registered after it, and no end or update is due, the activity is started again on that token
only, once per registration (`_restarts`). Only a token already known to the live activity counts:
one a start went to, or one seen registered after a start. The first registration of a token
not known yet (the new one iOS gives after a start) starts nothing and makes it known.

What it pushed is written to `[live_activity] state_file` before the push, so a restarted
watchdog neither starts a second activity nor repeats an event. Each push is one attempt per
device, never retried (`alerts.ApnsClient`); a 410 or BadDeviceToken drops that token. A status
file that is missing, unreadable or older than `[api] status_stale_seconds` pushes nothing: the
activity keeps its last state, and `stops_confirmed_at` shows its age.

The bot silent: while an activity is live and no fresh status file has been read for more than
`[runtime] watchdog_status_stale_seconds` (the watchdog's own measure of a bot that is down), one
update at priority 10 turns it into an alarm with reason `bot_silent`; the positions and the day
stay as last pushed (they are under broker stops), and `status_at` says since when. With no channel
and no device to push to, nothing is marked and the next look tries again (like a start). It never
ends by itself while silent. The first fresh status after it is one update with reason
`bot_answering` when the bot is calm (an alarm or a pause of its own wins), then the normal content
once something changes or the bot has answered for that same span again. While it stays silent, the
same alarm is pushed once more, at priority 10, after each regular open or close (the calendar)
since the last push: the app's footnote under a silent bot depends on the time (no broker stops
outside the regular session), and a Live Activity is drawn again only when a push arrives.

The server silent: while `[live_activity] keepalive_seconds` is on, every start and update
carries `aps.stale-date` = push time + `stale_after_seconds`, and one look (`[api]
poll_seconds`) before `keepalive_seconds` without a push the watchdog pushes the last content
again at `routine_priority`, so that push is sent by `refresh_at`. Every push carries
`pushed_at` and `refresh_at` (the latest time of the next push), which the app counts down to. A
calm day so never goes stale; when it does anyway (Apple delays pushes) the app shows the
last content in grey, "No update since". When the watchdog or the whole server stops, the
off-server alarm (runtime/offsite.py) pushes the red silent alarm from outside the server.

The engine never imports this module (tests/runtime/test_live_activity.py checks it).
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import ROUND_HALF_EVEN, Decimal
from enum import StrEnum
from typing import Any

from tickr.api import contract
from tickr.api.contract import AccountV1, PushTokenKind, QuotesV1, StatusV1, StopState
from tickr.calendar import CalendarCause, CalendarRefused, SessionCalendar
from tickr.config import Config, LiveActivityConfig
from tickr.engine.core import OPERATOR_FENCES, Fence
from tickr.runtime.alerts import ApnsClient, NotifyError
from tickr.runtime.push_tokens import PushToken, short_hash

# Apple, "Starting and updating Live Activities with ActivityKit push notifications": the push
# type, the topic suffix after the app's bundle id, and the two priorities (10 = at once, 5 =
# when the device's budget allows).
PUSH_TYPE = "liveactivity"
TOPIC_SUFFIX = ".push-type.liveactivity"
PRIORITY_NOW = "10"
PRIORITY_BUDGETED = "5"
CENTS_PER_DOLLAR = 100
# Layout of the state file, which GET /live-activity reads too.
STATE_VERSION = contract.LIVE_ACTIVITY_STATE_VERSION
# The journaled cause of a start not sent: the app has registered no push-to-start token.
NO_START_TOKEN = "no-start-token: the app has registered no activity_start token"
NO_UPDATE_TOKEN = "no-update-token: the app has registered no activity_update token"
# Apple's message storage policy of a broadcast channel: 0 = nothing stored for an offline device
# (the higher publishing budget, Apple's choice for frequent updates; the next push is at most
# `[live_activity] keepalive_seconds` away). A protocol constant.
CHANNEL_NO_STORAGE = 0
RECORD = "live-activity"  # the watchdog journal's record name for each push and failure
# The record name of the keep-alives' pushes counted per UTC hour, for channels and device tokens
# apart: how many APNs took, answered 429 or answered otherwise (the per-push lines name only a
# change of outcome).
KEPT_RECORD = "live-activity-keepalives"
KEPT_HOUR_FORMAT = "%Y-%m-%dT%H"  # the hour a keep-alive count names, UTC
KEPT_KEYS = tuple(f"{target}_{outcome}" for target in ("channel", "device")
                  for outcome in ("taken", "throttled", "other"))  # the counts of that line
# Reasons of the activity's own (contract/codes.json `live_activity_reasons`): no fresh status
# for longer than the watchdog's measure of a bot that is down, and the first answer after it.
BOT_SILENT = "bot_silent"
BOT_ANSWERING = "bot_answering"
SILENT = "silent"  # key in the pushed events: the silent alarm was pushed
ANSWERING = "answering"  # key in the pushed events: unix seconds the bot_answering update went
# Fences that say a held position has no verified stop (the bot alerts unprotected-position).
UNPROTECTED_FENCES = frozenset({Fence.UNPROTECTED, Fence.UNPROTECTED_TIMEOUT})


# The content-state's types live in the API contract, which GET /live-activity serves too.
ActivityState = contract.LiveActivityState
ActivityPosition = contract.LiveActivityPositionV1
ContentState = contract.LiveActivityContentV1


class Event(StrEnum):
    START = "start"
    UPDATE = "update"
    END = "end"


@dataclass(frozen=True)
class Observation:
    """One look at the bot's files: the content-state, what a change of is an event, and the
    broker read time when every open position's stop was verified (else None)."""

    content: ContentState
    events: dict[str, Any]
    confirmed_at: int | None


def cents(usd: Decimal) -> int:
    return int((usd * CENTS_PER_DOLLAR).to_integral_value(ROUND_HALF_EVEN))


def _unix(at: datetime) -> int:
    return int(at.timestamp())


def _alarm_fence(status: StatusV1, now: datetime, alarm_after: Decimal) -> contract.Fence | None:
    """The fence the bot alerts as unprotected-position (runtime/watch.py: at once for an
    operator fence, after `[alerts] fence_alert_after_seconds` for one that clears itself)."""
    for fence in sorted(status.fences, key=lambda f: f.kind):
        base = fence.kind.split(":", 1)[0]
        if base not in UNPROTECTED_FENCES:
            continue
        if base in OPERATOR_FENCES or contract.seconds_between(fence.since, now) >= alarm_after:
            return fence
    return None


def live_bids(quotes: QuotesV1 | None, now: datetime, max_age: Decimal) -> dict[str, Decimal]:
    """Each symbol's live bid, by the apps' rule (TickrKit `LivePrice`): none while the stream's
    last delivery (`stream_received_at`, or from an older bot the quote's own time) is older
    than `[api] live_quote_max_age_seconds`, and never a quote received before the stream last
    came up."""
    if quotes is None:
        return {}
    bids = {}
    for quote in quotes.quotes:
        connected = quotes.stream_connected_at
        if connected is not None and quote.received_at < connected:
            continue
        delivered = quotes.stream_received_at or quote.quoted_at
        if contract.seconds_between(delivered, now) <= max_age:
            bids[quote.symbol] = quote.bid
    return bids


def observe(status: StatusV1, account: AccountV1 | None, now: datetime,
            alarm_after: Decimal, bids: dict[str, Decimal] | None = None) -> Observation:
    """The content-state of `status`. A position's price and unrealized P&L are its live bid
    from `bids` and (bid - entry) x quantity, as the apps show them; without one, the broker's
    from `account` (None when missing or stale)."""
    held = sorted(status.positions, key=lambda p: p.symbol)
    broker = {} if account is None else {p.symbol: p for p in account.positions}
    live = bids or {}
    positions = []
    open_usd: Decimal | None = Decimal(0)
    for p in held:
        row = broker.get(p.symbol)
        bid = live.get(p.symbol)
        if bid is not None:
            last, unrealized = bid, (bid - p.entry_price) * p.quantity
        else:
            last = None if row is None else row.last_price
            unrealized = None if row is None else row.unrealized_pl_usd
        open_usd = None if open_usd is None or unrealized is None else open_usd + unrealized
        positions.append(ActivityPosition(
            p.symbol, last, p.stop.price, None,
            None if unrealized is None else cents(unrealized),
            p.stop.state is StopState.VERIFIED, p.stop.state is StopState.WATCHED))
    unverified = [p.symbol for p in held if p.stop.state is not StopState.VERIFIED]
    state, reason, alarm_symbol = ActivityState.OPEN, None, None
    fence = _alarm_fence(status, now, alarm_after) if unverified else None
    if not held:
        state = ActivityState.FLAT
    elif fence is not None:
        state, reason, alarm_symbol = ActivityState.ALARM, fence.code, unverified[0]
    elif status.entry_block is not None and status.entry_block.attention:
        state, reason = ActivityState.PAUSED, status.entry_block.cause
    # The day as the apps show it: today's closed trades (net, gross while fees are unknown)
    # plus every open position at the same price as its row; while any open position has no
    # price yet, the closed trades alone.
    result = status.result_today_net_usd
    closed = status.result_today_gross_usd if result is None else result
    day = cents(closed + (open_usd or 0))
    read = status.freshness.last_broker_read_at
    confirmed = _unix(read) if held and not unverified and read is not None else None
    content = ContentState(state, day, tuple(positions), None, reason, alarm_symbol,
                           _unix(status.written_at))
    # A closed trade is an event; the open positions' share moves with the prices, which only the
    # price refresh pushes.
    events = {"state": state.value, "day_pnl_cents": cents(closed), "reason_code": reason,
              "alarm_symbol": alarm_symbol,
              "positions": [[p.symbol, contract.to_jsonable(p.stop.price),
                             p.stop.state is StopState.VERIFIED,
                             p.stop.state is StopState.WATCHED] for p in held]}
    return Observation(content, events, confirmed)


def stamped(event: Event, content: dict[str, Any], now: int,
            live: LiveActivityConfig) -> dict[str, Any]:
    """`content` as pushed at `now`: `pushed_at` now, and `refresh_at` when the next push is due
    at the latest (the keep-alive's time); no next push is promised for an end, a silent alarm
    (no keep-alive runs while the bot is silent) or with keep-alives off."""
    due = (event is not Event.END and live.keepalive_seconds > 0
           and content.get("reason_code") != BOT_SILENT)
    return {**content, "pushed_at": now,
            "refresh_at": now + live.keepalive_seconds if due else None}


def payload(event: Event, content: dict[str, Any], now: int, live: LiveActivityConfig,
            channel: str | None = None) -> bytes:
    """The push body: aps {timestamp, event, content-state}, plus on start the attributes and the
    alert iOS needs to start an activity by push (and, with `channel`, the broadcast channel the
    new activity listens on: aps.input-push-channel), on start and update the stale date
    (`[live_activity] stale_after_seconds` on; none while keepalive_seconds is 0), and on end the
    dismissal date (`[live_activity] end_linger_seconds` after it; 0 = at once)."""
    attributes_type, linger_seconds = live.attributes_type, live.end_linger_seconds
    aps: dict[str, Any] = {"timestamp": now, "event": event.value,
                           "content-state": stamped(event, content, now, live)}
    if event is Event.START:
        aps["attributes-type"] = attributes_type
        aps["attributes"] = {}
        # Localized by the app (its String Catalog keys are these English texts, so an app
        # without the key shows the English text itself).
        aps["alert"] = {"title": {"loc-key": live.start_alert_title},
                        "body": {"loc-key": live.start_alert_body}}
        if channel is not None:
            aps["input-push-channel"] = channel
    if event is not Event.END and live.keepalive_seconds > 0:
        aps["stale-date"] = now + live.stale_after_seconds
    if event is Event.END:
        aps["dismissal-date"] = now + linger_seconds
    return json.dumps({"aps": aps}, separators=(",", ":"), sort_keys=True).encode("utf-8")


@dataclass(frozen=True)
class Sent:
    """What was last pushed, kept in the state file."""

    active: bool
    events: dict[str, Any]
    content: dict[str, Any]
    sent_at: int
    # Unix seconds of the last start pushed; None in a state file written before it was kept
    # (such an activity is never started again by `_restarts`).
    started_at: int | None = None
    # The broadcast channel the activity listens on, by APNs environment (`[live_activity]
    # channels`): made at its start, kept after its end until a later start retires it.
    channels: dict[str, str] = field(default_factory=dict)
    # Channels of ended activities waiting to be deleted: (environment, channel, end time in unix
    # seconds), deleted at a start `channel_delete_after_seconds` or more after that end.
    retired: tuple[tuple[str, str, int], ...] = ()
    # The push-to-start tokens known to the live activity, `short_hash` -> unix seconds of the
    # registration it is known by: the one a start went to, or the first one seen after a start
    # (the new token iOS gives after a start, which starts nothing). Only a later registration
    # of a known token starts the activity again (`_restarts`), and that one is then kept.
    start_tokens: dict[str, int] = field(default_factory=dict)


# Keys of a content-state that change on their own (every status write, every push), never a
# change worth a push.
CLOCK_KEYS = frozenset({"status_at", "pushed_at", "refresh_at"})


def _prices(content: dict[str, Any]) -> dict[str, Any]:
    """A pushed content-state without the keys that only follow the clock (`CLOCK_KEYS`)."""
    return {k: v for k, v in content.items() if k not in CLOCK_KEYS}


Journal = Callable[[str, dict[str, Any]], None]


def _retired(value: object) -> tuple[tuple[str, str, int], ...]:
    """The state file's `retired` ([environment, channel, ended unix], ...): absent or null is
    none; anything else malformed raises ValueError."""
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ValueError("retired")
    out = []
    for entry in value:
        if not (isinstance(entry, list) and len(entry) == 3
                and all(isinstance(v, str) and v for v in entry[:2])
                and isinstance(entry[2], int) and not isinstance(entry[2], bool)):
            raise ValueError("retired")
        out.append((entry[0], entry[1], entry[2]))
    return tuple(out)


def _same(data: bytes) -> Callable[[str | None], bytes]:
    """A push body that names no channel (every push but a start)."""
    return lambda _channel: data


class Publisher:
    def __init__(self, config: Config, client: ApnsClient, journal: Journal,
                 clock: Callable[[], datetime]) -> None:
        data = config.root / config.run.data_dir
        self._config = config
        self._live = config.live_activity
        self._client = client
        self._journal = journal
        self._clock = clock
        self._status_path = data / config.api.status_file
        self._account_path = data / config.api.account_file
        self._quotes_path = data / config.api.quotes_file
        self._state_path = data / self._live.state_file
        self._sent = self._load()
        # Why the last start found no device to push to, once journaled; None once a start had
        # one. A start with no device is never sent; the journal names a cause once until it
        # changes or a start is sent.
        self._no_start: str | None = None
        # The same for the silent alarm: why the last one found no device, once journaled.
        self._no_silent: str | None = None
        # The same for an update: why the last one found no device (a new activity whose update
        # token the app has not registered yet), once journaled; nothing is marked sent meanwhile.
        self._no_update: str | None = None
        # The keep-alive's own clock (unix seconds of the last one tried) and the outcome last
        # journaled for it: a keep-alive never moves `Sent.sent_at`, which the price refresh
        # reads, and is journaled only when its outcome changes. Not kept across a restart: the
        # first keep-alive after one may come early, with content already shown.
        self._kept_at: int | None = None
        self._kept_outcome: str | None = None
        # The keep-alive pushes counted in the UTC hour being counted (`KEPT_RECORD`), journaled
        # by the first keep-alive of a later hour or by an end; lost when the watchdog stops.
        self._kept_hour: str | None = None
        self._kept_counts: dict[str, int] = {}
        # The push-to-start registrations (token, time) last checked for a restart that started
        # nothing (`_restarts`): not read again until another one stands.
        self._checked: frozenset[tuple[str, datetime]] = frozenset()
        # The session calendar, read on first need (the bot's day, the silent footnote's
        # session crossing); None until read.
        self._calendar: SessionCalendar | None = None
        # Whether the last readable status said the bot stopped cleanly (`stopped`) with no
        # position open: only then may a flat card end without the silent alarm.
        self._stopped = False
        # When the bot wrote the last status read fresh (unix seconds): since then it is silent.
        self._status_at: int | None = None
        if self._sent is not None and isinstance(self._sent.content.get("status_at"), int):
            self._status_at = self._sent.content["status_at"]

    @property
    def live(self) -> bool:
        """Whether the state file says an activity is live (pushed started, not ended)."""
        return self._sent is not None and self._sent.active

    def recipients(self, event: Event) -> tuple[list[PushToken], list[str]]:
        """The app's tokens for `event` (`_recipients`), for the test activity."""
        return self._recipients(event)

    def _load(self) -> Sent | None:
        try:
            raw = json.loads(self._state_path.read_text("utf-8"))
            if raw.get("version") != STATE_VERSION:
                raise ValueError("version")
            started = raw.get("started_at")
            channels = contract.live_activity_channels(raw.get("channels"))
            retired = _retired(raw.get("retired"))
            known = raw.get("start_tokens", {})
            if not isinstance(known, dict) or not all(
                    isinstance(k, str) and type(v) is int for k, v in known.items()):
                raise ValueError("start_tokens")
            return Sent(bool(raw["active"]), dict(raw["events"]), dict(raw["content"]),
                        int(raw["sent_at"]), None if started is None else int(started),
                        channels, retired, dict(known))
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            # Unknown: start as if no activity is live (one may start twice), and say so.
            self._journal(RECORD, {"state_file": f"unreadable ({type(exc).__name__})"})
            return None

    def _save(self, sent: Sent) -> None:
        contract.write_atomic(self._state_path, json.dumps(
            {"version": STATE_VERSION, "active": sent.active, "events": sent.events,
             "content": sent.content, "sent_at": sent.sent_at, "started_at": sent.started_at,
             "channels": sent.channels, "retired": [list(r) for r in sent.retired],
             "start_tokens": sent.start_tokens},
            sort_keys=True))

    def _status(self, now: datetime) -> StatusV1 | None:
        """The status file when fresh; a readable one also sets when the bot last wrote it."""
        try:
            status = contract.read_status(self._status_path)
        except (FileNotFoundError, contract.ContractError, OSError):
            return None
        age = contract.seconds_between(status.written_at, now)
        self._stopped = status.bot_state is contract.BotState.STOPPED and not status.positions
        if age >= 0:
            self._status_at = _unix(status.written_at)
        return status if 0 <= age <= self._config.api.status_stale_seconds else None

    def _bids(self, now: datetime) -> dict[str, Decimal]:
        """The live bids of the quotes file; none when it is missing or unreadable."""
        try:
            quotes = contract.read_quotes(self._quotes_path)
        except (FileNotFoundError, contract.ContractError, OSError):
            return {}
        return live_bids(quotes, now, self._config.api.live_quote_max_age_seconds)

    def _account(self, now: datetime) -> AccountV1 | None:
        try:
            account = contract.read_account(self._account_path)
        except (FileNotFoundError, contract.ContractError, OSError):
            return None
        age = contract.seconds_between(account.read_at, now)
        return account if 0 <= age <= self._config.api.account_stale_seconds else None

    def step(self) -> Event | None:
        """One look; the event pushed, or None."""
        now = self._clock()
        unix = _unix(now)
        status = self._status(now)
        sent = self._sent
        active = sent is not None and sent.active
        silent_after = self._config.runtime.watchdog_status_stale_seconds
        if status is None:
            # Silent since the last status the bot wrote; when none was read since the watchdog
            # started (a state file without `status_at`), since the last push, whose content
            # came from a status fresh at that time.
            since = sent.sent_at if active and self._status_at is None else self._status_at
            if not active or since is None or unix - since <= silent_after:
                return None
            if self._stopped and not sent.content.get("positions"):
                # A clean stop while flat (stop-bot, a deploy): nothing to watch, never silent.
                return self._ended(sent, unix)
            if sent.events.get(SILENT):
                return self._crossed(sent, now, unix)
            return self._silent(sent, unix)
        seen = observe(status, self._account(now), now,
                       self._config.alerts.fence_alert_after_seconds, self._bids(now))
        confirmed = seen.confirmed_at
        if confirmed is None and active:
            confirmed = sent.content.get("stops_confirmed_at")
        content = replace(seen.content, stops_confirmed_at=confirmed)
        events = seen.events
        refresh = self._live.pnl_refresh_seconds
        keepalive = self._live.keepalive_seconds
        answering = None if sent is None else sent.events.get(ANSWERING)
        before = None if sent is None else {
            k: v for k, v in sent.events.items() if k != ANSWERING}
        restart: list[PushToken] = []
        workday = (self._live.all_day and status.bot_state is not contract.BotState.STOPPED
                   and self._workday(now))
        if not active:
            if content.state is ActivityState.FLAT and not workday:
                return None
            event = Event.START
        elif content.state is ActivityState.FLAT and not workday:
            event = Event.END
        elif sent.events.get(SILENT):
            event = Event.UPDATE
            if content.state is ActivityState.OPEN:
                content = replace(content, reason_code=BOT_ANSWERING)
                events = {**events, ANSWERING: unix}
        elif events != before:
            event = Event.UPDATE
        elif answering is not None and unix - answering >= silent_after:
            event = Event.UPDATE
        elif (answering is None and refresh > 0
              and unix - max(sent.sent_at, self._kept_at or 0) >= refresh
              and _prices(content.jsonable()) != _prices(sent.content)):
            event = Event.UPDATE
        elif answering is None and self._renewal_due(sent, unix):
            # iOS ends an activity 8 hours after its start: end it here, and the next look starts
            # a new one (not live, with the day still on).
            event = Event.END
        elif answering is None and (restart := self._restarts(sent, unix)):
            # Only when no end or update is due, nor the update that clears `bot_answering`:
            # those go to every update token first, and the start follows on a later look.
            event = Event.START
        elif (keepalive > 0 and unix - max(sent.sent_at, self._kept_at or 0)
              >= keepalive - self._config.api.poll_seconds):
            # One look early: the look after this one may already be past refresh_at, and the
            # card's countdown to refresh_at must not run out before the next push is sent.
            return self._keepalive(self._sent or sent, unix)  # with tokens `_restarts` added
        else:
            return None
        if event is Event.END:
            self._flush_kept()  # the ended activity's last hour, not left for the next day
        devices, failures = (restart, []) if restart else self._recipients(event)
        channels = {} if sent is None else sent.channels
        if event is Event.START and devices:
            channels, retired = self._open_channels(sent, active, devices, unix, failures)
        elif sent is not None:
            retired = sent.retired
        else:
            retired = ()
        if event is Event.START and not devices:
            # Nothing can start an activity: it stays not live, and the next look tries again.
            cause = "; ".join(failures) or NO_START_TOKEN
            if cause != self._no_start:
                self._no_start = cause
                self._journal(RECORD, {"event": event.value, "state": content.state.value,
                                       "sent": 0, "failures": [cause]})
            return None
        if event is Event.UPDATE and not devices and not channels:
            # A push-to-start made a new activity whose update token the app has not registered
            # yet (the old one is gone) and that listens on no channel: nothing is marked sent,
            # so the next look pushes the change once the token is there. The journal names the
            # cause once per wait.
            cause = "; ".join(failures) or NO_UPDATE_TOKEN
            if cause != self._no_update:
                self._no_update = cause
                self._journal(RECORD, {"event": event.value, "state": content.state.value,
                                       "sent": 0, "failures": [cause]})
            return None
        if event is Event.START:
            self._no_start = None
        self._no_update = None
        started = unix if event is Event.START else (None if sent is None else sent.started_at)
        # `self._sent`, not `sent`: `_restarts` may have added tokens it saw in this look.
        starts = {} if self._sent is None else self._sent.start_tokens
        if event is Event.START:
            # A start again keeps its registrations among the live activity's known tokens; a new
            # activity knows only its own.
            sent_to = {short_hash(d.token): _unix(d.registered_at) for d in devices}
            starts = {**starts, **sent_to} if active else sent_to
        self._sent = Sent(event is not Event.END, events,
                          stamped(event, content.jsonable(), unix, self._live), unix, started,
                          channels, retired, starts)
        self._save(self._sent)  # before the push: never pushed twice, also across a restart
        recovered = active and bool(sent.events.get(SILENT))
        # The start and a new state (open, paused, alarm) are shown at once: at priority 5 Apple
        # may hold them for minutes, leaving a cleared pause or alarm on screen. Price and row
        # changes go at `routine_priority`.
        moved = active and sent.content.get("state") != content.state.value
        urgent = (event is not Event.UPDATE or content.state is ActivityState.ALARM
                  or recovered or moved)
        routine = str(self._live.routine_priority)
        body = self._push(event, content, unix, PRIORITY_NOW if urgent else routine,
                          devices, failures, channels)
        if event is Event.UPDATE and body["sent"] == 0 and sent is not None and not channels:
            # Every token answered gone (410 or BadDeviceToken, so the client dropped it), as an
            # ended activity's does after a push-to-start: the phone still shows the last
            # delivered content, so the change waits for the new activity's token (the no-token
            # path above). Any other failure (an outage, 429, a bad key) keeps it marked sent:
            # never pushed again.
            left = {d.token for d in self._recipients(Event.UPDATE)[0]}
            if not left & {d.token for d in devices}:
                self._sent = sent
                self._save(sent)
        return event

    def _ended(self, sent: Sent, unix: int) -> Event | None:
        """The end of a flat activity whose bot stopped cleanly, with the last pushed content and
        the dismissal date; with no device to push to nothing is marked and the next look tries
        again."""
        devices, failures = self._recipients(Event.END)
        if not devices and not sent.channels:
            return None
        self._flush_kept()
        self._sent = replace(sent, active=False,
                             content=stamped(Event.END, sent.content, unix, self._live),
                             sent_at=unix)
        self._save(self._sent)  # before the push: never pushed twice, also across a restart
        data = payload(Event.END, sent.content, unix, self._live)
        self._send(Event.END, ActivityState(sent.content["state"]), _same(data), PRIORITY_NOW,
                   devices, failures, sent.channels)
        return Event.END

    def _keepalive(self, sent: Sent, unix: int) -> Event:
        """The last pushed content again at `routine_priority`: only its stale date, `pushed_at`
        and `refresh_at` move on, so a calm day never looks stale while the watchdog runs. The
        state file keeps the push's `pushed_at` and `refresh_at` (GET /live-activity serves
        them), nothing else; the journal
        gets a line only when the outcome (sent, or the failures met) differs from the last
        keep-alive's."""
        self._kept_at = unix
        self._sent = replace(sent, content=stamped(Event.UPDATE, sent.content, unix, self._live))
        self._save(self._sent)
        devices, failures = self._recipients(Event.UPDATE)
        if not devices and not sent.channels:
            failures = failures or [NO_UPDATE_TOKEN]
        data = payload(Event.UPDATE, sent.content, unix, self._live)
        state = ActivityState(sent.content["state"])
        self._kept_hour_at(unix)
        body = self._send(Event.UPDATE, state, _same(data), str(self._live.routine_priority),
                          devices, failures, sent.channels, record=False,
                          tally=self._count_kept)
        outcome = "; ".join(body["failures"])
        if outcome != self._kept_outcome:
            self._kept_outcome = outcome
            self._journal(RECORD, {**body, "keepalive": True})
        return Event.UPDATE

    def _kept_hour_at(self, unix: int) -> None:
        """The UTC hour the next keep-alive's pushes count into; the hour before is journaled."""
        hour = datetime.fromtimestamp(unix, UTC).strftime(KEPT_HOUR_FORMAT)
        if hour != self._kept_hour:
            self._flush_kept()
            self._kept_hour = hour

    def _count_kept(self, target: str, error: str | None) -> None:
        """Counts one keep-alive push to a `channel` or a `device` token by APNs's answer."""
        outcome = "taken" if error is None else (
            "throttled" if error.startswith(THROTTLED) else "other")
        key = f"{target}_{outcome}"
        self._kept_counts[key] = self._kept_counts.get(key, 0) + 1

    def _flush_kept(self) -> None:
        """Journals the counted hour's keep-alives (`KEPT_RECORD`), if any, and starts afresh."""
        if self._kept_hour is not None and self._kept_counts:
            self._journal(KEPT_RECORD, {"hour": self._kept_hour,
                                        **dict.fromkeys(KEPT_KEYS, 0), **self._kept_counts})
        self._kept_hour = None
        self._kept_counts = {}

    def _silent(self, sent: Sent, unix: int) -> Event | None:
        """The silent alarm: the last pushed content as an alarm with reason bot_silent and the
        time of the last fresh status, at priority 10; once per silence. With no device to push
        to, like a start, nothing is marked and the next look tries again."""
        devices, failures = self._recipients(Event.UPDATE)
        if not devices and not sent.channels:
            cause = "; ".join(failures) or NO_UPDATE_TOKEN
            if cause != self._no_silent:
                self._no_silent = cause
                self._journal(RECORD, {"event": Event.UPDATE.value,
                                       "state": ActivityState.ALARM.value, "sent": 0,
                                       "failures": [cause]})
            return None
        self._no_silent = None
        content = {**sent.content, "state": ActivityState.ALARM.value, "reason_code": BOT_SILENT,
                   "alarm_symbol": None, "status_at": self._status_at}
        content["silent_stops"] = self._silent_stops(content, datetime.fromtimestamp(unix, UTC))
        self._sent = replace(sent, active=True, events={**sent.events, SILENT: True},
                             content=stamped(Event.UPDATE, content, unix, self._live),
                             sent_at=unix)
        self._save(self._sent)  # before the push: never pushed twice, also across a restart
        data = payload(Event.UPDATE, content, unix, self._live)
        self._send(Event.UPDATE, ActivityState.ALARM, _same(data), PRIORITY_NOW, devices,
                   failures, sent.channels)
        return Event.UPDATE

    def _crossed(self, sent: Sent, now: datetime, unix: int) -> Event | None:
        """The silent alarm again, unchanged, at priority 10, once the regular session opened or
        closed since it was last pushed, so the app draws its time-dependent footnote again.
        Nothing when the calendar cannot say (outside its coverage, an unreadable file) or there
        is no device to push to: the next look tries again."""
        then = self._regular(datetime.fromtimestamp(sent.sent_at, UTC))
        here = self._regular(now)
        if then is None or here is None or then == here:
            return None
        devices, failures = self._recipients(Event.UPDATE)
        if not devices and not sent.channels:
            return None
        content = {**sent.content, "silent_stops": self._silent_stops(sent.content, now)}
        self._sent = replace(sent, content=stamped(Event.UPDATE, content, unix, self._live),
                             sent_at=unix)
        self._save(self._sent)  # before the push: never pushed twice, also across a restart
        data = payload(Event.UPDATE, content, unix, self._live)
        self._send(Event.UPDATE, ActivityState.ALARM, _same(data), PRIORITY_NOW, devices,
                   failures, sent.channels)
        return Event.UPDATE

    def _silent_stops(self, content: dict[str, Any], now: datetime) -> str | None:
        """The silent bot's footnote (contract.SilentStops): broker stops only when every
        position's stop is verified at the broker, none is watched by the bot, and the regular
        session is open now (a broker stop acts only then); null with no position."""
        positions = content.get("positions") or []
        if not positions:
            return None
        broker = (all(p.get("stop_verified") and not p.get("stop_watched") for p in positions)
                  and self._regular(now) is True)
        return (contract.SilentStops.BROKER if broker else contract.SilentStops.NONE).value

    def _renewal_due(self, sent: Sent, unix: int) -> bool:
        """Whether the live activity has stood `[live_activity] renew_after_seconds` since its
        start (0: never; never for a state file without a start time)."""
        renew = self._live.renew_after_seconds
        return renew > 0 and sent.started_at is not None and unix - sent.started_at >= renew

    def _workday(self, instant: datetime) -> bool:
        """Whether `instant` is in the bot's day: from the pre-market open to the extended close
        of a trading day. False on a weekend or a holiday, on a half day unless `[session]
        half_days_enabled` (the bot does not run then), and when the calendar cannot say: the
        card never claims the bot works on a day it does not."""
        try:
            if self._calendar is None:
                self._calendar = SessionCalendar.load(
                    (self._config.root / self._config.session.calendar_file).parent)
            day = self._calendar.day_at(instant)
        except CalendarRefused:
            return False
        if day.half_day and not self._config.session.half_days_enabled:
            return False
        return day.premarket_open <= instant < day.extended_close

    def _regular(self, instant: datetime) -> bool | None:
        """Whether `instant` is in a regular session: False on a weekend or holiday, None when
        the calendar cannot say."""
        try:
            if self._calendar is None:
                self._calendar = SessionCalendar.load(
                    (self._config.root / self._config.session.calendar_file).parent)
            return self._calendar.day_at(instant).in_regular_session(instant)
        except CalendarRefused as refused:
            closed = (CalendarCause.WEEKEND, CalendarCause.HOLIDAY)
            return False if refused.cause in closed else None

    def _restarts(self, sent: Sent, unix: int) -> list[PushToken]:
        """The push-to-start tokens to start the live activity again on: those registered after
        the last start and after every activity_update token, and standing for `[live_activity]
        restart_after_seconds`. The app sends its push-to-start token again at each launch with
        no activity showing, and an activity's update token as soon as one shows; a start token
        known to the activity (`Sent.start_tokens`), registered again with no update token after
        it, means no activity shows there (it was swiped away and the app could not start it
        again itself). So it is started again after every such launch, once per registration.
        A token's first registration is not taken as one: iOS gives a new push-to-start token
        after a start, which the app sends at once, and a card that listens on a broadcast
        channel has no update token to tell that it shows, so that token would start a showing
        activity again (and move its renewal). Each push-to-start token registered after the
        start is made known by its first registration seen, whatever follows it (saved in the
        state file with that registration's time), so only the app sending it again at a later
        launch with no card starts the activity; a registration already known never starts it,
        also after a restart of the watchdog.
        The wait covers an update token that arrives a few seconds late, so a showing activity
        is never started twice.

        Nothing while the state file has no start time or the wait is 0. The timing comes from
        one quiet read of the stored tokens (`ApnsClient.registered`), every update token
        counted; the start goes only to those of them the device list says are current
        (`ApnsClient.held`), checked once per registration. Nothing, and nothing marked
        checked, while either cannot be read: an unknown is never taken as no update token."""
        wait = self._live.restart_after_seconds
        if sent.started_at is None or wait == 0:
            return []
        try:
            stored = {k: t for k, t in self._client.registered().items()
                      if t.bundle_id == self._live.app_bundle_id}
        except NotifyError:
            return []
        known = dict(sent.start_tokens)
        for t in stored.values():
            if (t.kind is PushTokenKind.ACTIVITY_START and short_hash(t.token) not in known
                    and _unix(t.registered_at) > sent.started_at):
                known[short_hash(t.token)] = _unix(t.registered_at)  # first seen: starts nothing
        if known != sent.start_tokens:
            self._sent = replace(sent, start_tokens=known)
            self._save(self._sent)
        waiting = frozenset(
            (token, at) for token, at in _restartable(list(stored.values()), sent.started_at,
                                                      unix, wait)
            if short_hash(token) in known and _unix(at) > known[short_hash(token)])
        if waiting <= self._checked:
            return []
        try:
            held = self._client.held(stored)
        except NotifyError:
            return []
        self._checked = waiting
        return [t for t in held if t.kind is PushTokenKind.ACTIVITY_START
                and (t.token, t.registered_at) in waiting]

    def _recipients(self, event: Event) -> tuple[list[PushToken], list[str]]:
        """The app's tokens for `event`'s kind (start: push-to-start; update, end: the live
        activity's), and the failures met finding them."""
        kind = PushTokenKind.ACTIVITY_START if event is Event.START else (
            PushTokenKind.ACTIVITY_UPDATE)
        try:
            recipients = self._client.devices(kind)
        except NotifyError as exc:
            return [], [str(exc)]
        return ([d for d in recipients.tokens if d.bundle_id == self._live.app_bundle_id],
                list(recipients.failures))

    def _push(self, event: Event, content: ContentState, now: int, priority: str,
              devices: list[PushToken], failures: list[str],
              channels: dict[str, str]) -> dict[str, Any]:
        jsonable = content.jsonable()
        return self._send(event, content.state,
                          lambda channel: payload(event, jsonable, now, self._live, channel),
                          priority, devices, failures, channels)

    def _open_channels(self, sent: Sent | None, active: bool, devices: list[PushToken],
                       unix: int, failures: list[str]
                       ) -> tuple[dict[str, str], tuple[tuple[str, str, int], ...]]:
        """The channels a start names, by environment, and the retired ones left. A start again
        of the live activity (`_restarts`) keeps its channels; a new activity gets new ones, and
        the last one's channels are retired at its end time (`Sent.sent_at` of the end), then
        every retired channel `[live_activity] channel_delete_after_seconds` past its end is
        deleted. A channel is made for each environment of `devices` that has none; one APNs
        does not make leaves that environment's devices on the update-token way, its cause in
        `failures` (the start's journal line)."""
        # The switch decides only whether a new channel is made: a live card keeps listening on
        # its channels, and ended ones are still deleted, whatever it says.
        channels = dict(sent.channels) if active and sent is not None else {}
        retired = [] if sent is None else list(sent.retired)
        if not active and sent is not None:
            retired += [(env, channel, sent.sent_at) for env, channel in sent.channels.items()]
        left = []
        for env, channel, ended in retired:
            if unix - ended < self._live.channel_delete_after_seconds:
                left.append((env, channel, ended))
                continue
            try:
                self._client.delete_channel(env, self._live.app_bundle_id, channel)
            except NotifyError as exc:
                failures.append(f"channel {short_hash(channel)} of {env}: {exc}")
                left.append((env, channel, ended))
        if not self._live.channels:
            return channels, tuple(left)
        for env in sorted({device.environment for device in devices} - channels.keys()):
            try:
                channels[env] = self._client.create_channel(env, self._live.app_bundle_id,
                                                            CHANNEL_NO_STORAGE)
            except NotifyError as exc:
                failures.append(f"channel of {env}: {exc}")
        return channels, tuple(left)

    def _send(self, event: Event, state: ActivityState, data: Callable[[str | None], bytes],
              priority: str, devices: list[PushToken], failures: list[str],
              channels: dict[str, str], record: bool = True,
              tally: Callable[[str, str | None], None] | None = None) -> dict[str, Any]:
        """One push of `event` to each device, and, but for a start, one to each channel: the
        body of a start names the channel of the device's environment (`data(channel)`), every
        other push is the same body (`data(None)`). `tally` gets each push's target (`device` or
        `channel`) and its error (None when APNs took it)."""
        body: dict[str, Any] = {"event": event.value, "state": state.value,
                                "priority": priority, "sent": 0, "failures": list(failures)}
        start = event is Event.START
        for device in devices:
            error = self._client.send(
                device, data(channels.get(device.environment) if start else None),
                push_type=PUSH_TYPE, priority=priority, topic_suffix=TOPIC_SUFFIX)
            if tally is not None:
                tally("device", error)
            if error is None:
                body["sent"] += 1
            else:
                body["failures"].append(f"device {short_hash(device.token)}: {error}")
        if not start:
            for env, channel in sorted(channels.items()):
                error = self._client.broadcast(env, self._live.app_bundle_id, channel, data(None),
                                               push_type=PUSH_TYPE, priority=priority)
                if tally is not None:
                    tally("channel", error)
                if error is None:
                    body["sent"] += 1
                else:
                    body["failures"].append(f"channel {short_hash(channel)}: {error}")
        if event is Event.END:
            # The ended activity's update token takes no push again. Until the next activity
            # registers its own, the publisher would otherwise go on pushing updates to the old
            # one, and iOS, which throttles a burst of pushes and shows only the newest, can let
            # such an update win over the end: the old card stays on screen, frozen, beside the
            # next one.
            for device in devices:
                try:
                    self._client.retire(device.token)
                except NotifyError as exc:
                    body["failures"].append(f"device {short_hash(device.token)}: {exc}")
        if record:
            self._journal(RECORD, body)
        return body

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
    """The publisher's daemon thread when `[live_activity] enabled`; None otherwise."""
    if not config.live_activity.enabled:
        return None
    publisher = Publisher(config, client, journal, clock)
    thread = threading.Thread(target=publisher.run, args=(threading.Event(),),
                              name="live-activity", daemon=True)
    thread.start()
    return thread


TEST_RECORD = "live-activity-test"  # the printed line's record name
ACTIVE_REFUSED = ("refused: a real Live Activity is live (the state file says so); "
                  "test after it ends")


def test_activity(config: Config, client: ApnsClient, clock: Callable[[], datetime],
                  wait: Callable[[float], None], out: Journal) -> bool:
    """The test activity (`python -m tickr.runtime live-activity-test`): start an activity with an
    open, empty day on every device with a push-to-start token, then push `[live_activity]
    test_updates` priority 5 updates (update n shows n cents as the day's result), then end it,
    each step `test_seconds` after the last, the updates and the end to every device that
    registered the activity's update token by then. Never touches the publisher's state file, and
    refuses while it says an activity is live. Each step is one line to `out` (device hashes and
    causes only, the update number and the send time in unix seconds). True when every step
    reached a device."""
    live = config.live_activity
    publisher = Publisher(config, client, out, clock)
    if publisher.live:
        out(TEST_RECORD, {"event": Event.START.value, "sent": 0, "failures": [ACTIVE_REFUSED]})
        return False
    steps = [(Event.START, ActivityState.OPEN, 0, PRIORITY_NOW)]
    steps += [(Event.UPDATE, ActivityState.OPEN, n, PRIORITY_BUDGETED)
              for n in range(1, live.test_updates + 1)]
    steps.append((Event.END, ActivityState.FLAT, 0, PRIORITY_NOW))
    reached = []
    for event, state, number, priority in steps:
        if event is not Event.START:
            wait(float(live.test_seconds))
        content = ContentState(state, number, (), None, None, None)
        devices, failures = publisher.recipients(event)
        body: dict[str, Any] = {"event": event.value, "sent": 0, "failures": list(failures)}
        if event is Event.START and not devices and not failures:
            body["failures"].append(NO_START_TOKEN)
        now = _unix(clock())
        if event is Event.UPDATE:
            body["update"], body["sent_at"] = number, now
        data = payload(event, content.jsonable(), now, live)
        for device in devices:
            error = client.send(device, data, push_type=PUSH_TYPE, priority=priority,
                                topic_suffix=TOPIC_SUFFIX)
            if error is None:
                body["sent"] += 1
            else:
                body["failures"].append(f"device {short_hash(device.token)}: {error}")
        out(TEST_RECORD, body)
        reached.append(body["sent"] > 0)
        if not reached[0]:
            return False
    return all(reached)


PROBE_RECORD = "live-activity-channel-probe"  # the printed line's record name
PROBE_PRIORITIES = (PRIORITY_NOW, PRIORITY_BUDGETED)  # each probe interval at both priorities
THROTTLED = "HTTP 429"  # how ApnsClient.broadcast names APNs's TooManyRequests answer
PROBE_ACTIVE_REFUSED = ("refused: a real Live Activity is live (the state file says so); "
                        "probe after it ends")


def probe_channels(config: Config, client: ApnsClient, clock: Callable[[], datetime],
                   wait: Callable[[float], None], out: Journal) -> bool:
    """The channel probe (`python -m tickr.runtime live-activity-channel-probe`): for each APNs
    environment of the app's push-to-start tokens, each priority of `PROBE_PRIORITIES` and each
    `[live_activity] probe_intervals_seconds`, a channel of its own that no card listens on gets
    `probe_pushes` flat updates that far apart and is deleted, also when the run is stopped
    midway. One line per step: how many APNs took, how many it answered 429, at which push the
    first 429 came, and any other answers (channel ids by hash only). Measures the broadcast
    rate APNs takes on one channel, which Apple does not publish. Refuses while the state file
    says a card is live, read again before each push, and stops (deleting the step's channel)
    once it does, so a card's pushes and the probe's never share a window. True when every
    channel was made and deleted."""
    live = config.live_activity

    def card_live() -> bool:
        return Publisher(config, client, out, clock).live

    if card_live():
        out(PROBE_RECORD, {"failures": [PROBE_ACTIVE_REFUSED]})
        return False
    devices, failures = Publisher(config, client, out, clock).recipients(Event.START)
    environments = sorted({device.environment for device in devices})
    if not environments:
        out(PROBE_RECORD, {"failures": failures or [NO_START_TOKEN]})
        return False
    clean = True
    for environment in environments:
        for priority in PROBE_PRIORITIES:
            for interval in live.probe_intervals_seconds:
                if card_live():
                    out(PROBE_RECORD, {"failures": [PROBE_ACTIVE_REFUSED]})
                    return False
                body: dict[str, Any] = {"environment": environment, "priority": priority,
                                        "interval_seconds": interval, "pushes": live.probe_pushes,
                                        "taken": 0, "throttled": 0, "first_throttled": None,
                                        "other": []}
                try:
                    channel = client.create_channel(environment, live.app_bundle_id,
                                                    CHANNEL_NO_STORAGE)
                except NotifyError as exc:
                    out(PROBE_RECORD, {**body, "other": [str(exc)]})
                    clean = False
                    continue
                try:
                    stopped = _probe_step(client, live, environment, channel, priority, interval,
                                          body, clock, wait, card_live)
                finally:
                    # Also when stopped midway: no channel is left at APNs, the counts are printed.
                    try:
                        client.delete_channel(environment, live.app_bundle_id, channel)
                    except NotifyError as exc:
                        body["other"].append(f"channel {short_hash(channel)} not deleted: {exc}")
                        clean = False
                    out(PROBE_RECORD, body)
                if stopped:
                    out(PROBE_RECORD, {"failures": [PROBE_ACTIVE_REFUSED]})
                    return False
    return clean


def _probe_step(client: ApnsClient, live: LiveActivityConfig, environment: str, channel: str,
                priority: str, interval: int, body: dict[str, Any],
                clock: Callable[[], datetime], wait: Callable[[float], None],
                card_live: Callable[[], bool]) -> bool:
    """One probe step's broadcasts on `channel`, counted into `body`; True when it stopped
    because a card went live."""
    for number in range(1, live.probe_pushes + 1):
        if number > 1:
            wait(float(interval))
            if card_live():
                return True
        content = ContentState(ActivityState.FLAT, number, (), None, None, None)
        data = payload(Event.UPDATE, content.jsonable(), _unix(clock()), live)
        error = client.broadcast(environment, live.app_bundle_id, channel, data,
                                 push_type=PUSH_TYPE, priority=priority)
        if error is None:
            body["taken"] += 1
        elif error.startswith(THROTTLED):
            body["throttled"] += 1
            body["first_throttled"] = body["first_throttled"] or number
        else:
            body["other"].append(f"push {number}: {error}")
    return False


def _restartable(tokens: list[PushToken], started_at: int, unix: int,
                 wait: int) -> frozenset[tuple[str, datetime]]:
    """The push-to-start registrations among `tokens` newer than `started_at` and than every
    activity_update token among them, standing for `wait` seconds at `unix`."""
    after = max([started_at, *(_unix(t.registered_at) for t in tokens
                               if t.kind is PushTokenKind.ACTIVITY_UPDATE)])
    return frozenset((t.token, t.registered_at) for t in tokens
                     if t.kind is PushTokenKind.ACTIVITY_START
                     and after < _unix(t.registered_at) <= unix - wait)
