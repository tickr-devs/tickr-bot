"""The revoke listener: a third loopback port (`[api] revoke_port`, 0 = off) that answers two
requests, POST /internal/revoke and POST /internal/recovery, from tickr-auth only. It is never put
behind a proxy.

tickr-auth sends {"event_id", "account", "security_version", "cause", "generation", "revision"}
after a security change on the account (`parse_event`), with a bearer token whose SHA-256 is in
`[api] revoke_token_hash_file` (the token is only in tickr-auth's secret). Under the pairing
locks, the account's floors that hold tickr-auth's versions rise to the version and are written
first (api/revocation.py; `revoked_keys` in api/server.py): the site's browser sessions' floor
while they are on, and the apps' floor while the apps sign in through tickr-auth too
(`apps_follow`). Every sign-in under a raised floor and below the version loses access and
refresh at that moment; an app that signs in through another issuer, and the Live trading it
turned on, are left alone (`apply`). Then the device list drops the ended sign-ins in one write,
their open challenges are voided, their push tokens dropped, and push tokens left by any ended
sign-in, or bound to an earlier holder of a name a new sign-in took, are swept. The answer is
204 only after all of that; if the push store could not be cleaned, it is 503 (the floor
stands) and tickr-auth's retry of the same event repeats the sweep until it succeeds. The
operation is idempotent: a repeated or older event leaves the floor where it is and only
finishes cleanup, so duplicate or out-of-order delivery never ends a later sign-in. Nothing
secret is logged; the token is never echoed.

`generation` and `revision` are tickr-auth's store identity and the store revision of the
change. While `[api] auth_sync_enabled` is true, every event is also applied to the authority
checkpoint (`ApiServer.reconciler`, api/authsync.py) after the floor, and a body without them
is refused; while it is false they are only checked, and a body without them (from a tickr-auth
older than this format) is still read.

POST /internal/recovery {"account", "recovery"} (same token, api/accountrecovery.py) tells whether
a self-service recovery of the account is open: 204 once the state is written; a new one raises
the `account-recovery` alert first, so a crash in between repeats the alert rather than losing it.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import re
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, NamedTuple

from tickr.api import accountrecovery, authsync, contract, devices, revocation
from tickr.api.server import (
    LOCAL_DEVICE,
    SIMULATOR_DEVICE,
    ApiServer,
    _pairing_lock,
    _write_private,
    apps_follow,
    drop_push_tokens,
    load_devices,
    revoked_keys,
)
from tickr.runtime.alerts import AlertKind
from tickr.runtime.push_tokens import StoreError

ROUTE = "/internal/revoke"
RECOVERY_ROUTE = "/internal/recovery"
BEARER = "Bearer "
FIELDS = frozenset({"event_id", "account", "security_version", "cause", "generation",
                    "revision"})
SYNC_FIELDS = frozenset({"generation", "revision"})  # optional while auth sync is off
EVENT_ID = re.compile(r"^[A-Za-z0-9-]{1,64}$")  # tickr-auth's outbox row id
CAUSE = re.compile(r"^[a-z_]{1,32}$")  # e.g. password_set, passkey_removed, account_disabled
# Why an event is not acknowledged (`take`); the listener answers it as `error`.
UNKNOWN_ACCOUNT = "unknown_account"
UNAVAILABLE = "unavailable"
CLEANUP_PENDING = "cleanup_pending"
MIN_VERSION = 1  # a revoke always raises the floor above a fresh account's 0
MIN_REVISION = 1  # queuing the event itself is a step of the store revision


class RevokeServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, api: ApiServer) -> None:
        self.api = api  # the local listener: its settings, locks, challenges and alerter
        settings = api.settings
        super().__init__((settings.host, settings.revoke_port), RevokeHandler)


def make_revoke_server(api: ApiServer) -> RevokeServer | None:
    """The revoke listener next to `api`, or None while `[api] revoke_port` is 0."""
    if api.settings.revoke_port == 0:
        return None
    return RevokeServer(api)


class RevokeHandler(BaseHTTPRequestHandler):
    server: RevokeServer

    def setup(self) -> None:
        self.timeout = float(self.server.api.settings.request_timeout_seconds)
        super().setup()

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - the base's name
        sys.stderr.write(f"api revoke: {self.command} {self.path.split('?')[0]}\n")

    def do_GET(self) -> None:  # noqa: N802 - http.server's name
        self._error(404, "not_found")

    do_PUT = do_DELETE = do_PATCH = do_GET  # noqa: N815

    def do_POST(self) -> None:  # noqa: N802 - http.server's name
        settings = self.server.api.settings
        if self.path not in (ROUTE, RECOVERY_ROUTE):
            self._error(404, "not_found")
            return
        if not ipaddress.ip_address(self.client_address[0]).is_loopback \
                or self.headers.get("Host") != f"{settings.host}:{self.server.server_port}":
            self._error(403, "forbidden_host")
            return
        if not self._token_matches():
            self._error(401, "unauthorized")
            return
        body = self._body()
        if body is None:
            return
        if self.path == RECOVERY_ROUTE:
            self._recovery(body)
            return
        if not parse_event(body, sync=settings.auth_sync is not None):
            self._error(400, "bad_request")
            return
        cause = take(self.server.api, body)
        if cause is not None:
            self._error(409 if cause == UNKNOWN_ACCOUNT else 503, cause)
            return
        self._done()

    def _done(self) -> None:
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _recovery(self, body: Any) -> None:
        refused = take_notice(self.server.api, body)
        if refused is None:
            self._done()
            return
        if refused.status == HTTPStatus.SERVICE_UNAVAILABLE:
            sys.stderr.write(f"api revoke: recovery notice not kept ({refused.cause})\n")
        self._error(refused.status, refused.error)

    def _token_matches(self) -> bool:
        header = self.headers.get("Authorization") or ""
        try:
            expected = self.server.api.settings.revoke_token_hash_path.read_text("ascii").strip()
        except (OSError, UnicodeDecodeError):
            return False  # not set up: every revoke is refused
        if not header.startswith(BEARER) or not devices.HEX_DIGEST.match(expected):
            return False
        presented = hashlib.sha256(header[len(BEARER):].encode("utf-8")).hexdigest()
        return hmac.compare_digest(presented, expected)

    def _body(self) -> Any:
        settings = self.server.api.settings
        if self.headers.get_content_type() != "application/json":
            self._error(415, "unsupported_media_type")
            return None
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self._error(411, "length_required")
            return None
        if not 0 < length <= settings.max_request_body_bytes:
            self._error(413, "too_large")
            return None
        try:
            body = json.loads(self.rfile.read(length))
        except (ValueError, UnicodeDecodeError):
            body = None
        if body is None:
            self._error(400, "bad_request")
        return body

    def _error(self, status: int, code: str) -> None:
        payload = json.dumps({"error": code}).encode("ascii")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def take(api: ApiServer, event: dict[str, Any]) -> str | None:
    """Apply one event `parse_event` read; None once it may be acknowledged, else why not (it is
    then sent, or fetched, again)."""
    rules = api.settings.signin_rules
    if rules is None or event["account"] not in rules.accounts:
        return UNKNOWN_ACCOUNT
    try:
        ended = apply(api, event["account"], event["security_version"])
    except (OSError, devices.DeviceFileError, revocation.FloorFileError) as exc:
        sys.stderr.write(f"api revoke: event {event['event_id']} not applied "
                         f"({type(exc).__name__})\n")
        return UNAVAILABLE
    except CleanupPending:
        # The floor is in force; only the acknowledgement waits, so the same event comes again
        # and the repeat finishes the sweep.
        sys.stderr.write(f"api revoke: event {event['event_id']} applied, push tokens not "
                         "yet swept; not acknowledged until a repeat sweeps them\n")
        return CLEANUP_PENDING
    sys.stderr.write(f"api revoke: event {event['event_id']} ({event['cause']}) applied for "
                     f"account {event['account']!r} at version {event['security_version']}: "
                     f"{len(ended)} sign-in(s) ended\n")
    return None if _reconciled(api, event) else UNAVAILABLE


def _reconciled(api: ApiServer, event: dict[str, Any]) -> bool:
    """Hand the event to the authority checkpoint (api/authsync.py) after the floor: the
    account's version rises there and it is held until a complete snapshot at or past the
    event's revision. False (the event comes again) only when the checkpoint could not be
    written; any other cause is logged and the event acknowledged, since repeating it cannot
    change that cause."""
    if api.reconciler is None:
        return True
    cause = api.reconciler.event(event["generation"], event["account"],
                                 event["security_version"], event["revision"], None)
    if cause is None:
        return True
    sys.stderr.write(f"api revoke: event {event['event_id']} not kept for reconciliation "
                     f"({cause})\n")
    return cause != authsync.UNREADABLE


def parse_event(body: Any, sync: bool) -> bool:
    """Whether `body` is a revoke event this listener applies: exactly FIELDS (or, with `sync`
    off, FIELDS without SYNC_FIELDS), each of its type and shape."""
    if not isinstance(body, dict):
        return False
    keys = set(body)
    if keys != FIELDS and (sync or keys != FIELDS - SYNC_FIELDS):
        return False
    if not isinstance(body["event_id"], str) or not EVENT_ID.match(body["event_id"]) \
            or not isinstance(body["account"], str) or not body["account"] \
            or type(body["security_version"]) is not int \
            or body["security_version"] < MIN_VERSION \
            or not isinstance(body["cause"], str) or not CAUSE.match(body["cause"]):
        return False
    if keys == FIELDS:
        return isinstance(body["generation"], str) \
            and authsync.GENERATION.fullmatch(body["generation"]) is not None \
            and type(body["revision"]) is int and body["revision"] >= MIN_REVISION
    return True


class CleanupPending(Exception):
    """The floor and the device list are written, but push tokens of an ended sign-in may
    remain; the same event applied again finishes the sweep. The text says why (no token)."""


def apply(api: ApiServer, account: str, version: int) -> tuple[str, ...]:
    """Raise `account`'s floors that hold tickr-auth's versions (`revoked_keys`) to `version` and
    end every sign-in below them; while the apps follow, also every unbound sign-in and the Live
    trading an older app sign-in turned on. The names ended by this call. Repeating it only
    finishes what a crash left undone.
    CleanupPending when the push store could not be swept: the revoke is in force, its
    acknowledgement waits for a repeat that sweeps."""
    settings = api.settings
    with api.pair_lock, _pairing_lock(settings):
        floors = revocation.load(settings.revocation_path)
        new = floors
        follow = apps_follow(settings)
        for key in revoked_keys(settings, account, floors):
            new = revocation.raised(new, key, version, unbound=follow)
        if new != floors:
            # The floor first: from this write on, every sign-in below it is refused.
            _write_private(settings.revocation_path, revocation.render(new))
        # Only app sign-ins turn Live trading on: a version of another issuer never ends it.
        left = api.end_live_below(account, version) if follow else ""
        kept, ended = revocation.swept(load_devices(settings), new)
        if ended:
            _write_private(settings.devices_path, devices.render(kept))
        for name in ended:
            api.void_challenges(name)
            left += drop_push_tokens(settings, name)
        try:
            # Tokens of a sign-in an earlier, interrupted revoke ended, and tokens bound to an
            # earlier holder of a name now held by another sign-in.
            holders = {d.name: (d.session.family if d.session else None) for d in kept}
            settings.alerts.push_tokens.keep_devices(
                holders | {LOCAL_DEVICE: None, SIMULATOR_DEVICE: None})
        except StoreError as exc:
            left += f"; push tokens not swept ({type(exc).__name__})"
        # A repeat that finds nothing to write still makes the earlier writes durable: their
        # rename may have landed while the directory sync after it failed.
        for folder in {settings.revocation_path.parent, settings.devices_path.parent,
                       settings.alerts.push_tokens.path.parent}:
            if folder.is_dir():
                contract.fsync_dir(folder)
    if ended or left:
        text = (f"a security change on account {account!r} ended the sign-in of "
                f"{', '.join(repr(n) for n in ended) or 'no device'}{left}")
        # tickr-auth repeats an unacknowledged event until it gets 204: a repeat that finds
        # the same state again is not alerted again.
        if api.revoke_alerted.get(account) != text:
            api.revoke_alerted[account] = text
            _alert(api, text)
    if left:
        raise CleanupPending(left.lstrip("; "))
    return ended


class NoticeRefused(NamedTuple):
    status: HTTPStatus
    error: str
    cause: str  # for stderr; never the notice's content


def take_notice(api: ApiServer, body: Any) -> NoticeRefused | None:
    """Keep one recovery notice, posted here or fetched (api/revokepull.py); why not, if not."""
    try:
        account, recovery = accountrecovery.parse_notice(body)
    except accountrecovery.RecoveryFileError:
        return NoticeRefused(HTTPStatus.BAD_REQUEST, "bad_request", "out of shape")
    rules = api.settings.signin_rules
    if rules is None or account not in rules.accounts:
        return NoticeRefused(HTTPStatus.CONFLICT, UNKNOWN_ACCOUNT, UNKNOWN_ACCOUNT)
    try:
        changed = tell_recovery(api, account, recovery)
    except (OSError, accountrecovery.RecoveryFileError) as exc:
        return NoticeRefused(HTTPStatus.SERVICE_UNAVAILABLE, "unavailable", type(exc).__name__)
    if changed:
        sys.stderr.write(f"api revoke: a recovery of account {account!r} is "
                         f"{'open' if recovery is not None else 'over'}\n")
    return None


def tell_recovery(api: ApiServer, account: str,
                  recovery: accountrecovery.Recovery | None) -> bool:
    """Keep what tickr-auth says about the account's recovery, alerting a new one; whether it was
    news. An unreadable file is refused (accountrecovery.RecoveryFileError), since a notice is about
    one account and the file holds every account's; a new recovery is alerted all the same."""
    path = api.settings.recovery_path
    with api.recovery_lock:
        try:
            known = accountrecovery.load(path)
        except (OSError, accountrecovery.RecoveryFileError):
            _alert_recovery(api, account, recovery, kept=False)
            raise
        new = accountrecovery.told(known, account, recovery)
        if new is None:
            return False
        _alert_recovery(api, account, recovery)
        _write_private(path, accountrecovery.render(new))
    return True


def _alert_recovery(api: ApiServer, account: str,
                    recovery: accountrecovery.Recovery | None, kept: bool = True) -> None:
    """Alert an open recovery once, however often its notice is refused and sent again."""
    if recovery is not None and api.recovery_alerted.get(account) != recovery:
        api.recovery_alerted[account] = recovery
        _alert(api, accountrecovery.alert_text(account, recovery, kept),
               AlertKind.ACCOUNT_RECOVERY)


def _alert(api: ApiServer, text: str, kind: AlertKind = AlertKind.DEVICE_SESSION) -> None:
    """One alert; a failing alert never undoes the change it tells."""
    if api.alerter is None:
        return
    try:
        with api.alert_lock:
            api.alerter.alert(kind, text)
            api.alerter.completed()
    except Exception as exc:  # noqa: BLE001 - the change stands whatever the alert does
        sys.stderr.write(f"api revoke: alert failed ({type(exc).__name__})\n")
