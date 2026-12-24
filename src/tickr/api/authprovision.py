"""Provisioning the API's first authority checkpoint (api/authsync.py) from one complete
snapshot of tickr-auth's authority. Nothing calls this on its own: a missing checkpoint keeps
every account refused (`uninitialized`) until an explicit provisioning step installs one.

`install` validates the snapshot before taking any lock (the caller fetches it first, with its
own deadline, so no network wait happens under the lock). Then, under the pairing locks that
every sign-in, refresh and pairing of the API takes too (server.py `_pairing_lock`), it checks
again that no file is at the checkpoint's path, reads the revocation floors as they are now, and
publishes the first checkpoint with `authsync.create`: never over an existing or corrupt file,
so of two runs exactly one wins. A snapshot that lists an account below the floor this API
already enforces is refused (`floor_ahead`): tickr-auth would be behind what this side already
enforces, so it is no authority to start from. A running API picks the file up on its next
use and stays stale until it applies a complete snapshot itself.

`enroll` is the one source of that snapshot: tickr-auth's explicit enrollment operation, asked
on its own socket (`[api] auth_sync_enroll_socket`), never by the poller. It refuses before
asking while no deployment id is installed or a file is already at the checkpoint's path (a
claim is never spent for nothing), sends {"format", "deployment", "recipient"} with the socket's
deadline and outside every lock, checks that the answer is bound to this deployment and
recipient, and installs its snapshot. tickr-auth commits the claim before it answers, so each
refusal carries what it did to the claim (`claim_state`): untouched when nothing left this
side or tickr-auth refused before claiming (run again once the cause is fixed); possibly or
certainly spent after that (no answer, an answer out of shape, `already_enrolled`, a refused
install), resolved through recovery, never by asking again; `checkpoint_not_durable` installed
the checkpoint, so only its folder sync is left to check.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import TYPE_CHECKING, NamedTuple

from tickr.api import authsocket, authsync, revocation

if TYPE_CHECKING:
    from tickr.api.server import ApiSettings

SYNC_OFF = "auth_sync_off"  # [api] auth_sync_enabled is false: nothing to provision
EXISTS = "checkpoint_exists"  # a file is already at the checkpoint's path
FLOORS_UNREADABLE = "floors_unreadable"  # the revocation floors could not be read
NO_DEPLOYMENT = "no_deployment"  # [api] auth_sync_deployment is "none": nothing to ask for
# A local file (the pairing lock, or the checkpoint's path) could not be used.
LOCAL_IO = "local_io_failed"
# The enrollment socket failed before a byte of the request left (absent, wrong owner, ...).
NOT_SENT = "enrollment_not_sent"
# The request was sent but no answer came (or none in shape): the claim may be spent.
UNANSWERED = "enrollment_unanswered"
MALFORMED = "enrollment_malformed"
# tickr-auth refused the request; its cause follows this prefix (already_enrolled, ...).
ISSUER_REFUSED = "issuer_"
# tickr-auth's refusals made before it claims anything (auth/syncsocket.py `EnrollServer`).
ISSUER_SPENDS_NOTHING = frozenset({"bad_request", "no_deployment", "wrong_deployment",
                                   "wrong_recipient"})
ISSUER_ALREADY_ENROLLED = "already_enrolled"  # a claim exists from an earlier request

# What a refusal did to tickr-auth's one claim (`ProvisionRefused.claim_state`).
UNTOUCHED = "untouched"  # nothing spent: fix the cause and run again
MAYBE_SPENT = "maybe_spent"  # sent, outcome unknown: recovery, never asking again
SPENT = "spent"  # a claim exists (named in `claim` when this request's answer gave it)
FLOOR_AHEAD = "floor_ahead"  # an account's floor here is above the snapshot's version
UNWRITABLE = "checkpoint_unwritable"  # the file could not be written; nothing was published
# The file is published (a running API may already use it) but its directory was not synced:
# check the file is there and sync the folder before relying on it after a power cut.
NOT_DURABLE = "checkpoint_not_durable"


class ProvisionRefused(Exception):
    """`cause` is one of the names above; nothing was written, except with
    `checkpoint_not_durable`, where the file is published. `claim` is tickr-auth's claim id when
    its answer named one; `claim_state` says what the refusal did to the claim."""

    def __init__(self, cause: str, claim: str | None = None,
                 claim_state: str = UNTOUCHED) -> None:
        super().__init__(cause)
        self.cause = cause
        self.claim = claim
        self.claim_state = SPENT if claim is not None else claim_state


def install(settings: ApiSettings, text: str | bytes) -> authsync.Checkpoint:
    """Install the first checkpoint from one complete snapshot body; the checkpoint written,
    or SnapshotError / ProvisionRefused. Every refusal but `checkpoint_not_durable` wrote
    nothing; that one published the file without proving it survives a power cut."""
    try:
        return _install(settings, text)
    except OSError:  # the pairing lock or the checkpoint's path could not be used
        raise ProvisionRefused(LOCAL_IO) from None


def _install(settings: ApiSettings, text: str | bytes) -> authsync.Checkpoint:
    from tickr.api.server import _pairing_lock, revoked_keys  # the API's cross-process lock

    sync = settings.auth_sync
    if sync is None:
        raise ProvisionRefused(SYNC_OFF)
    document = authsync.loads(text)
    authsync.parse_snapshot(document)  # out of shape: refused before any lock
    with _pairing_lock(settings):
        path = sync.checkpoint
        if path.exists() or path.is_symlink():
            raise ProvisionRefused(EXISTS)
        try:
            floors = revocation.load(settings.revocation_path)
        except (OSError, revocation.FloorFileError):
            raise ProvisionRefused(FLOORS_UNREADABLE) from None
        checkpoint = authsync.first(document)
        # Every floor that holds tickr-auth's versions: the site's, and the apps' while they
        # sign in through tickr-auth too (`revoked_keys` in api/server.py).
        if any(revocation.highest(floors, revoked_keys(settings, account, floors))
               > state.version
               for account, state in checkpoint.accounts.items()):
            raise ProvisionRefused(FLOOR_AHEAD)
        try:
            authsync.create(path, checkpoint)
        except authsync.CheckpointExists:
            raise ProvisionRefused(EXISTS) from None
        except authsync.NotDurable:
            raise ProvisionRefused(NOT_DURABLE) from None
        except OSError:
            raise ProvisionRefused(UNWRITABLE) from None
    return checkpoint


ENROLL_REQUEST_FORMAT = "tickr-auth-enroll-request-v1"  # protocol constant of a request
ENROLLMENT_FORMAT = "tickr-auth-enrollment-v1"  # protocol constant of an answer
ANSWER_FIELDS = frozenset({"format", "deployment", "recipient", "claim", "snapshot"})
CLAIM = re.compile(r"[0-9a-f]{32}")  # a claim id (16 random bytes, hex; fullmatch)
ISSUER_CAUSE = re.compile(r"[a-z_]{1,32}")  # a refusal cause of tickr-auth (fullmatch)


class Enrolled(NamedTuple):
    claim: str  # tickr-auth's claim id (not secret): names this enrollment in its store
    checkpoint: authsync.Checkpoint


def enroll(settings: ApiSettings,
           exchange: Callable[[authsocket.Source, bytes | None], str] = authsocket.exchange,
           ) -> Enrolled:
    """Ask tickr-auth for this API's one enrollment and install its snapshot; Enrolled, or
    ProvisionRefused (`claim` set when tickr-auth's answer named one)."""
    sync = settings.auth_sync
    if sync is None or sync.enroll is None:
        raise ProvisionRefused(SYNC_OFF)
    if sync.deployment == authsocket.NO_DEPLOYMENT:
        raise ProvisionRefused(NO_DEPLOYMENT)
    try:
        present = sync.checkpoint.exists() or sync.checkpoint.is_symlink()
    except OSError:
        raise ProvisionRefused(LOCAL_IO) from None
    if present:
        raise ProvisionRefused(EXISTS)  # checked before asking: no claim spent for nothing
    request = json.dumps({"format": ENROLL_REQUEST_FORMAT, "deployment": sync.deployment,
                          "recipient": sync.recipient}, sort_keys=True).encode("ascii")
    try:
        text = exchange(sync.enroll, request)
    except authsocket.FetchError as exc:
        if not exc.sent:
            raise ProvisionRefused(NOT_SENT) from None
        raise ProvisionRefused(UNANSWERED, claim_state=MAYBE_SPENT) from None
    try:
        answer = authsync.loads(text)
    except authsync.SnapshotError:
        raise ProvisionRefused(MALFORMED, claim_state=MAYBE_SPENT) from None
    if isinstance(answer, dict) and set(answer) == {"format", "refused"} \
            and answer["format"] == ENROLLMENT_FORMAT and isinstance(answer["refused"], str) \
            and ISSUER_CAUSE.fullmatch(answer["refused"]):
        refused = answer["refused"]
        state = UNTOUCHED if refused in ISSUER_SPENDS_NOTHING \
            else SPENT if refused == ISSUER_ALREADY_ENROLLED else MAYBE_SPENT
        raise ProvisionRefused(ISSUER_REFUSED + refused, claim_state=state)
    if not isinstance(answer, dict) or set(answer) != ANSWER_FIELDS \
            or answer["format"] != ENROLLMENT_FORMAT \
            or answer["deployment"] != sync.deployment or answer["recipient"] != sync.recipient \
            or not isinstance(answer["claim"], str) or not CLAIM.fullmatch(answer["claim"]):
        raise ProvisionRefused(MALFORMED, claim_state=MAYBE_SPENT)
    claim = answer["claim"]
    try:
        checkpoint = install(settings, json.dumps(answer["snapshot"]))
    except ProvisionRefused as exc:
        raise ProvisionRefused(exc.cause, claim) from None
    except authsync.SnapshotError:
        raise ProvisionRefused(MALFORMED, claim) from None
    return Enrolled(claim, checkpoint)
