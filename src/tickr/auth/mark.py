"""Security-write evidence kept outside a service's own store: pending record, commit, mark.

The API and tickr-auth each keep, in a folder outside their data disk (the host's root volume),
one *mark*: the generation, the store's security sequence and, for the API, every account's
revocation floor. A restore of the store alone then shows up as a store behind its mark, and the
service refuses to serve (`verify`).

A security write (anything that can change access) runs in four durable steps:
1. `begin` records a *pending* file naming the operation, the previous mark's digest and the
   whole next mark;
2. the caller commits its database change with `pending.next_seq` and `pending.op_id`;
3. `finish` writes the next mark;
4. `finish` removes the pending file; only then is the change acknowledged.

At start `resolve` settles a pending file left by a crash, and only one case is settled: the
store holds exactly the pending operation (its sequence and its id), and the mark on disk is
exactly the previous one or exactly the next one. Every other state, a store at the previous
sequence included, is refused: "never committed" and "committed, then the store restored" look
the same, so the change is never dropped. Marks are never rebuilt from the store alone.

Nothing here is wired into a service yet; the binding design keeps it off until the start gate
and the bind command exist.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

MARK_SUFFIX = ".mark"  # <name>.mark: the service's current mark
PENDING_SUFFIX = ".pending"  # <name>.pending: the security write in progress
FORMAT = 1  # version of both files' JSON


class MarkRefused(Exception):
    """A typed refusal with one cause; the service stays closed."""

    MISSING = "mark-missing"
    UNREADABLE = "mark-unreadable"
    EXISTS = "mark-exists"
    PENDING = "pending-unresolved"
    CONFLICT = "mark-conflict"
    GENERATION = "generation-mismatch"
    SEQUENCE = "sequence-mismatch"
    FLOOR = "floor-below-mark"
    LOWERED = "floor-lowered"
    BROKEN = "writer-broken"

    def __init__(self, cause: str, detail: str = "") -> None:
        super().__init__(f"{cause}: {detail}" if detail else cause)
        self.cause = cause


@dataclass(frozen=True)
class Mark:
    generation: str
    seq: int
    floors: Mapping[str, int] = field(default_factory=dict)

    def to_json(self) -> dict[str, object]:
        return {"v": FORMAT, "generation": self.generation, "seq": self.seq,
                "floors": dict(sorted(self.floors.items()))}

    @property
    def digest(self) -> str:
        text = json.dumps(self.to_json(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(text.encode()).hexdigest()

    @classmethod
    def from_json(cls, data: object) -> Mark:
        if not isinstance(data, dict) or data.get("v") != FORMAT:
            raise MarkRefused(MarkRefused.UNREADABLE, "format")
        generation, seq, floors = data.get("generation"), data.get("seq"), data.get("floors")
        if not isinstance(generation, str) or not generation \
                or type(seq) is not int or seq < 0 or not isinstance(floors, dict) \
                or not all(isinstance(k, str) and type(v) is int and v >= 0
                           for k, v in floors.items()):
            raise MarkRefused(MarkRefused.UNREADABLE, "fields")
        return cls(generation, seq, dict(floors))


@dataclass(frozen=True)
class Pending:
    op_id: str
    prev_digest: str
    next: Mark

    @property
    def next_seq(self) -> int:
        return self.next.seq

    def to_json(self) -> dict[str, object]:
        return {"v": FORMAT, "op_id": self.op_id, "prev_digest": self.prev_digest,
                "next": self.next.to_json()}

    @classmethod
    def from_json(cls, data: object) -> Pending:
        if not isinstance(data, dict) or data.get("v") != FORMAT:
            raise MarkRefused(MarkRefused.UNREADABLE, "pending format")
        op_id, prev = data.get("op_id"), data.get("prev_digest")
        if not isinstance(op_id, str) or not op_id or not isinstance(prev, str) or not prev:
            raise MarkRefused(MarkRefused.UNREADABLE, "pending fields")
        return cls(op_id, prev, Mark.from_json(data.get("next")))


def _fsync_dir(folder: Path) -> None:
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class MarkStore:
    """One service's mark and pending files in `folder` (outside the service's data disk)."""

    def __init__(self, folder: Path | str, name: str) -> None:
        self.folder = Path(folder)
        self.mark_path = self.folder / f"{name}{MARK_SUFFIX}"
        self.pending_path = self.folder / f"{name}{PENDING_SUFFIX}"

    def _read(self, path: Path) -> object | None:
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise MarkRefused(MarkRefused.UNREADABLE, path.name) from exc
        try:
            return json.loads(raw)
        except ValueError as exc:
            raise MarkRefused(MarkRefused.UNREADABLE, path.name) from exc

    def read_mark(self) -> Mark | None:
        data = self._read(self.mark_path)
        return None if data is None else Mark.from_json(data)

    def read_pending(self) -> Pending | None:
        data = self._read(self.pending_path)
        return None if data is None else Pending.from_json(data)

    def _write(self, path: Path, data: dict[str, object]) -> None:
        tmp = path.with_name(path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, json.dumps(data, sort_keys=True).encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
        _fsync_dir(self.folder)

    def _remove_pending(self) -> None:
        self.pending_path.unlink()
        _fsync_dir(self.folder)

    def create_first(self, mark: Mark) -> None:
        """The first mark of a binding: only where neither file exists."""
        if self.read_mark() is not None or self.read_pending() is not None:
            raise MarkRefused(MarkRefused.EXISTS)
        self._write(self.mark_path, mark.to_json())

    def begin(self, op_id: str, floors: Mapping[str, int]) -> Pending:
        """Step 1: record the write in progress; the next sequence is the current one plus one."""
        if self.read_pending() is not None:
            raise MarkRefused(MarkRefused.PENDING)
        current = self.read_mark()
        if current is None:
            raise MarkRefused(MarkRefused.MISSING)
        for account, floor in current.floors.items():
            if floors.get(account, -1) < floor:  # a floor never goes down nor disappears
                raise MarkRefused(MarkRefused.LOWERED, account)
        pending = Pending(op_id, current.digest,
                          Mark(current.generation, current.seq + 1, dict(floors)))
        self._write(self.pending_path, pending.to_json())
        return pending

    def finish(self, pending: Pending) -> None:
        """Steps 3 and 4: write the next mark, then remove the pending file."""
        if self.read_pending() != pending:
            raise MarkRefused(MarkRefused.CONFLICT, "pending changed")
        current = self.read_mark()
        if current is None:
            raise MarkRefused(MarkRefused.MISSING)
        if current != pending.next:
            if current.digest != pending.prev_digest:
                raise MarkRefused(MarkRefused.CONFLICT)
            self._write(self.mark_path, pending.next.to_json())
        self._remove_pending()

    def resolve(self, store_seq: int, store_op_id: str | None) -> None:
        """At start, under the lifetime lock, before `verify`: settle a pending file or refuse."""
        pending = self.read_pending()
        if pending is None:
            return
        if store_seq != pending.next_seq or store_op_id != pending.op_id:
            raise MarkRefused(MarkRefused.PENDING, "store is not at the pending operation")
        self.finish(pending)

    def verify(self, generation: str, store_seq: int, store_floors: Mapping[str, int]) -> Mark:
        """The store matches its mark exactly; every floor of the mark is held by the store."""
        if self.read_pending() is not None:
            raise MarkRefused(MarkRefused.PENDING)
        mark = self.read_mark()
        if mark is None:
            raise MarkRefused(MarkRefused.MISSING)
        if mark.generation != generation:
            raise MarkRefused(MarkRefused.GENERATION)
        if mark.seq != store_seq:
            raise MarkRefused(MarkRefused.SEQUENCE, f"store {store_seq}, mark {mark.seq}")
        for account, floor in mark.floors.items():
            if store_floors.get(account, -1) < floor:  # a missing account fails too
                raise MarkRefused(MarkRefused.FLOOR, account)
        return mark


class SecurityWriter:
    """Serializes one service's security writes, from `begin` until the pending file is gone.

    A write whose commit or finish fails leaves its pending file; the writer then refuses every
    further write, and the service stays closed until a restart resolves it or recovery runs.
    """

    def __init__(self, marks: MarkStore) -> None:
        self.marks = marks
        self._lock = threading.Lock()
        self.broken = False

    @contextmanager
    def write(self, op_id: str, floors: Mapping[str, int]) -> Iterator[Pending]:
        with self._lock:
            if self.broken:
                raise MarkRefused(MarkRefused.BROKEN)
            pending = self.marks.begin(op_id, floors)
            try:
                yield pending  # the caller commits with pending.next_seq and pending.op_id
                self.marks.finish(pending)
            except BaseException:
                self.broken = True
                raise
