"""What a running bot tells the credentials worker about the key it runs (docs/broker-keys.md): one
small file per environment, `<environment>.json`, in a folder in the server's memory that only
the bot and the worker mount. The worker ends a key change on it, so it is written by the
process that holds the key and reads the account, and never by the API. It holds no key and no
account id.

`flat` answers for one change only: `issued` is the number of that change (`broker/keystate.py`),
and the broker was read after the bot saw it, when entries were closed already. A report made for
an earlier change says nothing about this one.
"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path

FORMAT = "tickr-broker-key-report-v1"
FILE_MODE = 0o644  # the worker reads it under its own account; nothing in it is secret
MAX_BYTES = 1024  # a report is far smaller; more is not one


@dataclass(frozen=True)
class KeyReport:
    environment: str
    generation: int  # the key this process was started with; 0 = none from the site
    account_read: bool  # the traded account was in the key's list at the latest read
    issued: int  # the change `flat` answers for
    flat: bool  # no position, no working order and no order with an unknown outcome
    written_at: datetime


def path(folder: Path, environment: str) -> Path:
    return folder / f"{environment}.json"


def write(folder: Path, report: KeyReport) -> None:
    """Whole or not at all. Raises OSError."""
    target = path(folder, report.environment)
    temp = folder / f".{uuid.uuid4().hex}.tmp"
    document = {"format": FORMAT, **asdict(report), "written_at": report.written_at.isoformat()}
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
        with os.fdopen(fd, "w", encoding="ascii") as out:
            os.fchmod(out.fileno(), FILE_MODE)  # whatever the umask
            json.dump(document, out)
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)


def read(folder: Path, environment: str, now: datetime, max_age: timedelta) -> KeyReport | None:
    """The report of a bot that runs now; None for no report, an old one, one from the future or
    anything that is not one. The caller then goes on waiting: silence never ends a change."""
    report = last(folder, environment)
    return report if report and timedelta(0) <= now - report.written_at <= max_age else None


def last(folder: Path, environment: str) -> KeyReport | None:
    """The latest report, whatever its time; None for no report or anything that is not one."""
    try:
        with open(path(folder, environment), "rb") as source:
            raw = source.read(MAX_BYTES + 1)
        found = json.loads(raw) if len(raw) <= MAX_BYTES else None
        if not isinstance(found, dict) or found.pop("format", None) != FORMAT:
            return None
        report = KeyReport(**{**found, "written_at": datetime.fromisoformat(found["written_at"])})
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return None
    sound = (report.environment == environment and report.written_at.utcoffset() is not None
             and type(report.generation) is int and type(report.issued) is int
             and type(report.account_read) is bool and type(report.flat) is bool)
    return report if sound else None
