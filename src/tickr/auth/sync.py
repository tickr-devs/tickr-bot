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
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from tickr.auth.passkey import LIVE_ROLE, SIGNING_ROLES
from tickr.auth.store import Store


def snapshot(store: Store, now: datetime) -> dict[str, Any]:
    """The store's authority as one consistent read."""
    reader = store.read()
    db = reader.db
    try:
        db.execute("BEGIN")  # one snapshot of the database for every read below
        generation, revision = reader.authority()
        accounts = {}
        for account_id, role, active, version, changed, oldest in reader.account_states():
            accounts[account_id] = {
                "version": version,
                "eligible": active and role in SIGNING_ROLES,
                "live": active and role == LIVE_ROLE,
                "changed_revision": changed,
                "oldest_undelivered_seconds": None if oldest is None else max(
                    0, int((now - datetime.fromisoformat(oldest)).total_seconds())),
            }
        db.execute("COMMIT")
    finally:
        db.close()
    return {"generation": generation, "revision": revision, "accounts": accounts}
