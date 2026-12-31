"""Owner alerts (spec section 11): a Telegram message to the owner's chat and a line in the
alerts feed file (`[alerts] feed_file`), which a Claude session waits on, and the apps' APNs push
(`ApnsNotifier`). `[alerts] main_channel` names the one that must be there: Telegram, or the push on
a server whose user has no Telegram bot. The other is an extra one.

`Alerter.alert(kind, text)` never raises and never retries. It returns an `AlertOutcome` that the
caller always writes to its journal, whether the notification was shown, suppressed as a repeat,
or could not be delivered. Repeats of the same kind and text inside the configured window are
suppressed so that a condition that persists does not flood the owner. The owner's routing
(`runtime/alert_routing.py`) may turn a kind off on some channels; critical kinds are never off,
and what was skipped is named in the outcome.

Alert text must never contain a secret value: callers pass variable NAMES, never contents.
The Telegram bot token and chat id are personal data: only the variable NAMES are configuration
(`[alerts] bot_token_variable`, `chat_id_variable`); the values are read from the
environment at the moment of one send and never stored, logged or put in an error text. The
channel is off while neither variable is set.
APNs push to the Tickr apps works the same way: `[alerts] apns_*_variable` NAME the key id, team
id and the path of the .p8 signing key; the key is read from that path only to sign a provider
token and is never logged. The apps' device tokens are personal data (`runtime/push_tokens.py`):
an error names a device by `short_hash` only.
"""

from __future__ import annotations

import base64
import json
import os
import queue
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol

from tickr.api.contract import PushTokenKind
from tickr.config import AlertsConfig, Config
from tickr.runtime.push_tokens import (
    Key,
    PushToken,
    PushTokenStore,
    StoreError,
    short_hash,
    stderr_note,
)

if TYPE_CHECKING:
    from cryptography.hazmat.primitives.asymmetric import ec

# h2 and cryptography are imported inside the APNs code path only (signing, sending, the key
# check), so the bot, the watchdog and the API import this module on a machine without them
# and only a configured push needs them.

FEED = "feed"
TELEGRAM = "telegram"
PUSH = "push"
NOTIFIER = "notifier"  # name of a single channel given to Alerter


class AlertKind(StrEnum):
    """Every alert the owner can receive (spec section 11). Values are stable journal names."""

    UNPROTECTED_POSITION = "unprotected-position"
    STOP_REJECTED = "stop-rejected"
    # A closing order was refused; the stop is back and the operator must look.
    EXIT_REFUSED = "exit-refused"
    UNKNOWN_ORDER_STATUS = "unknown-order-status"
    FOREIGN_EXPOSURE = "foreign-exposure"
    BROKER_READS_FAILING = "broker-reads-failing"
    STREAM_LOST_WITH_POSITION = "stream-lost-with-position"
    # The Massive market stream has had no live connection for [alerts]
    # fence_alert_after_seconds: no new entries, and a bot-watched stop goes blind if it stays
    # down for [session] extended_stream_down_blind_seconds.
    MARKET_FEED_DOWN = "market-feed-down"
    DAILY_CEILING_REACHED = "daily-ceiling-reached"
    BOT_CRASHED = "bot-crashed"
    BOT_DID_NOT_START = "bot-did-not-start"
    # Added to the spec list by review of #13: SIGTERM forwarded, bot still running.
    BOT_DID_NOT_STOP = "bot-did-not-stop"
    PREFLIGHT_FAILED = "preflight-failed"
    TOKEN_NEEDS_CONFIRMATION = "token-needs-confirmation"
    # The observer queue overflowed: observers are switched off for the run (trading goes on).
    OBSERVERS_STOPPED = "observers-stopped"
    # The active strategy or its settings version (backlog S3) was refused at start: the bot
    # protects and reconciles, but opens no entries this run.
    STRATEGY_NOT_LOADED = "strategy-not-loaded"
    # Broker reads after the flatten time (plus grace) still show our position or order.
    NOT_FLAT_AFTER_FLATTEN = "not-flat-after-flatten"
    # Raised by the separate watchdog job (runtime/watchdog.py), which outlives a crashed bot:
    # broker reads after the flatten time show any position or any open order;
    WATCHDOG_NOT_FLAT = "watchdog-not-flat"
    # the watchdog could not tell (broker read, database or calendar failed);
    WATCHDOG_CANNOT_CHECK = "watchdog-cannot-check"
    # during the session the bot process is not running while the database shows an open trade.
    BOT_DOWN_WITH_OPEN_TRADE = "bot-down-with-open-trade"
    # at any hour the bot is not running (or hung) although its last status was not a clean stop;
    BOT_DOWN = "bot-down"
    # at any hour the bot's data disk has less free space than [runtime] disk_warn_free_mb;
    DISK_LOW = "disk-low"
    # near the flatten time the watchdog started the bot job (once a day) so it flattens;
    WATCHDOG_RESTARTED_BOT = "watchdog-restarted-bot"
    # it would have, but may not (stop marker present, restart record unreadable, day unknown);
    WATCHDOG_RESTART_REFUSED = "watchdog-restart-refused"
    # the restart failed: the command failed, or at a later check the bot is still down or the
    # broker is still not flat. The loudest watchdog alert: act by hand now.
    WATCHDOG_RESTART_FAILED = "watchdog-restart-failed"
    # A closing order is still not filled [orders] max_exit_seconds after it was sent.
    EXIT_NOT_FILLED = "exit-not-filled"
    # A close (session flatten or any other exit) was due outside the regular session: no
    # MARKET order was sent and the stop stays; the owner closes by hand (fence market-closed).
    FLATTEN_AFTER_CLOSE = "flatten-after-close"
    # A finished order with fills still has no recorded broker fees after
    # [orders] fees_unknown_alert_seconds: today's money is unknown, so entries are refused.
    FEES_UNKNOWN = "fees-unknown"
    # The account's cash activity proved an order's recorded fees wrong; they were replaced.
    FEES_CORRECTED = "fees-corrected"
    # Raised by the API at its start: it holds a credential variable (it must hold none; the
    # chart feed holds the chart's keys): its compose service is stale or hand-edited.
    API_CREDENTIALS_UNEXPECTED = "api-credentials-unexpected"
    # A change of config/bot.toml the running bot did not adopt: invalid or unreadable, looser
    # protection, or a setting outside live protection (runtime/liveprotection.py).
    PROTECTION_CHANGE_IGNORED = "protection-change-ignored"
    # Raised by the API when a client address used up its failed-authentication budget on the
    # remote port (device token or POST /pair), or every new address is refused because the
    # address table is full of recent failures (api/authlimit.py).
    REMOTE_AUTH_BLOCKED = "remote-auth-blocked"
    # Raised by the API for each accepted entry-stop "off" or start-bot: the device (by name),
    # the port and the time, so a stolen device token shows up at once.
    RISK_COMMAND_USED = "risk-command-used"
    # Raised by the API when a device signs in with an account grant, signs out, or is signed out
    # because a retired refresh token came back: whoever controls tickr-auth's signing key could
    # sign a device in, so every new device shows up at once.
    DEVICE_SESSION = "device-session"
    # Raised by the API when tickr-auth says that a recovery of an account was started: after its
    # wait, whoever has the account's mailbox sets it up anew, unless somebody cancels.
    ACCOUNT_RECOVERY = "account-recovery"
    # Raised by the API when its standing with tickr-auth's authority changes (api/authpoll.py):
    # not set up, unreadable, distrusted as a whole, stale, accounts blocked, or restored.
    # While any but "restored" holds, tickr.bot sign-ins are refused.
    AUTH_AUTHORITY = "auth-authority"
    # Raised by the watchdog once a trading day at [runtime] operator_hold_reminder_local while the
    # operator's stop or entry-stop, or the bot's stops-refused block, is in force. A reminder
    # only: nothing is cleared.
    OPERATOR_HOLD = "operator-hold"


class Delivery(StrEnum):
    SHOWN = "shown"
    SUPPRESSED_REPEAT = "suppressed-repeat"
    NO_NOTIFIER = "no-notifier"
    SENDING = "sending"  # background channels only; their outcomes follow
    FAILED = "failed"
    # The owner's routing turned this kind off on every channel this process has.
    ROUTED_OFF = "routed-off"


class NotifyError(Exception):
    """The notification could not be shown; the message says why."""


class NoRecipient(NotifyError):
    """The channel has nobody to send to and already said so in this process (the apps' push
    before any device registered). Nothing is sent; the alert gets no outcome for this channel,
    so the journal names the empty channel once, not on every alert."""


class Notifier(Protocol):
    """One alert delivery channel (`TelegramNotifier`, `FeedNotifier`), or several at once
    (`Channels`). `default_notifier` chooses them for the bot and the watchdog alike."""

    def notify(self, title: str, text: str) -> None:
        """Show one notification or raise NotifyError."""


# Telegram Bot API protocol constants: the method, its JSON fields and the HTTPS scheme.
TELEGRAM_SCHEME = "https"
TELEGRAM_METHOD = "sendMessage"
# No link preview: every alert names Tickr.bot, which Telegram would turn into a site card.
TELEGRAM_NO_PREVIEW = {"is_disabled": True}
HTTP_OK = 200
Opener = Callable[[urllib.request.Request, float], Any]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A 3xx answer is refused, never followed: the bot token is in the request path."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


_OPENER = urllib.request.build_opener(_NoRedirect())


def _open(request: urllib.request.Request, timeout: float) -> Any:
    return _OPENER.open(request, timeout=timeout)


def telegram_on(config: AlertsConfig, environ: Mapping[str, str]) -> bool:
    """Whether the owner set up Telegram: either variable is present (presence only). Neither
    present = the channel is off; one alone is a half setup that preflight refuses."""
    return any(environ.get(name) for name in (config.bot_token_variable, config.chat_id_variable)
               if name)


def telegram_missing(config: AlertsConfig, environ: Mapping[str, str]) -> list[str]:
    """NAMES of the Telegram variables not set (empty when it is off or complete). Presence
    only: the values are compared with "" and never stored, printed or returned."""
    if not telegram_on(config, environ):
        return []
    return [name for name in (config.bot_token_variable, config.chat_id_variable)
            if not environ.get(name)]


class TelegramNotifier:
    """One Telegram message to the owner's chat (HTTPS POST to the Bot API), so the owner is
    told away from the desk. One attempt per alert, never retried. Errors name the failure kind
    or the HTTP status only: the request address holds the bot token."""

    def __init__(self, config: AlertsConfig, environ: Mapping[str, str] = os.environ,
                 opener: Opener = _open) -> None:
        self._config = config
        self._environ = environ
        self._timeout = float(config.notification_timeout_seconds)
        self._opener = opener

    def notify(self, title: str, text: str) -> None:
        try:
            self._send(title, text)
        except NotifyError:
            raise
        except Exception as exc:  # noqa: BLE001 - a Telegram failure never breaks the caller
            # Only the type: the message or the traceback of an unexpected error may hold the
            # request address (with the token) or the chat id. `from None` drops the chain.
            raise NotifyError(f"telegram failed: {type(exc).__name__}") from None

    def _send(self, title: str, text: str) -> None:
        missing = telegram_missing(self._config, self._environ)
        if missing:
            raise NotifyError("telegram-missing: " + ", ".join(missing) + " not set")
        token = self._environ[self._config.bot_token_variable]
        body = json.dumps({"chat_id": self._environ[self._config.chat_id_variable],
                           "text": f"{title}\n{text}",
                           "link_preview_options": TELEGRAM_NO_PREVIEW}).encode()
        url = f"{TELEGRAM_SCHEME}://{self._config.telegram_host}/bot{token}/{TELEGRAM_METHOD}"
        request = urllib.request.Request(url, data=body, method="POST",
                                         headers={"Content-Type": "application/json"})
        try:
            with self._opener(request, self._timeout) as response:
                status = response.status
        except urllib.error.HTTPError as exc:
            raise NotifyError(f"telegram answered HTTP {exc.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise NotifyError(f"telegram did not answer: {type(exc).__name__}") from None
        if status != HTTP_OK:
            raise NotifyError(f"telegram answered HTTP {status}")


# APNs protocol constants (Apple, "Sending notification requests to APNs" and "Establishing a
# token-based connection to APNs"): HTTPS port, HTTP/2 by ALPN, the request path, the headers and
# answers this sender reads, and the ES256 provider token (a JWT signed with P-256 and SHA-256,
# its signature the raw 32-byte r and s).
APNS_PORT = 443
APNS_ALPN = "h2"
APNS_PATH = "/3/device/"
APNS_PUSH_TYPE = "alert"
APNS_PRIORITY = "10"  # deliver at once (alerts are never deferred to save power)
APNS_SOUND = "default"
APNS_CRITICAL_LEVEL = "time-sensitive"  # breaks through Focus; iOS uses "active" until allowed
APNS_GONE = 410  # the device token is no longer active for the topic
APNS_BAD_DEVICE_TOKEN = "BadDeviceToken"
APNS_EXPIRED_TOKEN = "ExpiredProviderToken"
APNS_REASON = re.compile(r"^[A-Za-z]{1,64}$")  # Apple's reasons are one CamelCase word
# Apple, "Sending broadcast push notification requests to APNs" and "Sending channel management
# requests to APNs": a Live Activity's broadcast push goes to the push host at this path plus the
# bundle id, naming its channel in the header below; a channel is made (201, its id in that same
# header of the answer) and deleted (204) at the channel path on the environment's management
# host. The channel's push type, Apple's spelling.
APNS_BROADCAST_PATH = "/4/broadcasts/apps/"
APNS_CHANNELS_PATH = "/1/apps/{bundle}/channels"
APNS_CHANNEL_HEADER = "apns-channel-id"
APNS_EXPIRATION_HEADER = "apns-expiration"
APNS_NO_EXPIRATION = "0"  # deliver once, store nothing (the only value a no-storage channel takes)
APNS_CHANNEL_PUSH_TYPE = "LiveActivity"
APNS_CREATED = 201
APNS_DELETED = 204
APNS_NOT_FOUND = 404  # a channel delete that finds none: it is gone all the same
# A channel id as APNs gives it: base64 (Apple: "don't make assumptions on the channel ID size").
APNS_CHANNEL_ID = re.compile(r"^[A-Za-z0-9+/=_-]+$")
JWT_ALGORITHM = "ES256"
ES256_COORDINATE_BYTES = 32
H2_READ_BYTES = 65535  # one socket read: the HTTP/2 default flow-control window


def apns_names(config: AlertsConfig) -> tuple[str, str, str]:
    return (config.apns_key_id_variable, config.apns_team_id_variable,
            config.apns_key_variable)


def apns_on(config: AlertsConfig, environ: Mapping[str, str]) -> bool:
    """Whether the owner set up APNs: any of its variables is present (presence only). None
    present = the push channel is off; some alone is a half setup that preflight refuses."""
    return any(environ.get(name) for name in apns_names(config) if name)


def apns_missing(config: AlertsConfig, environ: Mapping[str, str]) -> list[str]:
    """NAMES of the APNs variables not set (empty when it is off or complete). Presence only."""
    if not apns_on(config, environ):
        return []
    return [name for name in apns_names(config) if not environ.get(name)]


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def sign_provider_token(key: ec.EllipticCurvePrivateKey, key_id: str, team_id: str,
                        issued_at: int) -> str:
    """The APNs provider token: an ES256 JWT {alg, kid} . {iss, iat}."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    header = _b64url(json.dumps({"alg": JWT_ALGORITHM, "kid": key_id},
                                separators=(",", ":")).encode())
    claims = _b64url(json.dumps({"iss": team_id, "iat": issued_at},
                                separators=(",", ":")).encode())
    signing_input = f"{header}.{claims}".encode("ascii")
    r, s = decode_dss_signature(key.sign(signing_input, ec.ECDSA(hashes.SHA256())))
    signature = (r.to_bytes(ES256_COORDINATE_BYTES, "big")
                 + s.to_bytes(ES256_COORDINATE_BYTES, "big"))
    return f"{header}.{claims}.{_b64url(signature)}"


def load_key(encoded: str) -> ec.EllipticCurvePrivateKey:
    """The APNs signing key from its variable's value: Apple's .p8 file base64-encoded on one
    line (`base64 -i AuthKey_<key id>.p8`), so it fits the env file and the server's secret.
    Errors name the failure kind only, never the content. Preflight calls it too, so a wrong
    key refuses the start, not the first alert."""
    from cryptography.exceptions import UnsupportedAlgorithm
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    try:
        data = base64.b64decode(encoded.strip(), validate=True)
    except ValueError:  # binascii.Error is a ValueError
        raise NotifyError("apns-key-unreadable: not base64") from None
    try:
        key = serialization.load_pem_private_key(data, password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        raise NotifyError("apns-key-invalid: not a PEM private key") from None
    if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != ec.SECP256R1.name:
        raise NotifyError("apns-key-invalid: not a P-256 key")
    return key


class ProviderToken:
    """The signed provider token, reused for `[alerts] apns_token_lifetime_seconds` (below
    Apple's one hour) and signed again after that, or when a variable changes. Thread-safe: the
    background sends share it."""

    def __init__(self, config: AlertsConfig, environ: Mapping[str, str],
                 clock: Callable[[], float] = time.time) -> None:
        self._config = config
        self._environ = environ
        self._clock = clock
        self._lock = threading.Lock()
        self._cached: tuple[tuple[str, str, str], float, str] | None = None

    def get(self) -> str:
        """The token; NotifyError when the key cannot be read or is not a P-256 key."""
        names = apns_names(self._config)
        ids = (self._environ[names[0]], self._environ[names[1]], self._environ[names[2]])
        now = self._clock()
        with self._lock:
            if self._cached is not None:
                cached_ids, issued_at, token = self._cached
                if (cached_ids == ids
                        and now - issued_at < self._config.apns_token_lifetime_seconds):
                    return token
            issued = int(now)
            token = sign_provider_token(load_key(ids[2]), ids[0], ids[1], issued)
            self._cached = (ids, issued, token)
            return token

    def forget(self) -> None:
        """APNs said the token expired: the next send signs a new one."""
        with self._lock:
            self._cached = None


# One HTTP/2 POST: (host, path, headers, body, timeout seconds) -> (status, response body).
Transport = Callable[[str, str, list[tuple[str, str]], bytes, float], tuple[int, bytes]]
# One HTTP/2 request that also answers with its headers: (method, host[:port], path, headers,
# body, timeout seconds) -> (status, response headers, response body); the channel management.
Request = Callable[[str, str, str, list[tuple[str, str]], bytes, float],
                   tuple[int, dict[str, str], bytes]]
Connect = Callable[[str, float], Any]


def _tls_connect(authority: str, timeout: float) -> ssl.SSLSocket:
    """A TLS connection agreeing to HTTP/2 to `authority`, "host" (port 443) or "host:port"."""
    host, _, port = authority.partition(":")
    context = ssl.create_default_context()
    context.set_alpn_protocols([APNS_ALPN])
    raw = socket.create_connection((host, int(port) if port else APNS_PORT), timeout=timeout)
    try:
        sock = context.wrap_socket(raw, server_hostname=host)
    except BaseException:
        raw.close()
        raise
    if sock.selected_alpn_protocol() != APNS_ALPN:
        sock.close()
        raise NotifyError("apns did not agree to HTTP/2")
    return sock


def h2_post(host: str, path: str, headers: list[tuple[str, str]], body: bytes,
            timeout: float, connect: Connect = _tls_connect) -> tuple[int, bytes]:
    """One POST on a new HTTP/2 connection, closed after the answer (`h2_request`)."""
    status, _headers, data = h2_request("POST", host, path, headers, body, timeout, connect)
    return status, data


def h2_request(method: str, authority: str, path: str, headers: list[tuple[str, str]],
               body: bytes, timeout: float,
               connect: Connect = _tls_connect) -> tuple[int, dict[str, str], bytes]:
    """One request on a new HTTP/2 connection to `authority` ("host" or "host:port"), closed
    after the answer: its status, its headers and its body. Raises NotifyError (the stream or
    connection ended without an answer, or an answer without a numeric status), OSError or an
    h2 error."""
    import h2.config
    import h2.connection
    import h2.events
    sock = connect(authority, timeout)
    try:
        conn = h2.connection.H2Connection(
            h2.config.H2Configuration(client_side=True, header_encoding="utf-8"))
        conn.initiate_connection()
        stream = conn.get_next_available_stream_id()
        conn.send_headers(stream, [(":method", method), (":scheme", "https"),
                                   (":authority", authority), (":path", path), *headers,
                                   ("content-length", str(len(body)))])
        conn.send_data(stream, body, end_stream=True)
        sock.sendall(conn.data_to_send())
        status: int | None = None
        answered_headers: dict[str, str] = {}
        data = bytearray()
        while True:
            chunk = sock.recv(H2_READ_BYTES)
            if not chunk:
                raise NotifyError("apns closed the connection before answering")
            for event in conn.receive_data(chunk):
                if isinstance(event, h2.events.ResponseReceived) and event.stream_id == stream:
                    answered_headers = {str(k): str(v) for k, v in event.headers}
                    answered = answered_headers.get(":status")
                    if not (isinstance(answered, str) and answered.isdigit()):
                        raise NotifyError("apns answered without a numeric status")
                    status = int(answered)
                elif isinstance(event, h2.events.DataReceived) and event.stream_id == stream:
                    data += event.data
                    conn.acknowledge_received_data(event.flow_controlled_length, stream)
                elif isinstance(event, h2.events.StreamEnded) and event.stream_id == stream:
                    if status is None:
                        raise NotifyError("apns ended the stream without a status")
                    return status, answered_headers, bytes(data)
                elif isinstance(event, h2.events.StreamReset) and event.stream_id == stream:
                    raise NotifyError(f"apns reset the stream (HTTP/2 error {event.error_code})")
                elif isinstance(event, h2.events.ConnectionTerminated):
                    raise NotifyError(f"apns closed the connection (HTTP/2 error "
                                      f"{event.error_code})")
            pending = conn.data_to_send()
            if pending:
                sock.sendall(pending)
    finally:
        sock.close()


def apns_payload(kind: str | None, title: str, text: str, critical: bool,
                 localized: bool = False) -> bytes:
    """The notification: alert title and body with the default sound, grouped by kind
    (`thread-id`, and `kind` for the app); a critical kind is time-sensitive. `localized`: a
    fixed text the apps translate, so the title and body are also their String Catalog keys
    (`title-loc-key`, `loc-key`; an app without the key shows the English text)."""
    alert: dict[str, str] = {"title": title, "body": text}
    if localized:
        alert |= {"title-loc-key": title, "loc-key": text}
    aps: dict[str, Any] = {"alert": alert, "sound": APNS_SOUND}
    body: dict[str, Any] = {"aps": aps}
    if kind is not None:
        aps["thread-id"] = kind
        body["kind"] = kind
    if critical:
        aps["interruption-level"] = APNS_CRITICAL_LEVEL
    return json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8")


def _apns_reason(body: bytes) -> str:
    """Apple's reason word from an error answer, or "" (anything else is never echoed)."""
    try:
        reason = json.loads(body).get("reason")
    except (ValueError, AttributeError):
        return ""
    return reason if isinstance(reason, str) and APNS_REASON.match(reason) else ""


def _never_critical(_kind: str) -> bool:
    return False


class Recipients(NamedTuple):
    """`ApnsClient.devices`: the tokens to push to, what went wrong on the way (never a
    token), and whether live tokens of the spared sign-in were left out."""

    tokens: list[PushToken]
    failures: tuple[str, ...]
    spared: bool = False


# Told the names of the devices whose push tokens a sender just dropped because their sign-in
# ended (`ApnsClient.devices`); `ended_to_feed` is the one used outside tests.
EndedSink = Callable[[tuple[str, ...]], None]
# The product name every alert title starts with (Telegram, push, the alerts feed): the one source
# for the API, the runtime commands and `tickr run`. Internal names (package, services) stay Tickr.
ALERT_TITLE = "Tickr.bot"
# The feed line's title for an ended sign-in: the watchdog relays a feed line whose title ends
# with " device-session" (`watchdog._relayed_text`), as the API's own device-session alerts.
ENDED_TITLE = f"{ALERT_TITLE}: {AlertKind.DEVICE_SESSION.value}"


def _ignore_ended(_names: tuple[str, ...]) -> None:
    return None


def ended_to_feed(feed: Path) -> EndedSink:
    """One `device-session` line per device in the alerts feed: its sign-in ended because it
    stopped refreshing, so nothing is pushed to it again. The watchdog relays the line to the
    owner. Raises NotifyError when the feed cannot be written."""
    def sink(names: tuple[str, ...]) -> None:
        notifier = FeedNotifier(feed)
        for name in names:
            notifier.notify(ENDED_TITLE, (
                f"device {name!r} signed out: it stopped refreshing, so its sign-in ended and "
                "nothing is pushed to it any more; it signs in again to get alerts back"))
    return sink


class ApnsClient:
    """One APNs POST to one registered device of the Tickr apps (`push_tokens.PushTokenStore`),
    to the APNs host of its build's environment, and only for a bundle id in `[alerts]
    apns_topics`; shared by the alert push (`ApnsNotifier`) and the Live Activity publisher
    (`runtime/live_activity.py`). One attempt, never retried. A token APNs says is gone (410, or
    BadDeviceToken) is removed and the removal named in the error, which the caller journals.
    A token whose device is signed out (`PushToken.expires_at`) is never a recipient and is
    dropped (`devices`). Errors name the device by `short_hash`, the HTTP status and Apple's
    reason only: never a device token, the key or the provider token."""

    def __init__(self, config: AlertsConfig, store: PushTokenStore,
                 environ: Mapping[str, str] = os.environ, transport: Transport = h2_post,
                 clock: Callable[[], float] = time.time,
                 ended: EndedSink = _ignore_ended, request: Request = h2_request) -> None:
        self._config = config
        self._ended = ended
        self._store = store
        self._environ = environ
        self._transport = transport
        self._request = request
        self._timeout = float(config.notification_timeout_seconds)
        self._clock = clock
        self._provider = ProviderToken(config, environ, clock)

    def devices(self, kind: PushTokenKind,
                note: Callable[[str], None] | None = None,
                spare: str | None = None) -> Recipients:
        """The live registered tokens of `kind`, in a stable order: the one place every APNs
        sender (alerts, Live Activity) takes its recipients from. Tokens whose device's sign-in
        has ended are left out and dropped from the store, and the devices whose tokens this
        call dropped are told to `ended` once; a failed drop or report is named in `failures`,
        the tokens are left out all the same. NotifyError while APNs is not set up
        or the store cannot be read. Tokens left out because their name is not current, and an
        unreadable device list, are told to `note` (one line each, never a token), stderr by
        default; a caller that looks often passes its own and says each once. The tokens
        registered by sign-in `spare` (a `Session.family`), if given, are left out too: the
        sign-in an alert is about, which needs no push telling it what it just did itself.
        Matched by sign-in, never by name, so a later holder of the same name is still told."""
        missing = apns_missing(self._config, self._environ)
        if missing or not apns_on(self._config, self._environ):
            raise NotifyError("apns-missing: " + ", ".join(missing or apns_names(self._config))
                              + " not set")
        now = datetime.fromtimestamp(self._clock(), UTC)
        try:
            tokens = self._store.read()
        except StoreError as exc:
            raise NotifyError(f"apns-store-unreadable: {exc}") from None
        failures = []
        if any(token.expired(now) for token in tokens.values()):
            # A signed-out device (it stopped refreshing): never pushed to, dropped or not.
            try:
                dropped = self._store.drop_expired(now)
            except (OSError, StoreError) as exc:
                failures.append(f"tokens of an ended sign-in not dropped: {type(exc).__name__}")
            else:
                if dropped:
                    try:
                        self._ended(dropped)
                    except NotifyError as exc:
                        failures.append(f"an ended sign-in not reported: {exc}")
        # Only the current holder of each name: a token of a sign-in that ended (its cleanup
        # still pending) or of an earlier holder of a reused name is never a recipient.
        current = self._store.current(tokens, note)
        left_out = sorted({short_hash(t.token) for k, t in tokens.items()
                           if k not in current and t.kind is kind})
        if left_out:
            # Visible in the log: a recipient whose name is held by another sign-in, or by none.
            (note or stderr_note)(f"push: {len(left_out)} token(s) not current, left out: "
                              f"{', '.join(left_out)}")
        live = [token for _key, token in sorted(current.items())
                if token.kind is kind and not token.expired(now)]
        mine = [token for token in live if spare is not None and token.family == spare]
        return Recipients([token for token in live if token not in mine], tuple(failures),
                          bool(mine))

    def registered(self) -> dict[Key, PushToken]:
        """Every stored token as last registered, read with no side effect (nothing dropped,
        reported or logged): for a cheap look between pushes. NotifyError when the store cannot
        be read."""
        try:
            return self._store.read()
        except StoreError as exc:
            raise NotifyError(f"apns-store-unreadable: {exc}") from None

    def held(self, tokens: dict[Key, PushToken]) -> list[PushToken]:
        """Those of `tokens` (from `registered`) whose device's sign-in holds them now and that
        have not expired, read with no side effect; NotifyError while the device list cannot be
        read (never the local app's alone, as `devices` falls back to) or APNs is not set up."""
        missing = apns_missing(self._config, self._environ)
        if missing or not apns_on(self._config, self._environ):
            raise NotifyError("apns-missing: " + ", ".join(missing or apns_names(self._config))
                              + " not set")
        now = datetime.fromtimestamp(self._clock(), UTC)
        try:
            held = self._store.held(tokens)
        except StoreError as exc:
            raise NotifyError(f"apns-store-unreadable: {exc}") from None
        return [t for _key, t in sorted(held.items()) if not t.expired(now)]

    def retire(self, token: str) -> None:
        """Drop every stored entry holding `token`, as a 410 would: a Live Activity's update token
        once its end was pushed (the activity takes no push after it). NotifyError when the store
        cannot be written."""
        try:
            self._store.remove_token(token)
        except (OSError, StoreError) as exc:
            raise NotifyError(f"apns-store-unwritable: {type(exc).__name__}") from None

    def send(self, device: PushToken, payload: bytes, *, push_type: str, priority: str,
             topic_suffix: str = "") -> str | None:
        """One push to one device on topic `<bundle id><topic_suffix>`; the error text, or None
        when APNs accepted it."""
        if device.bundle_id not in self._config.apns_topics:
            return "topic-refused: the bundle id is not in [alerts] apns_topics"
        host = self._config.apns_hosts.get(device.environment)
        if host is None:
            return "environment-unknown: not a key of [alerts] apns_hosts"
        try:
            jwt = self._provider.get()
        except NotifyError as exc:
            return str(exc)
        headers = [("authorization", f"bearer {jwt}"),
                   ("apns-topic", device.bundle_id + topic_suffix),
                   ("apns-push-type", push_type), ("apns-priority", priority),
                   ("content-type", "application/json")]
        try:
            status, body = self._transport(host, APNS_PATH + device.token,
                                           headers, payload, self._timeout)
        except NotifyError as exc:
            return str(exc)
        except Exception as exc:  # noqa: BLE001 - OSError, an h2 error: one device's failure
            # (h2 is imported only inside the transport.) Only the type, never the message.
            return f"apns did not answer: {type(exc).__name__}"
        if status == HTTP_OK:
            return None
        reason = _apns_reason(body)
        text = f"HTTP {status}" + (f" {reason}" if reason else "")
        if reason == APNS_EXPIRED_TOKEN:
            self._provider.forget()
        if status == APNS_GONE or reason == APNS_BAD_DEVICE_TOKEN:
            try:
                removed = self._store.remove_token(device.token)
            except (OSError, StoreError) as exc:
                return f"{text} (token not removed: {type(exc).__name__})"
            if removed:
                return f"{text} (token removed)"
        return text


    # ------------------------------------------------------------ broadcast channels

    def _answer(self, status: int, body: bytes) -> str:
        reason = _apns_reason(body)
        if reason == APNS_EXPIRED_TOKEN:
            self._provider.forget()
        return f"HTTP {status}" + (f" {reason}" if reason else "")

    def _manage(self, method: str, environment: str, bundle_id: str,
                headers: list[tuple[str, str]], body: bytes) -> tuple[int, dict[str, str], bytes]:
        """One channel management request for `bundle_id` in `environment`; NotifyError when it
        cannot be sent or gets no answer (the cause, never the provider token)."""
        if bundle_id not in self._config.apns_topics:
            raise NotifyError("topic-refused: the bundle id is not in [alerts] apns_topics")
        host = self._config.apns_channel_hosts.get(environment)
        if host is None:
            raise NotifyError("environment-unknown: not a key of [alerts] apns_channel_hosts")
        jwt = self._provider.get()
        path = APNS_CHANNELS_PATH.format(bundle=bundle_id)
        try:
            return self._request(method, host, path,
                                 [("authorization", f"bearer {jwt}"), *headers], body,
                                 self._timeout)
        except NotifyError:
            raise
        except Exception as exc:  # noqa: BLE001 - OSError, an h2 error: only the type
            raise NotifyError(f"apns did not answer: {type(exc).__name__}") from None

    def create_channel(self, environment: str, bundle_id: str, storage_policy: int) -> str:
        """A new broadcast channel for `bundle_id`'s Live Activities in `environment` (a channel
        of one environment takes no push of the other), with Apple's message storage policy
        `storage_policy` (0: nothing stored, 1: the most recent message); its id. NotifyError when
        APNs made none (the HTTP status and Apple's reason)."""
        body = json.dumps({"message-storage-policy": storage_policy,
                           "push-type": APNS_CHANNEL_PUSH_TYPE},
                          separators=(",", ":"), sort_keys=True).encode("utf-8")
        status, headers, answer = self._manage(
            "POST", environment, bundle_id, [("content-type", "application/json")], body)
        if status != APNS_CREATED:
            raise NotifyError(f"channel not made: {self._answer(status, answer)}")
        channel = headers.get(APNS_CHANNEL_HEADER, "")
        if not APNS_CHANNEL_ID.match(channel):
            raise NotifyError("channel not made: the answer names no channel id")
        return channel

    def delete_channel(self, environment: str, bundle_id: str, channel: str) -> None:
        """Delete broadcast channel `channel`; one APNs no longer knows (404) is gone all the
        same. NotifyError for any other failure."""
        status, _headers, answer = self._manage(
            "DELETE", environment, bundle_id, [(APNS_CHANNEL_HEADER, channel)], b"")
        if status not in (APNS_DELETED, APNS_NOT_FOUND):
            raise NotifyError(f"channel not deleted: {self._answer(status, answer)}")

    def broadcast(self, environment: str, bundle_id: str, channel: str, payload: bytes, *,
                  push_type: str, priority: str) -> str | None:
        """One Live Activity push on broadcast channel `channel` of `bundle_id` in `environment`,
        to every activity listening on it; delivered once and never stored (expiration 0). The
        error text (the HTTP status and Apple's reason), or None when APNs accepted it."""
        if bundle_id not in self._config.apns_topics:
            return "topic-refused: the bundle id is not in [alerts] apns_topics"
        host = self._config.apns_hosts.get(environment)
        if host is None:
            return "environment-unknown: not a key of [alerts] apns_hosts"
        try:
            jwt = self._provider.get()
        except NotifyError as exc:
            return str(exc)
        headers = [("authorization", f"bearer {jwt}"), (APNS_CHANNEL_HEADER, channel),
                   ("apns-push-type", push_type), ("apns-priority", priority),
                   (APNS_EXPIRATION_HEADER, APNS_NO_EXPIRATION),
                   ("content-type", "application/json")]
        try:
            status, body = self._transport(host, APNS_BROADCAST_PATH + bundle_id, headers,
                                           payload, self._timeout)
        except NotifyError as exc:
            return str(exc)
        except Exception as exc:  # noqa: BLE001 - OSError, an h2 error: only the type
            return f"apns did not answer: {type(exc).__name__}"
        return None if status == HTTP_OK else self._answer(status, body)


class ApnsNotifier:
    """The alert push: one notification per device's `alert` token (`ApnsClient`). The Live
    Activity tokens are never pushed to here."""

    def __init__(self, config: AlertsConfig, store: PushTokenStore,
                 environ: Mapping[str, str] = os.environ, transport: Transport = h2_post,
                 critical: Callable[[str], bool] = _never_critical,
                 clock: Callable[[], float] = time.time,
                 ended: EndedSink = _ignore_ended) -> None:
        self._client = ApnsClient(config, store, environ, transport, clock, ended)
        self._critical = critical
        # Whether "no device registered" was already reported by this process; set again
        # once a device is seen, so the journal names it once per empty spell, not per alert.
        self._reported_empty = False
        self._empty_lock = threading.Lock()

    def notify(self, title: str, text: str) -> None:
        self.notify_kind(None, title, text)

    def notify_kind(self, kind: str | None, title: str, text: str,
                    origin: str | None = None) -> None:
        """Push to every live device but the tokens of sign-in `origin`, the one the alert is
        about."""
        try:
            self._push(kind, title, text, origin)
        except NotifyError:
            raise
        except Exception as exc:  # noqa: BLE001 - a push failure never breaks the caller
            # Only the type: an unexpected error's message may hold a device or provider token.
            # `from None` drops the chain.
            raise NotifyError(f"apns failed: {type(exc).__name__}") from None

    def _push(self, kind: str | None, title: str, text: str, origin: str | None) -> None:
        devices, dropped, spared = self._client.devices(PushTokenKind.ALERT, spare=origin)
        if not devices and spared and not dropped:
            # The only live device is the sign-in the alert is about: nobody else to tell.
            raise NoRecipient("apns-no-other-device: only the sign-in this alert is about "
                              "has a live push token")
        with self._empty_lock:
            if not devices:
                if dropped:
                    raise NotifyError("apns-no-device: no app has a live push token; "
                                      + "; ".join(dropped))
                if self._reported_empty:
                    raise NoRecipient("apns-no-device: no app has registered a push token")
                self._reported_empty = True
                raise NotifyError("apns-no-device: no app has registered a push token")
            self._reported_empty = False
        payload = apns_payload(kind, title, text, kind is not None and self._critical(kind))
        failures = list(dropped)
        for device in devices:
            error = self._client.send(device, payload, push_type=APNS_PUSH_TYPE,
                                      priority=APNS_PRIORITY)
            if error is not None:
                failures.append(f"device {short_hash(device.token)}: {error}")
        if failures:
            raise NotifyError("apns: " + "; ".join(failures))


class FeedNotifier:
    """Appends one JSON line per alert ({at, title, text}, plus `device` when the alert is about
    one sign-in) to the alerts feed file, so whatever waits on that file (a Claude session)
    learns of the alert at once. Every process
    that alerts appends to the same file; one short `write` in append mode per line. Raises
    NotifyError when the file cannot be written (a full disk, a missing folder)."""

    def __init__(self, path: Path, clock: Callable[[], datetime] | None = None) -> None:
        self._path = path
        self._clock = clock or _utc_now

    def notify(self, title: str, text: str, origin: str | None = None) -> None:
        """One line; `origin`, the sign-in the alert is about (`Session.family`, a public id),
        is kept as its `device` so the watchdog's relay leaves that sign-in's tokens out of the
        push."""
        fields = {"at": self._clock().isoformat(), "title": title, "text": text}
        if origin is not None:
            fields["device"] = origin
        line = json.dumps(fields, sort_keys=True) + "\n"
        try:
            with self._path.open("a", encoding="utf-8") as handle:
                handle.write(line)
        except OSError as exc:
            raise NotifyError(f"feed not written: {type(exc).__name__}") from exc


def feed_path(root: Path, data_dir: str, config: AlertsConfig) -> Path:
    """The alerts feed file: `[alerts] feed_file` under `[run] data_dir`."""
    return root / data_dir / config.feed_file


class Done(Protocol):
    """A background channel's result: its name, the error or None when shown, and `quiet`
    when it had nobody to send to and already said so (`NoRecipient`): no outcome follows."""

    def __call__(self, name: str, error: str | None, quiet: bool = False) -> None: ...


def _spawn_daemon(target: Callable[[], None]) -> threading.Thread:
    thread = threading.Thread(target=target, name="alert-channel", daemon=True)
    thread.start()
    return thread


class Channels:
    """Every alert through every channel; a failing channel never stops the others.

    `channels` run in the caller's thread. `background` channels each run once on a daemon
    thread, so the bot's loop never waits on the network; each
    reports its result through `done` exactly once. Never retried."""

    def __init__(self, channels: tuple[tuple[str, Notifier], ...],
                 background: tuple[tuple[str, Notifier], ...] = (),
                 spawn: Callable[[Callable[[], None]], threading.Thread] = _spawn_daemon,
                 ) -> None:
        self._channels = channels
        self.background = tuple(name for name, _ in background)
        self._background = background
        self._spawn = spawn
        self._threads: list[threading.Thread] = []

    def background_except(self, skip: frozenset[str]) -> tuple[str, ...]:
        """Names of the background channels a send that skips `skip` starts."""
        return tuple(name for name in self.background if name not in skip)

    def names(self) -> tuple[str, ...]:
        return tuple(name for name, _ in self._channels) + self.background

    def send(self, title: str, text: str, done: Done,
             skip: frozenset[str] = frozenset(),
             kind: str | None = None,
             origin: str | None = None) -> list[tuple[str, str | None]]:
        """Start the background channels, run the others, all but those named in `skip`;
        (name, error or None) of the ones run in this thread. `kind` (an AlertKind value)
        reaches the channels that use it (the app push groups and ranks by it), and so does
        `origin`, the sign-in the alert is about (its `Session.family`): the push leaves out
        the tokens that sign-in registered, the feed records it."""
        self._threads = [t for t in self._threads if t.is_alive()]
        for name, channel in self._background:
            if name in skip:
                continue
            try:
                self._threads.append(self._spawn(_once(channel, name, kind, title, text, done,
                                                       origin)))
            except Exception as exc:  # noqa: BLE001 - a thread that cannot start
                # Reported like any failed send, so the caller never raises into the bot's
                # loop and never waits for an outcome that cannot come.
                done(name, f"not started: {type(exc).__name__}")
        results: list[tuple[str, str | None]] = []
        for name, channel in self._channels:
            if name in skip:
                continue
            try:
                _deliver(channel, kind, title, text, origin)
            except NoRecipient:
                continue  # nobody to send to, already reported: no result
            except NotifyError as exc:
                results.append((name, str(exc)))
            else:
                results.append((name, None))
        return results

    def notify(self, title: str, text: str) -> None:
        failed = [f"{n}: {e}" for n, e in self.send(title, text, _ignore) if e is not None]
        if failed:
            raise NotifyError("; ".join(failed))

    def wait(self) -> None:
        """Until the background sends started so far have finished (each is bounded by its own
        timeout). For short-lived commands, which would otherwise exit first."""
        for thread in self._threads:
            thread.join()
        self._threads = []


def _ignore(_name: str, _error: str | None, _quiet: bool = False) -> None:
    return None


def _deliver(channel: Notifier, kind: str | None, title: str, text: str,
             origin: str | None = None) -> None:
    if isinstance(channel, ApnsNotifier):
        channel.notify_kind(kind, title, text, origin)
    elif isinstance(channel, FeedNotifier):
        channel.notify(title, text, origin)
    else:
        channel.notify(title, text)


def _once(channel: Notifier, name: str, kind: str | None, title: str, text: str,
          done: Done, origin: str | None = None) -> Callable[[], None]:
    def run() -> None:
        try:
            _deliver(channel, kind, title, text, origin)
        except NoRecipient as exc:
            done(name, str(exc), quiet=True)
        except NotifyError as exc:
            done(name, str(exc))
        except Exception as exc:  # noqa: BLE001 - a background channel never raises upward
            done(name, f"{type(exc).__name__}")
        else:
            done(name, None)
    return run


def main_channel_names(config: AlertsConfig) -> tuple[str, ...]:
    """NAMES of the variables that set up the main channel, for a message about its absence."""
    return apns_names(config) if config.main_channel == PUSH else (config.bot_token_variable,
                                                                   config.chat_id_variable)


def default_notifier(config: AlertsConfig, environ: Mapping[str, str] = os.environ,
                     feed: Path | None = None,
                     data_dir: Path | None = None,
                     devices_file: str | None = None,
                     revocation_file: str | None = None) -> Notifier | None:
    """The channels for this machine: Telegram once one of its variables is set, the apps' push
    once an APNs variable is set (given the data folder that holds their device tokens) and,
    given its path, the alerts feed file, all in the background because the network can take
    seconds and the bot's loop must not wait for it. None while `[alerts] main_channel` is not set
    up: neither the feed file nor the other channel alone is a way to reach the user (preflight
    refuses, `alert-channel-missing`). The same on every operating system.

    With the push as the main channel this says only that it is set up; that a phone is
    registered is preflight's check (`alert-push-no-device`), because phones come and go while
    the bot runs."""
    if not {TELEGRAM: telegram_on, PUSH: apns_on}[config.main_channel](config, environ):
        return None
    background: list[tuple[str, Notifier]] = []
    if telegram_on(config, environ):
        background.append((TELEGRAM, TelegramNotifier(config, environ)))
    if apns_on(config, environ) and data_dir is not None:
        # Imported here: alert_routing imports this module (its delivery names).
        from tickr.runtime.alert_routing import LOCKED
        locked = frozenset(kind.value for kind in LOCKED)
        store = PushTokenStore(
            data_dir / config.push_tokens_file,
            None if devices_file is None else data_dir / devices_file,
            None if revocation_file is None else data_dir / revocation_file)
        background.append((PUSH, ApnsNotifier(
            config, store, environ, critical=locked.__contains__,
            ended=_ignore_ended if feed is None else ended_to_feed(feed))))
    if feed is not None:
        background.append((FEED, FeedNotifier(feed)))
    return Channels((), tuple(background))


@dataclass(frozen=True)
class AlertOutcome:
    """What happened to one alert. The caller journals `journal_body()`.

    `pending` names background channels still sending; each later yields its own outcome
    (from `Alerter.completed`) with `channel` set. `routed_off` names the channels the owner's
    routing skipped for this kind."""

    kind: AlertKind
    text: str
    at: datetime
    delivery: Delivery
    error: str | None
    pending: tuple[str, ...] = ()
    channel: str | None = None
    routed_off: tuple[str, ...] = ()

    def journal_body(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "kind": self.kind.value,
            "text": self.text,
            "at": self.at.isoformat(),
            "delivery": self.delivery.value,
            "error": self.error,
        }
        if self.pending:
            body["pending"] = list(self.pending)
        if self.channel is not None:
            body["channel"] = self.channel
        if self.routed_off:
            body["routed_off"] = list(self.routed_off)
        return body


def _utc_now() -> datetime:
    return datetime.now(UTC)


# The channels (by their names in `Channels`) the owner's routing turned off for one kind;
# `alert_routing.Routing.skipped` reads the routing file on each call.
Routing = Callable[[AlertKind], frozenset[str]]


def route_all(_kind: AlertKind) -> frozenset[str]:
    return frozenset()


class Alerter:
    """Shows alerts with repeat suppression. One instance per process.

    An alert counts as shown (for repeat suppression) once any channel delivered it, so a
    channel that keeps failing does not repeat the others on every occurrence. While a
    background send of the same alert is still running it is a repeat too, so a condition
    raised on every loop pass starts one send, not one per pass. Background
    results arrive through `completed()`, which the owner of the journal calls regularly (the
    bot once per loop pass), and `flush()` before a short-lived process exits.

    `routing` names the channels to skip for a kind (the owner's routing; never a critical
    kind). An alert every channel of which is skipped is `routed-off`, never counted as shown."""

    def __init__(
        self,
        config: AlertsConfig,
        title: str,
        notifier: Notifier | None,
        clock: Callable[[], datetime] = _utc_now,
        routing: Routing = route_all,
    ) -> None:
        self._window = timedelta(seconds=float(config.dedupe_window_seconds))
        self._title = title
        self._channels = (notifier if isinstance(notifier, Channels) or notifier is None
                          else Channels(((NOTIFIER, notifier),)))
        self._clock = clock
        self._routing = routing
        self._last_shown: dict[tuple[AlertKind, str], datetime] = {}
        # Background sends of each alert not yet collected by completed().
        self._sending: dict[tuple[AlertKind, str], int] = {}
        self._done: queue.SimpleQueue[tuple[AlertKind, str, str, str | None, bool]] = \
            queue.SimpleQueue()

    def alert(self, kind: AlertKind, text: str, origin: str | None = None) -> AlertOutcome:
        """Show `kind` with `text` on every channel. `origin` is the sign-in the alert is
        about (`Session.family` of a device that just signed in): the push leaves out the
        tokens that sign-in registered, since it needs no notification of what it did itself,
        and the feed records it."""
        if not isinstance(kind, AlertKind):
            raise TypeError(f"kind must be an AlertKind, got {kind!r}")
        now = self._clock()
        key = (kind, text)
        last = self._last_shown.get(key)
        if (last is not None and now - last < self._window) or key in self._sending:
            return AlertOutcome(kind, text, now, Delivery.SUPPRESSED_REPEAT, None)
        if self._channels is None:
            return AlertOutcome(kind, text, now, Delivery.NO_NOTIFIER, None)

        def done(name: str, error: str | None, quiet: bool = False) -> None:  # background
            self._done.put((kind, text, name, error, quiet))

        try:
            skip = self._routing(kind)
        except Exception:  # noqa: BLE001 - an injected routing never drops an alert
            skip = frozenset()
        routed_off = tuple(name for name in self._channels.names() if name in skip)
        if routed_off and len(routed_off) == len(self._channels.names()):
            return AlertOutcome(kind, text, now, Delivery.ROUTED_OFF, None,
                                routed_off=routed_off)
        pending = self._channels.background_except(skip)
        if pending:
            self._sending[key] = len(pending)
        try:
            results = self._channels.send(f"{self._title}: {kind.value}", text, done, skip,
                                          kind=kind.value, origin=origin)
        except BaseException:
            # No outcome will follow for sends that never started: the alert must not stay
            # suppressed until the process restarts.
            self._sending.pop(key, None)
            raise
        failed = [error if name == NOTIFIER else f"{name}: {error}"
                  for name, error in results if error is not None]
        if len(failed) < len(results):
            self._last_shown[key] = now
        if failed:
            # The next occurrence tries again (never an automatic retry).
            return AlertOutcome(kind, text, now, Delivery.FAILED, "; ".join(failed), pending,
                                routed_off=routed_off)
        if not results:  # background channels only: their outcomes follow
            return AlertOutcome(kind, text, now, Delivery.SENDING, None, pending,
                                routed_off=routed_off)
        return AlertOutcome(kind, text, now, Delivery.SHOWN, None, pending,
                            routed_off=routed_off)

    def completed(self) -> list[AlertOutcome]:
        """Outcomes of background sends that finished since the last call."""
        outcomes = []
        while True:
            try:
                kind, text, name, error, quiet = self._done.get_nowait()
            except queue.Empty:
                return outcomes
            now = self._clock()
            left = self._sending.get((kind, text), 1) - 1
            if left > 0:
                self._sending[(kind, text)] = left
            else:
                self._sending.pop((kind, text), None)
            if quiet:
                continue  # nobody to send to, reported once already: no outcome, not shown
            if error is None:
                self._last_shown[(kind, text)] = now
            outcomes.append(AlertOutcome(kind, text, now,
                                         Delivery.SHOWN if error is None else Delivery.FAILED,
                                         None if error is None else f"{name}: {error}",
                                         channel=name))

    def flush(self) -> list[AlertOutcome]:
        """Wait for the background sends, then their outcomes (short-lived commands only)."""
        if self._channels is not None:
            self._channels.wait()
        return self.completed()


def token_pending_text(config: Config) -> str:
    """Text of the TOKEN_NEEDS_CONFIRMATION alert: the SDK now waits for the owner, at most the
    connection's token check duration."""
    return (f"approve the API token in the {config.broker.display_name} app within "
            f"{config.connection.token_check_duration_seconds} s")
