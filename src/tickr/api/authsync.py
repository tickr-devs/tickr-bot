"""The bot's copy of tickr-auth's authority: the checkpoint reconciliation keeps. The rules
below are pure functions; `Reconciler` is the API's one holder of the checkpoint (lock, file,
freshness). While `[api] auth_sync_enabled` is true, the poller (api/authpoll.py) applies a
snapshot to it every `auth_sync_poll_seconds` and the revoke listener (api/revoke.py) applies
each event, and the API's gate (server.py `_authority_refused`) asks it before every sign-in,
refresh and request of a signed-in device.

tickr-auth's store has a random `generation` and a `revision` that rises with every authority
change (tickr/auth/sync.py there). This side keeps, in one private file:

- `generation` and `revision`: the store and the highest revision of a COMPLETE snapshot this
  side applied (a single account's revoke event never moves it, so an event for one account at
  revision 12 cannot acknowledge another account's change at 11 still in flight);
- per account: the highest security version seen (it only rises), eligibility and the Live
  role as of `as_of` (the revision they were last set from), a block with its cause, and
  whether a complete snapshot ever listed it (`listed`);
- `pending`: accounts a revoke event restricted, held until a complete snapshot at or after
  the event's revision has been applied;
- `distrusted`: set by the first snapshot or event of another generation, or by a second
  complete snapshot at the applied revision that says something else. From then on every
  account is refused with that first cause (a later one never replaces it) until the store's
  lineage is settled (a later step): an unchanged checkpoint must not keep answering for a
  store that may have been restored;
- `digest`: what the last applied complete snapshot said about authority (delivery lag left
  out), so the comparison above survives a restart.

Rules (each refusal names one cause):
- a snapshot or an event of another generation changes no account and distrusts the whole
  checkpoint at once (`generation_changed`); a snapshot of a lower revision than applied is
  not applied (`snapshot_older`);
- an account a snapshot listed before and now leaves out (`account_missing`), or a version
  lower than one learned at or before the snapshot's revision (`version_lower`), blocks that
  account until an operator clears it (a snapshot older than an event may show the older
  version: no block; an account so far seen only in an event newer than the snapshot is not
  missing from it);
- eligibility follows revision order: an event that says "not eligible" applies at once; one
  that does not say holds the account `pending`; a snapshot sets eligibility only when its
  revision is at least the account's `as_of`, and clears `pending` only then;
- a version change from an event also holds the account `pending` until a snapshot at or past
  it, so a disable followed by a re-enable can never revive a session of an older version.

An account may sign in, refresh or command only when eligible, unblocked and not pending
(`allowed`). The pure rules read no clock; `Reconciler` adds freshness on the API's monotonic
clock: a process starts stale, and only a complete snapshot applied and written renews it (never
an event, an older or refused snapshot, a conflict or a failed write). Past `[api]
auth_sync_max_age_seconds` (Live: `auth_sync_live_max_age_seconds`) every account is refused
(`snapshot_stale`); a checkpoint that cannot be read or written refuses every account
(`checkpoint_unreadable`) until a restart reads it again.

The checkpoint file (`load`, `save`, `create`): a missing file is no checkpoint, so every
account is refused (`uninitialized`); nothing here makes a first checkpoint by itself. A lost
file therefore fails closed: `first` and `create` are called only by an explicit provisioning
step (api/authprovision.py), never because the file is absent. `create` publishes a first file
without ever replacing one, so of two provisioning runs exactly one wins and an existing or
corrupt file survives a refused run. A file out of shape is a SnapshotError, never replaced by a
fresh one. A running `Reconciler` that has no checkpoint reads the file again on each use, so a
checkpoint provisioned from outside is picked up without a restart; it still starts stale until
this process applies a complete snapshot of its own.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

GENERATION = re.compile(r"[0-9a-f]{32}")  # used with fullmatch
DIGEST = re.compile(r"[0-9a-f]{64}")  # SHA-256 hex, used with fullmatch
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
STALE = "snapshot_stale"  # no complete snapshot applied recently enough
UNREADABLE = "checkpoint_unreadable"  # the file could not be read or written
CONFLICT = "snapshot_conflict"  # two different authorities at one complete revision
VERSION_BEHIND = "version_behind"  # a sign-in or grant below the account's known version
FETCH_FAILED = "snapshot_fetch_failed"  # Live: the snapshot at confirm time could not be read
MALFORMED = "snapshot_malformed"  # a fetched snapshot out of shape
CAUSE = re.compile(r"[a-z_]{1,32}")  # a stored cause, one of the names above (fullmatch)


class SnapshotError(ValueError):
    """A snapshot or checkpoint out of shape; never applied, never guessed."""


@dataclass(frozen=True)
class AccountState:
    version: int  # the highest security version seen; only rises
    eligible: bool  # may sign in (active, set up, owner or admin), as of `as_of`
    live: bool  # may confirm Live (the owner role), as of `as_of`
    as_of: int  # the revision eligibility and role were last set from
    version_at: int  # the revision `version` was learned at (an older snapshot may be lower)
    blocked: str | None = None  # a sticky cause until an operator clears it
    listed: bool = True  # a complete snapshot has listed it (False: seen only in events)


@dataclass(frozen=True)
class Checkpoint:
    generation: str
    revision: int  # the highest complete snapshot applied
    accounts: dict[str, AccountState] = field(default_factory=dict)
    pending: dict[str, int] = field(default_factory=dict)  # account -> event revision
    distrusted: str | None = None  # the first cause refusing every account
    digest: str | None = None  # authority of the last applied complete snapshot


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
    """The checkpoint a first snapshot makes (explicit provisioning only, never because a file
    is missing: api/authprovision.py)."""
    generation, revision, accounts = parse_snapshot(document)
    return Checkpoint(generation, revision, {
        a: AccountState(r["version"], r["eligible"], r["live"], revision, revision)
        for a, r in accounts.items()}, digest=_authority(document))


def apply_snapshot(checkpoint: Checkpoint, document: Any) -> tuple[Checkpoint, str | None]:
    """`checkpoint` advanced by a complete snapshot, and None; or the checkpoint unchanged and
    why it was not applied (GENERATION_CHANGED, SNAPSHOT_OLDER)."""
    generation, revision, accounts = parse_snapshot(document)
    if generation != checkpoint.generation:
        return (replace(checkpoint, distrusted=checkpoint.distrusted or GENERATION_CHANGED),
                GENERATION_CHANGED)
    if revision < checkpoint.revision:
        return checkpoint, SNAPSHOT_OLDER
    states = dict(checkpoint.accounts)
    for account, old in checkpoint.accounts.items():
        if account not in accounts \
                and (old.listed or checkpoint.pending.get(account, 0) <= revision):
            # (An account seen only in an event newer than this snapshot is not missing from
            # it; it stays held pending until a snapshot at or past that event.)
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
    return Checkpoint(generation, revision, states, pending, checkpoint.distrusted,
                      checkpoint.digest), None


def apply_event(checkpoint: Checkpoint, generation: str, account: str, version: int,
                revision: int, eligible: bool | None) -> Checkpoint:
    """A revoke event for one account of store `generation`: its version rises at once; "not
    eligible" applies at once; the account is held pending until a complete snapshot at or past
    `revision` (the store revision of the change itself, never a send time). The checkpoint's
    own revision does not move. An event of another generation changes no account and
    distrusts the checkpoint."""
    if generation != checkpoint.generation:
        return replace(checkpoint, distrusted=checkpoint.distrusted or GENERATION_CHANGED)
    old = checkpoint.accounts.get(account, AccountState(0, False, False, 0, 0, listed=False))
    state = old
    if version >= old.version:
        state = replace(old, version=version, version_at=max(old.version_at, revision))
    if eligible is False and revision >= old.as_of:
        state = replace(state, eligible=False, live=False, as_of=revision)
    pending = dict(checkpoint.pending)
    pending[account] = max(pending.get(account, 0), revision)
    return replace(checkpoint, accounts={**checkpoint.accounts, account: state}, pending=pending)


def refused(checkpoint: Checkpoint | None, account: str, live: bool = False,
            version: int | None = None) -> str | None:
    """Why `account` may not sign in, refresh or command now (or confirm Live, with `live`),
    or None when it may. With `version` (the security version a sign-in or grant carries), a
    version below the highest this checkpoint learned for the account, from a snapshot or an
    event, is refused too: a revoke event that is late or lost cannot keep it alive."""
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
    if version is not None and version < state.version:
        return VERSION_BEHIND
    return None


def render(checkpoint: Checkpoint) -> str:
    return json.dumps({
        "generation": checkpoint.generation, "revision": checkpoint.revision,
        "accounts": {a: {"version": s.version, "eligible": s.eligible, "live": s.live,
                         "as_of": s.as_of, "version_at": s.version_at, "blocked": s.blocked,
                         "listed": s.listed}
                     for a, s in sorted(checkpoint.accounts.items())},
        "pending": dict(sorted(checkpoint.pending.items())),
        "distrusted": checkpoint.distrusted,
        "digest": checkpoint.digest,
    }, indent=1) + "\n"


def loads(text: str | bytes) -> Any:
    """JSON text as a document, refusing a key written twice in any object (the last one would
    otherwise win silently) and NaN or Infinity; SnapshotError when it is not one JSON
    document. Used for the checkpoint file and for every snapshot body before
    `parse_snapshot`."""
    try:
        return json.loads(text, object_pairs_hook=_unique_keys, parse_constant=_no_constant,
                          parse_float=_finite)
    except SnapshotError:
        raise  # its own cause (a key written twice, NaN or Infinity), not renamed
    except (ValueError, RecursionError):  # RecursionError: nested past the parser's depth
        raise SnapshotError("not one JSON document") from None


def _finite(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise SnapshotError("a number out of range")
    return value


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
                                 "distrusted", "digest"}:
        raise SnapshotError("checkpoint keys")
    generation, revision = document["generation"], document["revision"]
    accounts, pending = document["accounts"], document["pending"]
    distrusted, digest = document["distrusted"], document["digest"]
    if not isinstance(generation, str) or not GENERATION.fullmatch(generation) \
            or not _count(revision) or not isinstance(accounts, dict) \
            or not isinstance(pending, dict) \
            or any(not _name(a) or not _count(r) for a, r in pending.items()) \
            or not (distrusted is None or _cause(distrusted)) \
            or not (digest is None or (isinstance(digest, str) and DIGEST.fullmatch(digest))):
        raise SnapshotError("checkpoint header")
    states = {}
    for account, row in accounts.items():
        if not _name(account) or not isinstance(row, dict) \
                or set(row) != {"version", "eligible", "live", "as_of", "version_at",
                                "blocked", "listed"} \
                or not _count(row["version"]) or type(row["eligible"]) is not bool \
                or type(row["live"]) is not bool or not _count(row["as_of"]) \
                or not _count(row["version_at"]) \
                or not (row["blocked"] is None or _cause(row["blocked"])) \
                or type(row["listed"]) is not bool:
            raise SnapshotError("checkpoint account")
        states[account] = AccountState(row["version"], row["eligible"], row["live"],
                                       row["as_of"], row["version_at"], row["blocked"],
                                       row["listed"])
    return Checkpoint(generation, revision, states, dict(pending), distrusted, digest)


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


class CheckpointExists(Exception):
    """`create` found a file (any file, readable or not) at the checkpoint's path; it is left
    exactly as it was."""


class NotDurable(OSError):
    """`create` published the file (a running API may already use it) but syncing its
    directory failed, so the entry may not survive a power cut."""


NEW_SUFFIX = ".new"  # a not yet published first checkpoint; removed by its run or the next one
NEW_TOKEN_BYTES = 8  # random bytes in that file's name, so two runs never share one


def create(path: Path, checkpoint: Checkpoint) -> None:
    """Publish `checkpoint` as the first file at `path`, never replacing one: written in full to
    a private 0600 file beside it, synced, then linked to `path` (which fails when anything is
    there: CheckpointExists), and the directory synced (NotDurable when removing the temporary
    name or the sync fails after the link: the file is published). Read back before it is
    published, so a file this writes always parses. The caller holds the pairing locks
    (api/authprovision.py), so no other run's file can be live: a `<name>.*.new` left by a run
    that was killed is removed first. Any other OSError means nothing was published."""
    from tickr.api import contract
    from tickr.api.server import PRIVATE_FILE_MODE

    text = render(checkpoint)
    if parse(text) != checkpoint:
        raise SnapshotError("checkpoint does not read back as written")
    path.parent.mkdir(parents=True, exist_ok=True)
    for leftover in path.parent.glob(f"{path.name}.*{NEW_SUFFIX}"):
        leftover.unlink(missing_ok=True)
    new = path.with_name(f"{path.name}.{secrets.token_hex(NEW_TOKEN_BYTES)}{NEW_SUFFIX}")
    fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, PRIVATE_FILE_MODE)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            os.fchmod(handle.fileno(), PRIVATE_FILE_MODE)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(new, path)  # atomic and exclusive: never over an existing entry
    except BaseException as exc:
        with contextlib.suppress(OSError):  # nothing published: the cause is the one above
            new.unlink(missing_ok=True)
        if isinstance(exc, FileExistsError):
            raise CheckpointExists(str(path)) from None
        raise
    # Published from here on: a failure now is NotDurable, never "nothing written".
    try:
        new.unlink()
        contract.fsync_dir(path.parent)
    except OSError as exc:
        raise NotDurable(f"published, not synced ({type(exc).__name__})") from None


@dataclass(frozen=True)
class Freshness:
    """How old the last applied complete snapshot may be (seconds on the API's monotonic
    clock) before every account is refused (`[api] auth_sync_*`)."""
    max_age_seconds: int  # sign-in, refresh, account-bound requests, sensitive commands
    live_max_age_seconds: int  # Live confirmation (an upper bound; it also pulls fresh)


# The API's standing with tickr-auth's authority as a whole (`Reconciler.condition`).
READY = "ready"  # a fresh snapshot applied, nothing distrusted
DISTRUSTED = "distrusted"  # every account refused for a cause only an operator clears


@dataclass(frozen=True)
class Condition:
    """`state` is READY, UNINITIALIZED, UNREADABLE, DISTRUSTED (with `cause`, the checkpoint's
    `distrusted`) or STALE. `blocked` counts accounts held by a sticky per-account cause, by
    cause, apart from the whole-checkpoint state: one account blocked refuses that account
    only."""
    state: str
    cause: str | None = None
    blocked: tuple[tuple[str, int], ...] = ()


class Reconciler:
    """The API's one holder of the checkpoint: load, apply and save happen under one lock, and
    freshness is published only after a complete snapshot was applied and written. A process
    starts with no fresh snapshot. A checkpoint that cannot be read or written refuses every
    account (`checkpoint_unreadable`) until a restart reads it again. While there is no file,
    each use reads the path again (`_discover`), so one provisioned from outside is picked up;
    freshness still waits for a snapshot this process applies."""

    def __init__(self, path: Path, freshness: Freshness,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.path = path
        self.freshness = freshness
        self._clock = clock
        self._lock = threading.Lock()
        self._applied_at: float | None = None
        self._broken = False
        try:
            self._checkpoint = load(path)
        except (OSError, SnapshotError):
            self._checkpoint, self._broken = None, True

    def snapshot(self, text: str | bytes) -> str | None:
        """Apply one complete snapshot body; None when applied (freshness renewed), else the
        cause it was not (SnapshotError for a body out of shape)."""
        document = loads(text)
        _, revision, _ = parse_snapshot(document)
        digest = _authority(document)
        with self._lock:
            self._discover()
            if self._broken:
                return UNREADABLE
            checkpoint = self._checkpoint
            if checkpoint is None:
                return UNINITIALIZED
            if checkpoint.digest not in (None, digest) and revision == checkpoint.revision \
                    and checkpoint.generation == document["generation"]:
                new, cause = replace(checkpoint, distrusted=checkpoint.distrusted or CONFLICT), \
                    CONFLICT
            else:
                new, cause = apply_snapshot(checkpoint, document)
                if cause is None:
                    new = replace(new, digest=digest)
            if not self._store(new):
                return UNREADABLE
            if cause is None:
                self._applied_at = self._clock()
            return cause

    def event(self, generation: str, account: str, version: int, revision: int,
              eligible: bool | None) -> str | None:
        """Apply one revoke event (never renews freshness); None, or why it was not kept
        (SnapshotError for fields out of shape, refused before anything is written)."""
        if not isinstance(generation, str) or not GENERATION.fullmatch(generation) \
                or not _name(account) or not _count(version) or not _count(revision) \
                or not (eligible is None or type(eligible) is bool):
            raise SnapshotError("event fields")
        with self._lock:
            self._discover()
            if self._broken:
                return UNREADABLE
            if self._checkpoint is None:
                return UNINITIALIZED
            new = apply_event(self._checkpoint, generation, account, version, revision, eligible)
            if not self._store(new):
                return UNREADABLE
            return GENERATION_CHANGED if generation != new.generation else None

    def refused(self, account: str, live: bool = False,
                version: int | None = None) -> str | None:
        """Why `account` may not act now, or None: the checkpoint's own answer (`refused`,
        with `version`), then age."""
        with self._lock:
            self._discover()
            if self._broken:
                return UNREADABLE
            cause = refused(self._checkpoint, account, live, version)
            if cause is not None:
                return cause
            limit = self.freshness.live_max_age_seconds if live \
                else self.freshness.max_age_seconds
            if self._applied_at is None or self._clock() - self._applied_at > limit:
                return STALE
            return None

    def condition(self) -> Condition:
        """The standing as a whole now (no account named), for status and alerts."""
        with self._lock:
            self._discover()
            if self._broken:
                return Condition(UNREADABLE)
            checkpoint = self._checkpoint
            if checkpoint is None:
                return Condition(UNINITIALIZED)
            counts: dict[str, int] = {}
            for state in checkpoint.accounts.values():
                if state.blocked is not None:
                    counts[state.blocked] = counts.get(state.blocked, 0) + 1
            blocked = tuple(sorted(counts.items()))
            if checkpoint.distrusted is not None:
                return Condition(DISTRUSTED, checkpoint.distrusted, blocked)
            if self._applied_at is None \
                    or self._clock() - self._applied_at > self.freshness.max_age_seconds:
                return Condition(STALE, None, blocked)
            return Condition(READY, None, blocked)

    def live_refused(self, account: str, version: int,
                     fetch: Callable[[], str | bytes]) -> str | None:
        """The check at the moment Live is confirmed: one snapshot fetched now (`fetch`, the
        socket round trip with its own deadline, called outside this lock) and applied, then
        `refused(account, live=True, version=version)`. A fetch that fails, or a snapshot that
        is not applied, refuses Live with its cause (`FETCH_FAILED`, `MALFORMED` or the
        snapshot's), whatever an earlier snapshot said: Live never rests on a cached answer."""
        try:
            text = fetch()
        except Exception:  # noqa: BLE001 - any failed pull keeps Live off
            return FETCH_FAILED
        try:
            cause = self.snapshot(text)
        except SnapshotError:
            return MALFORMED
        if cause is not None:
            return cause
        return self.refused(account, live=True, version=version)

    def _discover(self) -> None:
        """Under the lock: with no checkpoint held, read the file again. A file that appeared
        and cannot be read breaks the checkpoint like one unreadable at start."""
        if self._broken or self._checkpoint is not None:
            return
        try:
            self._checkpoint = load(self.path)
        except (OSError, SnapshotError):
            self._broken = True

    def _store(self, new: Checkpoint) -> bool:
        if new == self._checkpoint:
            return True
        try:
            save(self.path, new)
        except OSError:
            self._broken, self._applied_at = True, None
            return False
        self._checkpoint = new
        return True


def _authority(document: dict[str, Any]) -> str:
    """A digest of what a snapshot says about authority, leaving out delivery lag."""
    accounts = {a: {k: v for k, v in r.items() if k != "oldest_undelivered_seconds"}
                for a, r in document["accounts"].items()}
    body = json.dumps([document["generation"], document["revision"], accounts], sort_keys=True)
    return hashlib.sha256(body.encode("ascii")).hexdigest()
