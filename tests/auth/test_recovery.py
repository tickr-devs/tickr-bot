"""Recovery after every passkey is lost: the operator's approval, one replacement passkey, the
account's stable user handle."""

from __future__ import annotations

import base64
import sqlite3
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from authenticator import HANDLE, OWNER, Authenticator
from test_factors import _enrolled
from test_factors import factors as factors  # noqa: F401 - the fixture

from tickr.auth import __main__ as cli
from tickr.auth import config, flows, passkey, recovery
from tickr.auth.store import SCHEMA, SCHEMA_VERSION, Refusal, Store, StoreError


def _handle(options):
    value = options["user"]["id"]
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _replace_key(f, secret, name=b"replacement", now=None):
    started = recovery.register_start(f, secret, now=now)
    device = Authenticator(credential_id=name, handle=_handle(started["options"]))
    return started, device, device.registration(started["options"]["challenge"])


def test_total_loss_retires_every_factor_and_one_new_passkey_signs_in(factors, cfg):
    f, store, device = factors
    now = datetime.now(UTC)
    _enrolled(factors, cfg, device, now)
    before = store.read().account(OWNER).security_version
    secret = recovery.approve(cfg, store, OWNER, now)
    work = store.read()
    assert work.account(OWNER).security_version == before + 1
    assert work.passkeys_of(OWNER) == [] and work.totp(OWNER) is None
    assert work.password_hash(OWNER) is None and work.revoke_pending(OWNER)
    with pytest.raises(Refusal):  # the old passkey is gone
        challenge = passkey.challenge(store, cfg.passkey)["challenge"]
        passkey.sign_in(store, cfg.passkey, device.assertion(challenge))
    started, fresh, created = _replace_key(f, secret, now=now)
    assert _handle(started["options"]) == HANDLE  # the account's own handle
    assert started["options"]["authenticatorSelection"]["userVerification"] == "required"
    recovery.register_finish(f, started["registration"], created, now=now)
    challenge = passkey.challenge(store, cfg.passkey)["challenge"]
    assert passkey.sign_in(store, cfg.passkey, fresh.assertion(challenge)).account.id == OWNER
    with pytest.raises(Refusal):  # spent: no second passkey from one approval
        recovery.register_start(f, secret, now=now)


def test_no_approval_secret_is_at_rest_while_a_registration_waits(factors, cfg):
    f, store, _ = factors
    now = datetime.now(UTC)
    secret = recovery.approve(cfg, store, OWNER, now)
    recovery.register_start(f, secret, now=now)
    raw = passkey.unb64url(secret)
    with open(store.path, "rb") as stored:
        content = stored.read()
    for table in ("pending", "recovery_approvals", "journal"):
        for row in store.read().db.execute(f"SELECT * FROM {table}"):
            for value in row:
                text = value if isinstance(value, bytes) else str(value).encode()
                assert raw not in text and secret.encode() not in text, table
    assert raw not in content


def test_opening_the_page_spends_nothing_and_one_attempt_per_registration(factors, cfg):
    f, store, _ = factors
    now = datetime.now(UTC)
    secret = recovery.approve(cfg, store, OWNER, now)
    first, _, _ = _replace_key(f, secret, now=now)
    second, _, created = _replace_key(f, secret, b"second", now)
    with pytest.raises(Refusal):  # a check fails: that registration is over
        recovery.register_finish(f, first["registration"],
                                 Authenticator().registration("wrong-challenge"), now=now)
    with pytest.raises(Refusal):
        recovery.register_finish(f, first["registration"], created, now=now)
    recovery.register_finish(f, second["registration"], created, now=now)


def test_two_concurrent_completions_store_one_passkey(factors, cfg):
    f, store, _ = factors
    now = datetime.now(UTC)
    secret = recovery.approve(cfg, store, OWNER, now)
    runs = [_replace_key(f, secret, name, now) for name in (b"a-key", b"b-key")]
    results, start = [], threading.Barrier(len(runs))

    def finish(started, created):
        start.wait()
        try:
            recovery.register_finish(f, started["registration"], created, now=now)
            results.append("ok")
        except Refusal:
            results.append("refused")
    threads = [threading.Thread(target=finish, args=(s, c)) for s, _, c in runs]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == ["ok", "refused"]
    assert len(store.read().passkeys_of(OWNER)) == 1


def test_expiry_a_newer_approval_and_a_later_change_end_an_approval(factors, cfg):
    f, store, _ = factors
    now = datetime.now(UTC)
    old = recovery.approve(cfg, store, OWNER, now)
    late = now + timedelta(seconds=cfg.recovery.approval_seconds)
    with pytest.raises(Refusal):
        recovery.register_start(f, old, now=late)
    started, _, created = _replace_key(f, old, now=now)
    newer = recovery.approve(cfg, store, OWNER, now)
    with pytest.raises(Refusal):  # superseded between start and finish
        recovery.register_finish(f, started["registration"], created, now=now)
    started, _, created = _replace_key(f, newer, now=now)
    with store.ceremony() as work:
        work.advance(OWNER, "sign_out_everywhere", now)
    with pytest.raises(Refusal):
        recovery.register_finish(f, started["registration"], created, now=now)
    assert store.read().passkeys_of(OWNER) == []


def test_a_restored_store_does_not_revive_a_spent_approval(factors, cfg, tmp_path):
    f, store, _ = factors
    now = datetime.now(UTC)
    secret = recovery.approve(cfg, store, OWNER, now)
    backup = tmp_path / "backup.sqlite3"
    with sqlite3.connect(store.path) as source, sqlite3.connect(backup) as target:
        source.backup(target)
    started, _, created = _replace_key(f, secret, now=now)
    recovery.register_finish(f, started["registration"], created, now=now)
    # A copy taken before the approval was spent would revive it until it expires; restoring
    # the store raises every account's version first (docs/auth.md), which ends it.
    restored = Store(backup, cfg.store.busy_timeout_seconds)
    restored.open()
    with restored.ceremony() as work:
        work.advance(OWNER, "store_restored", now)
    with pytest.raises(Refusal):
        recovery.register_start(replace(f, store=restored), secret, now=now)


def test_conflicting_handles_refuse_recovery_and_registration(factors, cfg):
    f, store, _ = factors
    now = datetime.now(UTC)
    with store.ceremony() as work:
        work.db.execute("UPDATE accounts SET user_handle = NULL")
        work.db.execute("INSERT INTO passkeys VALUES (?, ?, ?, ?, 0, 1, ?, NULL, '')",
                        (b"other", OWNER, b"another-handle", Authenticator().cose(),
                         now.isoformat()))
    with pytest.raises(recovery.NotApproved, match="disagree"):
        recovery.approve(cfg, store, OWNER, now)
    with pytest.raises(StoreError):
        with store.ceremony() as work:
            work.add_passkey(Authenticator(b"third", HANDLE).passkey(), now)


def test_an_account_without_passkeys_gets_a_fresh_handle(factors, cfg):
    f, store, _ = factors
    now = datetime.now(UTC)
    with store.ceremony() as work:
        work.add_account(flows.Account("2", "admin@example.invalid", "admin", True), now)
    secret = recovery.approve(cfg, store, "2", now)
    started, _, created = _replace_key(f, secret, now=now)
    assert len(_handle(started["options"])) == cfg.recovery.handle_bytes
    recovery.register_finish(f, started["registration"], created, now=now)
    assert store.read().user_handle("2") == _handle(started["options"])


def test_a_version_6_store_gets_each_accounts_handle(cfg):
    store = Store(cfg.database_path, cfg.store.busy_timeout_seconds)
    store.open()
    with store.ceremony() as work:
        work.add_account(flows.Account(OWNER, "owner@example.invalid", "owner", True),
                         datetime.now(UTC))
        work.add_passkey(Authenticator().passkey(), datetime.now(UTC))
        # Back to version 6: the version 11 and 9 revisions first, then what versions 7 and 8
        # added.
        for (name,) in work.db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall():
            work.db.execute(f"DROP TRIGGER {name}")
        work.db.execute("ALTER TABLE outbox DROP COLUMN revision")
        work.db.execute("DROP TABLE authority")
        work.db.execute("ALTER TABLE accounts DROP COLUMN changed_revision")
        work.db.execute("UPDATE accounts SET user_handle = NULL")
        work.db.execute("ALTER TABLE accounts DROP COLUMN user_handle")
        work.db.execute("DROP TABLE recovery_approvals")
        work.db.execute("DROP TABLE recovery_codes")
        work.db.execute("DROP TABLE recovery_requests")
        work.db.execute("DROP TABLE enrollments")
        work.db.execute("DROP TABLE mails")
        work.db.execute("DROP TABLE notices")
        work.db.execute("DROP TABLE closings")
        work.db.execute("ALTER TABLE passkeys DROP COLUMN system")
        work.db.execute("PRAGMA user_version = 6")
    store.open()
    work = store.read()
    assert work.db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert work.user_handle(OWNER) == HANDLE
    assert "recovery_approvals" not in SCHEMA  # created by the migration only


def test_the_command_writes_the_secret_to_a_new_private_file(factors, cfg, tmp_path, capsys,
                                                               monkeypatch):
    f, store, _ = factors
    on = replace(cfg, recovery=replace(cfg.recovery, enabled=True))
    monkeypatch.setattr(cli.config, "load", lambda path: on)
    out = tmp_path / "secret"
    assert cli.main(["recover", "--id", OWNER, "--out", str(out)]) == 0
    secret = out.read_text("ascii").strip()
    assert out.stat().st_mode & 0o777 == 0o600
    assert secret not in capsys.readouterr().out
    recovery.register_start(f, secret)
    assert cli.main(["recover", "--id", "nobody", "--out", str(tmp_path / "other")]) == 1
    assert not (tmp_path / "other").exists()
    with pytest.raises(FileExistsError):  # never overwrites
        cli.main(["recover", "--id", OWNER, "--out", str(out)])


def test_the_command_changes_nothing_while_recovery_is_off(factors, cfg, tmp_path, monkeypatch):
    _, store, _ = factors
    before = store.read().passkeys_of(OWNER)
    shipped = config.load(config.Path(config.__file__).parents[3] / "config" / "auth.toml",
                          root=cfg.root)
    monkeypatch.setattr(cli.config, "load", lambda path: shipped)
    out = tmp_path / "secret"
    assert cli.main(["recover", "--id", OWNER, "--out", str(out)]) == 1
    assert not out.exists() and store.read().passkeys_of(OWNER) == before
    assert store.read().db.execute("SELECT COUNT(*) FROM recovery_approvals").fetchone()[0] == 0


def test_the_shipped_config_keeps_recovery_off_and_refuses_turning_it_on(cfg):
    assert cfg.recovery.enabled is False
    raw = config.tomllib.loads(config.Path(config.__file__).parents[3].joinpath(
        "config", "auth.toml").read_text("utf-8"))
    raw["recovery"]["enabled"] = True
    with pytest.raises(config.ConfigError, match="handoff"):
        config.parse(raw, cfg.root)
