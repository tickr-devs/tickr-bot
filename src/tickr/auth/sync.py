"""The authority snapshot the trading API pulls to reconcile its revocation state with this
store (`tickr.api` there), served on a Unix socket by `syncsocket` while `[sync] enabled`.

One read transaction gives {"generation", "revision", "accounts": {id: {"version", "eligible",
"live", "changed_revision", "oldest_undelivered_seconds"}}}: every account, including one that
never queued a revoke event. `eligible` is whether the trading API may take its sign-in (active,
set up, and a role in BOT_ROLES, so never a member), `live` whether it may also confirm Live (the
owner role). `changed_revision` is the store revision of the account's last authority change, so
a recipient can tell how current its copy of that account is; `oldest_undelivered_seconds` is
the age of its oldest revoke event not yet acknowledged, or null. Account ids, versions and
roles are not secret; no email, key or factor ever enters a snapshot.

A snapshot never enrolls anyone. Enrollment (`enroll`) is its own explicit operation, asked for
on its own socket (`syncsocket.EnrollServer`): one write transaction refuses a recipient that
already has a claim, renders the snapshot, and records a new claim with its revision; the
claim is committed before the answer is sent. The answer {"format", "deployment", "recipient",
"claim", "snapshot"} is bound to the deployment and recipient it was asked for and, through its
snapshot, to this store's generation. A lost answer leaves the claim in place: the recipient is
never given a second first-use authorization, and gets back through recovery instead.
"""

from __future__ import annotations

import secrets
from datetime import datetime
from typing import Any

from tickr.auth.passkey import LIVE_ROLE
from tickr.auth.store import BOT_ROLES, Ceremony, Store

ENROLLMENT_FORMAT = "tickr-auth-enrollment-v1"  # protocol constant of an enrollment answer
CLAIM_BYTES = 16  # random bytes of a claim id (hex in the answer and the store)


class AlreadyEnrolled(Exception):
    """The recipient has a claim already; nothing was rendered or recorded."""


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


def enroll(store: Store, deployment: str, recipient: str, now: datetime) -> dict[str, Any]:
    """The one enrollment of `recipient` for `deployment`: claimed and committed in the
    transaction that renders its snapshot, or AlreadyEnrolled with nothing written."""
    with store.ceremony() as work:
        if work.enrollment(recipient) is not None:
            raise AlreadyEnrolled(recipient)
        document = _render(work, now)
        claim = secrets.token_hex(CLAIM_BYTES)
        work.claim_enrollment(recipient, deployment, claim, document["revision"], now)
        work.journal(now, "enrollment_claimed", None, recipient)
    return {"format": ENROLLMENT_FORMAT, "deployment": deployment, "recipient": recipient,
            "claim": claim, "snapshot": document}


def _render(work: Ceremony, now: datetime) -> dict[str, Any]:
    generation, revision = work.authority()
    accounts = {}
    for account_id, role, active, version, changed, oldest in work.account_states():
        accounts[account_id] = {
            "version": version,
            "eligible": active and role in BOT_ROLES,
            "live": active and role == LIVE_ROLE,
            "changed_revision": changed,
            "oldest_undelivered_seconds": None if oldest is None else max(
                0, int((now - datetime.fromisoformat(oldest)).total_seconds())),
        }
    return {"generation": generation, "revision": revision, "accounts": accounts}
