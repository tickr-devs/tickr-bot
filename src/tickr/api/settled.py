"""Answers of a settled (past) day, kept so picking a past day in the apps shows it at once.

A past day's GET /flow, /watching, /symbols, /movers, /observers and /skipped (`ROUTES`) are
built from files the bot no longer writes: the day's decision file (tens of MB on a busy day),
its capture folder (bars, screener and discovery passes, hundreds of MB) and the trades the
database holds for it. The API's readers keep only the last past day parsed, so every pick of
another day, and the first after a restart, cost 10-15 s (measured 2026-11-22); so a past day's
answers are built once and kept:

- The key of a day (`DayKey`) has two parts. `inputs` is a SHA-256 over the records its answers
  are built from: the size and modification time of every file in the day's decision and capture
  folders, the content of the replay settings, of the session calendar and of the shown
  strategies' files (these come with the release, and every image build gives them new
  modification times), and the day's trades as the database lists them for GET /flow
  (`History.entries`, a query of a few ms). `release` is a SHA-256 over what builds them: the
  code (`code_key`: every .py file of the running package, read once at start) and the config
  file's digest. A key is taken before
  building, so an input that changes meanwhile is caught by the next request.
- Another `inputs` (a late write, an archived (.gz) file) never serves the kept answers: they
  are built again first. Another `release` alone still serves them (`older`), so a release does
  not make every past day slow to open: the same records were already read once, and the
  answers are built again under the new release ahead of a pick (api/warm.py), which replaces
  them. An answer whose JSON schema changed with the release is not served (`ANSWER_FORMATS` is
  part of its file name), so an app never reads a shape the running API does not send.
- Only days before today's New York date are kept; today is always built live.
- An answer is kept only when nothing transient decided it (an unreadable file, a calendar that
  could not be read): one built from a failure is answered once and never kept, and a refused
  read (a 503) is never kept at all.
- Answers are kept as their encoded JSON body, in memory for the `[api] settled_memory_days` most
  recently used days, and gzipped on disk under `[api] settled_cache_dir` (one folder per day, one
  file per route named by the key) for the `[api] settled_disk_days` newest days, so a restart
  does not make the first pick slow again. Files are written whole (a temporary file, then
  a rename); older day folders are deleted when another day is written, never the one being
  written: a day older than those kept is still answered, and stays until the next build.
- One past day is built at a time, whichever day (one lock, `build_lock`, shared with
  `DayBarsIndex`): the apps read the six routes of a pick at once, and the first request builds
  all six from one read of the day's records while the others wait for it, instead of six
  requests parsing the same files at once; a request for another past day, or the warm
  (api/warm.py), waits too, so the API never holds two past days' parsed files at once (on the
  1.9 GB bot server, past days built side by side ran the API out of memory).

`DayBarsIndex` does the same for the bars GET /days/<date> and /bars read: a past day's captured
bars by symbol, indexed once per bars file and release, an older release's index serving until
then. The API builds the days it keeps ahead of the first pick
(`ApiServer.warm_past_day`, api/warm.py). Display only: nothing here is read by the bot.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import shutil
import threading
import zlib
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import NamedTuple, TypeVar

from tickr.api.contract import SCHEMA_TYPES, BarV1, json_schema
from tickr.version import CODE_ROOT

# The routes whose past-day answers are kept, by their path.
ROUTES = ("/flow", "/watching", "/symbols", "/movers", "/observers", "/skipped")
BODY_SUFFIX = ".json.gz"
TEMPORARY_SUFFIX = ".tmp"
KEY_SEPARATOR = "-"  # <route>-<inputs>-<release>.json.gz
TRIED = "tried"  # tried-<inputs>-<release>: a build under that key kept less than the whole day
# <day>/day-bars-<bars file>-<release>/: the day's bars by symbol (`DayBarsIndex`)
BARS_FOLDER = "day-bars"
SYMBOLS_FILE = f"symbols{BODY_SUFFIX}"  # in a bars folder: the symbols with bars, written last
PACKAGE = CODE_ROOT / "src" / "tickr"  # the running code, hashed once into `code_key`

_Stamp = tuple[str, int, int]  # file name, size in bytes, modification time in ns


_Content = tuple[str, str]  # file name, SHA-256 of what it holds


class DayKey(NamedTuple):
    """What a past day's answers are kept under."""

    inputs: str  # the day's records: another value never serves the kept answers
    release: str  # the code and config that build from them: another value still serves


def code_key(package: Path = PACKAGE) -> str:
    """SHA-256 of every .py file under `package` (relative path and content): the code part of
    `DayKey.release` and of a bars index's name, so what another version of the code built is
    known as such and built again (`older` serves it until then)."""
    digest = hashlib.sha256()
    for path in sorted(package.rglob("*.py")):
        digest.update(path.relative_to(package).as_posix().encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def folder_stamps(folder: Path) -> tuple[_Stamp, ...]:
    """(name, size, mtime ns) of every file directly in `folder`; empty when it does not exist.
    OSError when it cannot be listed."""
    if not folder.is_dir():
        return ()
    found = []
    for entry in sorted(os.scandir(folder), key=lambda e: e.name):
        if entry.is_file():
            stat = entry.stat()
            found.append((entry.name, stat.st_size, stat.st_mtime_ns))
    return tuple(found)


def file_stamp(path: Path) -> _Stamp | None:
    """(name, size, mtime ns) of `path`, None when it does not exist."""
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return (path.name, stat.st_size, stat.st_mtime_ns)


def folder_contents(folder: Path) -> tuple[_Content, ...]:
    """(name, SHA-256) of every file directly in `folder`, for small files that come with the
    release; empty when it does not exist. OSError when one cannot be read."""
    if not folder.is_dir():
        return ()
    return tuple((path.name, hashlib.sha256(path.read_bytes()).hexdigest())
                 for path in sorted(folder.iterdir()) if path.is_file())


def file_content(path: Path) -> _Content | None:
    """(name, SHA-256) of `path`, None when it does not exist."""
    try:
        return (path.name, hashlib.sha256(path.read_bytes()).hexdigest())
    except FileNotFoundError:
        return None


def day_key(parts: Iterable[object]) -> str:
    """The key of one day: SHA-256 over the text of its input parts (stamps, digests, rows)."""
    digest = hashlib.sha256()
    for part in parts:
        digest.update(repr(part).encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def route_name(route: str) -> str:
    return route.strip("/")


def _answer_format(route: str) -> str:
    """SHA-256 of the JSON schema of `route`'s answer (every version of it the contract has)."""
    found = {name: json_schema(cls) for name, cls in SCHEMA_TYPES.items()
             if name.startswith(f"{route_name(route)}-v")}
    if not found:
        raise ValueError(f"{route} has no schema in the contract")
    return hashlib.sha256(json.dumps(found, sort_keys=True).encode("utf-8")).hexdigest()


ANSWER_FORMATS = {route: _answer_format(route) for route in ROUTES}
# How this module writes and reads a bars index: another version of the file, another format.
INDEX_FORMAT = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


class SettledAnswers:
    """Encoded answers of past days by (day, route) under one key per day. Thread safe."""

    def __init__(self, folder: Path, memory_days: int, disk_days: int,
                 build_lock: threading.RLock | None = None) -> None:
        self.folder = folder  # <data_dir>/<settled_cache_dir>/<environment>
        self.memory_days = memory_days
        self.disk_days = disk_days
        self._lock = threading.Lock()
        # day -> {route: (its file's name, body)}, most recently used last.
        self._memory: OrderedDict[date, dict[str, tuple[str, bytes]]] = OrderedDict()
        # One past day built at a time, of any day; re-entrant, so a build that indexes the
        # day's bars (`DayBarsIndex`, given the same lock) does not wait for itself.
        self.build_lock = build_lock or threading.RLock()

    def get(self, day: date, key: DayKey, route: str) -> bytes | None:
        """The kept body of `route` on `day` under `key`, from memory or disk; None otherwise."""
        return self._load(day, route, self._file(day, key, route))

    def older(self, day: date, key: DayKey, route: str) -> bytes | None:
        """The body another release built for `route` from the same records (`key.inputs`), in
        the present answer format; None otherwise."""
        pattern = self._file(day, key._replace(release="*"), route)
        for path in pattern.parent.glob(pattern.name):
            body = self._load(day, route, path)
            if body is not None:
                return body
        return None

    def _load(self, day: date, route: str, path: Path) -> bytes | None:
        with self._lock:
            held = self._memory.get(day, {}).get(route)
            if held is not None and held[0] == path.name:
                self._memory.move_to_end(day)
                return held[1]
        try:
            body = _read_whole(path)
        except FileNotFoundError:
            return None
        except DamagedFile:
            path.unlink(missing_ok=True)  # no longer counts as kept: built again
            return None
        self._remember(day, {route: (path.name, body)})
        return body

    def kept(self, day: date, key: DayKey) -> bool:
        """Whether every route of `day` is kept on disk under `key`; nothing is read."""
        return all(self._file(day, key, route).is_file() for route in ROUTES)

    def tried(self, day: date, key: DayKey) -> bool:
        """Whether `day` was built ahead under `key` and could not be kept whole."""
        return self._tried(day, key).is_file()

    def mark_tried(self, day: date, key: DayKey) -> None:
        """Note that building `day` under `key` keeps less than the whole day. OSError when the
        disk cannot be written."""
        mark = self._tried(day, key)
        mark.parent.mkdir(parents=True, exist_ok=True)
        for other in mark.parent.glob(f"{TRIED}{KEY_SEPARATOR}*"):
            other.unlink(missing_ok=True)
        mark.touch()

    def _tried(self, day: date, key: DayKey) -> Path:
        return self.folder / day.isoformat() / KEY_SEPARATOR.join((TRIED, *key))

    def put(self, day: date, key: DayKey, bodies: Mapping[str, bytes]) -> None:
        """Keep `bodies` (route -> body) of `day` under `key`, in memory and on disk. OSError
        (a disk that cannot be written) is raised after memory took them."""
        if not bodies:
            return
        self._remember(day, {route: (self._file(day, key, route).name, body)
                             for route, body in bodies.items()})
        folder = self.folder / day.isoformat()
        folder.mkdir(parents=True, exist_ok=True)
        for route, body in bodies.items():
            target = self._file(day, key, route)
            _write_whole(target, body)
            prefix = route_name(route) + KEY_SEPARATOR
            for other in folder.iterdir():  # the route's answers under another key
                if other.name.startswith(prefix) and other != target:
                    other.unlink(missing_ok=True)
        self._trim_disk(day)

    def _file(self, day: date, key: DayKey, route: str) -> Path:
        records = day_key((key.inputs, ANSWER_FORMATS[route]))
        name = KEY_SEPARATOR.join((route_name(route), records, key.release)) + BODY_SUFFIX
        return self.folder / day.isoformat() / name

    def _remember(self, day: date, bodies: dict[str, tuple[str, bytes]]) -> None:
        with self._lock:
            self._memory.setdefault(day, {}).update(bodies)
            self._memory.move_to_end(day)
            while len(self._memory) > self.memory_days:
                self._memory.popitem(last=False)

    def _trim_disk(self, written: date) -> None:
        """Delete day folders beyond the `disk_days` newest ones, except the day just written."""
        for day in self.days()[self.disk_days:]:
            if day == written:  # its reader has not read it yet
                continue
            shutil.rmtree(self.folder / day.isoformat(), ignore_errors=True)

    def days(self) -> list[date]:
        """The days with a folder on disk, newest first. OSError when it cannot be listed."""
        found = []
        for entry in self.folder.iterdir() if self.folder.is_dir() else ():
            try:
                day = date.fromisoformat(entry.name)
            except ValueError:
                continue
            if entry.name == day.isoformat():  # anything else is not a day folder of ours
                found.append(day)
        return sorted(found, reverse=True)


BuildBars = Callable[[], Mapping[str, Sequence[BarV1]]]  # every symbol's bars on the day
BuildElsewhere = Callable[[date], None]  # builds a past day's answers and index in a child
_Read = TypeVar("_Read")


class PastDayBuildFailed(Exception):
    """The child process that builds a past day (`python -m tickr.api build-day`) failed, was
    killed or did not end in time, or kept nothing for what was asked; the message names the
    exit code, the signal or the timeout only."""


class DayBarsIndex:
    """A past day's captured bars that start on that day, by symbol, on disk: GET /days/<date>
    needs only which symbols have bars and the bars of the day's traded symbols, but the captured
    bars file holds every bar of every symbol received that day (hundreds of MB, 5-10 s to
    parse). Built once per bars file from one parse (`build`) into `<day>/day-bars-<key>/`, one
    gzipped file per symbol plus `SYMBOLS_FILE`, written last, so a half-written index is never
    read. Its name covers the bars file (name, size, modification time) with `INDEX_FORMAT`, and
    the code: an index another code built from the same bars file is read until `refresh` builds
    it again (the warm of the day does). An index with a damaged file is built once more. Kept
    and deleted with the day's folder (`SettledAnswers`). Thread safe."""

    def __init__(self, folder: Path, code: str, build_lock: threading.RLock | None = None) -> None:
        self.folder = folder  # the same folder as SettledAnswers'
        self.code = code
        self.build_lock = build_lock or threading.RLock()  # SettledAnswers.build_lock
        # Set by the serving API: a missing index is built by a child process, never parsed
        # in this one (`ApiServer.build_past_day_in_child`). None: built here with `build`.
        self.elsewhere: BuildElsewhere | None = None

    def symbols(self, day: date, bars_file: Path, build: BuildBars) -> tuple[str, ...]:
        """The symbols with bars on `day`, sorted. Raises what `build` and the disk raise."""
        return tuple(json.loads(self._read(day, bars_file, build,
                                           lambda index: _read_whole(index / SYMBOLS_FILE))))

    def bars(self, day: date, bars_file: Path, build: BuildBars, symbol: str) -> list[BarV1]:
        """`symbol`'s bars on `day`, oldest first; empty when it has none."""
        def read(index: Path) -> bytes | None:
            try:
                return _read_whole(index / _symbol_file(symbol))
            except FileNotFoundError:
                if not (index / SYMBOLS_FILE).is_file():  # deleted by a newer build meanwhile
                    raise
                return None

        body = self._read(day, bars_file, build, read)
        if body is None:
            return []
        return [BarV1(datetime.fromisoformat(start), *(Decimal(v) for v in values))
                for start, *values in json.loads(body)]

    def refresh(self, day: date, bars_file: Path, build: BuildBars) -> None:
        """Index `day`'s bars with the present code, unless that is done."""
        self._index(day, bars_file, build, older=False)

    def _read(self, day: date, bars_file: Path, build: BuildBars,
              read: Callable[[Path], _Read]) -> _Read:
        """`read` of the day's index, built once more when a file of it is damaged. Only
        `SYMBOLS_FILE` is deleted for that: the build then replaces every other file whole, so a
        request reading meanwhile never takes a missing symbol file for a symbol without bars."""
        try:
            return read(self._index(day, bars_file, build))
        except (DamagedFile, FileNotFoundError):  # or its `SYMBOLS_FILE` was just deleted here
            with self.build_lock:
                index = self._index(day, bars_file, build)
                try:
                    return read(index)  # built again while this request waited
                except DamagedFile:
                    (index / SYMBOLS_FILE).unlink(missing_ok=True)
                return read(self._index(day, bars_file, build))

    def kept(self, day: date, bars_file: Path) -> bool:
        """Whether the present code indexed `day`'s bars in `bars_file`; nothing is read."""
        return (self._path(day, bars_file) / SYMBOLS_FILE).is_file()

    def _path(self, day: date, bars_file: Path) -> Path:
        records = day_key((INDEX_FORMAT, file_stamp(bars_file)))
        return self.folder / day.isoformat() / KEY_SEPARATOR.join(
            (BARS_FOLDER, records, self.code))

    def _older(self, index: Path) -> Path | None:
        """An index of the same bars file and format as `index`, built by another code."""
        records, _ = index.name.rsplit(KEY_SEPARATOR, 1)
        return next((done.parent for done in
                     index.parent.glob(f"{records}{KEY_SEPARATOR}*/{SYMBOLS_FILE}")), None)

    def _index(self, day: date, bars_file: Path, build: BuildBars, older: bool = True) -> Path:
        index = self._path(day, bars_file)
        if (index / SYMBOLS_FILE).is_file():
            return index
        found = self._older(index) if older else None
        if found is not None:
            return found
        with self.build_lock:
            if (index / SYMBOLS_FILE).is_file():  # built while this request waited
                return index
            if self.elsewhere is not None:
                self.elsewhere(day)
                if not (index / SYMBOLS_FILE).is_file():
                    raise PastDayBuildFailed(f"the past-day build kept no bars index for "
                                             f"{day.isoformat()}")
                return index
            by_symbol = build()
            index.mkdir(parents=True, exist_ok=True)
            for symbol, bars in by_symbol.items():
                rows = [[b.start.isoformat(), str(b.open), str(b.high), str(b.low), str(b.close),
                         str(b.volume)] for b in bars]
                _write_whole(index / _symbol_file(symbol), json.dumps(rows).encode("utf-8"))
            _write_whole(index / SYMBOLS_FILE, json.dumps(sorted(by_symbol)).encode("utf-8"))
            for other in index.parent.glob(f"{BARS_FOLDER}{KEY_SEPARATOR}*"):
                if other != index:  # another bars file or code: never read again
                    # First its `SYMBOLS_FILE`, so a reader of it knows it is going (`bars`).
                    (other / SYMBOLS_FILE).unlink(missing_ok=True)
                    shutil.rmtree(other, ignore_errors=True)
        return index


class DamagedFile(OSError):
    """A kept file that does not decompress (the disk lost part of it)."""


def _symbol_file(symbol: str) -> str:
    """A symbol's file name in a bars index: its UTF-8 bytes in hex, so no ticker can name a
    path or clash with `SYMBOLS_FILE`."""
    return f"{symbol.encode('utf-8').hex()}{BODY_SUFFIX}"


def _write_whole(target: Path, body: bytes) -> None:
    """Write `body` gzipped (the fastest level) to a temporary file next to `target`, then
    rename it over `target`."""
    temporary = target.with_name(target.name + TEMPORARY_SUFFIX)
    temporary.write_bytes(gzip.compress(body, compresslevel=1))
    os.replace(temporary, target)


def _read_whole(path: Path) -> bytes:
    """The body `_write_whole` wrote to `path`. OSError when it is missing or unreadable,
    `DamagedFile` when it does not decompress."""
    body = path.read_bytes()
    try:
        return gzip.decompress(body)
    except (EOFError, zlib.error, gzip.BadGzipFile) as exc:
        raise DamagedFile(type(exc).__name__) from exc
