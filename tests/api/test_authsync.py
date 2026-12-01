"""The checkpoint rules of reconciliation with tickr-auth (api/authsync.py)."""

from __future__ import annotations

import pytest

from tickr.api import authsync as s

GEN = "ab" * 16


def snap(revision, accounts, generation=GEN):
    return {"generation": generation, "revision": revision, "accounts": {
        a: {"version": v, "eligible": e, "live": live, "changed_revision": min(c, revision),
            "oldest_undelivered_seconds": None}
        for a, (v, e, live, c) in accounts.items()}}


OWNER = ("1", (1, True, True, 1))
ADMIN = ("2", (1, True, False, 1))


def start():
    return s.first(snap(5, dict([OWNER, ADMIN])))


def test_a_first_snapshot_allows_its_eligible_accounts_and_only_the_owner_for_live():
    cp = start()
    assert s.refused(cp, "1") is None and s.refused(cp, "1", live=True) is None
    assert s.refused(cp, "2") is None and s.refused(cp, "2", live=True) == s.NOT_ELIGIBLE
    assert s.refused(cp, "3") == s.UNKNOWN_ACCOUNT
    assert s.refused(None, "1") == s.UNINITIALIZED


def test_another_generation_or_an_older_snapshot_is_not_applied():
    cp = start()
    assert s.apply_snapshot(cp, snap(6, dict([OWNER, ADMIN]), "cd" * 16)) == (
        cp, s.GENERATION_CHANGED)
    assert s.apply_snapshot(cp, snap(4, dict([OWNER, ADMIN]))) == (cp, s.SNAPSHOT_OLDER)


def test_an_event_for_one_account_never_acknowledges_another_in_flight():
    cp = start()
    # Account 2's event at revision 12 arrives; account 1's at 11 is still in flight.
    cp = s.apply_event(cp, "2", 2, 12, eligible=None)
    assert cp.revision == 5  # no complete snapshot past 5 yet
    assert s.refused(cp, "2") == s.PENDING and s.refused(cp, "1") is None
    # A complete snapshot at 12 carries account 1's change too and clears the hold.
    cp, why = s.apply_snapshot(cp, snap(12, {"1": (2, True, True, 11), "2": (2, True, False, 12)}))
    assert why is None and cp.revision == 12 and not cp.pending
    assert cp.accounts["1"].version == 2 and s.refused(cp, "2") is None


def test_a_disable_is_never_cleared_by_an_older_eligible_snapshot():
    cp = s.apply_event(start(), "1", 2, 12, eligible=False)
    assert s.refused(cp, "1") == s.PENDING
    # A snapshot taken at 11, before the disable, arrives late.
    cp, why = s.apply_snapshot(cp, snap(11, {"1": (1, True, True, 1), "2": ADMIN[1]}))
    assert why is None and not cp.accounts["1"].eligible and s.refused(cp, "1") == s.PENDING
    # Re-enabled at 13: the hold clears only with a snapshot at or past it, at the new version.
    cp, _ = s.apply_snapshot(cp, snap(13, {"1": (3, True, True, 13), "2": ADMIN[1]}))
    assert s.refused(cp, "1") is None and cp.accounts["1"].version == 3


def test_a_missing_known_account_or_a_lower_version_blocks_that_account_only():
    cp, _ = s.apply_snapshot(start(), snap(6, {"1": (1, True, True, 1)}))
    assert s.refused(cp, "2") == s.ACCOUNT_MISSING and s.refused(cp, "1") is None
    cp, _ = s.apply_snapshot(cp, snap(7, {"1": (0, True, True, 7), "2": ADMIN[1]}))
    assert s.refused(cp, "1") == s.VERSION_LOWER
    assert cp.accounts["1"].version == 1  # never lowered
    assert s.refused(cp, "2") == s.ACCOUNT_MISSING  # sticky until an operator clears it


def test_a_snapshot_at_the_same_revision_still_applies():
    cp = start()
    cp2, why = s.apply_snapshot(cp, snap(5, {**dict([OWNER, ADMIN]), "3": (0, True, False, 5)}))
    assert why is None and s.refused(cp2, "3") is None


@pytest.mark.parametrize("bad", [
    {}, {"generation": "x", "revision": 1, "accounts": {}},
    {"generation": GEN, "revision": -1, "accounts": {}},
    {"generation": GEN, "revision": 1, "accounts": {"1": {"version": 1}}},
    snap(1, {"1": (True, True, True, 1)}),
])
def test_a_snapshot_out_of_shape_is_refused(bad):
    with pytest.raises(s.SnapshotError):
        s.apply_snapshot(start(), bad)


def test_the_checkpoint_survives_its_file():
    cp = s.apply_event(start(), "2", 2, 9, eligible=False)
    assert s.parse(s.render(cp)) == cp
    with pytest.raises(s.SnapshotError):
        s.parse("{")
