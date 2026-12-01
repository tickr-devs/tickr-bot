"""The authority snapshot (tickr.auth.sync) and the store revision behind it (schema 9)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from authenticator import OWNER

from tickr.auth import sync
from tickr.auth.store import SCHEMA, SCHEMA_VERSION, Account


def revision(store):
    return store.read().authority()[1]


def test_every_authority_change_moves_the_revision_in_its_own_transaction(setup):
    store, device = setup
    start = revision(store)
    now = datetime.now(UTC)
    with store.ceremony() as work:
        work.add_account(Account("2", "admin@example.invalid", "admin", True), now)
    assert revision(store) == start + 1
    with store.ceremony() as work:
        work.advance(OWNER, "password_set", now)  # a version change and its revoke event
    after_advance = revision(store)
    assert after_advance > start + 1
    with store.ceremony() as work:
        work.db.execute("UPDATE passkeys SET sign_count = sign_count + 1, last_used_at = ?",
                        (now.isoformat(),))
    assert revision(store) == after_advance  # use is not authority
    try:
        with store.ceremony() as work:
            work.db.execute("UPDATE accounts SET active = 0 WHERE id = '2'")
            raise RuntimeError("rolled back")
    except RuntimeError:
        pass
    assert revision(store) == after_advance  # the revision rolls back with the change
    with store.ceremony() as work:
        work.db.execute("UPDATE accounts SET active = 0 WHERE id = '2'")
    assert revision(store) == after_advance + 1


def test_the_snapshot_lists_every_account_with_its_rule_and_last_change(setup):
    store, _ = setup
    now = datetime.now(UTC)
    with store.ceremony() as work:
        work.add_account(Account("2", "admin@example.invalid", "admin", True), now)
        work.add_account(Account("3", "gone@example.invalid", "admin", False), now)
    with store.ceremony() as work:
        work.advance(OWNER, "password_set", now - timedelta(seconds=90))
    shot = sync.snapshot(store, now)
    generation, rev = store.read().authority()
    assert (shot["generation"], shot["revision"]) == (generation, rev)
    assert len(generation) == 32
    assert set(shot["accounts"]) == {OWNER, "2", "3"}  # "2" and "3" never queued an event
    owner = shot["accounts"][OWNER]
    assert owner["version"] == 1 and owner["eligible"] and owner["live"]
    assert owner["changed_revision"] == rev
    assert 90 <= owner["oldest_undelivered_seconds"] <= 91
    admin = shot["accounts"]["2"]
    assert admin["eligible"] and not admin["live"] and admin["oldest_undelivered_seconds"] is None
    assert not shot["accounts"]["3"]["eligible"]
    assert "email" not in str(shot)


def test_a_version_8_store_gets_a_generation_and_keeps_it(setup, cfg):
    store, _ = setup
    with store.ceremony() as work:  # back to version 8
        for (name,) in work.db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall():
            work.db.execute(f"DROP TRIGGER {name}")
        work.db.execute("DROP TABLE authority")
        work.db.execute("ALTER TABLE accounts DROP COLUMN changed_revision")
        work.db.execute("PRAGMA user_version = 8")
    store.open()
    first = store.read().authority()
    assert first[1] == 0 and len(first[0]) == 32
    store.open()
    assert store.read().authority() == first  # written once, never again
    assert store.read().db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert "authority" not in SCHEMA  # created by the migration only
    with store.ceremony() as work:
        work.advance(OWNER, "password_set", datetime.now(UTC))
    assert revision(store) > 0
