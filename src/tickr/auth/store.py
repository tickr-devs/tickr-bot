"""tickr-auth's own store: accounts, passkeys, one-time challenges and the journal, in one
SQLite file in the service's own data folder (never the bot's).

Every ceremony runs in one write transaction (`ceremony()`, BEGIN IMMEDIATE): consuming its
challenge, raising the credential's counter high-water mark and journaling the outcome commit
together or not at all, so a crash or a concurrent request can neither redeem a challenge twice
nor lower a counter. Only digests of challenges are kept. The journal holds the event, the
account id and a cause, never an address, a credential, a challenge or anything a person typed.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

SCHEMA_VERSION = 2  # PRAGMA user_version of a store this code reads and writes
FILE_MODE = 0o600  # owner read/write only
FOLDER_MODE = 0o700
SECONDS_PER_DAY = 86400

SCHEMA = """
CREATE TABLE accounts (
  id TEXT PRIMARY KEY,
  email TEXT NOT NULL UNIQUE,
  role TEXT NOT NULL CHECK (role IN ('owner', 'admin')),
  active INTEGER NOT NULL CHECK (active IN (0, 1)),
  created_at TEXT NOT NULL
);
CREATE TABLE passkeys (
  credential_id BLOB PRIMARY KEY,
  account_id TEXT NOT NULL REFERENCES accounts(id),
  user_handle BLOB NOT NULL,
  public_key BLOB NOT NULL,
  sign_count INTEGER NOT NULL CHECK (sign_count >= 0),
  backup_eligible INTEGER NOT NULL CHECK (backup_eligible IN (0, 1)),
  created_at TEXT NOT NULL,
  last_used_at TEXT
);
CREATE TABLE challenges (
  digest TEXT PRIMARY KEY,
  purpose TEXT NOT NULL,
  expires_at REAL NOT NULL,
  requester TEXT NOT NULL DEFAULT ''
);
CREATE TABLE journal (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at TEXT NOT NULL,
  event TEXT NOT NULL,
  account_id TEXT,
  cause TEXT NOT NULL
);
"""


# Added in version 2: passwords, TOTP, half-finished sign-ins and the requester of a challenge
# (MIGRATIONS[1] adds them to a version 1 store).
SCHEMA_2 = """
CREATE TABLE passwords (
  account_id TEXT PRIMARY KEY REFERENCES accounts(id),
  hash TEXT NOT NULL,
  changed_at TEXT NOT NULL
);
CREATE TABLE totp (
  account_id TEXT PRIMARY KEY REFERENCES accounts(id),
  secret BLOB NOT NULL,
  last_step INTEGER NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE pending (
  digest TEXT PRIMARY KEY,
  account_id TEXT NOT NULL REFERENCES accounts(id),
  kind TEXT NOT NULL,
  data BLOB,
  expires_at REAL NOT NULL,
  attempts INTEGER NOT NULL
);
"""
# A version 1 challenges table gets the requester column; a new store has it already.
MIGRATIONS = {1: "ALTER TABLE challenges ADD COLUMN requester TEXT NOT NULL DEFAULT '';"
                 + SCHEMA_2}  # from version N to N + 1


class StoreError(Exception):
    """The store file is not one this code reads (wrong schema version, unreadable)."""


@dataclass(frozen=True)
class Account:
    id: str
    email: str
    role: str
    active: bool


@dataclass(frozen=True)
class Passkey:
    credential_id: bytes
    account_id: str
    user_handle: bytes
    public_key: bytes
    sign_count: int
    backup_eligible: bool


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


class Store:
    def __init__(self, path: Path, busy_timeout_seconds: int) -> None:
        self.path = path
        self.busy_timeout_seconds = busy_timeout_seconds

    def open(self) -> None:
        """Create the folder and file (0700/0600) with the schema, or check an existing one."""
        self.path.parent.mkdir(mode=FOLDER_MODE, parents=True, exist_ok=True)
        if not self.path.exists():
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, FILE_MODE)
            os.close(fd)
            with self._connect() as db:
                db.executescript(SCHEMA + SCHEMA_2)
                db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            return
        db = self._connect()
        try:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            while version in MIGRATIONS:
                db.executescript(f"BEGIN IMMEDIATE; {MIGRATIONS[version]} "
                                 f"PRAGMA user_version = {version + 1}; COMMIT;")
                version += 1
        finally:
            db.close()
        if version != SCHEMA_VERSION:
            raise StoreError(f"store schema {version}, this code reads {SCHEMA_VERSION}")

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=self.busy_timeout_seconds,
                             isolation_level=None, check_same_thread=False)
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA synchronous = FULL")
        return db

    @contextlib.contextmanager
    def ceremony(self) -> Iterator[Ceremony]:
        """One write transaction: everything done through the yielded Ceremony commits when
        the block ends, also when it ends by a refusal raised inside it (the refusal's
        consumed challenge and journal line must stay), and rolls back on any other error."""
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            work = Ceremony(db)
            try:
                yield work
            except Refusal:
                db.execute("COMMIT")
                raise
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")
        finally:
            db.close()

    def read(self) -> Ceremony:
        """A read-only view (autocommit); for commands and tests."""
        return Ceremony(self._connect())


class Refusal(Exception):
    """A ceremony refused; whatever it consumed or journaled before raising is committed."""

    def __init__(self, code: str, cause: str, account_id: str | None = None) -> None:
        super().__init__(cause)
        self.code = code
        self.cause = cause
        self.account_id = account_id  # the account the refused attempt named, when known


class Ceremony:
    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db

    # challenges

    def waiting_challenges(self, now: float, requester: str = "") -> tuple[int, int]:
        """(all waiting challenges, those of `requester`), after dropping expired ones."""
        self.db.execute("DELETE FROM challenges WHERE expires_at <= ?", (now,))
        total = self.db.execute("SELECT COUNT(*) FROM challenges").fetchone()[0]
        mine = self.db.execute("SELECT COUNT(*) FROM challenges WHERE requester = ?",
                               (digest(requester.encode()),)).fetchone()[0]
        return total, mine

    def add_challenge(self, challenge: bytes, purpose: str, expires_at: float,
                      requester: str = "") -> None:
        """`requester` (the client address key) is kept as a digest only."""
        self.db.execute("INSERT INTO challenges VALUES (?, ?, ?, ?)",
                        (digest(challenge), purpose, expires_at,
                         digest(requester.encode())))

    def consume_challenge(self, challenge: bytes, purpose: str, now: float) -> bool:
        """True once for a waiting, unexpired challenge of this purpose; it is gone after."""
        row = self.db.execute("DELETE FROM challenges WHERE digest = ? RETURNING purpose, "
                              "expires_at", (digest(challenge),)).fetchone()
        return row is not None and row[0] == purpose and row[1] > now

    # accounts and passkeys

    def add_account(self, account: Account, now: datetime) -> None:
        self.db.execute("INSERT INTO accounts VALUES (?, ?, ?, ?, ?)",
                        (account.id, account.email, account.role, int(account.active),
                         now.isoformat()))

    def account(self, account_id: str) -> Account | None:
        row = self.db.execute("SELECT id, email, role, active FROM accounts WHERE id = ?",
                              (account_id,)).fetchone()
        return Account(row[0], row[1], row[2], bool(row[3])) if row else None

    def add_passkey(self, key: Passkey, now: datetime) -> None:
        self.db.execute("INSERT INTO passkeys VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
                        (key.credential_id, key.account_id, key.user_handle, key.public_key,
                         key.sign_count, int(key.backup_eligible), now.isoformat()))

    def passkey(self, credential_id: bytes) -> Passkey | None:
        row = self.db.execute("SELECT credential_id, account_id, user_handle, public_key, "
                              "sign_count, backup_eligible FROM passkeys "
                              "WHERE credential_id = ?", (credential_id,)).fetchone()
        return Passkey(row[0], row[1], row[2], row[3], row[4], bool(row[5])) if row else None

    def passkeys_of(self, account_id: str) -> list[Passkey]:
        rows = self.db.execute("SELECT credential_id, account_id, user_handle, public_key, "
                               "sign_count, backup_eligible FROM passkeys "
                               "WHERE account_id = ? ORDER BY created_at", (account_id,))
        return [Passkey(r[0], r[1], r[2], r[3], r[4], bool(r[5])) for r in rows]

    def used_passkey(self, credential_id: bytes, sign_count: int, now: datetime) -> None:
        """Raise the counter high-water mark (never lower it) and stamp the use."""
        self.db.execute("UPDATE passkeys SET sign_count = MAX(sign_count, ?), last_used_at = ? "
                        "WHERE credential_id = ?", (sign_count, now.isoformat(), credential_id))

    def remove_passkey(self, credential_id: bytes) -> bool:
        return self.db.execute("DELETE FROM passkeys WHERE credential_id = ?",
                               (credential_id,)).rowcount == 1

    # passwords and TOTP

    def password_hash(self, account_id: str) -> str | None:
        row = self.db.execute("SELECT hash FROM passwords WHERE account_id = ?",
                              (account_id,)).fetchone()
        return row[0] if row else None

    def set_password(self, account_id: str, hashed: str, now: datetime) -> None:
        self.db.execute("INSERT INTO passwords VALUES (?, ?, ?) ON CONFLICT(account_id) DO "
                        "UPDATE SET hash = excluded.hash, changed_at = excluded.changed_at",
                        (account_id, hashed, now.isoformat()))

    def account_by_email(self, email: str) -> Account | None:
        row = self.db.execute("SELECT id, email, role, active FROM accounts "
                              "WHERE lower(email) = lower(?)", (email,)).fetchone()
        return Account(row[0], row[1], row[2], bool(row[3])) if row else None

    def totp(self, account_id: str) -> tuple[bytes, int] | None:
        row = self.db.execute("SELECT secret, last_step FROM totp WHERE account_id = ?",
                              (account_id,)).fetchone()
        return (row[0], row[1]) if row else None

    def set_totp(self, account_id: str, sealed: bytes, step: int, now: datetime) -> None:
        self.db.execute("INSERT INTO totp VALUES (?, ?, ?, ?) ON CONFLICT(account_id) DO "
                        "UPDATE SET secret = excluded.secret, last_step = excluded.last_step, "
                        "created_at = excluded.created_at",
                        (account_id, sealed, step, now.isoformat()))

    def used_totp_step(self, account_id: str, step: int) -> None:
        self.db.execute("UPDATE totp SET last_step = MAX(last_step, ?) WHERE account_id = ?",
                        (step, account_id))

    # half-finished sign-ins and enrolments

    def waiting_pending(self, now: float, account_id: str = "") -> tuple[int, int]:
        """(all live pending entries, those of `account_id`), after dropping expired ones."""
        self.db.execute("DELETE FROM pending WHERE expires_at <= ?", (now,))
        total = self.db.execute("SELECT COUNT(*) FROM pending").fetchone()[0]
        mine = self.db.execute("SELECT COUNT(*) FROM pending WHERE account_id = ?",
                               (account_id,)).fetchone()[0]
        return total, mine

    def add_pending(self, token: bytes, account_id: str, kind: str, data: bytes | None,
                    expires_at: float) -> None:
        self.db.execute("INSERT INTO pending VALUES (?, ?, ?, ?, ?, 0)",
                        (digest(token), account_id, kind, data, expires_at))

    def pending(self, token: bytes, kind: str, now: float) -> tuple[str, bytes | None, int] | None:
        """(account id, data, attempts so far) of a live pending entry of this kind."""
        row = self.db.execute("SELECT account_id, data, attempts, kind, expires_at FROM pending "
                              "WHERE digest = ?", (digest(token),)).fetchone()
        if row is None or row[3] != kind or row[4] <= now:
            return None
        return row[0], row[1], row[2]

    def pending_attempt(self, token: bytes) -> None:
        self.db.execute("UPDATE pending SET attempts = attempts + 1 WHERE digest = ?",
                        (digest(token),))

    def end_pending(self, token: bytes) -> None:
        self.db.execute("DELETE FROM pending WHERE digest = ?", (digest(token),))

    # journal

    def journal(self, now: datetime, event: str, account_id: str | None, cause: str) -> None:
        self.db.execute("INSERT INTO journal (at, event, account_id, cause) VALUES (?, ?, ?, ?)",
                        (now.isoformat(), event, account_id, cause))

    def prune_journal(self, now: datetime, days: int) -> None:
        cutoff = (now - timedelta(days=days)).astimezone(UTC).isoformat()
        self.db.execute("DELETE FROM journal WHERE at < ?", (cutoff,))

    def journal_lines(self) -> list[tuple[str, str, str | None, str]]:
        return [tuple(r) for r in self.db.execute(
            "SELECT at, event, account_id, cause FROM journal ORDER BY id")]
