"""Provisioning the first authority checkpoint (api/authprovision.py, authsync.create): one
winner, never over an existing or corrupt file, floors kept, and a running API picks it up."""

from __future__ import annotations

import json
import os
import stat
import threading
from dataclasses import replace

import pytest

from tickr.api import (
    authpoll,
    authprovision,
    authsocket,
    authsync,
    contract,
    revocation,
    websession,
)

from .test_authgate import GEN, snapshot
from .test_authsync import FRESH
from .test_authsync import Clock as MonoClock
from .test_revocation import ACCOUNT
from .test_session import settings as settings  # noqa: F401 - fixture
from .test_signin import RULES


@pytest.fixture
def synced(settings, tmp_path):  # noqa: F811
    sync = authpoll.SyncSettings(tmp_path / "sync" / "auth-sync.json", FRESH,
                                 authsocket.Source(tmp_path / "s.sock", 1501, 2, 1024), 20)
    return replace(settings, auth_sync=sync)


def test_install_writes_a_private_checkpoint_that_reads_back(synced):
    checkpoint = authprovision.install(synced, snapshot(5))
    path = synced.auth_sync.checkpoint
    assert authsync.load(path) == checkpoint
    assert checkpoint.generation == GEN and checkpoint.revision == 5
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert os.listdir(path.parent) == [path.name]  # no leftover beside it


def test_an_existing_or_corrupt_file_survives_a_refused_install(synced):
    path = synced.auth_sync.checkpoint
    path.parent.mkdir(parents=True)
    for content in ("not a checkpoint\n", authsync.render(authsync.first(
            json.loads(snapshot(9))))):
        path.write_text(content, "ascii")
        with pytest.raises(authprovision.ProvisionRefused) as refused:
            authprovision.install(synced, snapshot(5))
        assert refused.value.cause == authprovision.EXISTS
        assert path.read_text("ascii") == content
        assert os.listdir(path.parent) == [path.name]


def test_create_never_replaces_even_past_the_check(tmp_path):
    """The link itself is exclusive: a file that appears after any check still wins."""
    path = tmp_path / "auth-sync.json"
    path.write_text("first\n", "ascii")
    with pytest.raises(authsync.CheckpointExists):
        authsync.create(path, authsync.first(json.loads(snapshot(5))))
    assert path.read_text("ascii") == "first\n" and os.listdir(tmp_path) == [path.name]


def test_of_concurrent_installs_exactly_one_wins(synced):
    start = threading.Barrier(4)
    results: list[object] = []

    def run(revision):
        start.wait()
        try:
            results.append(authprovision.install(synced, snapshot(revision)).revision)
        except authprovision.ProvisionRefused as exc:
            results.append(exc.cause)

    threads = [threading.Thread(target=run, args=(r,)) for r in (5, 6, 7, 8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    won = [r for r in results if isinstance(r, int)]
    assert len(won) == 1 and results.count(authprovision.EXISTS) == 3
    assert authsync.load(synced.auth_sync.checkpoint).revision == won[0]


def test_a_snapshot_below_a_floor_is_refused_and_floors_hold_across_a_restart(synced):
    floors = revocation.raised(revocation.Floors(), ACCOUNT, 4)
    synced.revocation_path.parent.mkdir(parents=True, exist_ok=True)
    synced.revocation_path.write_text(revocation.render(floors), "ascii")
    with pytest.raises(authprovision.ProvisionRefused) as ahead:
        authprovision.install(synced, snapshot(5, version=3))
    assert ahead.value.cause == authprovision.FLOOR_AHEAD
    assert not synced.auth_sync.checkpoint.exists()
    authprovision.install(synced, snapshot(5, version=4))
    reloaded = authsync.Reconciler(synced.auth_sync.checkpoint, FRESH, MonoClock())
    assert reloaded.snapshot(snapshot(6, version=4)) is None
    assert reloaded.refused(ACCOUNT, version=3) == authsync.VERSION_BEHIND
    assert reloaded.refused(ACCOUNT, version=4) is None
    assert revocation.load(synced.revocation_path) == floors  # never lowered


def test_unreadable_floors_or_sync_off_or_a_bad_snapshot_write_nothing(synced, settings):  # noqa: F811
    with pytest.raises(authprovision.ProvisionRefused) as off:
        authprovision.install(settings, snapshot(5))
    assert off.value.cause == authprovision.SYNC_OFF
    with pytest.raises(authsync.SnapshotError):
        authprovision.install(synced, '{"generation": "x"}')
    synced.revocation_path.parent.mkdir(parents=True, exist_ok=True)
    synced.revocation_path.write_text("not json", "ascii")
    with pytest.raises(authprovision.ProvisionRefused) as floors:
        authprovision.install(synced, snapshot(5))
    assert floors.value.cause == authprovision.FLOORS_UNREADABLE
    assert not synced.auth_sync.checkpoint.exists()


def test_a_running_api_picks_up_a_provisioned_checkpoint_and_starts_stale(synced):
    reconciler = authsync.Reconciler(synced.auth_sync.checkpoint, FRESH, MonoClock())
    assert reconciler.refused(ACCOUNT) == authsync.UNINITIALIZED
    assert reconciler.snapshot(snapshot(5)) == authsync.UNINITIALIZED  # a read changes nothing
    assert not synced.auth_sync.checkpoint.exists()
    authprovision.install(synced, snapshot(5))
    assert reconciler.refused(ACCOUNT) == authsync.STALE  # held, but not fresh in this process
    assert reconciler.snapshot(snapshot(6)) is None
    assert reconciler.refused(ACCOUNT) is None


def test_a_corrupt_file_that_appears_breaks_the_checkpoint_and_is_never_reprovisioned(synced):
    reconciler = authsync.Reconciler(synced.auth_sync.checkpoint, FRESH, MonoClock())
    path = synced.auth_sync.checkpoint
    path.parent.mkdir(parents=True)
    path.write_text("half a file", "ascii")
    assert reconciler.refused(ACCOUNT) == authsync.UNREADABLE
    with pytest.raises(authprovision.ProvisionRefused):
        authprovision.install(synced, snapshot(5))
    assert reconciler.snapshot(snapshot(6)) == authsync.UNREADABLE
    assert path.read_text("ascii") == "half a file"


def test_a_revoke_event_right_after_provisioning_is_kept(synced):
    """The first use after provisioning may be a revoke event: it must find the file, not be
    answered `uninitialized` and lost."""
    reconciler = authsync.Reconciler(synced.auth_sync.checkpoint, FRESH, MonoClock())
    authprovision.install(synced, snapshot(5))
    assert reconciler.event(GEN, ACCOUNT, 2, 7, None) is None
    assert reconciler.snapshot(snapshot(6)) is None
    assert reconciler.refused(ACCOUNT) == authsync.PENDING
    assert authsync.load(synced.auth_sync.checkpoint).accounts[ACCOUNT].version == 2


def test_a_revoke_event_finding_a_corrupt_file_is_unreadable(synced):
    reconciler = authsync.Reconciler(synced.auth_sync.checkpoint, FRESH, MonoClock())
    path = synced.auth_sync.checkpoint
    path.parent.mkdir(parents=True)
    path.write_text("half a file", "ascii")
    assert reconciler.event(GEN, ACCOUNT, 2, 7, None) == authsync.UNREADABLE
    assert path.read_text("ascii") == "half a file"


def test_a_killed_runs_leftover_is_removed_by_the_next(synced):
    path = synced.auth_sync.checkpoint
    path.parent.mkdir(parents=True)
    leftover = path.with_name(f"{path.name}.{'ab' * 8}{authsync.NEW_SUFFIX}")
    leftover.write_text("partial", "ascii")
    authprovision.install(synced, snapshot(5))
    assert os.listdir(path.parent) == [path.name]


def test_an_unwritable_folder_is_a_typed_refusal_with_nothing_published(synced):
    path = synced.auth_sync.checkpoint
    path.parent.write_text("a file where the folder should be", "ascii")  # fails even as root
    with pytest.raises(authprovision.ProvisionRefused) as refused:
        authprovision.install(synced, snapshot(5))
    assert refused.value.cause == authprovision.UNWRITABLE
    assert path.parent.read_text("ascii") == "a file where the folder should be"


def test_a_failed_folder_sync_after_the_link_says_the_file_is_published(synced, monkeypatch):
    def fail(_path):
        raise OSError("sync failed")

    monkeypatch.setattr(contract, "fsync_dir", fail)
    with pytest.raises(authprovision.ProvisionRefused) as refused:
        authprovision.install(synced, snapshot(5))
    assert refused.value.cause == authprovision.NOT_DURABLE
    assert authsync.load(synced.auth_sync.checkpoint).revision == 5  # it is there
    monkeypatch.undo()
    with pytest.raises(authprovision.ProvisionRefused) as again:
        authprovision.install(synced, snapshot(6))
    assert again.value.cause == authprovision.EXISTS


def test_any_other_write_failure_publishes_nothing(synced, monkeypatch):
    def fail(*_args):
        raise PermissionError("link refused")

    monkeypatch.setattr(os, "link", fail)
    with pytest.raises(authprovision.ProvisionRefused) as refused:
        authprovision.install(synced, snapshot(5))
    assert refused.value.cause == authprovision.UNWRITABLE
    assert os.listdir(synced.auth_sync.checkpoint.parent) == []


def test_a_failure_after_the_link_says_the_file_is_published(synced, monkeypatch):
    real_unlink = type(synced.auth_sync.checkpoint).unlink

    def fail(self, missing_ok=False):
        if self.name.endswith(authsync.NEW_SUFFIX) and synced.auth_sync.checkpoint.exists():
            raise OSError("unlink failed")
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(type(synced.auth_sync.checkpoint), "unlink", fail)
    with pytest.raises(authprovision.ProvisionRefused) as refused:
        authprovision.install(synced, snapshot(5))
    assert refused.value.cause == authprovision.NOT_DURABLE
    assert authsync.load(synced.auth_sync.checkpoint).revision == 5


@pytest.mark.parametrize("issuer", ["https://api.tickr.bot/auth", RULES.issuer])
def test_the_sites_floor_counts_while_its_sessions_are_on(synced, issuer):
    """tickr-auth's versions are under the site's floor key while its browser sessions are on
    (and under the apps' too while they share the issuer): a snapshot below it is refused."""
    web = websession.WebRules(
        origin="https://tickr.bot", signin=replace(RULES, issuer=issuer,
                                                   audience="https://tickr.bot/web"),
        cookie_name="__Host-tickr_session", idle_seconds=3600, absolute_seconds=7200,
        activity_write_seconds=60, cors_max_age_seconds=600,
        read_routes=frozenset({"/status"}), key=synced.signin_key)
    on = replace(synced, web=web, signin_rules=RULES)
    floors = revocation.raised(revocation.Floors(), revocation.floor_key(ACCOUNT, True), 4)
    on.revocation_path.parent.mkdir(parents=True, exist_ok=True)
    on.revocation_path.write_text(revocation.render(floors), "ascii")
    with pytest.raises(authprovision.ProvisionRefused) as ahead:
        authprovision.install(on, snapshot(5, version=3))
    assert ahead.value.cause == authprovision.FLOOR_AHEAD
    authprovision.install(on, snapshot(5, version=4))
