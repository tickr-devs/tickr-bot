"""The member role and an account's setup (schema 13): a member signs in here and never at the
bot, and an account in setup gets no grant until its last factor is stored."""

from __future__ import annotations

import sqlite3
import threading
from dataclasses import replace
from datetime import UTC, datetime
from http.server import ThreadingHTTPServer

import pytest
from authenticator import OWNER, Authenticator
from test_live_proof import BINDING, _bot_rules, _call, _parts

from tickr.auth import __main__ as cli
from tickr.auth import grant, server, sync
from tickr.auth.store import SCHEMA_VERSION, Account, StoreError

MEMBER = "member-1"
EMAIL = "member@example.invalid"
NOW = datetime(2026, 12, 1, tzinfo=UTC)


def _member(store, setup_required=False):
    device = Authenticator(credential_id=b"member-credential", handle=b"member-user-handle")
    with store.ceremony() as work:
        work.add_account(Account(MEMBER, EMAIL, "member", True, setup_required=setup_required),
                         NOW)
        work.add_passkey(device.passkey(MEMBER), NOW)
    return device


@pytest.fixture
def serving(cfg, setup, rsa_key):
    store, _ = setup
    on = replace(cfg, grant=replace(cfg.grant, web_enabled=True),
                 site=replace(cfg.site, enabled=True), live=replace(cfg.live, enabled=True),
                 places=replace(cfg.places, enabled=True),
                 broker=replace(cfg.broker, enabled=True))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.handler(server.Service.build(
        on, store, grant.signer(rsa_key, on.grant))))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd.server_address[1], on
    httpd.shutdown()
    httpd.server_close()


def _sign_in(port, device, client="tickr-web"):
    origin = {} if client == "tickr-web" else {"origin": None}  # an app sends no Origin
    _, body = _call(port, "/passkey/challenge", {"client": client}, **origin)
    return _call(port, "/passkey/sign-in", {"credential": device.assertion(body["challenge"])},
                 **origin)


@pytest.mark.parametrize("client", ["tickr-web", "tickr-ios"])
def test_a_member_without_a_bot_gets_no_grant_for_one(setup, serving, rsa_key, client):
    from tickr.api import signin
    store, owner = setup
    port, on = serving
    device = _member(store)
    key = signin.load_key(grant.public_pem(grant.signer(rsa_key, on.grant)).decode())
    _, app, web = _bot_rules(on)
    rules = web if client == "tickr-web" else app
    status, answer = _sign_in(port, device, client)
    if client == "tickr-ios":
        assert (status, answer) == (403, {"error": server.NO_BOT})
    else:
        assert status == 200 and "grant" not in answer and answer["bot"] is None
        assert _parts(answer["site_grant"])[1]["email"] == EMAIL
    _, answer = _sign_in(port, owner, client)  # the same check takes the owner's
    assert signin.check(answer["grant"], key, rules, datetime.now(UTC)).account == OWNER


def test_the_snapshot_never_lets_a_member_or_an_account_in_setup_through(setup):
    store, _ = setup
    _member(store)
    with store.ceremony() as work:
        work.add_account(Account("2", "admin@example.invalid", "admin", True,
                                 setup_required=True), NOW)
    accounts = sync.snapshot(store, NOW)["accounts"]
    assert (accounts[MEMBER]["eligible"], accounts[MEMBER]["live"]) == (False, False)
    assert not accounts["2"]["eligible"]
    assert accounts[OWNER]["eligible"] and accounts[OWNER]["live"]


def test_a_change_of_an_account_without_a_bot_holds_nothing_back(setup, serving):
    store, _ = setup
    port, _ = serving
    device = _member(store)
    with store.ceremony() as work:
        assert work.advance(MEMBER, "password_set", NOW) == 1
    assert store.read().revoke_pending(MEMBER)  # until the sender closes it (test_bot_events)
    status, answer = _sign_in(port, device)
    assert status == 200 and _parts(answer["site_grant"])[1]["sv"] == 1


@pytest.mark.parametrize("client", ["tickr-web", "tickr-ios"])
def test_no_grant_while_a_factor_is_missing(setup, serving, client):
    store, _ = setup
    port, _ = serving
    device = _member(store, setup_required=True)
    add = [lambda work: work.set_password(MEMBER, "hash", NOW),
           lambda work: work.set_totp(MEMBER, b"sealed", 0, NOW)]
    for step in add:
        assert _sign_in(port, device, client) == (403, {"error": "setup_required"})
        with store.ceremony() as work:
            step(work)
    status, answer = _sign_in(port, device, client)
    if client == "tickr-web":
        assert status == 200 and "site_grant" in answer
    else:  # out of setup; it still has no bot to open
        assert (status, answer) == (403, {"error": server.NO_BOT})


@pytest.mark.parametrize("last", ["passkey", "password", "totp"])
def test_the_last_factor_ends_setup_whichever_it_is(setup, last):
    store, _ = setup
    device = Authenticator(credential_id=b"member-credential", handle=b"member-user-handle")
    add = {"passkey": lambda work: work.add_passkey(device.passkey(MEMBER), NOW),
           "password": lambda work: work.set_password(MEMBER, "hash", NOW),
           "totp": lambda work: work.set_totp(MEMBER, b"sealed", 0, NOW)}
    with store.ceremony() as work:
        work.add_account(Account(MEMBER, EMAIL, "member", True, setup_required=True), NOW)
        for name in [*(n for n in add if n != last), last]:
            assert work.account(MEMBER).setup_required
            add[name](work)
        assert not work.account(MEMBER).setup_required
        assert work.account(OWNER) == Account(OWNER, "owner@example.invalid", "owner", True)


def test_the_owner_without_a_password_is_not_in_setup(setup, serving):
    store, owner = setup
    assert store.read().password_hash(OWNER) is None
    assert _sign_in(serving[0], owner)[0] == 200


@pytest.mark.parametrize(("path", "ask"), [
    ("/live/proof", {"purpose": "live-on", "binding": BINDING}),
    ("/places/proof", {"purpose": "device-places", "binding": BINDING}),
    ("/broker/grant", {"purpose": "broker-key",
                       "request": {"action": "read", "environment": "sandbox"}})])
def test_an_owner_in_setup_gets_no_proof_and_no_broker_grant(cfg, setup, serving, path, ask):
    store, owner = setup
    port, _ = serving
    for held, wanted in ((1, 403), (0, 200)):
        with store.ceremony() as work:
            work.db.execute("UPDATE accounts SET setup_required = ?", (held,))
        _, body = _call(port, "/passkey/challenge", {**ask, "client": "tickr-web"})
        status, answer = _call(port, path, {"credential": owner.assertion(body["challenge"])})
        assert status == wanted, answer
        assert held == 0 or answer == {"error": "setup_required"}


@pytest.mark.parametrize("command", ["sign-out-everywhere", "disable-account"])
def test_the_commands_say_what_ends_for_an_account_without_a_bot(
        cfg, setup, monkeypatch, capsys, command):
    store, _ = setup
    _member(store)
    monkeypatch.setattr(cli.config, "load", lambda path: cfg)
    assert cli.main([command, "--id", MEMBER]) == 0
    said = capsys.readouterr().out
    assert "it has no bot" in said and "ends its sign-ins" not in said
    assert cli.main([command, "--id", OWNER]) == 0
    assert "trading API ends its sign-ins" in capsys.readouterr().out


def test_a_members_email_never_changes(setup):
    store, _ = setup
    _member(store)
    with pytest.raises(sqlite3.IntegrityError, match="never changes"), store.ceremony() as work:
        work.db.execute("UPDATE accounts SET email = 'other@example.invalid' WHERE id = ?",
                        (MEMBER,))
    assert store.read().account(MEMBER).email == EMAIL


def test_the_command_adds_no_member(cfg, monkeypatch, capsys):
    monkeypatch.setattr(cli.config, "load", lambda path: cfg)
    with pytest.raises(SystemExit):
        cli.main(["add-account", "--id", "9", "--email", EMAIL, "--role", "member"])
    assert "invalid choice" in capsys.readouterr().err


# migration from schema 12

ACCOUNTS_12 = """
CREATE TABLE old (
  id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE,
  role TEXT NOT NULL CHECK (role IN ('owner', 'admin')),
  active INTEGER NOT NULL CHECK (active IN (0, 1)), created_at TEXT NOT NULL,
  security_version INTEGER NOT NULL DEFAULT 0, user_handle BLOB,
  changed_revision INTEGER NOT NULL DEFAULT 0);
INSERT INTO old SELECT id, email, role, active, created_at, security_version, user_handle,
  changed_revision FROM accounts;
"""


def _back_to_version_12(store):
    """The shape before the rebuild: the narrower role CHECK and no setup column."""
    db = store.read().db
    db.execute("PRAGMA foreign_keys = OFF")
    db.execute("PRAGMA legacy_alter_table = ON")
    triggers = [sql for (sql,) in db.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'accounts' "
        "AND name != 'accounts_email_fixed'")]
    db.executescript(ACCOUNTS_12 + "DROP TABLE accounts; ALTER TABLE old RENAME TO accounts;")
    for sql in triggers:
        db.execute(sql.replace(", setup_required", ""))
    db.execute("DROP TABLE mails")
    db.execute("DROP TABLE notices")
    db.execute("DROP TABLE closings")
    db.execute("ALTER TABLE passkeys DROP COLUMN system")
    db.execute("PRAGMA user_version = 12")
    db.close()


def _shape(store):
    return dict(store.read().db.execute("SELECT name, sql FROM sqlite_master WHERE type = "
                                        "'trigger'"))


def test_a_version_12_store_keeps_its_accounts_and_every_trigger(setup):
    store, device = setup
    with store.ceremony() as work:
        work.advance(OWNER, "password_set", NOW)
    wanted, before = _shape(store), store.read().db.execute(
        "SELECT * FROM accounts").fetchall()
    authority = store.read().authority()
    _back_to_version_12(store)
    assert "setup_required" not in str(store.read().db.execute(
        "SELECT sql FROM sqlite_master WHERE name = 'accounts'").fetchone())
    store.open()
    db = store.read().db
    assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert db.execute("SELECT * FROM accounts").fetchall() == before
    assert store.read().authority() == authority  # the rebuild changes nobody's access
    assert _shape(store) == wanted
    assert store.read().passkeys_of(OWNER)[0].credential_id == device.credential_id
    with pytest.raises(sqlite3.IntegrityError):  # references hold again after the rebuild
        db.execute("DELETE FROM accounts WHERE id = ?", (OWNER,))
    _member(store)


def test_a_migration_that_would_break_a_reference_changes_nothing(setup):
    store, _ = setup
    _back_to_version_12(store)
    db = store.read().db
    db.execute("PRAGMA foreign_keys = OFF")
    db.execute("INSERT INTO passwords VALUES ('nobody', 'hash', '')")
    with pytest.raises(StoreError, match="breaks a reference"):
        store.open()
    assert db.execute("PRAGMA user_version").fetchone()[0] == 12
    assert "setup_required" not in str(db.execute(
        "SELECT sql FROM sqlite_master WHERE name = 'accounts'").fetchone())
