"""The dated list of the market's stock types, as Massive gave it to the running bot.

Massive's ticker table answers with today's state, so a type asked for later is not always the
type a day traded with, and a delisted or renamed ticker is gone from it. The lists read the table
once a New York day anyway (`massive_lists.MassiveScreeners.load`: the active tickers of
`[massive] stock_types`); `TypesLog` keeps what that read returned, so a later training row can
take the type known on its own day. No request is made for it, and nothing the bot decides reads
it.

One gzip JSON file per read under `[run] data_dir` / `[massive] security_types_dir`:
`<date>T<HHMMSS>.json.gz` (New York), with the day, the read's instant and one row per ticker
(`FIELDS`; null where Massive sent none). A read equal to the day's newest file is not written
again. A ticker that is in no row of a day was not an active ticker of those types at that read.
"""

from __future__ import annotations

import datetime
import gzip
import json
import os
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from tickr.calendar import NEW_YORK
from tickr.config import Config
from tickr.model.errors import ModelRefused

TYPES_ERROR = "security-types"  # the `on_error` name of a list that could not be written
# The table's keys kept per ticker: its type and exchange, and the ids that follow a company
# through a ticker change.
FIELDS = ("ticker", "type", "primary_exchange", "cik", "composite_figi", "share_class_figi")
SUFFIX = ".json.gz"


def folder(cfg: Config) -> Path:
    rel = Path(cfg.massive.security_types_dir)
    if not rel.parts or rel.is_absolute() or ".." in rel.parts:
        raise ModelRefused("security_types_dir_outside",
                           "[massive] security_types_dir must be relative")
    return cfg.root / cfg.run.data_dir / rel


def read(path: Path) -> dict[str, Any]:
    """One written list: `day`, `read_at` and `tickers` (rows of `FIELDS`)."""
    try:
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            body = json.load(handle)
    except (OSError, EOFError, ValueError) as exc:
        raise ModelRefused("security_types_unreadable", path.name) from exc
    if not isinstance(body, dict) or not isinstance(body.get("tickers"), list):
        raise ModelRefused("security_types_unreadable", path.name)
    return body


def write(cfg: Config, day: datetime.date, rows: Sequence[Mapping[str, Any]],
          at: datetime.datetime) -> Path | None:
    """Keep `rows`, read at `at` for the New York day `day`; None when the day's newest file
    holds the same rows. The file appears whole or not at all."""
    base = folder(cfg)
    tickers = sorted(({key: row.get(key) for key in FIELDS} for row in rows),
                     key=lambda row: str(row["ticker"]))
    kept = sorted(base.glob(f"{day.isoformat()}T*{SUFFIX}"))
    if kept and read(kept[-1])["tickers"] == tickers:
        return None
    base.mkdir(parents=True, exist_ok=True)
    target = base / f"{day.isoformat()}T{at.astimezone(NEW_YORK):%H%M%S}{SUFFIX}"
    part = target.with_name(target.name + ".part")
    body = {"day": day.isoformat(), "read_at": at.isoformat(), "tickers": tickers}
    with open(part, "wb") as raw:
        raw.write(gzip.compress(json.dumps(body, separators=(",", ":")).encode()))
        raw.flush()
        os.fsync(raw.fileno())
    os.replace(part, target)
    return target


class TypesLog:
    """What `MassiveScreeners.load` hands its rows to. A failure (a full disk, an unreadable
    earlier file) goes to `on_error` and is never raised: the day's lists do not depend on it."""

    def __init__(self, cfg: Config, *, now: Callable[[], datetime.datetime],
                 on_error: Callable[[str, Exception], None]) -> None:
        self.cfg = cfg
        self._now = now
        self._on_error = on_error

    def __call__(self, day: datetime.date, rows: Sequence[Mapping[str, Any]]) -> None:
        try:
            write(self.cfg, day, rows, self._now())
        except Exception as exc:  # noqa: BLE001 - the lists go on without it (class text)
            self._on_error(TYPES_ERROR, exc)
