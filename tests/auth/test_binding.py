"""The binding record and start gate (tickr.auth.binding)."""

from __future__ import annotations

import json
import os
from dataclasses import replace

import pytest

from tickr.auth.binding import (
    RECORD_FILE,
    RECOVERING,
    VALID,
    Binding,
    GateRefused,
    Identity,
    gate,
    read_binding,
    volume_id,
    write_binding,
)

VOLS = {"root": "vol-0aaa", "data": "vol-0bbb", "auth": "vol-0ccc"}
API_IMAGE, AUTH_IMAGE = "sha256:" + "a" * 64, "sha256:" + "b" * 64


def binding(**changes) -> Binding:
    base = Binding(state=VALID, op_id="op-1", deployment="dep-1", generation="gen-1",
                   volumes=dict(VOLS), images={"api": (API_IMAGE,), "auth": (AUTH_IMAGE,)},
                   outcome="bound")
    return replace(base, **changes)


def api_identity(**changes) -> Identity:
    return replace(Identity("dep-1", "gen-1", VOLS["data"], "op-1"), **changes)


def check(record: Binding, **changes) -> None:
    args = {"service": "api", "deployment": "dep-1", "image": API_IMAGE,
            "volumes": dict(VOLS), "identity": api_identity()}
    args.update(changes)
    gate(record, **args)


def cause(record: Binding, **changes) -> str:
    with pytest.raises(GateRefused) as info:
        check(record, **changes)
    return info.value.cause


def test_a_matching_binding_opens():
    check(binding())
    gate(binding(), service="auth", deployment="dep-1", image=AUTH_IMAGE, volumes=dict(VOLS),
         identity=Identity("dep-1", "gen-1", VOLS["auth"], "op-1"))


def test_a_recovering_binding_never_opens():
    assert cause(binding(state=RECOVERING)) == GateRefused.NOT_VALID


@pytest.mark.parametrize("disk", ["root", "data", "auth"])
def test_a_restored_disk_has_a_new_volume_id_and_is_refused(disk):
    assert cause(binding(), volumes={**VOLS, disk: "vol-0new"}) == GateRefused.VOLUME


def test_a_restored_root_with_restored_data_disks_is_refused():
    """The record on a restored root names the old root, which is not the running one."""
    restored = {"root": "vol-0r2", "data": "vol-0d2", "auth": "vol-0a2"}
    assert cause(binding(), volumes=restored) == GateRefused.VOLUME


def test_an_unknown_volume_refuses():
    assert cause(binding(), volumes={"root": "vol-0aaa"}) == GateRefused.VOLUME_UNKNOWN


def test_an_old_image_with_a_matching_deployment_on_current_disks_is_refused():
    assert cause(binding(), image="sha256:" + "c" * 64) == GateRefused.IMAGE
    assert cause(binding(), image=AUTH_IMAGE) == GateRefused.IMAGE  # the other service's


def test_another_deployment_is_refused():
    assert cause(binding(), deployment="dep-2") == GateRefused.DEPLOYMENT


@pytest.mark.parametrize("identity", [
    None,
    api_identity(deployment="dep-2"),
    api_identity(generation="gen-0"),
    api_identity(volume="vol-0other"),  # a store copied from another disk
    api_identity(op_id="op-0"),  # a store from before the last bind or recovery
])
def test_a_store_with_another_identity_is_refused(identity):
    assert cause(binding(), identity=identity) == GateRefused.IDENTITY


def test_the_record_round_trips_and_refuses_missing_or_bad_files(tmp_path):
    with pytest.raises(GateRefused) as info:
        read_binding(tmp_path)
    assert info.value.cause == GateRefused.NO_RECORD
    write_binding(tmp_path, binding())
    assert read_binding(tmp_path) == binding()
    assert not (tmp_path / (RECORD_FILE + ".tmp")).exists()
    data = binding().to_json()
    for bad in ("{", json.dumps({**data, "state": "invalid"}),
                json.dumps({**data, "volumes": {"root": "vol-0aaa"}}),
                json.dumps({**data, "images": {"api": [], "auth": [AUTH_IMAGE]}}),
                json.dumps({**data, "op_id": ""})):
        (tmp_path / RECORD_FILE).write_text(bad)
        with pytest.raises(GateRefused) as info:
            read_binding(tmp_path)
        assert info.value.cause == GateRefused.UNREADABLE


def fake_sysfs(tmp_path, path, serial, partition):
    """A sysfs whose block device for `path`'s filesystem has the given NVMe serial."""
    dev = os.stat(path).st_dev
    disk = tmp_path / "devices" / "nvme0n1"
    node = disk / "nvme0n1p1" if partition else disk
    node.mkdir(parents=True)
    if partition:
        (node / "partition").write_text("1")
    (disk / "device").mkdir()
    (disk / "device" / "serial").write_text(serial + "\n")
    links = tmp_path / "dev" / "block"
    links.mkdir(parents=True)
    (links / f"{os.major(dev)}:{os.minor(dev)}").symlink_to(node)
    return tmp_path


@pytest.mark.parametrize("partition", [False, True])
def test_volume_id_reads_the_nvme_serial_behind_the_filesystem(tmp_path, partition):
    target = tmp_path / "store"
    target.mkdir()
    sysfs = fake_sysfs(tmp_path / "sys", target, "vol0123456789abcdef0", partition)
    assert volume_id(target, sysfs) == "vol-0123456789abcdef0"


def test_volume_id_refuses_a_disk_that_is_not_ebs(tmp_path):
    target = tmp_path / "store"
    target.mkdir()
    sysfs = fake_sysfs(tmp_path / "sys", target, "S4EWNX0R123456", False)
    with pytest.raises(GateRefused) as info:
        volume_id(target, sysfs)
    assert info.value.cause == GateRefused.VOLUME_UNKNOWN
    with pytest.raises(GateRefused):
        volume_id(target, tmp_path / "nowhere")
