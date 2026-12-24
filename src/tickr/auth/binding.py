"""The binding record and the start gate of the bot API and tickr-auth (inert).

`binding.json` lives in the host's state folder on the root volume, outside both data disks
and every image. Only the bind command and recovery write it. It says which deployment and
generation the two stores are bound to, which EBS volumes they live on (the root volume
itself included), and which image digests may serve. Its state is `valid` (the gate may open)
or `recovering` (an operation is in progress; every start is refused).

`gate` is the check a service runs under its lifetime lock, after the pending resolution of
`tickr.auth.mark` and before it serves. Every comparison must hold; anything missing,
unreadable or different is a typed `GateRefused` with one cause. An EBS restore always
yields a new volume id, so a restored root volume (whose record names the old root) fails
here, alone or together with the data disks. A copy of a store from elsewhere fails on its
identity row.

`volume_id` maps a path to the EBS volume behind its filesystem from the kernel's own
records (the device numbers of the mount, then the NVMe controller's serial in sysfs), never
from a name the path or a config gives.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

RECORD_FILE = "binding.json"  # in the host state folder
FORMAT = 1  # version of the record's JSON
VALID = "valid"
RECOVERING = "recovering"
SERVICES = ("api", "auth")  # the two bound services, as named in the record
VOLUMES = ("root", "data", "auth")  # root volume, the bot's data disk, tickr-auth's disk
EBS_SERIAL_PREFIX = "vol"  # an EBS NVMe controller's serial: "vol" + the id without its dash


class GateRefused(Exception):
    """The service stays closed, for one cause."""

    NO_RECORD = "binding-missing"
    UNREADABLE = "binding-unreadable"
    NOT_VALID = "binding-not-valid"
    VOLUME = "volume-mismatch"
    VOLUME_UNKNOWN = "volume-unknown"
    IMAGE = "image-not-approved"
    IDENTITY = "identity-mismatch"
    DEPLOYMENT = "deployment-mismatch"

    def __init__(self, cause: str, detail: str = "") -> None:
        super().__init__(f"{cause}: {detail}" if detail else cause)
        self.cause = cause


@dataclass(frozen=True)
class Identity:
    """The identity row each store holds, written by bind or recovery."""

    deployment: str
    generation: str
    volume: str  # the volume id the store was bound on
    op_id: str  # the bind or recovery operation that wrote it


@dataclass(frozen=True)
class Binding:
    state: str
    op_id: str
    deployment: str
    generation: str
    volumes: Mapping[str, str]
    images: Mapping[str, tuple[str, ...]]
    outcome: str = ""

    def to_json(self) -> dict[str, object]:
        return {"v": FORMAT, "state": self.state, "op_id": self.op_id,
                "deployment": self.deployment, "generation": self.generation,
                "volumes": dict(self.volumes),
                "images": {k: list(v) for k, v in self.images.items()},
                "outcome": self.outcome}

    @classmethod
    def from_json(cls, data: object) -> Binding:
        def text(value: object) -> str:
            if not isinstance(value, str) or not value:
                raise GateRefused(GateRefused.UNREADABLE, "field")
            return value

        if not isinstance(data, dict) or data.get("v") != FORMAT:
            raise GateRefused(GateRefused.UNREADABLE, "format")
        state = data.get("state")
        if state not in (VALID, RECOVERING):
            raise GateRefused(GateRefused.UNREADABLE, "state")
        volumes, images = data.get("volumes"), data.get("images")
        if not isinstance(volumes, dict) or set(volumes) != set(VOLUMES) \
                or not isinstance(images, dict) or set(images) != set(SERVICES):
            raise GateRefused(GateRefused.UNREADABLE, "volumes or images")
        outcome = data.get("outcome", "")
        if not isinstance(outcome, str):
            raise GateRefused(GateRefused.UNREADABLE, "outcome")
        return cls(state=str(state), op_id=text(data.get("op_id")),
                   deployment=text(data.get("deployment")),
                   generation=text(data.get("generation")),
                   volumes={k: text(v) for k, v in volumes.items()},
                   images={k: _digests(v) for k, v in images.items()},
                   outcome=outcome)


def _digests(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not value \
            or not all(isinstance(d, str) and d.startswith("sha256:") for d in value):
        raise GateRefused(GateRefused.UNREADABLE, "image digests")
    return tuple(value)


def read_binding(folder: Path | str) -> Binding:
    path = Path(folder) / RECORD_FILE
    try:
        raw = path.read_bytes()
    except FileNotFoundError as exc:
        raise GateRefused(GateRefused.NO_RECORD) from exc
    except OSError as exc:
        raise GateRefused(GateRefused.UNREADABLE, "read") from exc
    try:
        return Binding.from_json(json.loads(raw))
    except ValueError as exc:
        raise GateRefused(GateRefused.UNREADABLE, "json") from exc


def write_binding(folder: Path | str, binding: Binding) -> None:
    """One atomic, durable replacement: temp file, fsync, rename, fsync of the folder."""
    folder = Path(folder)
    path, tmp = folder / RECORD_FILE, folder / (RECORD_FILE + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, json.dumps(binding.to_json(), sort_keys=True).encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    dfd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def volume_id(path: Path | str, sysfs: Path | str = "/sys") -> str:
    """The EBS volume id behind `path`'s filesystem, from the kernel's device numbers."""
    try:
        dev = os.stat(path).st_dev
        node = (Path(sysfs) / "dev" / "block" / f"{os.major(dev)}:{os.minor(dev)}").resolve()
        if (node / "partition").exists():
            node = node.parent  # a partition's disk is the folder above it
        serial = (node / "device" / "serial").read_text().strip()
    except OSError as exc:
        raise GateRefused(GateRefused.VOLUME_UNKNOWN, str(path)) from exc
    if not serial.startswith(EBS_SERIAL_PREFIX) or len(serial) <= len(EBS_SERIAL_PREFIX):
        raise GateRefused(GateRefused.VOLUME_UNKNOWN, "not an EBS volume")
    return f"{EBS_SERIAL_PREFIX}-{serial[len(EBS_SERIAL_PREFIX):].lstrip('-')}"


def gate(binding: Binding, *, service: str, deployment: str, image: str,
         volumes: Mapping[str, str], identity: Identity | None) -> None:
    """Every check of the start gate; returns only if the service may serve.

    `volumes` are the ids actually found (`volume_id`) for every name in VOLUMES, `image` the
    running image's digest, `deployment` the one the deployed config names, and `identity` the
    store's own identity row (None when the store has none).
    """
    if binding.state != VALID:
        raise GateRefused(GateRefused.NOT_VALID, binding.state)
    if service not in SERVICES:
        raise GateRefused(GateRefused.IDENTITY, "service")
    for name in VOLUMES:
        found = volumes.get(name)
        if found is None:
            raise GateRefused(GateRefused.VOLUME_UNKNOWN, name)
        if found != binding.volumes[name]:
            raise GateRefused(GateRefused.VOLUME, name)
    if image not in binding.images[service]:
        raise GateRefused(GateRefused.IMAGE, service)
    if deployment != binding.deployment:
        raise GateRefused(GateRefused.DEPLOYMENT)
    store_volume = binding.volumes["data" if service == "api" else "auth"]
    expected = Identity(binding.deployment, binding.generation, store_volume, binding.op_id)
    if identity != expected:
        raise GateRefused(GateRefused.IDENTITY, service)
