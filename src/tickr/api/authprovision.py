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
on its own socket (`[api] auth_sync_enroll_socket`), never by the poller, in two steps.
`challenge` asks for one operator challenge (nothing is claimed; its answer is not secret and
goes to the operator, who signs a grant for it with the key only the operator holds).
`enroll` then sends that grant. Both refuse before asking while no deployment id is installed
or a file is already at the checkpoint's path (a claim is never spent for nothing), send their
request with the socket's deadline and outside every lock, and check that the answer is bound
to this deployment and recipient; `enroll` installs its snapshot. tickr-auth commits the claim
before it answers, so each refusal carries what it did to the claim (`claim_state`): untouched
when nothing left this side or tickr-auth refused before claiming (a refused or unknown grant
included: run again once the cause is fixed, with a new challenge if it expired); possibly or
certainly spent after that (no answer, an answer out of shape, `already_enrolled`, a refused
install), resolved through recovery, never by asking again; `checkpoint_not_durable` installed
the checkpoint, so only its folder sync is left to check.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, NamedTuple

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
# tickr-auth's refusals made before it claims anything (auth/syncsocket.py `EnrollServer`,
# auth/enrollgrant.py): a challenge never claims, and a refused grant consumes nothing.
ISSUER_SPENDS_NOTHING = frozenset({"bad_request", "no_deployment", "wrong_deployment",
                                   "wrong_recipient", "no_operator_key", "challenge_pending",
                                   "no_challenge", "bad_grant", "bad_signature",
                                   "grant_expired"})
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
    from tickr.api.server import _pairing_lock  # the API's one cross-process lock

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
        if any(floors.accounts.get(account, 0) > state.version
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


CHALLENGE_REQUEST_FORMAT = "tickr-auth-enroll-challenge-request-v1"  # protocol constant
ENROLL_REQUEST_FORMAT = "tickr-auth-enroll-request-v2"  # protocol constant of a grant request
CHALLENGE_FORMAT = "tickr-auth-enroll-challenge-v1"  # protocol constant of a challenge answer
ENROLLMENT_FORMAT = "tickr-auth-enrollment-v1"  # protocol constant of an answer
ANSWER_FIELDS = frozenset({"format", "deployment", "recipient", "claim", "snapshot"})
CHALLENGE_FIELDS = frozenset({"format", "deployment", "recipient", "challenge", "expires_at"})
CLAIM = re.compile(r"[0-9a-f]{32}")  # a claim id (16 random bytes, hex; fullmatch)
CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")  # 32 random bytes, unpadded base64url (fullmatch)
GRANT = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")  # the operator's grant text (fullmatch)
MAX_GRANT_CHARS = 1024  # tickr-auth refuses longer (auth/enrollgrant.py); not sent then
ISSUER_CAUSE = re.compile(r"[a-z_]{1,32}")  # a refusal cause of tickr-auth (fullmatch)
BAD_GRANT = "grant_malformed"  # the grant given to this command is not one grant text


class Enrolled(NamedTuple):
    claim: str  # tickr-auth's claim id (not secret): names this enrollment in its store
    checkpoint: authsync.Checkpoint


class Challenge(NamedTuple):
    challenge: str  # unpadded base64url; not secret, for the operator to sign
    expires_at: int  # Unix seconds


Exchange = Callable[[authsocket.Source, bytes | None], str]


def challenge(settings: ApiSettings, exchange: Exchange = authsocket.exchange) -> Challenge:
    """Ask tickr-auth for one operator challenge; Challenge, or ProvisionRefused (a challenge
    never claims, so every refusal leaves the claim untouched)."""
    source, sync = _ready(settings)
    answer = _ask(source, {"format": CHALLENGE_REQUEST_FORMAT, "deployment": sync.deployment,
                           "recipient": sync.recipient}, untouched=True, exchange=exchange)
    if not isinstance(answer, dict) or set(answer) != CHALLENGE_FIELDS \
            or answer["format"] != CHALLENGE_FORMAT \
            or answer["deployment"] != sync.deployment or answer["recipient"] != sync.recipient \
            or not isinstance(answer["challenge"], str) \
            or not CHALLENGE.fullmatch(answer["challenge"]) \
            or type(answer["expires_at"]) is not int:
        raise ProvisionRefused(MALFORMED)
    return Challenge(answer["challenge"], answer["expires_at"])


def enroll(settings: ApiSettings, grant: str, exchange: Exchange = authsocket.exchange,
           ) -> Enrolled:
    """Send the operator's grant for this API's one enrollment and install its snapshot;
    Enrolled, or ProvisionRefused (`claim` set when tickr-auth's answer named one)."""
    if not isinstance(grant, str) or len(grant) > MAX_GRANT_CHARS \
            or not GRANT.fullmatch(grant):
        raise ProvisionRefused(BAD_GRANT)  # checked before asking: nothing sent
    source, sync = _ready(settings)
    answer = _ask(source, {"format": ENROLL_REQUEST_FORMAT, "deployment": sync.deployment,
                           "recipient": sync.recipient, "grant": grant}, untouched=False,
                  exchange=exchange)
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


def _ready(settings: ApiSettings) -> tuple[authsocket.Source, Any]:
    """The enrollment socket and the sync settings, or ProvisionRefused before asking."""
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
    return sync.enroll, sync


def _ask(source: authsocket.Source, request: dict[str, object], untouched: bool,
         exchange: Exchange = authsocket.exchange) -> object:
    """tickr-auth's parsed answer to `request`, or ProvisionRefused: a refusal it sent, or a
    failed exchange (after the request left, the claim may be spent unless `untouched`)."""
    after_send = UNTOUCHED if untouched else MAYBE_SPENT
    try:
        text = exchange(source, json.dumps(request, sort_keys=True).encode("ascii"))
    except authsocket.FetchError as exc:
        if not exc.sent:
            raise ProvisionRefused(NOT_SENT) from None
        raise ProvisionRefused(UNANSWERED, claim_state=after_send) from None
    try:
        answer = authsync.loads(text)
    except authsync.SnapshotError:
        raise ProvisionRefused(MALFORMED, claim_state=after_send) from None
    if isinstance(answer, dict) and set(answer) == {"format", "refused"} \
            and answer["format"] == ENROLLMENT_FORMAT and isinstance(answer["refused"], str) \
            and ISSUER_CAUSE.fullmatch(answer["refused"]):
        refused = answer["refused"]
        state = SPENT if refused == ISSUER_ALREADY_ENROLLED \
            else UNTOUCHED if untouched or refused in ISSUER_SPENDS_NOTHING else MAYBE_SPENT
        raise ProvisionRefused(ISSUER_REFUSED + refused, claim_state=state)
    return answer
