"""The authority snapshot the trading API pulls to reconcile its revocation state with this
store (`tickr.api` there), served on a Unix socket by `syncsocket` while `[sync] enabled`.

One read transaction gives {"generation", "revision", "accounts": {id: {"version", "eligible",
"live", "changed_revision", "oldest_undelivered_seconds"}}}: every account, including one that
never queued a revoke event. `eligible` is the rule a grant is signed by (active, a signing
role), `live` whether it may also confirm Live (the owner role). `changed_revision` is the
store revision of the account's last authority change, so a recipient can tell how current its
copy of that account is; `oldest_undelivered_seconds` is the age of its oldest revoke event not
yet acknowledged, or null. Account ids, versions and roles are not secret; no email, key or
factor ever enters a snapshot.

A snapshot never enrolls anyone. Enrollment is its own explicit operation, asked for on its
own socket (`syncsocket.EnrollServer`) in two steps. `challenge` issues one operator challenge
(auth/enrollgrant.py) for a recipient that has no claim and no challenge out. `enroll` takes
the operator's signed grant for it: one write transaction refuses a recipient that already has
a claim, consumes the grant's challenge (it must be pending, unexpired, asked for this
deployment and recipient, and the grant must carry its exact server-issued expiry), renders the
snapshot, and records a new claim with its revision, the operator's reservation and the grant's
digest; the claim is committed before the answer is sent. The answer {"format", "deployment",
"recipient", "claim", "snapshot"} is bound to the deployment and recipient it was asked for
and, through its snapshot, to this store's generation. A lost answer leaves the claim in
place: the recipient is never given a second first-use authorization, and gets back through
recovery instead. A refused grant consumes nothing; a crash before the commit leaves the
challenge to expire.
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime
from typing import Any

from tickr.auth.enrollgrant import CHALLENGE_BYTES, Grant, b64url
from tickr.auth.passkey import LIVE_ROLE, SIGNING_ROLES
from tickr.auth.store import Ceremony, Store

ENROLLMENT_FORMAT = "tickr-auth-enrollment-v1"  # protocol constant of an enrollment answer
CHALLENGE_FORMAT = "tickr-auth-enroll-challenge-v1"  # protocol constant of a challenge answer
CLAIM_BYTES = 16  # random bytes of a claim id (hex in the answer and the store)


class AlreadyEnrolled(Exception):
    """The recipient has a claim already; nothing was rendered or recorded."""


class ChallengePending(Exception):
    """An unexpired challenge is out for the recipient already; nothing was recorded."""


class NoChallenge(Exception):
    """The grant names no pending, unexpired challenge of this deployment and recipient (never
    issued, spent, expired, or from a store restored to before it); nothing was recorded."""


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def challenge(store: Store, deployment: str, recipient: str, lifetime_seconds: int,
              now: datetime) -> dict[str, Any]:
    """One new enrollment challenge for `recipient`, its digest committed before the answer;
    AlreadyEnrolled or ChallengePending with nothing written."""
    value = secrets.token_bytes(CHALLENGE_BYTES)
    expires_at = int(now.timestamp()) + lifetime_seconds
    with store.ceremony() as work:
        if work.enrollment(recipient) is not None:
            raise AlreadyEnrolled(recipient)
        if work.enroll_challenge_pending(recipient, int(now.timestamp())):
            raise ChallengePending(recipient)
        work.add_enroll_challenge(digest(value), recipient, deployment, expires_at, now)
        work.journal(now, "enrollment_challenge", None, recipient)
    return {"format": CHALLENGE_FORMAT, "deployment": deployment, "recipient": recipient,
            "challenge": b64url(value), "expires_at": expires_at}


def snapshot(store: Store, now: datetime) -> dict[str, Any]:
    """The store's authority as one consistent read."""
    reader = store.read()
    db = reader.db
    try:
        db.execute("BEGIN")  # one snapshot of the database for every read below
        document = _render(reader, now)
        db.execute("COMMIT")
    finally:
        db.close()
    return document


def enroll(store: Store, grant: Grant, grant_text: str, now: datetime) -> dict[str, Any]:
    """The one enrollment of the grant's recipient for its deployment (the grant already
    checked by `enrollgrant.check`): its challenge consumed and the claim committed in the
    transaction that renders its snapshot, or AlreadyEnrolled / NoChallenge with nothing
    written."""
    deployment, recipient = grant.deployment, grant.recipient
    with store.ceremony() as work:
        if work.enrollment(recipient) is not None:
            raise AlreadyEnrolled(recipient)
        if not work.take_enroll_challenge(digest(grant.challenge), recipient, deployment,
                                          grant.expires_at, int(now.timestamp())):
            raise NoChallenge(recipient)
        document = _render(work, now)
        claim = secrets.token_hex(CLAIM_BYTES)
        work.claim_enrollment(recipient, deployment, claim, document["revision"], now,
                              grant.reservation, digest(grant_text.encode("ascii")))
        work.journal(now, "enrollment_claimed", None, recipient)
    return {"format": ENROLLMENT_FORMAT, "deployment": deployment, "recipient": recipient,
            "claim": claim, "snapshot": document}


def _render(work: Ceremony, now: datetime) -> dict[str, Any]:
    generation, revision = work.authority()
    accounts = {}
    for account_id, role, active, version, changed, oldest in work.account_states():
        accounts[account_id] = {
            "version": version,
            "eligible": active and role in SIGNING_ROLES,
            "live": active and role == LIVE_ROLE,
            "changed_revision": changed,
            "oldest_undelivered_seconds": None if oldest is None else max(
                0, int((now - datetime.fromisoformat(oldest)).total_seconds())),
        }
    return {"generation": generation, "revision": revision, "accounts": accounts}
