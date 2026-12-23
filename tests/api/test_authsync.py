"""The checkpoint rules of reconciliation with tickr-auth (api/authsync.py)."""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from tickr import config
from tickr.api import authsocket
from tickr.api import authsync as s
from tickr.api.server import settings_from_config

ROOT = Path(__file__).resolve().parents[2]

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
    lambda d: d.update(digest="x"),
    lambda d: d.update(digest="AB" * 32),
    lambda d: d.pop("digest"),
    lambda d: d["accounts"]["1"].update(listed=1),
    lambda d: d["accounts"]["1"].pop("listed"),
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


def test_an_overflowing_number_is_refused_by_the_reader():
    with pytest.raises(s.SnapshotError, match="out of range"):
        s.loads('{"revision": 1e400}')


def test_an_account_first_seen_in_a_newer_event_is_not_missing_from_an_older_snapshot():
    cp = s.apply_event(start(), GEN, "3", 1, 9, eligible=None)
    cp, why = s.apply_snapshot(cp, snap(8, dict([OWNER, ADMIN])))
    assert why is None and cp.accounts["3"].blocked is None and s.refused(cp, "3") == s.PENDING
    cp, _ = s.apply_snapshot(cp, snap(9, {**dict([OWNER, ADMIN]), "3": (1, True, False, 9)}))
    assert s.refused(cp, "3") is None


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


FRESH = s.Freshness(max_age_seconds=120, live_max_age_seconds=30)


def reconciler(tmp_path, checkpoint=None):
    path = tmp_path / "auth-sync.json"
    if checkpoint is not None:
        s.save(path, checkpoint)
    clock = Clock()
    return s.Reconciler(path, FRESH, clock), clock, path


def body(revision, accounts, generation=GEN, lag=None):
    document = snap(revision, accounts, generation)
    for row in document["accounts"].values():
        row["oldest_undelivered_seconds"] = lag
    return json.dumps(document)


def test_a_process_starts_with_no_fresh_snapshot_and_a_snapshot_renews_freshness(tmp_path):
    r, clock, path = reconciler(tmp_path, start())
    assert r.refused("1") == s.STALE
    assert r.snapshot(body(6, dict([OWNER, ADMIN]))) is None
    assert r.refused("1") is None and r.refused("1", live=True) is None
    clock.now += 31
    assert r.refused("1") is None and r.refused("1", live=True) == s.STALE
    clock.now += 90
    assert r.refused("1") == s.STALE
    assert s.load(path).revision == 6


def test_an_event_an_older_snapshot_or_a_refused_one_never_renews_freshness(tmp_path):
    r, clock, _ = reconciler(tmp_path, start())
    assert r.snapshot(body(6, dict([OWNER, ADMIN]))) is None
    clock.now += 121
    assert r.event(GEN, "2", 2, 7, eligible=None) is None
    assert r.refused("1") == s.STALE
    assert r.snapshot(body(5, dict([OWNER, ADMIN]))) == s.SNAPSHOT_OLDER
    assert r.refused("1") == s.STALE
    assert r.snapshot(body(8, dict([OWNER, ADMIN]), "cd" * 16)) == s.GENERATION_CHANGED
    assert r.refused("1") == s.GENERATION_CHANGED


def test_the_same_revision_renews_only_with_the_same_authority(tmp_path):
    r, clock, path = reconciler(tmp_path, start())
    assert r.snapshot(body(6, dict([OWNER, ADMIN]))) is None
    clock.now += 100
    assert r.snapshot(body(6, dict([OWNER, ADMIN]), lag=40)) is None  # only delivery lag differs
    clock.now += 100
    assert r.refused("1") is None
    assert r.snapshot(body(6, {"1": (1, True, False, 1), "2": ADMIN[1]})) == s.CONFLICT
    assert r.refused("2") == s.CONFLICT and s.load(path).distrusted == s.CONFLICT


def test_a_missing_or_unreadable_checkpoint_refuses_everyone(tmp_path):
    r, _, path = reconciler(tmp_path)
    assert r.snapshot(body(6, dict([OWNER, ADMIN]))) == s.UNINITIALIZED
    assert r.refused("1") == s.UNINITIALIZED and not path.exists()
    path.write_text("{")
    r = s.Reconciler(path, FRESH, Clock())
    assert r.refused("1") == s.UNREADABLE
    assert r.snapshot(body(6, dict([OWNER, ADMIN]))) == s.UNREADABLE
    assert r.event(GEN, "1", 2, 7, eligible=False) == s.UNREADABLE
    assert path.read_text() == "{"
    path.unlink()
    path.mkdir()
    assert s.Reconciler(path, FRESH, Clock()).refused("1") == s.UNREADABLE


def test_a_failed_write_refuses_everyone_and_publishes_no_freshness(tmp_path, monkeypatch):
    r, _, _ = reconciler(tmp_path, start())

    def fail(path, checkpoint):
        raise OSError("disk full")

    monkeypatch.setattr(s, "save", fail)
    assert r.snapshot(body(6, dict([OWNER, ADMIN]))) == s.UNREADABLE
    assert r.refused("1") == s.UNREADABLE


def test_a_body_out_of_shape_is_refused_before_the_lock(tmp_path):
    r, _, _ = reconciler(tmp_path, start())
    with pytest.raises(s.SnapshotError):
        r.snapshot('{"generation": "x"}')
    with pytest.raises(s.SnapshotError):
        r.snapshot(body(6, dict([OWNER])).replace('"revision": 6', '"revision": 6, "revision": 7'))
    assert r.refused("1") == s.STALE


@pytest.fixture
def cfg(tmp_path):
    shutil.copytree(ROOT / "config" / "calendar", tmp_path / "config" / "calendar")
    return config.load(ROOT / "config" / "bot.toml", root=tmp_path)


def test_the_shipped_config_reconciles_with_tickr_auth_and_its_numbers_are_checked(cfg,
                                                                                    tmp_path):
    assert settings_from_config(replace(cfg, api=replace(cfg.api, auth_sync_enabled=False))
                                ).auth_sync is None
    sync = settings_from_config(cfg).auth_sync  # on as shipped, with tickr-auth the issuer
    assert cfg.api.remote_signin_require_version and cfg.api.revoke_port
    assert sync.checkpoint == tmp_path / cfg.run.data_dir / "auth-sync.json"
    assert sync.freshness == s.Freshness(120, 30)
    assert sync.poll_seconds == 20
    for live, most in ((0, 120), (121, 120)):
        bad = replace(cfg, api=replace(cfg.api, auth_sync_live_max_age_seconds=live,
                                       auth_sync_max_age_seconds=most))
        with pytest.raises(config.ConfigError, match="auth_sync_live_max_age_seconds"):
            settings_from_config(bad)


def test_an_account_a_snapshot_listed_stays_missing_despite_a_newer_pending_event():
    cp = s.apply_event(start(), GEN, "2", 2, 12, eligible=None)
    cp, why = s.apply_snapshot(cp, snap(11, dict([OWNER])))
    assert why is None and cp.accounts["2"].blocked == s.ACCOUNT_MISSING
    cp, _ = s.apply_snapshot(cp, snap(12, {**dict([OWNER]), "2": (2, True, False, 12)}))
    assert s.refused(cp, "2") == s.ACCOUNT_MISSING


def test_the_same_revision_conflict_survives_a_restart(tmp_path):
    r, clock, path = reconciler(tmp_path, start())
    assert r.snapshot(body(6, dict([OWNER, ADMIN]))) is None
    r = s.Reconciler(path, FRESH, clock)
    assert r.snapshot(body(6, {"1": (1, True, False, 1), "2": ADMIN[1]})) == s.CONFLICT
    assert r.refused("1") == s.CONFLICT and s.load(path).distrusted == s.CONFLICT


def test_the_first_distrust_cause_is_kept(tmp_path):
    r, _, path = reconciler(tmp_path, start())
    assert r.snapshot(body(6, dict([OWNER, ADMIN]))) is None
    assert r.snapshot(body(7, dict([OWNER, ADMIN]), "cd" * 16)) == s.GENERATION_CHANGED
    assert r.snapshot(body(6, {"1": (1, True, False, 1), "2": ADMIN[1]})) == s.CONFLICT
    assert s.load(path).distrusted == s.GENERATION_CHANGED
    r2, _, path2 = reconciler(tmp_path / "b", start())
    assert r2.snapshot(body(6, dict([OWNER, ADMIN]))) is None
    assert r2.snapshot(body(6, {"1": (1, True, False, 1), "2": ADMIN[1]})) == s.CONFLICT
    assert r2.event("cd" * 16, "1", 9, 9, eligible=True) == s.GENERATION_CHANGED
    assert r2.snapshot(body(8, dict([OWNER, ADMIN]), "cd" * 16)) == s.GENERATION_CHANGED
    assert s.load(path2).distrusted == s.CONFLICT


def test_an_event_of_another_generation_says_so(tmp_path):
    r, _, path = reconciler(tmp_path, start())
    assert r.event("cd" * 16, "1", 9, 9, eligible=True) == s.GENERATION_CHANGED
    assert r.refused("1") == s.GENERATION_CHANGED
    assert s.load(path).accounts == start().accounts


@pytest.mark.parametrize("fields", [
    ("x", "1", 1, 1, None), (GEN, "", 1, 1, None), (GEN, "1", True, 1, None),
    (GEN, "1", 1, True, None), (GEN, "1", -1, 1, None), (GEN, "1", 1, 1, "no"),
])
def test_an_event_out_of_shape_is_refused_before_anything_is_written(tmp_path, fields):
    r, _, path = reconciler(tmp_path, start())
    before = path.read_text()
    with pytest.raises(s.SnapshotError):
        r.event(*fields)
    assert path.read_text() == before and s.load(path) == start()


def test_a_checkpoint_with_an_event_only_account_survives_its_file():
    cp = s.apply_event(start(), GEN, "9", 2, 9, eligible=None)
    assert cp.accounts["9"].listed is False and start().digest is not None
    assert s.parse(s.render(cp)) == cp


def test_a_different_authority_at_the_provisioning_revision_conflicts(tmp_path):
    r, _, path = reconciler(tmp_path, start())
    assert r.snapshot(body(5, {"1": (1, True, False, 1), "2": ADMIN[1]})) == s.CONFLICT
    assert r.refused("1") == s.CONFLICT and s.load(path).distrusted == s.CONFLICT
    r2, _, _ = reconciler(tmp_path / "b", start())
    assert r2.snapshot(body(5, dict([OWNER, ADMIN]), lag=7)) is None


def test_the_snapshot_source_comes_from_config_and_is_checked(cfg):
    on = replace(cfg, api=replace(cfg.api, auth_sync_enabled=True))
    source = settings_from_config(on).auth_sync.source
    assert source == authsocket.Source(Path("/run/tickr-auth-sync/snapshot.sock"), 1501, 2,
                                       1048576)
    enroll = settings_from_config(on).auth_sync
    assert enroll.enroll == replace(source, path=Path("/run/tickr-auth-sync/enroll.sock"))
    assert (enroll.deployment, enroll.recipient) == ("none", "api")
    for key, value in (("auth_sync_socket", "run/snapshot.sock"),
                       ("auth_sync_socket", "/" + "x" * authsocket.SUN_PATH_MAX),
                       ("auth_sync_uid", 0), ("auth_sync_max_snapshot_bytes", 0),
                       ("auth_sync_timeout_seconds", cfg.api.auth_sync_live_max_age_seconds),
                       ("auth_sync_poll_seconds", 0),
                       ("auth_sync_enroll_socket", "/run/tickr-auth-sync/snapshot.sock"),
                       ("auth_sync_enroll_socket", "/run/other/enroll.sock"),
                       ("auth_sync_enroll_socket", "run/enroll.sock"),
                       ("auth_sync_deployment", ""), ("auth_sync_deployment", "A" * 32),
                       ("auth_sync_recipient", "web"),
                       ("auth_sync_poll_seconds", cfg.api.auth_sync_live_max_age_seconds
                        - cfg.api.auth_sync_timeout_seconds)):
        bad = replace(cfg, api=replace(cfg.api, **{key: value}))
        with pytest.raises(config.ConfigError, match=key):
            settings_from_config(bad)


def test_live_is_checked_on_a_snapshot_fetched_at_confirm_time(tmp_path):
    r, clock, _ = reconciler(tmp_path, start())
    assert r.snapshot(body(6, dict([OWNER, ADMIN]))) is None
    assert r.refused("1", live=True) is None  # the cached answer would allow Live

    def failing():
        raise OSError("socket gone")

    # A failed pull keeps Live off whatever the last snapshot said.
    assert r.live_refused("1", 1, failing) == s.FETCH_FAILED
    assert r.live_refused("1", 1, lambda: "{not json") == s.MALFORMED
    assert r.live_refused("1", 1, lambda: "[" * 100_000) == s.MALFORMED  # nested too deep
    assert r.live_refused("1", 1, lambda: body(5, dict([OWNER, ADMIN]))) == s.SNAPSHOT_OLDER
    # The owner role lost since the last poll: refused at once, no event needed.
    demoted = ("1", (1, True, False, 7))
    assert r.live_refused("1", 1, lambda: body(7, dict([demoted, ADMIN]))) == s.NOT_ELIGIBLE
    restored = ("1", (2, True, True, 8))
    assert r.live_refused("1", 1, lambda: body(8, dict([restored, ADMIN]))) == s.VERSION_BEHIND
    assert r.live_refused("1", 2, lambda: body(9, dict([restored, ADMIN]))) is None
    assert r.live_refused("2", 1, lambda: body(10, dict([restored, ADMIN]))) == s.NOT_ELIGIBLE
    # An applied snapshot still renews freshness for everything else.
    clock.now += 200
    assert r.refused("1") == s.STALE
    assert r.live_refused("1", 2, lambda: body(11, dict([restored, ADMIN]))) is None
    assert r.refused("1") is None


def test_a_checkpoint_file_nested_too_deep_is_unreadable_not_a_crash(tmp_path):
    path = tmp_path / "auth-sync.json"
    path.write_text("[" * 100_000, "ascii")
    with pytest.raises(s.SnapshotError):
        s.load(path)
    assert s.Reconciler(path, FRESH, Clock()).refused("1") == s.UNREADABLE
