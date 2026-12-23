"""`python -m tickr.auth <command>` (each takes `--config`, default config/auth.toml):

- `serve`: run the service (needs the grant key variable, and the revoke token variable while
  `[revoke] enabled`).
- `add-account --id <account id> --email <address> --role owner|admin`: add an account. The id
  is the one the bot lists in `[api] remote_signin_accounts` (the grant's `sub`).
- `import-passkeys --file <export.json>`: add the login passkeys of a JSON export (a list of
  {account_id, credential_id, user_handle, public_key (COSE), sign_count, backup_eligible,
  passwordless}, base64url bytes). The whole file is checked first; one bad row, a credential
  already stored or a user handle other than its account's imports nothing.
- `list-passkeys --id <account id>`: each passkey's credential id (base64url), counter and
  last use.
- `remove-passkey --credential <base64url id>`: withdraw one passkey at once; the account's
  security version rises, so the trading API ends its sign-ins (`[revoke]`).
- `sign-out-everywhere --id <account id>`: raise the account's security version only, ending
  every sign-in of it on the trading API.
- `disable-account --id <account id>`: the account may no longer sign in; its sign-ins end too.
- `recover --id <account id> --out <file>`: refused while `[recovery] enabled` is false; after
  the owner was verified through the
  independent channel (docs/auth.md, "Recovery"), retire every factor of the account, end its
  sign-ins and write the one-use secret of a replacement-passkey approval to a new 0600 file,
  never to the terminal.
- `recovery-requests`: every recovery request (account id and time), oldest first; a
  request changes nothing, the operator still verifies the owner independently.
- `new-grant-key --out <file>`: write a new signing key (base64 PKCS#8 DER, the value of the
  grant key variable) to a new 0600 file, never to the terminal.
- `new-data-key --version <n> --out <file>`: the same for one data key that seals TOTP
  secrets (`<n>:<base64 of 32 bytes>`, an entry of `[secrets] data_key_variable`).
- `reseal`: seal every stored TOTP secret again with the newest data key (after adding one).
- `public-key`: print the public half of the current grant key (PEM, not a secret), for the
  bot's `[api] remote_signin_key_file`.
- `enrollment-status`: one JSON line, read only: the store's generation and revision, whether
  an enrollment challenge is out, and the API's enrollment if any (deployment, SHA-256 of the
  claim id, revision, reservation, grant SHA-256), for the operator to compare with the API's
  `auth-sync-status`.
- `new-operator-key --out <file>`: on the operator's machine, write a new Ed25519 enrollment
  key (base64 of its 32-byte seed) to a new 0600 file and print its public half (not secret),
  the value of `[sync] enroll_public_key`.
- `sign-enroll-grant --key <file> --reservation <hex> --challenge <challenge> --expires-at <s>`:
  on the operator's machine, print the grant for one enrollment challenge
  (auth/enrollgrant.py), bound to this config's `[sync] deployment` and `recipient`; the grant
  is not a secret, the key file never leaves the machine.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from tickr.auth import (
    config,
    enrollgrant,
    flows,
    grant,
    passkey,
    password,
    recovery,
    revoker,
    secretbox,
    server,
    syncsocket,
)
from tickr.auth.store import Account, Store, StoreError

DEFAULT_CONFIG = Path("config/auth.toml")
SECRET_FILE_MODE = 0o600


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tickr.auth")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve")
    add = commands.add_parser("add-account")
    add.add_argument("--id", required=True)
    add.add_argument("--email", required=True)
    add.add_argument("--role", required=True, choices=sorted(passkey.SIGNING_ROLES))
    imp = commands.add_parser("import-passkeys")
    imp.add_argument("--file", type=Path, required=True)
    listing = commands.add_parser("list-passkeys")
    listing.add_argument("--id", required=True)
    remove = commands.add_parser("remove-passkey")
    remove.add_argument("--credential", required=True)
    everywhere = commands.add_parser("sign-out-everywhere")
    everywhere.add_argument("--id", required=True)
    disable = commands.add_parser("disable-account")
    disable.add_argument("--id", required=True)
    recover = commands.add_parser("recover")
    recover.add_argument("--id", required=True)
    recover.add_argument("--out", type=Path, required=True)
    commands.add_parser("recovery-requests")
    new_key = commands.add_parser("new-grant-key")
    new_key.add_argument("--out", type=Path, required=True)
    new_data = commands.add_parser("new-data-key")
    new_data.add_argument("--version", type=int, required=True)
    new_data.add_argument("--out", type=Path, required=True)
    commands.add_parser("reseal")
    commands.add_parser("public-key")
    commands.add_parser("enrollment-status")
    operator_key = commands.add_parser("new-operator-key")
    operator_key.add_argument("--out", type=Path, required=True)
    signing = commands.add_parser("sign-enroll-grant")
    signing.add_argument("--key", type=Path, required=True)
    signing.add_argument("--reservation", required=True)
    signing.add_argument("--challenge", required=True)
    signing.add_argument("--expires-at", type=int, required=True)
    args = parser.parse_args(argv)

    cfg = config.load(args.config)
    if args.command == "new-grant-key":
        fd = os.open(args.out, os.O_CREAT | os.O_EXCL | os.O_WRONLY, SECRET_FILE_MODE)
        with os.fdopen(fd, "wb") as out:
            out.write(base64.b64encode(grant.new_key_der(cfg.grant.min_key_bits)) + b"\n")
        print(f"wrote a new grant key to {args.out} (0600); put it in {cfg.grant.key_variable}")
        return 0
    if args.command == "new-data-key":
        fd = os.open(args.out, os.O_CREAT | os.O_EXCL | os.O_WRONLY, SECRET_FILE_MODE)
        with os.fdopen(fd, "wb") as out:
            out.write(secretbox.new_key(args.version) + b"\n")
        print(f"wrote a new data key to {args.out} (0600); put it in "
              f"{cfg.secrets.data_key_variable}")
        return 0
    if args.command == "new-operator-key":
        key = Ed25519PrivateKey.generate()
        seed = key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
        fd = os.open(args.out, os.O_CREAT | os.O_EXCL | os.O_WRONLY, SECRET_FILE_MODE)
        with os.fdopen(fd, "wb") as out:
            out.write(base64.b64encode(seed) + b"\n")
        public = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        print(f"wrote a new operator key to {args.out} (0600); enroll_public_key = "
              f"\"{base64.b64encode(public).decode('ascii')}\"")
        return 0
    if args.command == "sign-enroll-grant":
        if cfg.sync.deployment == config.NO_DEPLOYMENT:
            print("not signed: [sync] deployment is not installed", file=sys.stderr)
            return 1
        if not enrollgrant.RESERVATION.fullmatch(args.reservation):
            print("not signed: --reservation is 32 lowercase hex digits", file=sys.stderr)
            return 1
        try:
            challenge = enrollgrant.unb64url(args.challenge)
        except (ValueError, binascii.Error):
            challenge = b""
        if len(challenge) != enrollgrant.CHALLENGE_BYTES:
            print("not signed: --challenge is not an enrollment challenge", file=sys.stderr)
            return 1
        seed = base64.b64decode(args.key.read_text("ascii").strip(), validate=True)
        key = Ed25519PrivateKey.from_private_bytes(seed)
        public = base64.b64encode(key.public_key().public_bytes(
            Encoding.Raw, PublicFormat.Raw)).decode("ascii")
        if public != cfg.sync.enroll_public_key:
            print("not signed: the key is not [sync] enroll_public_key", file=sys.stderr)
            return 1
        print(enrollgrant.sign({
            "v": enrollgrant.GRANT_VERSION, "purpose": enrollgrant.PURPOSE,
            "deployment": cfg.sync.deployment, "recipient": cfg.sync.recipient,
            "reservation": args.reservation, "challenge": args.challenge,
            "expires_at": args.expires_at}, key))
        return 0
    if args.command == "public-key":
        sys.stdout.write(grant.public_pem(grant.from_environment(cfg.grant)).decode("ascii"))
        return 0

    store = Store(cfg.database_path, cfg.store.busy_timeout_seconds)
    store.open()
    now = datetime.now(UTC)
    if args.command == "serve":
        signer = grant.from_environment(cfg.grant)
        with store.ceremony() as work:
            work.prune_journal(now, cfg.store.journal_days)
        factors = None
        if cfg.password.enabled or cfg.totp.enabled or cfg.passkey.enabled:
            factors = flows.Factors(cfg, store,
                                    password.Passwords(cfg.password,
                                                       cfg.server.request_timeout_seconds),
                                    secretbox.from_environment(cfg.secrets.data_key_variable))
        service = server.Service.build(cfg, store, signer, factors)
        if cfg.revoke.enabled:
            service.revoker = revoker.Revoker(cfg.revoke, store,
                                              revoker.token_from_environment(cfg.revoke))
            service.revoker.start()
        if cfg.sync.enabled:
            syncsocket.SnapshotServer(cfg.sync, store).start()
        if cfg.sync.enrollment_enabled:
            syncsocket.EnrollServer(cfg.sync, store).start()
        server.serve(service)
        return 0
    if args.command == "add-account":
        with store.ceremony() as work:
            work.add_account(Account(args.id, args.email, args.role, True), now)
            work.journal(now, "account_added", args.id, args.role)
        print(f"added account {args.id}")
        return 0
    if args.command == "import-passkeys":
        rows = json.loads(args.file.read_text("utf-8"))
        if not isinstance(rows, list) or not rows:
            print("the export is not a non-empty list", file=sys.stderr)
            return 1
        with store.ceremony() as work:
            known = {r[0] for r in work.db.execute("SELECT id FROM accounts")}
            keys = []
            for number, row in enumerate(rows, start=1):
                try:
                    keys.append(passkey.imported(row if isinstance(row, dict) else {}, known))
                except ValueError as exc:
                    raise SystemExit(f"row {number}: {exc}; nothing imported") from None
            for number, key in enumerate(keys, start=1):
                # A credential already stored (a second run, or twice in the file) or a user
                # handle other than its account's is a named refusal; the block rolls back.
                if work.passkey(key.credential_id) is not None:
                    raise SystemExit(f"row {number}: credential already in this store; "
                                     "nothing imported")
                try:
                    work.add_passkey(key, now)
                except StoreError as exc:
                    raise SystemExit(f"row {number}: {exc}; nothing imported") from None
                work.journal(now, "passkey_imported", key.account_id, "ok")
        print(f"imported {len(keys)} passkey(s)")
        return 0
    if args.command == "recover":
        if not cfg.recovery.enabled:
            # Retiring factors whose replacement no route accepts would only lock the account.
            print("not approved: [recovery] enabled is false, so no replacement passkey could "
                  "be registered; nothing changed", file=sys.stderr)
            return 1
        # The file is created first, so an existing one stops the command before any change.
        fd = os.open(args.out, os.O_CREAT | os.O_EXCL | os.O_WRONLY, SECRET_FILE_MODE)
        try:
            secret = recovery.approve(cfg, store, args.id, now)
        except BaseException as exc:
            os.close(fd)
            args.out.unlink()
            if not isinstance(exc, recovery.NotApproved):
                raise
            print(f"not approved: {exc}", file=sys.stderr)
            return 1
        with os.fdopen(fd, "w", encoding="ascii") as out:
            out.write(secret + "\n")
        print(f"approved; every factor of {args.id} is retired and its sign-ins end when the "
              f"revoke reaches the trading API; the one-use secret is in {args.out} (0600), "
              f"valid {cfg.recovery.approval_seconds} s")
        return 0
    if args.command == "recovery-requests":
        for account_id, opened_at in store.read().db.execute(
                "SELECT account_id, opened_at FROM recovery_requests ORDER BY id"):
            print(account_id, opened_at)
        return 0
    if args.command == "reseal":
        box = secretbox.from_environment(cfg.secrets.data_key_variable)
        with store.ceremony() as work:
            rows = work.db.execute("SELECT account_id, secret FROM totp").fetchall()
            changed = 0
            for account_id, sealed in rows:
                if box.sealed_with_newest(sealed):
                    continue
                try:
                    value = box.open(sealed, account_id, flows.TOTP_PURPOSE)
                except secretbox.Unsealed:
                    # Nothing is written: the transaction rolls back on this exit.
                    raise SystemExit(f"the TOTP secret of account {account_id} does not open "
                                     "under the listed data keys; nothing resealed") from None
                fresh = box.seal(value, account_id, flows.TOTP_PURPOSE)
                work.db.execute("UPDATE totp SET secret = ? WHERE account_id = ?",
                                (fresh, account_id))
                changed += 1
            work.journal(now, "totp_resealed", None, f"{changed} secret(s)")
        print(f"resealed {changed} TOTP secret(s)")
        return 0
    if args.command == "enrollment-status":
        with store.ceremony() as work:
            generation, revision = work.authority()
            row = work.db.execute(
                "SELECT deployment, claim, revision, reservation, grant_sha256 FROM enrollments "
                "WHERE recipient = ?", (cfg.sync.recipient,)).fetchone()
            pending = work.enroll_challenge_pending(cfg.sync.recipient, int(now.timestamp()))
        status: dict[str, object] = {
            "recipient": cfg.sync.recipient, "configured_deployment": cfg.sync.deployment,
            "generation": generation, "revision": revision, "challenge_pending": pending,
            "enrolled": row is not None}
        if row is not None:
            status.update({"deployment": row[0],
                           "claim_sha256": hashlib.sha256(str(row[1]).encode("ascii")).hexdigest(),
                           "enrolled_revision": row[2], "reservation": row[3],
                           "grant_sha256": row[4]})
        print(json.dumps(status))
        return 0
    if args.command == "list-passkeys":
        with store.ceremony() as work:
            for key in work.passkeys_of(args.id):
                print(passkey.b64url(key.credential_id), key.sign_count)
        return 0
    if args.command == "remove-passkey":
        credential = passkey.unb64url(args.credential)
        with store.ceremony() as work:
            key = work.passkey(credential)
            removed = key is not None and work.remove_passkey(credential)
            if key is not None and removed:
                work.advance(key.account_id, "passkey_removed", now)
                work.journal(now, "passkey_removed", key.account_id, "command")
        print("removed" if removed else "no such passkey")
        return 0 if removed else 1
    if args.command in ("sign-out-everywhere", "disable-account"):
        with store.ceremony() as work:
            if work.account(args.id) is None:
                print("no such account", file=sys.stderr)
                return 1
            cause = "sign_out_everywhere"
            if args.command == "disable-account":
                work.disable_account(args.id)
                cause = "account_disabled"
            version = work.advance(args.id, cause, now)
            work.journal(now, cause, args.id, "command")
        print(f"account {args.id} is at security version {version}; the trading API ends its "
              "sign-ins when the revoke reaches it")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
