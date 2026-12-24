"""Security-write marks (tickr.auth.mark): pending record, commit, mark; crash and restore cases."""

from __future__ import annotations

import os
import threading
import time

import pytest

from tickr.auth import mark as markmod
from tickr.auth.mark import Mark, MarkRefused, MarkStore, SecurityWriter

GEN = "gen-1"


class FakeStore:
    """A store's security state as the service would commit it, with copies as backups."""

    def __init__(self) -> None:
        self.seq, self.op_id, self.floors = 0, None, {}

    def commit(self, pending) -> None:
        self.seq, self.op_id = pending.next_seq, pending.op_id
        self.floors = dict(pending.next.floors)

    def backup(self):
        return self.seq, self.op_id, dict(self.floors)

    def restore(self, copy) -> None:
        self.seq, self.op_id, self.floors = copy[0], copy[1], dict(copy[2])


@pytest.fixture
def marks(tmp_path):
    store = MarkStore(tmp_path, "api")
    store.create_first(Mark(GEN, 0, {}))
    return store


def write(writer, store, op_id, floors):
    with writer.write(op_id, floors) as pending:
        store.commit(pending)


def test_a_clean_write_moves_store_and_mark_together(marks):
    store, writer = FakeStore(), SecurityWriter(marks)
    write(writer, store, "op-1", {"a": 3})
    assert marks.read_pending() is None
    assert marks.verify(GEN, store.seq, store.floors) == Mark(GEN, 1, {"a": 3})


def test_the_first_mark_is_written_only_once(marks):
    with pytest.raises(MarkRefused) as info:
        marks.create_first(Mark(GEN, 0, {}))
    assert info.value.cause == MarkRefused.EXISTS


def test_crash_after_commit_then_restore_to_the_previous_state_stays_closed(marks):
    """Revocation committed at r+1, crash before its mark, store restored to r: refused."""
    store, writer = FakeStore(), SecurityWriter(marks)
    write(writer, store, "op-1", {"a": 1})
    before = store.backup()
    pending = marks.begin("op-2", {"a": 2})
    store.commit(pending)  # the crash comes here: no mark yet, pending left
    store.restore(before)
    with pytest.raises(MarkRefused) as info:
        marks.resolve(store.seq, store.op_id)
    assert info.value.cause == MarkRefused.PENDING
    with pytest.raises(MarkRefused):
        marks.verify(GEN, store.seq, store.floors)


def test_a_same_sequence_store_without_the_change_is_refused_too(marks):
    """A crash between pending and commit looks the same as a restored store: never dropped."""
    store = FakeStore()
    marks.begin("op-1", {"a": 1})
    with pytest.raises(MarkRefused) as info:
        marks.resolve(store.seq, store.op_id)
    assert info.value.cause == MarkRefused.PENDING


@pytest.mark.parametrize("mark_written", [False, True])
def test_a_proven_commit_is_finished_from_either_mark_state(marks, mark_written):
    store = FakeStore()
    pending = marks.begin("op-1", {"a": 1})
    store.commit(pending)
    if mark_written:  # the crash came after step 3, before the pending file went
        marks._write(marks.mark_path, pending.next.to_json())
    marks.resolve(store.seq, store.op_id)
    assert marks.read_pending() is None
    assert marks.verify(GEN, store.seq, store.floors).seq == 1


def test_a_wrong_operation_id_at_the_pending_sequence_is_refused(marks):
    store = FakeStore()
    pending = marks.begin("op-1", {"a": 1})
    store.commit(pending)
    store.op_id = "op-other"
    with pytest.raises(MarkRefused) as info:
        marks.resolve(store.seq, store.op_id)
    assert info.value.cause == MarkRefused.PENDING


def test_a_newer_or_conflicting_mark_is_never_overwritten(marks):
    store = FakeStore()
    pending = marks.begin("op-1", {"a": 1})
    store.commit(pending)
    other = Mark(GEN, 5, {"a": 9})
    marks._write(marks.mark_path, other.to_json())
    with pytest.raises(MarkRefused) as info:
        marks.resolve(store.seq, store.op_id)
    assert info.value.cause == MarkRefused.CONFLICT
    assert marks.read_mark() == other


def test_a_store_behind_its_mark_is_refused(marks):
    store, writer = FakeStore(), SecurityWriter(marks)
    before = store.backup()
    write(writer, store, "op-1", {"a": 1})
    store.restore(before)  # an older copy of the database put back on the same disk
    with pytest.raises(MarkRefused) as info:
        marks.verify(GEN, store.seq, store.floors)
    assert info.value.cause == MarkRefused.SEQUENCE


def test_a_floor_below_the_mark_or_a_missing_account_is_refused(marks):
    store, writer = FakeStore(), SecurityWriter(marks)
    write(writer, store, "op-1", {"a": 2, "b": 1})
    for floors in ({"a": 1, "b": 1}, {"a": 2}):
        with pytest.raises(MarkRefused) as info:
            marks.verify(GEN, store.seq, floors)
        assert info.value.cause == MarkRefused.FLOOR


def test_another_generation_is_refused(marks):
    with pytest.raises(MarkRefused) as info:
        marks.verify("gen-2", 0, {})
    assert info.value.cause == MarkRefused.GENERATION


def test_a_floor_never_goes_down_or_disappears(marks):
    store, writer = FakeStore(), SecurityWriter(marks)
    write(writer, store, "op-1", {"a": 2})
    for floors in ({"a": 1}, {}):
        with pytest.raises(MarkRefused) as info:
            marks.begin("op-2", floors)
        assert info.value.cause == MarkRefused.LOWERED


def test_missing_or_unreadable_evidence_refuses(tmp_path):
    empty = MarkStore(tmp_path, "api")
    with pytest.raises(MarkRefused) as info:
        empty.verify(GEN, 0, {})
    assert info.value.cause == MarkRefused.MISSING
    empty.mark_path.write_text("{not json")
    with pytest.raises(MarkRefused) as info:
        empty.verify(GEN, 0, {})
    assert info.value.cause == MarkRefused.UNREADABLE
    empty.mark_path.write_text('{"v": 1, "generation": "g", "seq": -1, "floors": {}}')
    with pytest.raises(MarkRefused) as info:
        empty.verify("g", 0, {})
    assert info.value.cause == MarkRefused.UNREADABLE


def test_a_failed_commit_leaves_pending_and_breaks_the_writer(marks):
    store, writer = FakeStore(), SecurityWriter(marks)
    with pytest.raises(RuntimeError):
        with writer.write("op-1", {"a": 1}):
            raise RuntimeError("database write failed")
    assert marks.read_pending() is not None
    with pytest.raises(MarkRefused) as info:
        write(writer, store, "op-2", {"a": 1})
    assert info.value.cause == MarkRefused.BROKEN
    with pytest.raises(MarkRefused):
        marks.resolve(store.seq, store.op_id)


@pytest.mark.parametrize("failing_call", [1, 2, 3, 4])
def test_a_failed_sync_at_any_point_never_opens_a_changed_store(marks, monkeypatch, failing_call):
    """Fsync calls of one write: pending file, its folder, the mark file, its folder."""
    store, writer = FakeStore(), SecurityWriter(marks)
    real, calls = os.fsync, {"n": 0}

    def flaky(fd):
        calls["n"] += 1
        if calls["n"] == failing_call:
            raise OSError("sync failed")
        real(fd)

    monkeypatch.setattr(markmod.os, "fsync", flaky)
    with pytest.raises(OSError):
        write(writer, store, "op-1", {"a": 1})
    monkeypatch.setattr(markmod.os, "fsync", real)
    # Either the pending file is there (resolved only if the store holds the change) or the
    # write never began; a store that holds the change never passes without its mark.
    try:
        marks.resolve(store.seq, store.op_id)
        mark = marks.verify(GEN, store.seq, store.floors)
    except MarkRefused:
        return
    assert mark.seq == store.seq and mark.floors == store.floors


def test_two_writers_are_serialized(marks):
    store, writer = FakeStore(), SecurityWriter(marks)
    inside, overlap = [0], []

    def run(n):
        with writer.write(f"op-{n}", {"a": 1}) as pending:
            inside[0] += 1
            overlap.append(inside[0])
            time.sleep(0.01)
            store.commit(pending)
            inside[0] -= 1

    threads = [threading.Thread(target=run, args=(n,)) for n in (1, 2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert max(overlap) == 1
    assert marks.verify(GEN, store.seq, store.floors).seq == 2
