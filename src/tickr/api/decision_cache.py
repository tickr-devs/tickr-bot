"""Today's decision records for the API, parsed once and then read on from where the last read
stopped.

The apps poll GET /flow, /watching and /skipped every few seconds, and each answer needs the
day's decision records. `DecisionLog.records` parses the whole file every time; by the afternoon
of a day with a few dozen symbols that file holds tens of thousands of records, and the reparse
was most of the API's CPU. The bot only ever appends to today's file, so this cache keeps the
records parsed so far and the byte offset after the last complete line, and on each call parses
only the complete lines added since.

Only today's plain file is read on this way. It starts over from the top whenever the file is no
longer the one it read (another inode, or shorter than what was read, or a first line that is not
the one it read). The bot only appends to today's file. Reading never writes; the bot never waits
for it.

A day's records are not all kept: a busy day writes 200,000 or more, and holding every one parsed
grew the API by tens of megabytes an hour. Each line is parsed once and kept only when a route of
the day can read it (`day_records`):

- every observer record (GET /observers lists each observer decision and replays the observers'
  day; they are about a tenth of the file);
- of the active strategy's records, per symbol the first and the latest by record time
  (/symbols, /movers) and the latest by (bar start, record time) (/watching); every ENTER
  (/skipped, /flow's risk stage, /symbols' first taken entry); and the newest record with a
  measured quantity check (`contract.sized_quantity`, /watching's latest size). /flow's
  strategy stage needs only the symbols, which those keep. Every route answers from them exactly
  as from every record (ties go as a stable sort of the whole file would take them).

For the reads of one symbol (/decisions?symbol=, /explain) the byte offset of each of the
symbol's lines is kept, and its lines are read again from the file.

A past day's file (plain or archived) is parsed once and kept until another past day is asked
for or the file changes (another inode, size or modification time): picking a past day in Trades
asks for its flow, watching, symbols, movers, observers and skipped signals at once, and each
reparsed the whole file (tens of megabytes on a busy day, seconds each). The same records are kept
of it as of today, so the records no route reads are dropped as they are parsed. Only the last
past day asked for is kept. Requests for it that come while it is being parsed wait for that one
parse. A read of one symbol of a past day (/decisions?symbol=&date=) parses only that symbol's
lines (`DecisionLog.records`) and keeps nothing.
"""

from __future__ import annotations

import dataclasses
import json
import os
import threading
from array import array
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import cast

from tickr.api.contract import sized_quantity
from tickr.archive import existing, lines_from, open_text
from tickr.observers.log import DecisionLog, filter_keys
from tickr.research.errors import RecordFileError
from tickr.research.records import DecisionRecord, record_from_mapping
from tickr.strategy.base import Role, Verdict

BadLine = tuple[int, str, str]  # line number, text and cause of a malformed line
Kept = tuple[int, DecisionRecord]  # line number and record
OFFSETS = "q"  # array type code of the kept byte offsets: signed 64-bit
Values = dict[tuple[type, str], object]  # (type, text) -> the one kept value


def _shared(value: object, values: Values) -> object:
    """`value` built from values already kept, when equal ones were read before: a day's
    records repeat their strategy, version, symbol, rule names, operators, notes and
    thresholds, and one object per field of each record held today's records at about 3.4 KB
    each (80,000 on a busy day). A value is the same when its type and text are, so an equal
    Decimal written another way ("1.5", "1.50") stays its own and every record keeps exactly
    what was recorded. Dataclasses and tuples are rebuilt from their shared fields; anything
    else (an enum, a bool, an int, None) is kept as it is."""
    if isinstance(value, (str, Decimal, datetime)):
        return values.setdefault((type(value), str(value)), value)
    if isinstance(value, tuple):
        return tuple(_shared(item, values) for item in value)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return type(value)(**{f.name: _shared(getattr(value, f.name), values)
                              for f in dataclasses.fields(value) if f.init})
    return value


def _filtered(path: Path, records: tuple[DecisionRecord, ...] | list[DecisionRecord],
              bad: tuple[BadLine, ...] | list[BadLine], symbol: str | None,
              role: Role | None) -> tuple[DecisionRecord, ...]:
    """What `DecisionLog.records(symbol=, role=)` returns from these parsed lines: a malformed
    line refuses exactly the reads whose filter keys its text holds."""
    keys = filter_keys(symbol, role)
    for number, text, cause in bad:
        if all(key in text for key in keys):
            raise RecordFileError(str(path), number, cause)
    return tuple(r for r in records
                 if (symbol is None or r.symbol == symbol) and (role is None or r.role is role))


@dataclass(slots=True)
class _Symbol:
    """One symbol's kept active records (module text): first and latest by record time, latest
    by (bar start, record time)."""

    first: Kept
    latest: Kept
    latest_bar: Kept


def _order(record: DecisionRecord) -> tuple[datetime, datetime]:
    return record.bar_start, record.time  # as contract._oldest_first sorts


class _DayRecords:
    """What is kept of a day's records (module text): the observer records, and the active
    records the day routes read."""

    def __init__(self) -> None:
        self.observers: list[DecisionRecord] = []
        self.symbols: dict[str, _Symbol] = {}
        self.enters: list[Kept] = []
        self.quantity: Kept | None = None
        self._active: tuple[DecisionRecord, ...] | None = None  # built from the above

    def add(self, number: int, record: DecisionRecord, values: Values) -> None:
        """Keep the record of line `number` when a route reads it. Only the observer records are
        built from the shared `values`: all of them stay, and few of the active ones."""
        if record.role is not Role.ACTIVE:
            self.observers.append(cast(DecisionRecord, _shared(record, values)))
            return
        self._active = None
        kept = (number, record)
        found = self.symbols.get(record.symbol)
        if found is None:
            self.symbols[record.symbol] = _Symbol(kept, kept, kept)
        else:
            if record.time < found.first[1].time:
                found.first = kept
            if record.time >= found.latest[1].time:
                found.latest = kept
            if _order(record) >= _order(found.latest_bar[1]):
                found.latest_bar = kept
        if record.decision.verdict is Verdict.ENTER:
            self.enters.append(kept)
        if sized_quantity(record) is not None and (self.quantity is None
                                      or _order(record) >= _order(self.quantity[1])):
            self.quantity = kept

    def active(self) -> tuple[DecisionRecord, ...]:
        """The kept active records, each once, in file order."""
        if self._active is None:
            kept = dict(self.enters)
            for found in self.symbols.values():
                kept.update((found.first, found.latest, found.latest_bar))
            if self.quantity is not None:
                kept[self.quantity[0]] = self.quantity[1]
            self._active = tuple(kept[n] for n in sorted(kept))
        return self._active

    def of(self, role: Role) -> tuple[DecisionRecord, ...]:
        return tuple(self.observers) if role is Role.OBSERVER else self.active()


@dataclass(frozen=True)
class _PastDay:
    """A past day's file as parsed: which file (path, device, inode, size, modification time),
    what is kept of its records and its malformed lines."""

    file: tuple[str, int, int, int, int]
    records: _DayRecords
    bad: tuple[BadLine, ...]


class DecisionCache:
    def __init__(self, log: DecisionLog) -> None:
        self.log = log
        self._lock = threading.Lock()
        self._file: tuple[str, int, int] | None = None  # path, st_dev, st_ino of what was read
        self._offset = 0  # bytes of the file parsed so far: complete lines only
        self._lines = 0  # lines parsed so far, for the line number of a malformed record
        self._today = _DayRecords()
        self._offsets: dict[str, array[int]] = {}  # today's lines' byte offsets, by symbol
        self._bad: list[BadLine] = []
        self._values: Values = {}  # today's file's kept values (`_shared`)
        self._head = b""  # the file's first line as read; a different one means another file
        self._past_lock = threading.Lock()  # one parse of a past day at a time; today never waits
        self._past: _PastDay | None = None

    def records(self, day: date, today: date, *, symbol: str | None = None,
                role: Role | None = None) -> tuple[DecisionRecord, ...]:
        """What `DecisionLog.records(day, symbol=, role=)` returns. Today's plain file is read
        on incrementally, and a read of one symbol rereads only that symbol's lines. Any other
        read goes to DecisionLog: one symbol of a past day, whose other lines it skips unparsed,
        or a whole parse (no route asks for it: the day routes read `day_records`). A malformed
        line refuses exactly the reads DecisionLog.records refuses for it: those whose filter
        keys the line's text holds. Raises RecordFileError (malformed line) or OSError like
        DecisionLog.records."""
        path = self.log.path(day)
        if day == today and symbol is not None:
            with self._lock:
                try:
                    found = self._symbol_lines(str(path), symbol)
                except FileNotFoundError:  # no file yet, or archived meanwhile
                    found = None
                if found is not None:
                    return _filtered(path, found, self._bad, symbol, role)
        return self.log.records(day, symbol=symbol, role=role)

    def day_records(self, day: date, today: date, role: Role) -> tuple[DecisionRecord, ...]:
        """The records of `role` the day routes (/flow, /symbols, /movers, /watching, /skipped,
        /observers) read for `day`, as kept (module text), in file order. Raises like
        `records`."""
        path = self.log.path(day)
        if day != today:
            found = existing(path)
            if found is None:
                return ()
            with self._past_lock:
                past = self._past_day(path, found)
                return _filtered(path, past.records.of(role), past.bad, None, role)
        with self._lock:
            try:
                self._read_on(str(path))
            except FileNotFoundError:  # no file yet, or archived meanwhile
                pass
            else:
                return _filtered(path, self._today.of(role), self._bad, None, role)
        return self.log.records(day, role=role)

    def release_past(self) -> None:
        """Drop the kept past day's records (today's are kept): see `CapturedBarsDays`."""
        with self._past_lock:
            self._past = None

    def _past_day(self, path: Path, found: Path) -> _PastDay:
        """The parsed past day file `found` (the plain or archived file of `path`), parsed now
        unless it is the one kept. Parses as `DecisionLog.records` reads: a line without its
        newline and blank lines are not read."""
        stat = found.stat()
        file = (str(found), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
        if self._past is not None and self._past.file == file:
            return self._past
        bad: list[BadLine] = []
        values: Values = {}
        kept = _DayRecords()
        with open_text(path) as handle:
            for number, text in enumerate(handle, start=1):
                if not text.endswith("\n") or not text.strip():
                    continue
                try:
                    kept.add(number, record_from_mapping(json.loads(text)), values)
                except ValueError as exc:  # JSONDecodeError is a ValueError
                    bad.append((number, text, str(exc)))
        self._past = _PastDay(file, kept, tuple(bad))
        return self._past

    def _symbol_lines(self, path: str, symbol: str) -> list[DecisionRecord]:
        """Today's records of `symbol` in file order: the file read on, then the symbol's kept
        offsets read again (the file is the one just read on, and it only grows)."""
        self._read_on(path)
        offsets = self._offsets.get(symbol)
        if not offsets:
            return []
        found = []
        with open(path, "rb") as handle:
            for offset in offsets:
                handle.seek(offset)
                raw = handle.readline()
                try:
                    found.append(record_from_mapping(json.loads(raw.decode("utf-8"))))
                except ValueError as exc:  # changed under the offsets: refuse, never guess
                    raise RecordFileError(path, 0, f"line at byte {offset} unreadable: "
                                          f"{type(exc).__name__}") from exc
        return found

    def _read_on(self, path: str) -> None:
        with open(path, "rb") as handle:
            stat = os.fstat(handle.fileno())
            file = (path, stat.st_dev, stat.st_ino)
            head = handle.read(len(self._head)) if self._head else b""
        if (file != self._file or stat.st_size < self._offset
                or head != self._head):  # a recreated file can reuse the inode
            self._file, self._offset, self._lines, self._head = file, 0, 0, b""
            self._today, self._offsets, self._bad, self._values = _DayRecords(), {}, [], {}
        # One complete line at a time (a last line still being written is not read yet), never
        # the whole file at once: the first read of a busy day is tens of megabytes. Each line
        # is kept as soon as it is parsed, with the offset after it: a read that fails part way
        # keeps the lines before the failure and reads on from there, never one line twice.
        for raw in lines_from(Path(path), self._offset, open_tail=True):
            if not self._head:
                self._head = raw  # the first line, to know the file again
            start = self._offset
            number = self._lines + 1
            line = raw[:-1]
            text = line.decode("utf-8", errors="replace")
            if text.strip():  # str.strip, as DecisionLog.records
                try:
                    record = record_from_mapping(json.loads(line.decode("utf-8")))
                except ValueError as exc:  # JSONDecodeError, UnicodeDecodeError: ValueErrors
                    self._bad.append((number, text, str(exc)))
                else:
                    self._offsets.setdefault(record.symbol, array(OFFSETS)).append(start)
                    self._today.add(number, record, self._values)
            self._offset += len(raw)
            self._lines = number
