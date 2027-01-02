"""Kept results: a set of rules is calculated once for a day and read from then on.

`<folder>/<key>/<YYYY-MM-DD>.json.gz`, one `DayResult` each. The key is a digest of everything
besides the day that decides the result: the rules, the lengths of the indicators and the version
of the engine. The file names the size and time of the day file it was made from, so a day
imported again is calculated again. How far a run has come is how many of its days have a file.

The folder is a cache: what is missing, damaged or made from another day file is calculated again.
"""

from __future__ import annotations

import errno
import gzip
import hashlib
import json
import os
import re
import shutil
import zlib
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import asdict
from datetime import date
from pathlib import Path

from tickr.backtest.errors import BacktestRefused
from tickr.backtest.rules.book import RuleBook, Rules, rules_as_mapping
from tickr.backtest.rules.days import day_path, read_day, refuse_sealed_day
from tickr.backtest.rules.engine import ENGINE, DayResult, NotBought, Trade, run_day
from tickr.backtest.rules.files import write_whole

# Only folders named like a key are ever deleted, whatever the folder is set to.
KEY = re.compile(r"[0-9a-f]{32}")
BYTES_PER_MB = 1024 * 1024


def rules_key(rules: Rules, book: RuleBook) -> str:
    text = json.dumps({"engine": ENGINE, "lines": asdict(book.lines),
                       "rules": rules_as_mapping(rules, book)}, sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:32]


def _source(days: Path, day: date) -> list[int]:
    try:
        stat = day_path(days, day).stat()
    except OSError as exc:
        raise BacktestRefused("day_missing", day.isoformat()) from exc
    return [stat.st_size, stat.st_mtime_ns]


def _size(folder: Path) -> int:
    size = 0
    for file in folder.iterdir():
        with suppress(FileNotFoundError):
            size += file.stat().st_size
    return size


def _changed_meanwhile(_call: object, _path: str, error: BaseException) -> None:
    """Lets `rmtree` go on when another process deleted an entry or wrote a new one; a folder that
    cannot be deleted is a fault to see."""
    if not (isinstance(error, FileNotFoundError)
            or isinstance(error, OSError) and error.errno == errno.ENOTEMPTY):
        raise error


class ResultStore:
    def __init__(self, folder: Path, limit_mb: int) -> None:
        self.folder = folder
        self.limit = limit_mb * BYTES_PER_MB

    def path(self, key: str, day: date) -> Path:
        return self.folder / key / f"{day.isoformat()}.json.gz"

    def read(self, days: Path, key: str, day: date) -> DayResult | None:
        """None when it has to be calculated. A sealed day is refused, kept or not."""
        refuse_sealed_day(day)
        try:
            raw = json.loads(gzip.decompress(self.path(key, day).read_bytes()))
            if raw["source"] != _source(days, day):
                return None
            found = raw["result"]
            return DayResult(
                found["day"],
                tuple(Trade(**{**t, "stops": [(m, p) for m, p in t["stops"]]})
                      for t in found["trades"]),
                tuple(NotBought(n["symbol"], n["cause"], n["minute"], tuple(n["failed"]))
                      for n in found["not_bought"]),
                found["net_usd"])
        except (OSError, EOFError, zlib.error, ValueError, KeyError, TypeError):
            return None

    def write(self, key: str, day: date, source: list[int], result: DayResult) -> None:
        refuse_sealed_day(day)
        text = json.dumps({"source": source, "result": asdict(result)}, separators=(",", ":"))
        write_whole(self.path(key, day), gzip.compress(text.encode(), mtime=0))

    def touch(self, key: str) -> None:
        """Marks the key as used now, for `trim`."""
        folder = self.folder / key
        folder.mkdir(parents=True, exist_ok=True)
        os.utime(folder)

    def trim(self, keep: str) -> None:
        """Deletes the keys used longest ago until the rest fits; `keep` stays. Another process may
        write and trim the same folder meanwhile: what disappears under this one is gone."""
        found = []
        for folder in self.folder.iterdir():
            if folder.is_dir() and not folder.is_symlink() and KEY.fullmatch(folder.name):
                with suppress(FileNotFoundError):
                    found.append((folder.stat().st_mtime_ns, _size(folder), folder))
        total = sum(size for _, size, _ in found)
        for _, size, folder in sorted(found, key=lambda x: x[0]):
            if total <= self.limit:
                return
            if folder.name != keep:
                shutil.rmtree(folder, onexc=_changed_meanwhile)
                left = 0
                with suppress(FileNotFoundError):
                    left = _size(folder)
                total -= size - left


def backtest(days: Path, store: ResultStore, rules: Rules, book: RuleBook,
             wanted: Iterable[date]) -> int:
    """Calculates the days that have no result yet; returns how many it did. The folder is trimmed
    after a refused day too: the days before it have left their results."""
    key, done = rules_key(rules, book), 0
    try:
        for day in wanted:
            if store.read(days, key, day) is None:
                # Before the read: a file replaced meanwhile makes this result stale, not wrong.
                source = _source(days, day)
                header, stocks = read_day(days, day)
                store.write(key, day, source, run_day(header, stocks, rules, book.lines))
                done += 1
    finally:
        store.touch(key)
        store.trim(key)
    return done
