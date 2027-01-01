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
import secrets
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

from tickr.auth import mailtext

SCHEMA_VERSION = 17  # PRAGMA user_version of a store this code reads and writes
EVENT_ID_BYTES = 16  # an outbox event id: 16 random bytes, 32 hex characters
FILE_MODE = 0o600  # owner read/write only
FOLDER_MODE = 0o700
SECONDS_PER_DAY = 86400
MEMBER = "member"  # an invited person: signs in here, has no access to the trading API
# Roles the trading API of this server takes a sign-in of: it reads any other as not eligible
# (tickr.auth.sync).
BOT_ROLES = frozenset({"owner", "admin"})

INVITE = "invite"  # pending kind of an invite (tickr.auth.invite)
SETUP = "setup"  # pending kind of a setup token (tickr.auth.accountsetup), one per account
RESET_LINK = "reset-link"  # pending kind of a password reset link (tickr.auth.reset)
# Pending kinds of a self-service recovery (tickr.auth.selfrecovery): the mailed start link, then
# the open recovery (under the same token), its cancel token and its setup token.
RECOVERY_LINK = "recovery-link"
RECOVERY = "recovery"
RECOVERY_CANCEL = "recovery-cancel"
RECOVERY_SETUP = "recovery-setup"
RECOVERY_KINDS = (RECOVERY_LINK, RECOVERY, RECOVERY_CANCEL, RECOVERY_SETUP)
# Pending kinds bounded elsewhere, which take no place among an account's few pending ceremonies:
# only the owner makes an invite, an account has one setup token and one recovery at most, and a
# link that anyone may ask for is bounded by the mail budgets, so asking never blocks the
# account's own sign-in.
UNCOUNTED = (INVITE, SETUP, RESET_LINK, *RECOVERY_KINDS)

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
# Added in version 3: each account's security version (it rises with every security change and
# is in every grant), the version a half-finished ceremony started at, and the outbox of revoke
# events still to be delivered to the trading API (api/revoke.py there).
SCHEMA_3 = """
ALTER TABLE accounts ADD COLUMN security_version INTEGER NOT NULL DEFAULT 0;
ALTER TABLE pending ADD COLUMN version INTEGER NOT NULL DEFAULT 0;
CREATE TABLE outbox (
  event_id TEXT PRIMARY KEY,
  account_id TEXT NOT NULL REFERENCES accounts(id),
  version INTEGER NOT NULL,
  cause TEXT NOT NULL,
  created_at TEXT NOT NULL,
  delivered_at TEXT
);
"""
# Added in version 6: emailed sign-in codes, the mail outbox that carries them, and the request
# log their budgets count. A code row keeps only an HMAC verifier; an outbox row keeps the sealed
# recipient and code until it is sent, dropped or expired. Version 14 replaces the first two.
SCHEMA_6 = """
CREATE TABLE email_codes (
  digest TEXT PRIMARY KEY,
  account_id TEXT NOT NULL REFERENCES accounts(id),
  client TEXT NOT NULL,
  version INTEGER NOT NULL,
  key_version INTEGER NOT NULL,
  verifier BLOB NOT NULL,
  expires_at REAL NOT NULL,
  wrong INTEGER NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('open', 'used', 'void')),
  created_at REAL NOT NULL
);
CREATE TABLE mail_outbox (
  id TEXT PRIMARY KEY,
  code_digest TEXT NOT NULL UNIQUE REFERENCES email_codes(digest),
  sealed BLOB,
  state TEXT NOT NULL CHECK (state IN ('queued', 'sent', 'dropped')),
  claimed_until REAL,
  sends INTEGER NOT NULL,
  created_at REAL NOT NULL
);
CREATE TABLE mail_requests (
  at REAL NOT NULL,
  scope TEXT NOT NULL,
  key TEXT NOT NULL
);
CREATE INDEX mail_requests_key ON mail_requests (scope, key, at);
"""
# Added in version 7: each account's one stable WebAuthn user handle (filled from its passkeys
# where they agree, left empty where they conflict, so recovery refuses until it is resolved),
# and the operator's recovery approvals (tickr.auth.recovery), kept as digests of their secret.
SCHEMA_7 = """
ALTER TABLE accounts ADD COLUMN user_handle BLOB;
UPDATE accounts SET user_handle = (SELECT MIN(user_handle) FROM passkeys p WHERE p.account_id =
  accounts.id GROUP BY p.account_id HAVING COUNT(DISTINCT p.user_handle) = 1);
CREATE TABLE recovery_approvals (
  digest TEXT PRIMARY KEY,
  account_id TEXT NOT NULL REFERENCES accounts(id),
  version INTEGER NOT NULL,
  expires_at REAL NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('open', 'used', 'void')),
  approved_at TEXT NOT NULL,
  ended_at TEXT
);
"""
# Added in version 8: recovery codes (HMAC verifiers only, one set per account) and the recovery
# requests a password plus a saved code opens (tickr.auth.recovery); a request changes nothing.
SCHEMA_8 = """
CREATE TABLE recovery_codes (
  verifier BLOB PRIMARY KEY,
  account_id TEXT NOT NULL REFERENCES accounts(id),
  key_version INTEGER NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('open', 'used', 'void')),
  created_at TEXT NOT NULL,
  ended_at TEXT
);
CREATE TABLE recovery_requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  account_id TEXT NOT NULL REFERENCES accounts(id),
  opened_at TEXT NOT NULL
);
"""
# Added in version 9: the store's identity and authority revision, for the trading API's
# reconciliation (tickr.auth.sync). `generation` is random, written once when the store gets
# this version; `revision` rises by one in the same transaction as every write that changes who
# may sign in or with what (accounts, factors, recovery codes and approvals, revoke events),
# through the triggers below, so no code path can change authority without it; each account
# keeps the revision of its own last such change. A sign count, a last-used time or a TOTP step
# is not authority and does not move it.
def _revision_trigger(name: str, event: str, table: str, account: str) -> str:
    """One authority trigger: the store revision rises by one, and the account the row
    belongs to records it as its last change."""
    return (f"CREATE TRIGGER revision_{name} AFTER {event} ON {table} BEGIN "
            "UPDATE authority SET revision = revision + 1; "
            "UPDATE accounts SET changed_revision = (SELECT revision FROM authority) "
            f"WHERE id = {account}; END;")


# (name, event, table, the account the row belongs to), as version 9 created them
REVISION_TRIGGERS = (
    ("accounts_insert", "INSERT", "accounts", "NEW.id"),
    ("accounts_update", "UPDATE OF role, active, security_version, user_handle", "accounts",
     "NEW.id"),
    ("passkeys_insert", "INSERT", "passkeys", "NEW.account_id"),
    ("passkeys_delete", "DELETE", "passkeys", "OLD.account_id"),
    ("passwords_insert", "INSERT", "passwords", "NEW.account_id"),
    ("passwords_update", "UPDATE OF hash", "passwords", "NEW.account_id"),
    ("passwords_delete", "DELETE", "passwords", "OLD.account_id"),
    ("totp_insert", "INSERT", "totp", "NEW.account_id"),
    ("totp_update", "UPDATE OF secret", "totp", "NEW.account_id"),
    ("totp_delete", "DELETE", "totp", "OLD.account_id"),
    ("recovery_codes_insert", "INSERT", "recovery_codes", "NEW.account_id"),
    ("recovery_codes_update", "UPDATE OF state", "recovery_codes", "NEW.account_id"),
    ("recovery_codes_delete", "DELETE", "recovery_codes", "OLD.account_id"),
    ("recovery_approvals_insert", "INSERT", "recovery_approvals", "NEW.account_id"),
    ("recovery_approvals_update", "UPDATE OF state", "recovery_approvals", "NEW.account_id"),
    ("recovery_approvals_delete", "DELETE", "recovery_approvals", "OLD.account_id"),
    ("outbox_insert", "INSERT", "outbox", "NEW.account_id"),
)
SCHEMA_9 = """
CREATE TABLE authority (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  generation TEXT NOT NULL,
  revision INTEGER NOT NULL CHECK (revision >= 0)
);
INSERT INTO authority VALUES (1, lower(hex(randomblob(16))), 0);
ALTER TABLE accounts ADD COLUMN changed_revision INTEGER NOT NULL DEFAULT 0;
""" + "\n".join(_revision_trigger(*row) for row in REVISION_TRIGGERS) + "\n"
# Added in version 10: an account's email counts as authority (its mail goes to it), and so does a
# passkey row changed in place. Left out on purpose, as use rather than authority: challenges,
# half-finished ceremonies, the journal, the mail outbox and its request log, and recovery
# requests (they change nothing). A data-key rotation re-seals each TOTP secret and so moves the
# revision with no authority change: a higher revision says "look again", never "access changed".
SCHEMA_10 = """
DROP TRIGGER revision_accounts_update;
""" + _revision_trigger("accounts_update",
                        "UPDATE OF email, role, active, security_version, user_handle",
                        "accounts", "NEW.id") + "\n" + _revision_trigger(
    "passkeys_update", "UPDATE OF credential_id, account_id, user_handle, public_key",
    "passkeys", "NEW.account_id") + "\n"
# Added in version 11: each revoke event carries the store revision of the change that queued it
# (written by `advance` in that transaction, after the outbox row's own revision step), so the
# trading API holds the account until it has applied a complete snapshot at or past it. A
# revision, once set, never changes. Rows queued before this version get one step past the
# store's revision at this migration, so at or past the change each stands for, possibly many
# steps past it (an event read as later than it was only holds its account longer; never
# shorter).
SCHEMA_11 = """
ALTER TABLE outbox ADD COLUMN revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0);
UPDATE authority SET revision = revision + 1 WHERE EXISTS (SELECT 1 FROM outbox);
UPDATE outbox SET revision = (SELECT revision FROM authority);
CREATE TRIGGER outbox_revision_fixed BEFORE UPDATE OF revision ON outbox
WHEN OLD.revision != 0 BEGIN SELECT RAISE(ABORT, 'an event revision never changes'); END;
"""
# Added in version 12: the one-time enrollment of each recipient of the authority (the trading
# API's checkpoint), claimed in the transaction that renders its first snapshot and committed
# before that snapshot is sent. A claim is never changed or removed here: a lost answer leaves
# it claimed, so a second first-use authorization is never issued (recovery is its own step).
SCHEMA_12 = """
CREATE TABLE enrollments (
  recipient TEXT PRIMARY KEY CHECK (length(recipient) > 0),
  deployment TEXT NOT NULL CHECK (length(deployment) > 0),
  claim TEXT NOT NULL UNIQUE,
  revision INTEGER NOT NULL CHECK (revision >= 0),
  claimed_at TEXT NOT NULL
);
CREATE TRIGGER enrollments_fixed BEFORE UPDATE ON enrollments
BEGIN SELECT RAISE(ABORT, 'an enrollment never changes'); END;
CREATE TRIGGER enrollments_kept BEFORE DELETE ON enrollments
BEGIN SELECT RAISE(ABORT, 'an enrollment is never removed'); END;
"""
# Added in version 13: the role 'member', and whether an account still has to set up its factors
# (`setup_required`: nothing is signed for it until it has a passkey, a password and TOTP;
# written when the account is invited and cleared by the write that adds the last of the three,
# so an account made before this version, or by a command, is never held). A role is a CHECK of
# the table, so `accounts` is rebuilt, with every trigger that names it; the revision does not
# move. A member's email is the invited one and never changes.
_DROP_TRIGGERS = "\n".join(f"DROP TRIGGER revision_{name};" for name in (
    *(row[0] for row in REVISION_TRIGGERS), "passkeys_update"))
_KEPT_TRIGGERS = "\n".join(_revision_trigger(*row) for row in REVISION_TRIGGERS
                           if row[0] != "accounts_update")
ACCOUNT_COLUMNS_12 = ("id, email, role, active, created_at, security_version, user_handle, "
                      "changed_revision")
SCHEMA_13 = _DROP_TRIGGERS + f"""
CREATE TABLE accounts_13 (
  id TEXT PRIMARY KEY,
  email TEXT NOT NULL UNIQUE,
  role TEXT NOT NULL CHECK (role IN ('owner', 'admin', 'member')),
  active INTEGER NOT NULL CHECK (active IN (0, 1)),
  created_at TEXT NOT NULL,
  security_version INTEGER NOT NULL DEFAULT 0,
  user_handle BLOB,
  changed_revision INTEGER NOT NULL DEFAULT 0,
  setup_required INTEGER NOT NULL DEFAULT 0 CHECK (setup_required IN (0, 1))
);
INSERT INTO accounts_13 ({ACCOUNT_COLUMNS_12}) SELECT {ACCOUNT_COLUMNS_12} FROM accounts;
DROP TABLE accounts;
ALTER TABLE accounts_13 RENAME TO accounts;
CREATE TRIGGER accounts_email_fixed BEFORE UPDATE OF email ON accounts
WHEN OLD.role = '{MEMBER}' AND NEW.email IS NOT OLD.email
BEGIN SELECT RAISE(ABORT, 'a member''s email never changes'); END;
""" + _KEPT_TRIGGERS + "\n" + _revision_trigger(
    "accounts_update",
    "UPDATE OF email, role, active, security_version, user_handle, setup_required",
    "accounts", "NEW.id") + "\n" + _revision_trigger(
    "passkeys_update", "UPDATE OF credential_id, account_id, user_handle, public_key",
    "passkeys", "NEW.account_id") + "\n"
# Added in version 14: the outbox of every mail this service sends (tickr.auth.mail), in place of
# the emailed sign-in codes and their outbox, which no release ever turned on, so both are empty.
# `sealed` holds the recipient and the mail's values until the mail is sent, dropped or expired;
# `version` is the account's security version the mail is good for, NULL for a notice of a change
# that already happened. Like the request log, it is use, not authority: no trigger names it.
SCHEMA_14 = """
DROP TABLE IF EXISTS mail_outbox;
DROP TABLE IF EXISTS email_codes;
CREATE TABLE mails (
  id TEXT PRIMARY KEY,
  account_id TEXT NOT NULL REFERENCES accounts(id),
  kind TEXT NOT NULL,
  sealed BLOB,
  version INTEGER,
  due_at REAL NOT NULL,
  expires_at REAL NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('queued', 'sent', 'dropped')),
  claimed_until REAL,
  sends INTEGER NOT NULL,
  created_at REAL NOT NULL
);
CREATE INDEX mails_due ON mails (state, due_at);
"""
# One row per account whose self-service recovery the trading API is told of (tickr.auth.notices):
# the sealed cancel token it is given. The row stays until the end of the recovery is told too.
# Like mail, it is use, not authority: no trigger names it.
SCHEMA_15 = """
CREATE TABLE notices (
  account_id TEXT PRIMARY KEY REFERENCES accounts(id),
  sealed BLOB NOT NULL
);
"""
# One row per account whose bot is emptied before it is closed (tickr.auth.removal): who asked, the
# digest of the token that reads how far it is, how far, and when the bot's buys stopped (NULL: not
# yet). Kept after the end, until the account
# is invited again. The end itself is the account's own change, so no trigger names this table.
SCHEMA_16 = """
CREATE TABLE closings (
  account_id TEXT PRIMARY KEY REFERENCES accounts(id),
  asked_by TEXT NOT NULL REFERENCES accounts(id),
  watch TEXT NOT NULL,
  state TEXT NOT NULL,
  stopped_at TEXT
);
"""
# The system each passkey was made on ("macOS", "iOS"), for the person's own list; '' when the
# browser did not say, or it was made before.
SCHEMA_17 = "ALTER TABLE passkeys ADD COLUMN system TEXT NOT NULL DEFAULT '';"
# A version 1 challenges table gets the requester column; a new store has it already.
MIGRATIONS = {1: "ALTER TABLE challenges ADD COLUMN requester TEXT NOT NULL DEFAULT '';"
                 + SCHEMA_2,
              2: SCHEMA_3,
              # The client (app or site) a sign-in challenge was asked for; '' for a proof.
              3: "ALTER TABLE challenges ADD COLUMN client TEXT NOT NULL DEFAULT '';",
              # What a challenge was asked for: the bot's Live binding (base64url SHA-256) or a
              # broker key request (keygrant.bound); '' else.
              4: "ALTER TABLE challenges ADD COLUMN binding TEXT NOT NULL DEFAULT '';",
              5: SCHEMA_6,
              6: SCHEMA_7,
              7: SCHEMA_8,
              8: SCHEMA_9,
              9: SCHEMA_10,
              10: SCHEMA_11,
              11: SCHEMA_12,
              12: SCHEMA_13,
              13: SCHEMA_14,
              14: SCHEMA_15,
              15: SCHEMA_16,
              16: SCHEMA_17}
# from version N to N + 1
FRESH_VERSION = 2  # a new store is created at this version, then migrated like any other


# `DELETE/UPDATE ... RETURNING` (challenges, advance) needs this SQLite library or later.
MIN_SQLITE = (3, 35, 0)


class StoreError(Exception):
    """The store file is not one this code reads (wrong schema version, unreadable)."""


@dataclass(frozen=True)
class Account:
    id: str
    email: str
    role: str
    active: bool
    security_version: int = 0  # rises with every security change; in every grant (`sv`)
    setup_required: bool = False  # its passkey, password and TOTP are not all set yet: no grant


ACCOUNT_COLUMNS = "id, email, role, active, security_version, setup_required"


def _account(row: tuple | None) -> Account | None:
    return Account(row[0], row[1], row[2], bool(row[3]), row[4], bool(row[5])) if row else None


class Event(NamedTuple):
    """One revoke event as the sender posts it (tickr.auth.revoker)."""
    event_id: str
    account: str
    version: int  # the account's security version the change raised it to
    cause: str
    generation: str  # the store's identity (authority.generation; never changes)
    revision: int  # the store revision of the change (outbox.revision; never changes)


EVENT_COLUMNS = ("o.event_id, o.account_id, o.version, o.cause, "
                 "(SELECT generation FROM authority), o.revision")


@dataclass(frozen=True)
class Passkey:
    credential_id: bytes
    account_id: str
    user_handle: bytes
    public_key: bytes
    sign_count: int
    backup_eligible: bool
    system: str = ""  # what it was made on, for the person's list; '' = not known


class Closing(NamedTuple):
    account: str
    asked_by: str  # the owner's account
    state: str  # tickr.auth.removal.State
    stopped_at: str | None  # when the bot first said that it takes no more buys


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


class Store:
    def __init__(self, path: Path, busy_timeout_seconds: int) -> None:
        self.path = path
        self.busy_timeout_seconds = busy_timeout_seconds

    def open(self) -> None:
        """Create the folder and file (0700/0600) with the schema, or check an existing one."""
        if sqlite3.sqlite_version_info < MIN_SQLITE:
            raise StoreError(f"SQLite {sqlite3.sqlite_version} is older than "
                             f"{'.'.join(map(str, MIN_SQLITE))}")
        self.path.parent.mkdir(mode=FOLDER_MODE, parents=True, exist_ok=True)
        if not self.path.exists():
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, FILE_MODE)
            os.close(fd)
            with self._connect() as db:
                db.executescript(SCHEMA + SCHEMA_2)
                db.execute(f"PRAGMA user_version = {FRESH_VERSION}")
        db = self._connect()
        try:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            # Off for the migrations only (it cannot change inside a transaction): a rebuilt
            # table is dropped while others refer to it. Every reference is checked instead
            # before each migration commits.
            db.execute("PRAGMA foreign_keys = OFF")
            while version in MIGRATIONS:
                db.executescript(f"BEGIN IMMEDIATE; {MIGRATIONS[version]} "
                                 f"PRAGMA user_version = {version + 1};")
                if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise StoreError(f"migration to schema {version + 1} breaks a reference; "
                                     "the store is left as it was")
                db.execute("COMMIT")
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

    def __init__(self, code: str, cause: str, account_id: str | None = None,
                 retry_after: int | None = None) -> None:
        super().__init__(cause)
        self.code = code
        self.cause = cause
        self.retry_after = retry_after  # whole seconds until a spent budget frees, when known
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
                      requester: str = "", client: str = "", binding: str = "") -> None:
        """`requester` (the client address key) is kept as a digest only; `client` is the
        app or site the ceremony was started for ('' for a factor proof); `binding` what it was
        asked for: the bot's binding of a Live challenge, or the canonical broker key request
        (`keygrant.bound`) that is signed from here ('' for any other)."""
        self.db.execute("INSERT INTO challenges (digest, purpose, expires_at, requester, client, "
                        "binding) VALUES (?, ?, ?, ?, ?, ?)",
                        (digest(challenge), purpose, expires_at,
                         digest(requester.encode()), client, binding))

    def consume_challenge(self, challenge: bytes, purpose: str,
                          now: float) -> tuple[str, str] | None:
        """Once for a waiting, unexpired challenge of this purpose, the (client, binding) it
        was asked with; None otherwise. It is gone after."""
        row = self.db.execute("DELETE FROM challenges WHERE digest = ? RETURNING purpose, "
                              "expires_at, client, binding", (digest(challenge),)).fetchone()
        if row is None or row[0] != purpose or row[1] <= now:
            return None
        return row[2], row[3]

    # accounts and passkeys

    def add_account(self, account: Account, now: datetime) -> None:
        self.db.execute("INSERT INTO accounts (id, email, role, active, created_at, "
                        "setup_required) VALUES (?, ?, ?, ?, ?, ?)",
                        (account.id, account.email, account.role, int(account.active),
                         now.isoformat(), int(account.setup_required)))

    def account(self, account_id: str) -> Account | None:
        return _account(self.db.execute(f"SELECT {ACCOUNT_COLUMNS} FROM accounts WHERE id = ?",
                                        (account_id,)).fetchone())

    def _factor_added(self, account_id: str, now: datetime) -> None:
        """End the account's setup, with every half-finished ceremony and recovery of it, once it
        has a passkey, a password and TOTP; called by every write that adds one of them, so no
        path can add the last one and leave setup on."""
        ended = self.db.execute("UPDATE accounts SET setup_required = 0 WHERE id = ? AND "
                        "setup_required = 1 AND "
                        "EXISTS (SELECT 1 FROM passkeys WHERE account_id = accounts.id) AND "
                        "EXISTS (SELECT 1 FROM passwords WHERE account_id = accounts.id) AND "
                        "EXISTS (SELECT 1 FROM totp WHERE account_id = accounts.id)",
                        (account_id,)).rowcount
        if ended:
            self.end_recovery(account_id, now, "the setup was finished")
            self.end_pending_of(account_id)

    def restart_setup(self, account_id: str) -> None:
        """The account is active and has all its factors to set up again."""
        self.db.execute("UPDATE accounts SET active = 1, setup_required = 1 WHERE id = ?",
                        (account_id,))

    def disable_account(self, account_id: str) -> bool:
        return self.db.execute("UPDATE accounts SET active = 0 WHERE id = ?",
                               (account_id,)).rowcount == 1

    # removals of an account whose bot is emptied first

    def closing(self, account_id: str) -> Closing | None:
        return self._closing("account_id", account_id)

    def closing_watched(self, watch: str) -> Closing | None:
        return self._closing("watch", watch)

    def _closing(self, column: str, value: str) -> Closing | None:
        row = self.db.execute("SELECT account_id, asked_by, state, stopped_at FROM closings "
                              f"WHERE {column} = ?", (value,)).fetchone()
        return None if row is None else Closing(*row)

    def set_closing(self, closing: Closing, watch: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO closings (account_id, asked_by, state, stopped_at, "
                        "watch) VALUES (?, ?, ?, ?, ?)", (*closing, watch))

    def advance_closing(self, account_id: str, state: str, stopped_at: str | None) -> None:
        """The new state; `stopped_at` is kept from the first time there is one."""
        self.db.execute("UPDATE closings SET state = ?, stopped_at = coalesce(stopped_at, ?) "
                        "WHERE account_id = ?", (state, stopped_at, account_id))

    def end_closing(self, account_id: str) -> None:
        self.db.execute("DELETE FROM closings WHERE account_id = ?", (account_id,))

    # security versions and the revoke outbox

    def advance(self, account_id: str, cause: str, now: datetime) -> int:
        """Raise the account's security version and queue its revoke event, in this transaction;
        the new version. Whether the account has a bot to tell is the sender's to know
        (tickr.auth.revoker): it closes the event of one that has none."""
        version = self.db.execute(
            "UPDATE accounts SET security_version = security_version + 1 WHERE id = ? "
            "RETURNING security_version", (account_id,)).fetchone()[0]
        event_id = secrets.token_hex(EVENT_ID_BYTES)
        self.db.execute("INSERT INTO outbox (event_id, account_id, version, cause, created_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (event_id, account_id, version, cause, now.isoformat()))
        # The revision after the row's own step (revision_outbox_insert): a complete snapshot
        # at or past it includes this change.
        self.db.execute("UPDATE outbox SET revision = (SELECT revision FROM authority) "
                        "WHERE event_id = ?", (event_id,))
        self.end_pending_of(account_id)  # no ceremony started before the change finishes
        self.drop_mails(account_id)
        return version

    def revoke_pending(self, account_id: str) -> bool:
        """Whether a revoke event of the account is not yet acknowledged by the trading API."""
        return self.db.execute("SELECT 1 FROM outbox WHERE account_id = ? AND delivered_at IS "
                               "NULL LIMIT 1", (account_id,)).fetchone() is not None

    def undelivered(self) -> list[Event]:
        """Every unacknowledged event, oldest first."""
        return [Event(*r) for r in self.db.execute(
            f"SELECT {EVENT_COLUMNS} FROM outbox o WHERE delivered_at IS NULL "
            "ORDER BY created_at, version")]

    def authority(self) -> tuple[str, int]:
        """The store's (generation, revision): who it is and how far its authority moved."""
        row = self.db.execute("SELECT generation, revision FROM authority").fetchone()
        if row is None:
            raise StoreError("the store has no authority row")
        return str(row[0]), int(row[1])

    def account_states(self) -> list[tuple[str, str, bool, int, int, str | None]]:
        """Every account, never-evented ones too: (id, role, active and set up, security
        version, revision of its last authority change, creation time of its oldest undelivered
        revoke event or None), ordered by id."""
        return [(r[0], r[1], bool(r[2]), int(r[3]), int(r[4]), r[5]) for r in self.db.execute(
            "SELECT a.id, a.role, a.active AND NOT a.setup_required, a.security_version, "
            "a.changed_revision, "
            "(SELECT MIN(created_at) FROM outbox o WHERE o.account_id = a.id "
            "AND o.delivered_at IS NULL) FROM accounts a ORDER BY a.id")]

    def enrollment(self, recipient: str) -> tuple[str, str, int, str] | None:
        """The recipient's enrollment claim: (deployment, claim, revision, claimed_at), or
        None when it was never enrolled."""
        row = self.db.execute("SELECT deployment, claim, revision, claimed_at FROM enrollments "
                              "WHERE recipient = ?", (recipient,)).fetchone()
        return None if row is None else (str(row[0]), str(row[1]), int(row[2]), str(row[3]))

    def claim_enrollment(self, recipient: str, deployment: str, claim: str, revision: int,
                         now: datetime) -> None:
        """Record the recipient's one enrollment (a second raises sqlite3.IntegrityError)."""
        self.db.execute("INSERT INTO enrollments VALUES (?, ?, ?, ?, ?)",
                        (recipient, deployment, claim, revision, now.isoformat()))

    def newest_events(self) -> list[Event]:
        """Each account's newest event, delivered or not (sent again at every start, so a
        trading API restored from an older backup gets its floor back)."""
        return [Event(*r) for r in self.db.execute(
            f"SELECT {EVENT_COLUMNS} FROM outbox o WHERE version = "
            "(SELECT MAX(version) FROM outbox WHERE account_id = o.account_id) "
            "ORDER BY account_id")]

    def delivered(self, event_id: str, now: datetime) -> None:
        self.db.execute("UPDATE outbox SET delivered_at = ? WHERE event_id = ? AND "
                        "delivered_at IS NULL", (now.isoformat(), event_id))

    def add_passkey(self, key: Passkey, now: datetime) -> None:
        """A passkey must carry its account's one user handle; the first one sets it."""
        self.db.execute("UPDATE accounts SET user_handle = ? WHERE id = ? AND user_handle IS "
                        "NULL AND NOT EXISTS (SELECT 1 FROM passkeys WHERE account_id = ?)",
                        (key.user_handle, key.account_id, key.account_id))
        if self.user_handle(key.account_id) != key.user_handle:
            raise StoreError("the passkey's user handle is not its account's")
        self.db.execute("INSERT INTO passkeys VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?)",
                        (key.credential_id, key.account_id, key.user_handle, key.public_key,
                         key.sign_count, int(key.backup_eligible), now.isoformat(), key.system))
        self._factor_added(key.account_id, now)

    def user_handle(self, account_id: str) -> bytes | None:
        row = self.db.execute("SELECT user_handle FROM accounts WHERE id = ?",
                              (account_id,)).fetchone()
        return row[0] if row else None

    def set_user_handle(self, account_id: str, handle: bytes) -> None:
        self.db.execute("UPDATE accounts SET user_handle = ? WHERE id = ?", (handle, account_id))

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

    def passkey_list(self, account_id: str) -> list[tuple[bytes, str, str, str | None]]:
        """(credential id, system, created, last used) of the account's passkeys, oldest first."""
        return [tuple(r) for r in self.db.execute(
            "SELECT credential_id, system, created_at, last_used_at FROM passkeys "
            "WHERE account_id = ? ORDER BY created_at", (account_id,))]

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
        self._factor_added(account_id, now)

    def account_by_email(self, email: str) -> Account | None:
        return _account(self.db.execute(f"SELECT {ACCOUNT_COLUMNS} FROM accounts WHERE "
                                        "lower(email) = lower(?)", (email,)).fetchone())

    def totp(self, account_id: str) -> tuple[bytes, int] | None:
        row = self.db.execute("SELECT secret, last_step FROM totp WHERE account_id = ?",
                              (account_id,)).fetchone()
        return (row[0], row[1]) if row else None

    def set_totp(self, account_id: str, sealed: bytes, step: int, now: datetime) -> None:
        self.db.execute("INSERT INTO totp VALUES (?, ?, ?, ?) ON CONFLICT(account_id) DO "
                        "UPDATE SET secret = excluded.secret, last_step = excluded.last_step, "
                        "created_at = excluded.created_at",
                        (account_id, sealed, step, now.isoformat()))
        self._factor_added(account_id, now)

    def used_totp_step(self, account_id: str, step: int) -> None:
        self.db.execute("UPDATE totp SET last_step = MAX(last_step, ?) WHERE account_id = ?",
                        (step, account_id))

    # half-finished sign-ins and enrolments

    def waiting_pending(self, now: float, account_id: str = "") -> tuple[int, int]:
        """(all live half-finished ceremonies, those of `account_id`), after dropping expired
        ones; the UNCOUNTED kinds take no place."""
        self.db.execute("DELETE FROM pending WHERE expires_at <= ?", (now,))
        counted = f"kind NOT IN ({', '.join('?' * len(UNCOUNTED))})"
        total = self.db.execute(f"SELECT COUNT(*) FROM pending WHERE {counted}",
                                UNCOUNTED).fetchone()[0]
        mine = self.db.execute(f"SELECT COUNT(*) FROM pending WHERE {counted} AND "
                               "account_id = ?", (*UNCOUNTED, account_id)).fetchone()[0]
        return total, mine

    def add_pending(self, token: bytes, account_id: str, kind: str, data: bytes | None,
                    expires_at: float, version: int) -> None:
        """`version`: the account's security version the ceremony started at."""
        self.db.execute("INSERT INTO pending (digest, account_id, kind, data, expires_at, "
                        "attempts, version) VALUES (?, ?, ?, ?, ?, 0, ?)",
                        (digest(token), account_id, kind, data, expires_at, version))

    def pending(self, token: bytes, kind: str, now: float
                ) -> tuple[str, bytes | None, int, int] | None:
        """(account id, data, attempts so far, security version at its start) of a live
        pending entry of this kind."""
        return self.pending_row(digest(token), kind, now)

    def pending_row(self, token_digest: str, kind: str, now: float
                    ) -> tuple[str, bytes | None, int, int] | None:
        """`pending` by the digest of the token."""
        row = self.db.execute("SELECT account_id, data, attempts, kind, expires_at, version "
                              "FROM pending WHERE digest = ?", (token_digest,)).fetchone()
        if row is None or row[3] != kind or row[4] <= now:
            return None
        return row[0], row[1], row[2], row[5]

    def end_pending_of(self, account_id: str) -> None:
        """End every half-finished ceremony of the account (after a security change)."""
        self.db.execute("DELETE FROM pending WHERE account_id = ?", (account_id,))

    def end_pending_kind(self, account_id: str, kind: str) -> None:
        self.db.execute("DELETE FROM pending WHERE account_id = ? AND kind = ?",
                        (account_id, kind))

    def pending_of(self, account_id: str, kind: str, now: float) -> bytes | None:
        """The data of the account's newest live pending entry of this kind."""
        row = self.db.execute("SELECT data FROM pending WHERE account_id = ? AND kind = ? AND "
                              "expires_at > ? ORDER BY expires_at DESC LIMIT 1",
                              (account_id, kind, now)).fetchone()
        return row[0] if row else None

    def notices(self) -> list[tuple[str, bytes]]:
        """(account, sealed cancel token) of every recovery the trading API is told of."""
        return [tuple(r) for r in self.db.execute(
            "SELECT account_id, sealed FROM notices ORDER BY account_id")]

    def set_notice(self, account_id: str, sealed: bytes) -> None:
        self.db.execute("INSERT INTO notices (account_id, sealed) VALUES (?, ?) ON CONFLICT "
                        "(account_id) DO UPDATE SET sealed = excluded.sealed",
                        (account_id, sealed))

    def end_notice(self, account_id: str, sealed: bytes) -> None:
        self.db.execute("DELETE FROM notices WHERE account_id = ? AND sealed = ?",
                        (account_id, sealed))

    def end_recovery(self, account_id: str, now: datetime, cause: str) -> bool:
        """End the account's self-service recovery, open or only asked for, with its unsent
        mail; whether one was open."""
        opened = self.pending_of(account_id, RECOVERY, now.timestamp()) is not None
        for kind in RECOVERY_KINDS:
            self.end_pending_kind(account_id, kind)
        for kind in mailtext.RECOVERY_MAILS:
            self.db.execute("UPDATE mails SET sealed = NULL, state = 'dropped' WHERE state = "
                            "'queued' AND account_id = ? AND kind = ?", (account_id, kind))
        if opened:
            self.journal(now, "recovery_ended", account_id, cause)
        return opened

    def drop_mails(self, account_id: str) -> None:
        """Erase the account's unsent mail that was queued at a security version (its link ends
        with the version); a notice of a change that already happened is still sent."""
        self.db.execute("UPDATE mails SET sealed = NULL, state = 'dropped' WHERE state = "
                        "'queued' AND account_id = ? AND version IS NOT NULL", (account_id,))

    def pending_attempt(self, token: bytes) -> None:
        self.db.execute("UPDATE pending SET attempts = attempts + 1 WHERE digest = ?",
                        (digest(token),))

    def end_pending(self, token: bytes) -> bool:
        """End the ceremony; whether it was still there."""
        return self.db.execute("DELETE FROM pending WHERE digest = ?",
                               (digest(token),)).rowcount == 1

    # journal

    def journal(self, now: datetime, event: str, account_id: str | None, cause: str) -> None:
        self.db.execute("INSERT INTO journal (at, event, account_id, cause) VALUES (?, ?, ?, ?)",
                        (now.isoformat(), event, account_id, cause))

    def journal_once(self, now: datetime, event: str, account_id: str, cause: str,
                     since: str) -> None:
        """A line for something that repeats until it is done, unless the same is there already
        since the account's last `since` event."""
        if self.db.execute("SELECT 1 FROM journal WHERE event = ? AND account_id = ? AND cause = ? "
                           "AND id > (SELECT coalesce(max(id), 0) FROM journal WHERE event = ? "
                           "AND account_id = ?)",
                           (event, account_id, cause, since, account_id)).fetchone() is None:
            self.journal(now, event, account_id, cause)

    def prune_journal(self, now: datetime, days: int) -> None:
        cutoff = (now - timedelta(days=days)).astimezone(UTC).isoformat()
        self.db.execute("DELETE FROM journal WHERE at < ?", (cutoff,))

    def journal_lines(self) -> list[tuple[str, str, str | None, str]]:
        return [tuple(r) for r in self.db.execute(
            "SELECT at, event, account_id, cause FROM journal ORDER BY id")]
