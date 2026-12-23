"""The Live switch of one environment, its activation intents and the send admissions, kept in
one SQLite store so that every change of them is one transaction (docs/live-control.md).

States: off -> on (an owner confirmation commits an intent) -> winding_down (Off, a raised
account floor or a changed authority) -> off (only on a broker-confirmed flat with every
admission resolved), or back to on by a new confirmation under the same owner, account and key.
In winding_down no opening send is admitted; reducing sends for the bot's
own positions are, within the reconciled quantity (dispatch.py).

Every write is BEGIN IMMEDIATE, which is also the lock between processes: an Off, an intent
commit and a send admission are each wholly before or after one another. `revision` only rises;
every void, Off, activation and authority change advances it, so a confirmation issued for one
revision can never act on another.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import sqlite3
import stat
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, fields
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path

from tickr.api import stepup

SCHEMA_VERSION = 3  # layout of the store (user_version); a store of another version is refused
MIN_SQLITE = (3, 35, 0)  # RETURNING and the strict DDL below (protocol floor, as tickr-auth)
MESSAGE_PREFIX = "tickr-live-on/v2"  # first line of the confirmed bytes: they mean nothing else
NO_CHANGE = "-"  # its line for the next day's limits when no change waits
INTENT_ID_BYTES = 16  # 128 random bits per intent id (protocol constant)
PRINTABLE = range(0x21, 0x7F)  # bytes a field of the confirmed message may hold (no space, no LF)


class State(StrEnum):
    OFF = "off"
    ON = "on"
    WINDING_DOWN = "winding_down"


class Winding(StrEnum):
    """Why Live winds down. `finish_off` ends every one of them but LIMITS: a changed money limit
    waits for the owner's confirmation or Off, however long nothing is open."""

    OFF = "off"  # the owner turned it off
    LIMITS = "limits"  # a money limit differs from the confirmed ones
    AUTHORITY = "authority"  # the key, the account or the authorization changed, or is changing
    SECURITY = "security"  # the account's security version was raised above the confirming one


class IntentState(StrEnum):
    ISSUED = "issued"
    COMMITTED = "committed"
    VOID = "void"
    EXPIRED = "expired"


class Cause(StrEnum):
    """Why a Live step was refused: one recorded cause each (rule 7)."""

    NOT_OFF = "live_not_off"  # it is on already and no changed limit waits
    STILL_ENDING = "live_still_ending"  # what an earlier key, account or authorization opened
    PENDING = "authority_pending"  # a credential change is staged, or no valid authorization
    NOT_OWNER = "not_the_owner"  # the session's account is not the authorization's owner
    BELOW_FLOOR = "session_revoked"  # the session's security version is below its account floor
    UNKNOWN_INTENT = "intent_unknown"  # no such intent for this owner and environment
    INTENT_CLOSED = "intent_closed"  # committed, void or expired: never re-created
    EXPIRED = "intent_expired"
    STALE = "intent_stale"  # the switch, the authority or the session changed since issue
    PROOF_USED = "proof_used"  # this confirmation was already spent
    PROOF_MISMATCH = "proof_mismatch"  # wrong account, client, key, version or binding
    NOT_WINDING = "live_not_winding_down"
    WAITING = "confirmation_awaited"  # winds down for changed money limits: not ended by itself
    NOT_FLAT = "not_flat"  # the reconciliation does not show the armed account flat
    STILL_READ = "account_still_read"  # the key reads the armed account: the bot ends it itself
    UNRESOLVED = "admissions_unresolved"  # an admitted send has no resolved outcome yet


class LiveRefused(Exception):
    def __init__(self, cause: Cause) -> None:
        super().__init__(cause.value)
        self.cause = cause


@dataclass(frozen=True)
class Authority:
    """What the environment's authority is now, read by the caller from the committed
    credential state, the owner authorization and the loaded config (`limits_digest`: its money
    limits, config.config_digests). `pending` = one of them is changing or not valid, which blocks
    arming and opening sends."""

    environment: str
    owner: str
    account_digest: str
    generation: int
    limits_digest: str
    authorization_revision: int
    pending: bool
    # The limits the bot's next day starts with, when a saved change waits for it: the owner
    # confirms them together with today's. Read only where a confirmation is asked for.
    next_limits_digest: str | None = None


@dataclass(frozen=True)
class Session:
    """The signed-in session asking to arm Live: its key (native) or client (web) is the only
    thing that may confirm the intent issued to it."""

    family: str  # the sign-in: a new one of the same device has another
    account: str
    security_version: int
    credential: str  # native: SHA-256 hex of the step-up key; web: the client id


@dataclass(frozen=True)
class Intent:
    intent_id: str
    environment: str
    owner: str
    account_digest: str
    generation: int
    limits_digest: str
    next_limits_digest: str | None
    authorization_revision: int
    expected_revision: int
    session_family: str
    security_version: int
    credential: str
    issued_at: datetime
    expires_at: datetime

    def message(self) -> bytes:
        """The exact bytes the owner confirms: ASCII, one field per line, no trailing LF.
        Native: the step-up key signs these bytes (ECDSA P-256 over one SHA-256 pass). Web:
        `binding()` is what the Live proof carries."""
        parts = (MESSAGE_PREFIX, self.intent_id, self.environment, self.account_digest,
                 str(self.generation), self.limits_digest, self.next_limits_digest or NO_CHANGE,
                 str(self.authorization_revision), str(self.expected_revision), self.owner,
                 self.session_family, str(self.security_version))
        for part in parts:
            if not part or any(byte not in PRINTABLE for byte in part.encode("utf-8")):
                raise LiveRefused(Cause.PROOF_MISMATCH)
        return "\n".join(parts).encode("ascii")

    def binding(self) -> str:
        return base64.urlsafe_b64encode(hashlib.sha256(self.message()).digest()) \
            .rstrip(b"=").decode("ascii")


@dataclass(frozen=True)
class Switch:
    environment: str
    state: State
    revision: int
    owner: str | None
    account_digest: str | None
    generation: int | None
    security_version: int | None
    limits_digest: str | None
    next_limits_digest: str | None
    authorization_revision: int | None
    sender_epoch: int
    winding: Winding | None  # why it winds down; None in every other state


@dataclass(frozen=True)
class Receipt:
    intent_id: str
    outcome: str  # "on" or a Cause value
    revision: int  # the switch revision the outcome produced or found
    current: Switch


@dataclass(frozen=True)
class Flat:
    """A fresh broker reconciliation: no bot-owned position, no own working order, on the
    account read, at `read_at`."""

    account_digest: str
    read_at: datetime


SCHEMA = """
CREATE TABLE switch (environment TEXT PRIMARY KEY, state TEXT NOT NULL,
  revision INTEGER NOT NULL, owner TEXT, account_digest TEXT, generation INTEGER,
  security_version INTEGER, limits_digest TEXT, next_limits_digest TEXT,
  authorization_revision INTEGER,
  sender_epoch INTEGER NOT NULL, winding TEXT) STRICT;
CREATE TABLE floors (account TEXT PRIMARY KEY, version INTEGER NOT NULL) STRICT;
CREATE TABLE intents (intent_id TEXT PRIMARY KEY, environment TEXT NOT NULL, owner TEXT NOT NULL,
  account_digest TEXT NOT NULL, generation INTEGER NOT NULL, limits_digest TEXT NOT NULL,
  next_limits_digest TEXT,
  authorization_revision INTEGER NOT NULL, expected_revision INTEGER NOT NULL,
  session_family TEXT NOT NULL,
  security_version INTEGER NOT NULL, credential TEXT NOT NULL, issued_at TEXT NOT NULL,
  expires_at TEXT NOT NULL, state TEXT NOT NULL) STRICT;
CREATE TABLE limits (digest TEXT PRIMARY KEY, limit_values TEXT NOT NULL) STRICT;
CREATE TABLE used_proofs (digest TEXT PRIMARY KEY, keep_until TEXT NOT NULL) STRICT;
CREATE TABLE receipts (intent_id TEXT PRIMARY KEY, environment TEXT NOT NULL,
  owner TEXT NOT NULL, outcome TEXT NOT NULL, revision INTEGER NOT NULL, at TEXT NOT NULL) STRICT;
CREATE TABLE admissions (op_id TEXT PRIMARY KEY, environment TEXT NOT NULL,
  revision INTEGER NOT NULL, sender_epoch INTEGER NOT NULL, account_digest TEXT NOT NULL,
  generation INTEGER NOT NULL, kind TEXT NOT NULL, role TEXT NOT NULL, symbol TEXT NOT NULL,
  client_order_id TEXT NOT NULL, op_version INTEGER NOT NULL, quantity TEXT NOT NULL,
  opening INTEGER NOT NULL, state TEXT NOT NULL, admitted_at TEXT NOT NULL,
  resolved_at TEXT,
  UNIQUE (client_order_id, kind, op_version)) STRICT;
"""


class StoreUnusable(RuntimeError):
    """The control store cannot be opened; the text is the cause (names and types only)."""


class Store:
    """The control store (one file under the bot's data folder). Every method that writes is
    one transaction; readers see either all of it or none."""

    def __init__(self, path: Path) -> None:
        self._path = path
        try:
            self._prepare(path)
        except (sqlite3.Error, OSError) as exc:
            raise StoreUnusable(
                f"the live control store cannot be opened ({type(exc).__name__})") from exc

    def _prepare(self, path: Path) -> None:
        if sqlite3.sqlite_version_info < MIN_SQLITE:
            raise StoreUnusable("SQLite is older than the live control store needs")
        # Created owner-only before SQLite opens it, so it is never readable by others.
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if stat.S_IMODE(os.fstat(fd).st_mode) & 0o077:
                raise StoreUnusable("the live control store is open to other accounts")
        finally:
            os.close(fd)
        with self._write() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0 and not db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table'").fetchone():
                # One statement at a time: executescript would commit the open transaction.
                for statement in filter(str.strip, SCHEMA.split(";")):
                    db.execute(statement)
                db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            elif version != SCHEMA_VERSION:
                raise StoreUnusable("the live control store has an unknown layout")

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self._path, isolation_level=None)
        try:
            db.execute("PRAGMA journal_mode = DELETE")
            db.execute("PRAGMA synchronous = FULL")
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")
        finally:
            db.close()

    # --- reads inside a transaction -----------------------------------------------------------

    @staticmethod
    def read_switch(db: sqlite3.Connection, environment: str) -> Switch:
        row = db.execute("SELECT * FROM switch WHERE environment = ?", (environment,)).fetchone()
        if row is None:
            db.execute("INSERT INTO switch (environment, state, revision, sender_epoch) "
                       "VALUES (?, ?, 0, 0)", (environment, State.OFF.value))
            return Switch(environment, State.OFF, 0, None, None, None, None, None, None, None, 0,
                          None)
        return Switch(row[0], State(row[1]), *row[2:-1],
                      None if row[-1] is None else Winding(row[-1]))

    @staticmethod
    def _floor(db: sqlite3.Connection, account: str) -> int:
        row = db.execute("SELECT version FROM floors WHERE account = ?", (account,)).fetchone()
        return row[0] if row else 0

    @staticmethod
    def advance(db: sqlite3.Connection, environment: str, state: State,
                armed: tuple | None = None, winding: Winding | None = None) -> int:
        """Set the state (when arming, what it was armed with; when it winds down, `winding`,
        None keeping the recorded one); revision + 1."""
        if armed is None:
            db.execute("UPDATE switch SET state = ?, revision = revision + 1, winding = CASE "
                       "WHEN ? THEN coalesce(?, winding) END WHERE environment = ?",
                       (state.value, state is State.WINDING_DOWN, winding, environment))
        else:
            db.execute("UPDATE switch SET state = ?, revision = revision + 1, owner = ?, "
                       "account_digest = ?, generation = ?, security_version = ?, "
                       "limits_digest = ?, next_limits_digest = ?, authorization_revision = ?, "
                       "winding = NULL "
                       "WHERE environment = ?",
                       (state.value, *armed, environment))
        return db.execute("SELECT revision FROM switch WHERE environment = ?",
                          (environment,)).fetchone()[0]

    @staticmethod
    def _void_open(db: sqlite3.Connection, where: str, args: tuple) -> int:
        """Void the issued intents matching `where`; returns how many."""
        return db.execute(f"UPDATE intents SET state = ? WHERE state = ? AND {where}",
                          (IntentState.VOID.value, IntentState.ISSUED.value, *args)).rowcount

    # --- the owner's steps --------------------------------------------------------------------

    def switch(self, environment: str) -> Switch:
        with self._write() as db:
            return self.read_switch(db, environment)

    def issue(self, authority: Authority, session: Session, now: datetime,
              lifetime: timedelta) -> tuple[Intent, Switch]:
        """A new activation intent for `session` and the switch it was made against; any older
        open intent of the environment is voided (revision + 1), so only the newest can ever be
        confirmed."""
        with self._write() as db:
            current = self.read_switch(db, authority.environment)
            if authority.pending:
                raise LiveRefused(Cause.PENDING)
            if not _can_arm(current, authority):
                raise LiveRefused(Cause.STILL_ENDING if unlike(current, authority)
                                  is Winding.AUTHORITY else Cause.NOT_OFF)
            if session.account != authority.owner:
                raise LiveRefused(Cause.NOT_OWNER)
            if session.security_version < self._floor(db, session.account):
                raise LiveRefused(Cause.BELOW_FLOOR)
            revision = current.revision
            if self._void_open(db, "environment = ?", (authority.environment,)):
                revision = self.advance(db, authority.environment, current.state)
            intent = Intent(
                base64.urlsafe_b64encode(secrets.token_bytes(INTENT_ID_BYTES)).rstrip(b"=")
                .decode("ascii"), authority.environment, authority.owner,
                authority.account_digest, authority.generation, authority.limits_digest,
                authority.next_limits_digest, authority.authorization_revision, revision,
                session.family, session.security_version, session.credential, now, now + lifetime)
            intent.message()  # refuses a field the confirmed bytes cannot carry
            db.execute(f"INSERT INTO intents VALUES ({', '.join('?' * (len(fields(Intent)) + 1))})",
                       (*_row(intent), IntentState.ISSUED.value))
            return intent, current

    def remember_limits(self, digest: str, values: Mapping[str, str]) -> None:
        """What a digest of money limits stands for, so that a later change can be named."""
        with self._write() as db:
            db.execute("INSERT OR IGNORE INTO limits VALUES (?, ?)",
                       (digest, json.dumps(dict(values), sort_keys=True)))

    def limits(self, digest: str | None) -> dict[str, str] | None:
        """The limits `remember_limits` kept under `digest`; None when it never saw it."""
        with self._write() as db:
            row = db.execute("SELECT limit_values FROM limits WHERE digest = ?",
                             (digest,)).fetchone()
            return None if row is None else json.loads(row[0])

    def commit_native(self, intent_id: str, session: Session, key: bytes, signature: str,
                      authority: Authority, now: datetime, keep: timedelta) -> Receipt:
        """Confirm with the step-up key of `session`, which must be the sign-in that asked. A
        signature that does not verify leaves the intent as it was; only a verified confirmation
        can close it."""
        intent = self._intent(intent_id, session.account, authority.environment)
        if hashlib.sha256(key).hexdigest() != intent.credential:
            raise LiveRefused(Cause.PROOF_MISMATCH)
        try:
            stepup.verify(key, signature, intent.message())
        except stepup.StepUpRefused as exc:
            raise LiveRefused(Cause.PROOF_MISMATCH) from exc
        digest = "native:" + hashlib.sha256(signature.encode("ascii")).hexdigest()
        return self._commit(intent, session, digest, now + keep, session.security_version,
                            authority, now)

    def commit_web(self, intent_id: str, session: Session, proof_account: str, proof_client: str,
                   proof_binding: str, proof_jti: str, proof_version: int,
                   proof_expires_at: datetime, authority: Authority, now: datetime,
                   keep: timedelta) -> Receipt:
        """Confirm with a Live proof the caller has already checked (signin.check_live_proof)."""
        intent = self._intent(intent_id, session.account, authority.environment)
        if (proof_account, proof_client) != (intent.owner, intent.credential) \
                or not secrets.compare_digest(proof_binding, intent.binding()):
            raise LiveRefused(Cause.PROOF_MISMATCH)
        digest = "web:" + hashlib.sha256(proof_jti.encode("utf-8")).hexdigest()
        return self._commit(intent, session, digest, proof_expires_at + keep, proof_version,
                            authority, now)

    def _intent(self, intent_id: str, owner: str, environment: str) -> Intent:
        with self._write() as db:
            row = db.execute("SELECT * FROM intents WHERE intent_id = ? AND owner = ? AND "
                             "environment = ?", (intent_id, owner, environment)).fetchone()
        if row is None:
            raise LiveRefused(Cause.UNKNOWN_INTENT)
        return _from_row(row)

    def _commit(self, intent: Intent, session: Session, proof_digest: str, keep_until: datetime,
                version: int, authority: Authority, now: datetime) -> Receipt:
        with self._write() as db:
            state = IntentState(db.execute("SELECT state FROM intents WHERE intent_id = ?",
                                           (intent.intent_id,)).fetchone()[0])
            if state is not IntentState.ISSUED:
                raise LiveRefused(Cause.INTENT_CLOSED)
            if db.execute("SELECT 1 FROM used_proofs WHERE digest = ?",
                          (proof_digest,)).fetchone():
                raise LiveRefused(Cause.PROOF_USED)
            db.execute("DELETE FROM used_proofs WHERE keep_until <= ?", (now.isoformat(),))
            current = self.read_switch(db, intent.environment)
            cause = None
            if now >= intent.expires_at:
                cause, closed = Cause.EXPIRED, IntentState.EXPIRED
            elif (not _can_arm(current, authority) or current.revision != intent.expected_revision
                  or authority.pending or _frozen(authority) != _frozen_intent(intent)
                  or session.family != intent.session_family):
                cause, closed = Cause.STALE, IntentState.VOID
            elif version != intent.security_version \
                    or version < self._floor(db, intent.owner):
                cause, closed = Cause.BELOW_FLOOR, IntentState.VOID
            db.execute("INSERT INTO used_proofs VALUES (?, ?)", (proof_digest,
                                                                 keep_until.isoformat()))
            if cause is not None:
                db.execute("UPDATE intents SET state = ? WHERE intent_id = ?",
                           (closed.value, intent.intent_id))
                return self._receipt(db, intent, cause.value, current.revision, now)
            revision = self.advance(db, intent.environment, State.ON, (
                intent.owner, intent.account_digest, intent.generation, intent.security_version,
                intent.limits_digest, intent.next_limits_digest, intent.authorization_revision))
            db.execute("UPDATE intents SET state = ? WHERE intent_id = ?",
                       (IntentState.COMMITTED.value, intent.intent_id))
            return self._receipt(db, intent, State.ON.value, revision, now)

    def _receipt(self, db: sqlite3.Connection, intent: Intent, outcome: str, revision: int,
                 now: datetime) -> Receipt:
        db.execute("INSERT INTO receipts VALUES (?, ?, ?, ?, ?, ?)",
                   (intent.intent_id, intent.environment, intent.owner, outcome, revision,
                    now.isoformat()))
        return Receipt(intent.intent_id, outcome, revision,
                       self.read_switch(db, intent.environment))

    def receipt(self, intent_id: str, owner: str, environment: str) -> Receipt:
        """The recorded outcome of the owner's own intent and the switch as it is now; never
        writes and never re-creates an intent."""
        with self._write() as db:
            row = db.execute("SELECT outcome, revision FROM receipts WHERE intent_id = ? AND "
                             "owner = ? AND environment = ?",
                             (intent_id, owner, environment)).fetchone()
            if row is None:
                raise LiveRefused(Cause.UNKNOWN_INTENT)
            return Receipt(intent_id, row[0], row[1], self.read_switch(db, environment))

    def off(self, environment: str) -> Switch:
        """Off: on -> winding_down, and one that waited for its limits to be confirmed waits no
        more; in every state any open activation intent is voided with a
        new revision first, so a confirmation already on its way can never turn Live on. A
        second Off with nothing open writes nothing."""
        with self._write() as db:
            current = self.read_switch(db, environment)
            voided = self._void_open(db, "environment = ?", (environment,))
            if current.state is State.ON or current.winding is Winding.LIMITS:
                self.advance(db, environment, State.WINDING_DOWN, winding=Winding.OFF)
            elif voided:
                self.advance(db, environment, current.state)
            return self.read_switch(db, environment)

    # --- events from accounts and authority --------------------------------------------------

    def raise_floor(self, account: str, version: int) -> None:
        """An account-wide security change: the floor only rises. Every switch armed by that
        account at a lower version winds down and its lower open intents are voided, even if
        the session that armed it is gone. A duplicate or older notice changes no switch armed
        at or above the stored floor; it only finishes cleanup an interrupted one left."""
        with self._write() as db:
            db.execute("INSERT INTO floors VALUES (?, ?) ON CONFLICT (account) DO UPDATE SET "
                       "version = max(version, excluded.version)", (account, version))
            floor = self._floor(db, account)
            for (environment,) in db.execute(
                    "SELECT environment FROM switch WHERE owner = ? AND state = ? AND "
                    "security_version < ?", (account, State.ON.value, floor)).fetchall():
                self._void_open(db, "environment = ?", (environment,))
                self.advance(db, environment, State.WINDING_DOWN, winding=Winding.SECURITY)
            for (environment,) in db.execute(
                    "SELECT DISTINCT environment FROM intents WHERE owner = ? AND state = ? AND "
                    "security_version < ?", (account, IntentState.ISSUED.value, floor)).fetchall():
                self._void_open(db, "owner = ? AND security_version < ?", (account, floor))
                self.advance(db, environment, self.read_switch(db, environment).state)

    def authority_changed(self, authority: Authority) -> Switch:
        """A staged or committed change of the key, account, authorization or money limits: an
        active switch that no longer matches it winds down and its open intents are voided; while
        the change is pending, open intents are voided in every state. Any other open intent for
        an older authority is refused as stale when it is committed."""
        with self._write() as db:
            current = self.read_switch(db, authority.environment)
            why = unlike(current, authority)
            if why is None and current.limits_digest != authority.limits_digest:
                # The day the confirmed change was waiting for: from now on only it counts.
                db.execute("UPDATE switch SET limits_digest = ?, next_limits_digest = NULL "
                           "WHERE environment = ?", (authority.limits_digest,
                                                     authority.environment))
            if current.state is State.ON and why is not None:
                self._void_open(db, "environment = ?", (authority.environment,))
                self.advance(db, authority.environment, State.WINDING_DOWN, winding=why)
            elif current.winding is Winding.LIMITS and why is Winding.AUTHORITY:
                # Nothing is left to confirm the new limits for.
                self.advance(db, authority.environment, State.WINDING_DOWN, winding=why)
            elif authority.pending and self._void_open(db, "environment = ?",
                                                       (authority.environment,)):
                self.advance(db, authority.environment, current.state)
            return self.read_switch(db, authority.environment)

    def finish_off(self, environment: str, flat: Flat) -> Switch:
        """winding_down -> off, atomically with the check that every admitted send is resolved
        and that a fresh reconciliation on the armed account shows it flat. A failed or empty
        local read is never a Flat: the caller builds one only from a successful broker read.
        The read must be later than every admission and every resolution of the environment, so
        a fill that landed after an older flat read is never left unmanaged."""
        with self._write() as db:
            current = self.read_switch(db, environment)
            if current.state is not State.WINDING_DOWN:
                raise LiveRefused(Cause.NOT_WINDING)
            if current.winding is Winding.LIMITS:
                raise LiveRefused(Cause.WAITING)
            if flat.account_digest != current.account_digest:
                raise LiveRefused(Cause.NOT_FLAT)
            if db.execute("SELECT 1 FROM admissions WHERE environment = ? AND state != ?",
                          (environment, "resolved")).fetchone():
                raise LiveRefused(Cause.UNRESOLVED)
            for admitted, resolved in db.execute(
                    "SELECT admitted_at, resolved_at FROM admissions WHERE environment = ?",
                    (environment,)).fetchall():
                if any(datetime.fromisoformat(at) >= flat.read_at
                       for at in (admitted, resolved) if at is not None):
                    raise LiveRefused(Cause.NOT_FLAT)
            self.advance(db, environment, State.OFF)
            return self.read_switch(db, environment)

    def give_up(self, environment: str, account_digest: str | None, now: datetime,
                write_off: Callable[[], None]) -> Switch:
        """winding_down -> off by the operator's word, for an armed account no key reads any more:
        no Flat of it can come. `account_digest`: the account the key in place reads, None
        without a key; the armed one is refused, `finish_off` is its way. Sends whose outcome
        was never read end with it. `write_off` ends the bot's own records of that account; it
        runs once nothing here refuses and before the switch is off, so one that fails or a
        crash in between leaves the wind-down to be given up again."""
        with self._write() as db:
            current = self.read_switch(db, environment)
            if current.state is not State.WINDING_DOWN:
                raise LiveRefused(Cause.NOT_WINDING)
            if account_digest == current.account_digest:
                raise LiveRefused(Cause.STILL_READ)
            write_off()
            self._void_open(db, "environment = ?", (environment,))
            db.execute("UPDATE admissions SET state = ?, resolved_at = ? WHERE environment = ? "
                       "AND state != ?", ("resolved", now.isoformat(), environment, "resolved"))
            self.advance(db, environment, State.OFF)
            return self.read_switch(db, environment)

    # --- the sender -------------------------------------------------------------------------

    def start_sender(self, environment: str) -> int:
        """A new sending process registers and gets the next epoch; every admission of an older
        epoch is then from a sender that can no longer admit, so its outcome can be settled by
        reading the broker."""
        with self._write() as db:
            self.read_switch(db, environment)
            db.execute("UPDATE switch SET sender_epoch = sender_epoch + 1 WHERE environment = ?",
                       (environment,))
            return self.read_switch(db, environment).sender_epoch

    def prune(self, before: datetime) -> None:
        """Forget resolved admissions, closed intents and receipts older than `before`."""
        with self._write() as db:
            for (op_id, at) in db.execute("SELECT op_id, resolved_at FROM admissions WHERE "
                                          "resolved_at IS NOT NULL").fetchall():
                if datetime.fromisoformat(at) < before:
                    db.execute("DELETE FROM admissions WHERE op_id = ?", (op_id,))
            for (intent_id, at) in db.execute(
                    "SELECT intent_id, expires_at FROM intents WHERE state != ?",
                    (IntentState.ISSUED.value,)).fetchall():
                if datetime.fromisoformat(at) < before:
                    db.execute("DELETE FROM intents WHERE intent_id = ?", (intent_id,))
                    db.execute("DELETE FROM receipts WHERE intent_id = ?", (intent_id,))

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """For dispatch.py: one write transaction on this store."""
        with self._write() as db:
            yield db


def unlike(current: Switch, authority: Authority) -> Winding | None:
    """Why the switch no longer stands for what is in force now; None while it does."""
    if authority.pending or (current.owner, current.account_digest, current.generation,
                             current.authorization_revision) != (
            authority.owner, authority.account_digest, authority.generation,
            authority.authorization_revision):
        return Winding.AUTHORITY
    confirmed = (current.limits_digest, current.next_limits_digest)
    return None if authority.limits_digest in confirmed else Winding.LIMITS


def _can_arm(current: Switch, authority: Authority) -> bool:
    """Off, or still winding down what the same owner, account and key opened: the owner may turn
    Live on again before the last position is closed, for example to confirm a new limit. While it
    is on only changed limits are left to confirm, today's (also before the bot saw the change) or
    the next day's."""
    if current.state is State.OFF:
        return True
    if current.state is State.WINDING_DOWN:
        return (current.owner, current.account_digest, current.generation) == (
            authority.owner, authority.account_digest, authority.generation)
    why = unlike(current, authority)
    return why is Winding.LIMITS or (why is None and authority.next_limits_digest not in (
        None, current.limits_digest, current.next_limits_digest))


def _row(intent: Intent) -> tuple:
    return tuple(value.isoformat() if isinstance(value, datetime) else value
                 for value in (getattr(intent, f.name) for f in fields(Intent)))


def _from_row(row: tuple) -> Intent:
    values = list(row[:len(fields(Intent))])
    values[-2:] = [datetime.fromisoformat(values[-2]), datetime.fromisoformat(values[-1])]
    return Intent(*values)


def _frozen(authority: Authority) -> tuple:
    return (authority.owner, authority.account_digest, authority.generation,
            authority.limits_digest, authority.next_limits_digest,
            authority.authorization_revision)


def _frozen_intent(intent: Intent) -> tuple:
    return (intent.owner, intent.account_digest, intent.generation, intent.limits_digest,
            intent.next_limits_digest, intent.authorization_revision)
