"""The checkpoint rules of reconciliation with tickr-auth (api/authsync.py)."""

from __future__ import annotations

import json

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


def test_an_older_snapshot_is_not_applied():
    cp = start()
    assert s.apply_snapshot(cp, snap(4, dict([OWNER, ADMIN]))) == (cp, s.SNAPSHOT_OLDER)


def test_the_first_snapshot_of_another_generation_refuses_every_account_at_once():
    cp = start()
    after, why = s.apply_snapshot(cp, snap(6, dict([OWNER, ADMIN]), "cd" * 16))
    assert why == s.GENERATION_CHANGED and after.accounts == cp.accounts
    assert s.refused(after, "1") == s.GENERATION_CHANGED == s.refused(after, "2")
    # A later snapshot of the old generation does not lift it.
    after, why = s.apply_snapshot(after, snap(7, dict([OWNER, ADMIN])))
    assert why is None and s.refused(after, "1", live=True) == s.GENERATION_CHANGED
    assert s.parse(s.render(after)) == after


def test_an_event_of_another_generation_changes_no_account_and_refuses_every_account():
    cp = start()
    after = s.apply_event(cp, "cd" * 16, "1", 9, 12, eligible=True)
    assert after.accounts == cp.accounts and after.pending == cp.pending
    assert s.refused(after, "1") == s.GENERATION_CHANGED == s.refused(after, "2")


def test_an_event_for_one_account_never_acknowledges_another_in_flight():
    cp = start()
    # Account 2's event at revision 12 arrives; account 1's at 11 is still in flight.
    cp = s.apply_event(cp, GEN, "2", 2, 12, eligible=None)
    assert cp.revision == 5  # no complete snapshot past 5 yet
    assert s.refused(cp, "2") == s.PENDING and s.refused(cp, "1") is None
    # A complete snapshot at 12 carries account 1's change too and clears the hold.
    cp, why = s.apply_snapshot(cp, snap(12, {"1": (2, True, True, 11), "2": (2, True, False, 12)}))
    assert why is None and cp.revision == 12 and not cp.pending
    assert cp.accounts["1"].version == 2 and s.refused(cp, "2") is None


def test_a_disable_is_never_cleared_by_an_older_eligible_snapshot():
    cp = s.apply_event(start(), GEN, "1", 2, 12, eligible=False)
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
    cp = s.apply_event(start(), GEN, "2", 2, 9, eligible=False)
    assert s.parse(s.render(cp)) == cp
    with pytest.raises(s.SnapshotError):
        s.parse("{")


@pytest.mark.parametrize("change", [
    lambda d: d["accounts"].update({"": d["accounts"]["1"]}),
    lambda d: d["accounts"]["1"].update(version=-1),
    lambda d: d["accounts"]["1"].update(as_of=-1),
    lambda d: d["accounts"]["1"].update(version_at=-1),
    lambda d: d["accounts"]["1"].update(blocked=""),
    lambda d: d["accounts"]["1"].update(blocked="Not A Cause"),
    lambda d: d["pending"].update({"": 3}),
    lambda d: d["pending"].update({"1": -1}),
    lambda d: d.update(revision=-1),
    lambda d: d.update(distrusted=""),
    lambda d: d.pop("distrusted"),
])
def test_the_checkpoint_file_is_read_as_strictly_as_a_snapshot(change):
    document = json.loads(s.render(start()))
    change(document)
    with pytest.raises(s.SnapshotError):
        s.parse(json.dumps(document))


def test_a_trailing_newline_is_not_a_generation_or_a_cause():
    document = json.loads(s.render(start()))
    for change in (lambda d: d.update(generation=GEN + "\n"),
                   lambda d: d.update(distrusted=s.GENERATION_CHANGED + "\n")):
        bad = json.loads(json.dumps(document))
        change(bad)
        with pytest.raises(s.SnapshotError):
            s.parse(json.dumps(bad))
    with pytest.raises(s.SnapshotError):
        s.first(snap(5, dict([OWNER])) | {"generation": GEN + "\n"})


def test_a_missing_checkpoint_file_refuses_everyone_and_is_never_made_by_loading(tmp_path):
    path = tmp_path / "authsync.json"
    assert s.load(path) is None and s.refused(s.load(path), "1") == s.UNINITIALIZED
    assert not path.exists()
    cp = s.apply_event(start(), GEN, "2", 2, 9, eligible=False)
    s.save(path, cp)
    assert s.load(path) == cp and path.stat().st_mode & 0o777 == 0o600
    path.write_text("{")
    with pytest.raises(s.SnapshotError):
        s.load(path)
    path.write_bytes(b"\xff")
    with pytest.raises(s.SnapshotError):
        s.load(path)


def test_a_key_written_twice_is_refused_in_the_file_and_in_a_snapshot():
    text = s.render(start())
    doubled = text.replace('"revision": 5,', '"revision": 5, "revision": 6,', 1)
    assert doubled != text
    with pytest.raises(s.SnapshotError):
        s.parse(doubled)
    body = json.dumps(snap(5, dict([OWNER])))
    with pytest.raises(s.SnapshotError):
        s.loads(body.replace('"version": 1,', '"version": 1, "version": 2,', 1))
    assert s.parse_snapshot(s.loads(body))[1] == 5


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_nan_and_infinity_are_refused_by_the_reader(constant):
    with pytest.raises(s.SnapshotError, match="not a number"):
        s.loads(f'{{"revision": {constant}}}')


def test_a_key_written_twice_keeps_its_own_cause():
    with pytest.raises(s.SnapshotError, match="twice"):
        s.loads('{"a": 1, "a": 1}')
