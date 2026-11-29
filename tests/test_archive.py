"""The line readers of tickr/archive.py that the API's capture and decision readers use: one
line at a time, and a last line still being written is left for the next read."""

from __future__ import annotations

import gzip

from tickr.archive import complete_lines, lines_from, open_text


def test_lines_from_reads_on_from_an_offset_and_leaves_an_open_tail(tmp_path):
    path = tmp_path / "f.jsonl"
    path.write_bytes(b"one\ntwo\nthr")
    assert list(lines_from(path, 0, open_tail=True)) == [b"one\n", b"two\n"]
    assert list(lines_from(path, 4, open_tail=True)) == [b"two\n"]
    assert list(lines_from(path, 0, open_tail=False)) == [b"one\n", b"two\n", b"thr"]
    with path.open("ab") as handle:
        handle.write(b"ee\n")
    assert list(lines_from(path, 8, open_tail=True)) == [b"three\n"]


def test_complete_lines_of_a_plain_or_archived_file(tmp_path):
    plain = tmp_path / "p.jsonl"
    plain.write_text("a\nb\nc", "utf-8")
    with open_text(plain) as handle:
        assert list(complete_lines(handle, open_tail=True)) == ["a\n", "b\n"]
    with open_text(plain) as handle:
        assert list(complete_lines(handle, open_tail=False)) == ["a\n", "b\n", "c"]
    archived = tmp_path / "z.jsonl"
    with gzip.open(tmp_path / "z.jsonl.gz", "wt", encoding="utf-8") as handle:
        handle.write("x\ny\n")
    with open_text(archived) as handle:
        assert list(complete_lines(handle, open_tail=False)) == ["x\n", "y\n"]
