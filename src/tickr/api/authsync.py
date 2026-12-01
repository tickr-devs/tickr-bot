"""The bot's copy of tickr-auth's authority: the checkpoint reconciliation keeps (pure rules,
not wired to any route or listener yet).

tickr-auth's store has a random `generation` and a `revision` that rises with every authority
change (tickr/auth/sync.py there). This side keeps, in one private file:

- `generation` and `revision`: the store and the highest revision of a COMPLETE snapshot this
  side applied (a single account's revoke event never moves it, so an event for one account at
  revision 12 cannot acknowledge another account's change at 11 still in flight);
- per account: the highest security version seen (it only rises), eligibility and the Live
  role as of `as_of` (the revision they were last set from), and a block with its cause;
- `pending`: accounts a revoke event restricted, held until a complete snapshot at or after
  the event's revision has been applied;
- `distrusted`: set by the first snapshot or event of another generation. From then on every
  account is refused with that cause until the store's lineage is settled (a later step): an
  unchanged checkpoint must not keep answering for a store that may have been restored.

Rules (each refusal names one cause):
- a snapshot or an event of another generation changes no account and distrusts the whole
  checkpoint at once (`generation_changed`); a snapshot of a lower revision than applied is
  not applied (`snapshot_older`);
- a known account missing from a snapshot (`account_missing`), or a version lower than one
  learned at or before the snapshot's revision (`version_lower`), blocks that account until an
  operator clears it (a snapshot older than an event may show the older version: no block);
- eligibility follows revision order: an event that says "not eligible" applies at once; one
  that does not say holds the account `pending`; a snapshot sets eligibility only when its
  revision is at least the account's `as_of`, and clears `pending` only then;
- a version change from an event also holds the account `pending` until a snapshot at or past
  it, so a disable followed by a re-enable can never revive a session of an older version.

An account may sign in, refresh or command only when eligible, unblocked and not pending
(`allowed`). Nothing here reads a clock: freshness is the caller's.

The checkpoint file (`load`, `save`): a missing file is no checkpoint, so every account is
refused (`uninitialized`); nothing here makes a first checkpoint by itself. A lost file
therefore fails closed: `first` is called only by an explicit provisioning step, never because
the file is absent. A file out of shape is a SnapshotError, never replaced by a fresh one.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

GENERATION = re.compile(r"[0-9a-f]{32}")  # used with fullmatch
ACCOUNT_FIELDS = frozenset({"version", "eligible", "live", "changed_revision",
                            "oldest_undelivered_seconds"})

# Causes, one per refusal or block (never shown with any secret).
GENERATION_CHANGED = "generation_changed"
SNAPSHOT_OLDER = "snapshot_older"
ACCOUNT_MISSING = "account_missing"
VERSION_LOWER = "version_lower"
NOT_ELIGIBLE = "not_eligible"
PENDING = "pending_snapshot"
UNKNOWN_ACCOUNT = "unknown_account"
UNINITIALIZED = "uninitialized"
CAUSE = re.compile(r"[a-z_]{1,32}")  # a stored cause, one of the names above (fullmatch)


class SnapshotError(ValueError):
    """A snapshot or checkpoint out of shape; never applied, never guessed."""


@dataclass(frozen=True)
class AccountState:
    version: int  # the highest security version seen; only rises
    eligible: bool  # may sign in (active, a signing role), as of `as_of`
    live: bool  # may confirm Live (the owner role), as of `as_of`
    as_of: int  # the revision eligibility and role were last set from
    version_at: int  # the revision `version` was learned at (an older snapshot may be lower)
    blocked: str | None = None  # a sticky cause until an operator clears it


@dataclass(frozen=True)
class Checkpoint:
    generation: str
    revision: int  # the highest complete snapshot applied
    accounts: dict[str, AccountState] = field(default_factory=dict)
    pending: dict[str, int] = field(default_factory=dict)  # account -> event revision
    distrusted: str | None = None  # a cause refusing every account (another generation seen)


def parse_snapshot(document: Any) -> tuple[str, int, dict[str, dict[str, Any]]]:
    """(generation, revision, accounts) of a snapshot, or SnapshotError."""
    if not isinstance(document, dict) or set(document) != {"generation", "revision", "accounts"}:
        raise SnapshotError("snapshot keys")
    generation, revision, accounts = (document["generation"], document["revision"],
                                      document["accounts"])
    if not isinstance(generation, str) or not GENERATION.fullmatch(generation) \
            or type(revision) is not int or revision < 0 or not isinstance(accounts, dict):
        raise SnapshotError("snapshot header")
    for account, row in accounts.items():
        if not isinstance(account, str) or not account or not isinstance(row, dict) \
                or set(row) != ACCOUNT_FIELDS \
                or type(row["version"]) is not int or row["version"] < 0 \
                or type(row["eligible"]) is not bool or type(row["live"]) is not bool \
                or type(row["changed_revision"]) is not int \
                or not 0 <= row["changed_revision"] <= revision \
                or not (row["oldest_undelivered_seconds"] is None
                        or (type(row["oldest_undelivered_seconds"]) is int
                            and row["oldest_undelivered_seconds"] >= 0)):
            raise SnapshotError("snapshot account")
    return generation, revision, accounts


def first(document: Any) -> Checkpoint:
    """The checkpoint a first snapshot makes (clean provisioning only: a later step decides
    when a missing checkpoint is that and when it is a loss)."""
    generation, revision, accounts = parse_snapshot(document)
    return Checkpoint(generation, revision, {
        a: AccountState(r["version"], r["eligible"], r["live"], revision, revision)
        for a, r in accounts.items()})


def apply_snapshot(checkpoint: Checkpoint, document: Any) -> tuple[Checkpoint, str | None]:
    """`checkpoint` advanced by a complete snapshot, and None; or the checkpoint unchanged and
    why it was not applied (GENERATION_CHANGED, SNAPSHOT_OLDER)."""
    generation, revision, accounts = parse_snapshot(document)
    if generation != checkpoint.generation:
        return replace(checkpoint, distrusted=GENERATION_CHANGED), GENERATION_CHANGED
    if revision < checkpoint.revision:
        return checkpoint, SNAPSHOT_OLDER
    states = dict(checkpoint.accounts)
    for account, old in checkpoint.accounts.items():
        if account not in accounts:
            states[account] = replace(old, eligible=False, blocked=old.blocked or ACCOUNT_MISSING)
    for account, row in accounts.items():
        old = states.get(account)
        if old is None:
            states[account] = AccountState(row["version"], row["eligible"], row["live"],
                                           revision, revision)
            continue
        blocked = old.blocked
        if row["version"] < old.version and revision >= old.version_at:
            blocked = blocked or VERSION_LOWER  # the store went back on what it said before
        eligible, live, as_of = old.eligible, old.live, old.as_of
        if revision >= old.as_of:
            eligible, live, as_of = row["eligible"], row["live"], revision
        version_at = revision if row["version"] >= old.version else old.version_at
        states[account] = AccountState(max(old.version, row["version"]), eligible, live, as_of,
                                       version_at, blocked)
    pending = {a: r for a, r in checkpoint.pending.items() if r > revision}
    return Checkpoint(generation, revision, states, pending, checkpoint.distrusted), None


def apply_event(checkpoint: Checkpoint, generation: str, account: str, version: int,
                revision: int, eligible: bool | None) -> Checkpoint:
    """A revoke event for one account of store `generation`: its version rises at once; "not
    eligible" applies at once; the account is held pending until a complete snapshot at or past
    `revision` (the store revision of the change itself, never a send time). The checkpoint's
    own revision does not move. An event of another generation changes no account and
    distrusts the checkpoint."""
    if generation != checkpoint.generation:
        return replace(checkpoint, distrusted=GENERATION_CHANGED)
    old = checkpoint.accounts.get(account, AccountState(0, False, False, 0, 0))
    state = old
    if version >= old.version:
        state = replace(old, version=version, version_at=max(old.version_at, revision))
    if eligible is False and revision >= old.as_of:
        state = replace(state, eligible=False, live=False, as_of=revision)
    pending = dict(checkpoint.pending)
    pending[account] = max(pending.get(account, 0), revision)
    return replace(checkpoint, accounts={**checkpoint.accounts, account: state}, pending=pending)


def refused(checkpoint: Checkpoint | None, account: str, live: bool = False) -> str | None:
    """Why `account` may not sign in, refresh or command now (or confirm Live, with `live`),
    or None when it may."""
    if checkpoint is None:
        return UNINITIALIZED
    if checkpoint.distrusted is not None:
        return checkpoint.distrusted
    state = checkpoint.accounts.get(account)
    if state is None:
        return UNKNOWN_ACCOUNT
    if state.blocked is not None:
        return state.blocked
    if account in checkpoint.pending:
        return PENDING
    if not state.eligible or (live and not state.live):
        return NOT_ELIGIBLE
    return None


def render(checkpoint: Checkpoint) -> str:
    return json.dumps({
        "generation": checkpoint.generation, "revision": checkpoint.revision,
        "accounts": {a: {"version": s.version, "eligible": s.eligible, "live": s.live,
                         "as_of": s.as_of, "version_at": s.version_at, "blocked": s.blocked}
                     for a, s in sorted(checkpoint.accounts.items())},
        "pending": dict(sorted(checkpoint.pending.items())),
        "distrusted": checkpoint.distrusted,
    }, indent=1) + "\n"


def loads(text: str | bytes) -> Any:
    """JSON text as a document, refusing a key written twice in any object (the last one would
    otherwise win silently) and NaN or Infinity; SnapshotError when it is not one JSON
    document. Used for the checkpoint file and for every snapshot body before
    `parse_snapshot`."""
    try:
        return json.loads(text, object_pairs_hook=_unique_keys, parse_constant=_no_constant)
    except SnapshotError:
        raise  # its own cause (a key written twice, NaN or Infinity), not renamed
    except ValueError:
        raise SnapshotError("not one JSON document") from None


def _no_constant(name: str) -> Any:
    raise SnapshotError(f"{name} is not a number here")


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    document = dict(pairs)
    if len(document) != len(pairs):
        raise SnapshotError("a key written twice")
    return document


def parse(text: str) -> Checkpoint:
    """A checkpoint file's content, or SnapshotError (never completed by guessing): read as
    strictly as `parse_snapshot` reads a snapshot."""
    document = loads(text)
    if not isinstance(document, dict) \
            or set(document) != {"generation", "revision", "accounts", "pending",
                                 "distrusted"}:
        raise SnapshotError("checkpoint keys")
    generation, revision = document["generation"], document["revision"]
    accounts, pending = document["accounts"], document["pending"]
    distrusted = document["distrusted"]
    if not isinstance(generation, str) or not GENERATION.fullmatch(generation) \
            or not _count(revision) or not isinstance(accounts, dict) \
            or not isinstance(pending, dict) \
            or any(not _name(a) or not _count(r) for a, r in pending.items()) \
            or not (distrusted is None or _cause(distrusted)):
        raise SnapshotError("checkpoint header")
    states = {}
    for account, row in accounts.items():
        if not _name(account) or not isinstance(row, dict) \
                or set(row) != {"version", "eligible", "live", "as_of", "version_at",
                                "blocked"} \
                or not _count(row["version"]) or type(row["eligible"]) is not bool \
                or type(row["live"]) is not bool or not _count(row["as_of"]) \
                or not _count(row["version_at"]) \
                or not (row["blocked"] is None or _cause(row["blocked"])):
            raise SnapshotError("checkpoint account")
        states[account] = AccountState(row["version"], row["eligible"], row["live"],
                                       row["as_of"], row["version_at"], row["blocked"])
    return Checkpoint(generation, revision, states, dict(pending), distrusted)


def _count(value: Any) -> bool:
    return type(value) is int and value >= 0


def _name(value: Any) -> bool:
    return isinstance(value, str) and bool(value)


def _cause(value: Any) -> bool:
    return isinstance(value, str) and CAUSE.fullmatch(value) is not None


def load(path: Path) -> Checkpoint | None:
    """The checkpoint in `path`; None when there is no file (every account refused), or
    SnapshotError / OSError when it cannot be read as one (the caller refuses every account)."""
    try:
        text = path.read_text("ascii")
    except FileNotFoundError:
        return None
    except UnicodeDecodeError:
        raise SnapshotError("checkpoint not ASCII") from None
    return parse(text)


def save(path: Path, checkpoint: Checkpoint) -> None:
    """Write `checkpoint` to `path` (0600, atomic, synced with its directory) before anything
    acts on it."""
    from tickr.api.server import _write_private  # the API's one private-file writer

    _write_private(path, render(checkpoint))
