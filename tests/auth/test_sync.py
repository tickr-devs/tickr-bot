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
        work.db.execute("ALTER TABLE outbox DROP COLUMN revision")
        work.db.execute("DROP TABLE enrollments")
        work.db.execute("DROP TABLE enroll_challenges")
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


def _back_to_version_10(store):
    with store.ceremony() as work:
        work.db.execute("DROP TRIGGER outbox_revision_fixed")
        work.db.execute("ALTER TABLE outbox DROP COLUMN revision")
        work.db.execute("DROP TABLE enrollments")
        work.db.execute("DROP TABLE enroll_challenges")
        work.db.execute("PRAGMA user_version = 10")


def test_events_queued_before_version_11_get_a_revision_past_their_change(setup):
    store, _ = setup
    with store.ceremony() as work:
        work.advance(OWNER, "password_set", datetime.now(UTC))
    _back_to_version_10(store)
    before = revision(store)
    store.open()
    (event,) = store.read().undelivered()
    # The migration is one more step, so the old row reads as no earlier than its change.
    assert event.revision == revision(store) == before + 1
    assert store.read().db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_a_store_with_no_event_keeps_its_revision_through_version_11(setup):
    store, _ = setup
    _back_to_version_10(store)
    before = revision(store)
    store.open()
    assert revision(store) == before
    with store.ceremony() as work:
        work.advance(OWNER, "password_set", datetime.now(UTC))
    assert store.read().undelivered()[0].revision == revision(store)


# Tables with an account column whose writes are use, not authority (store.py, SCHEMA_10).
NOT_AUTHORITY = {"challenges", "journal", "pending", "email_codes", "mail_outbox",
                 "mail_requests", "recovery_requests"}


def test_every_table_that_holds_authority_has_its_triggers(setup):
    store, _ = setup
    db = store.read().db
    tables = {name for (name,) in db.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}
    triggers = {name for (name,) in db.execute(
        "SELECT name FROM sqlite_master WHERE type = 'trigger'")}
    for table in tables - NOT_AUTHORITY - {"authority", "sqlite_sequence"}:
        columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        if table != "accounts" and "account_id" not in columns:
            continue
        assert f"revision_{table}_insert" in triggers, table
        if table != "outbox":  # an event is only ever queued; its delivery is bookkeeping
            assert f"revision_{table}_update" in triggers, table


def test_an_email_or_a_passkey_changed_in_place_moves_the_revision(setup):
    store, _ = setup
    start = revision(store)
    with store.ceremony() as work:
        work.db.execute("UPDATE accounts SET email = 'new@example.invalid' WHERE id = ?",
                        (OWNER,))
    assert revision(store) == start + 1
    with store.ceremony() as work:
        work.db.execute("UPDATE passkeys SET public_key = x'00'")
    assert revision(store) == start + 2


def test_a_version_12_store_gets_enrollment_challenges_and_keeps_its_claim(setup):
    store, _ = setup
    now = datetime.now(UTC)
    with store.ceremony() as work:  # back to version 12, with a claim made then
        work.db.execute("DROP TABLE enroll_challenges")
        work.db.execute("DROP TRIGGER enrollments_fixed")
        work.db.execute("ALTER TABLE enrollments DROP COLUMN reservation")
        work.db.execute("ALTER TABLE enrollments DROP COLUMN grant_sha256")
        work.db.execute("INSERT INTO enrollments VALUES ('api', ?, ?, 0, ?)",
                        ("d1" * 16, "c1" * 16, now.isoformat()))
        work.db.execute("CREATE TRIGGER enrollments_fixed BEFORE UPDATE ON enrollments "
                        "BEGIN SELECT RAISE(ABORT, 'an enrollment never changes'); END;")
        work.db.execute("PRAGMA user_version = 12")
    store.open()
    reader = store.read()
    assert reader.db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert reader.enrollment("api")[:2] == ("d1" * 16, "c1" * 16)
    assert reader.db.execute("SELECT reservation, grant_sha256 FROM enrollments").fetchone() \
        == ("", "")
    assert reader.db.execute("SELECT COUNT(*) FROM enroll_challenges").fetchone() == (0,)
