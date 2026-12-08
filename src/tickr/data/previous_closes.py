"""The model's previous closes for a trading day, computed from Massive's minute-bar day files
the evening before and kept in one file, so the bot's lists (`tickr.data.massive_lists`)
measure change from the same price as the model's features without building the model's
whole 20-day state at start-up.

The rule is the model's (`features.history`, the pinned `wm.day` `lastc`): walking the
`TABLE_DEFAULTS["NDAYS"]` (20) trading sessions before the day, oldest first, each session's
splits are applied to the closes carried so far on its execution date, then every ticker with a
bar that session takes the close of its last regular-session minute bar (09:30-16:00, minutes
330-719 from 04:00), else the close of its last bar of the session. A ticker without a bar in
the 20 sessions has no previous close. The day's own splits are NOT in the file: they are read
and applied when the bot loads it (`MassiveScreeners.load`), so a split executing that morning
is never missed.

`write(cfg, calendar, day)` reads the day files one at a time (`model.massive.History.fetch`,
the same files the training reads; at most one in memory) and writes
`<data_dir>/[massive] previous_closes_file` atomically. `read(cfg, day)` returns the closes for
`day` or refuses by name: `previous_closes_missing` (no file), `previous_closes_stale` (a file
for another day), `previous_closes_unreadable`.
"""

from __future__ import annotations

import datetime
import json
import math
import os
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from tickr.calendar import SessionCalendar
from tickr.config import Config
from tickr.model import features, massive
from tickr.model.errors import ModelRefused

# Minutes from 04:00 New York of the regular session the model takes its close from (the pinned
# table code's C[:, 330:720]: 09:30 up to, not including, 16:00).
REGULAR_MINUTES = (330, 720)
FORMAT = 1  # version of the file's layout


class PreviousClosesRefused(ModelRefused):
    """The previous closes cannot be given: `cause` names why."""


def carry(days: Iterable[tuple[str, Any]],
          splits: Mapping[str, Iterable[tuple[str, float]]]) -> dict[str, float]:
    """The carried closes after `days` (day, raw bar frame), oldest first, by the model's rule
    (module text); a day's splits are applied before that day's bars."""
    state = features.DayState()
    for day, rows in days:
        features.apply_splits(state, splits.get(day, ()))
        state.prev.update(last_closes(features.bars_frame(rows, day)))
    return state.prev


def last_closes(frame: Any) -> dict[str, float]:
    """Per ticker of one checked day frame (`features.bars_frame`, with `m`): the close of its
    last regular-session minute bar, else of its last bar."""
    ordered = frame.sort_values(["ticker", "m"], kind="stable")
    last = ordered.groupby("ticker", sort=False).close.last()
    lo, hi = REGULAR_MINUTES
    regular = ordered[(ordered.m >= lo) & (ordered.m < hi)]
    last.update(regular.groupby("ticker", sort=False).close.last())
    return {str(t): float(c) for t, c in last.items()}


def path(cfg: Config) -> Path:
    rel = Path(cfg.massive.previous_closes_file)
    if not rel.parts or rel.is_absolute() or ".." in rel.parts:
        raise PreviousClosesRefused("previous_closes_path", "[massive] previous_closes_file")
    return cfg.root / cfg.run.data_dir / rel


def write(cfg: Config, calendar: SessionCalendar, day: datetime.date,
          history: massive.History | None = None,
          reference: massive.Reference | None = None) -> Path:
    """Compute the closes for `day` from the 20 sessions before it and write the file."""
    w_days = features.TABLE_DEFAULTS["NDAYS"]
    sessions = massive.previous_sessions(calendar, day, w_days,
                                         cfg.massive.calendar_lookback_days)
    history = history or massive.History(cfg)
    reference = reference or massive.Reference(cfg)
    splits = reference.splits(sessions[0], sessions[-1])
    closes = carry(((session, massive.read_day_file(history.fetch(session).read_bytes(),
                                                     session))
                     for session in sessions), splits)  # one day file in memory at a time
    keep = {history.path(s).name for s in sessions}
    for stale in history.folder.glob("*.csv.gz"):  # as History.window keeps its folder
        if stale.name not in keep:
            stale.unlink()
    target = path(cfg)
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_suffix(".part")
    part.write_text(json.dumps({"format": FORMAT, "day": day.isoformat(), "sessions": sessions,
                                "closes": closes}, sort_keys=True), "utf-8")
    os.replace(part, target)
    return target


def read(cfg: Config, day: datetime.date) -> dict[str, float]:
    """The closes for `day` (before `day`'s own splits), or a refusal by name."""
    target = path(cfg)
    try:
        body = json.loads(target.read_text("utf-8"))
    except FileNotFoundError as exc:
        raise PreviousClosesRefused("previous_closes_missing", str(target)) from exc
    except (OSError, ValueError) as exc:
        raise PreviousClosesRefused("previous_closes_unreadable", type(exc).__name__) from exc
    if not isinstance(body, dict) or body.get("format") != FORMAT:
        raise PreviousClosesRefused("previous_closes_unreadable", "format")
    if body.get("day") != day.isoformat():
        raise PreviousClosesRefused("previous_closes_stale",
                                    f"file for {body.get('day')}, wanted {day.isoformat()}")
    closes = body.get("closes")
    if not isinstance(closes, dict) or not closes:
        raise PreviousClosesRefused("previous_closes_unreadable", "no closes")
    out: dict[str, float] = {}
    for ticker, close in closes.items():
        if (isinstance(close, bool) or not isinstance(close, int | float)
                or not math.isfinite(close) or close <= 0):
            raise PreviousClosesRefused("previous_closes_unreadable", f"close of {ticker}")
        out[ticker] = float(close)
    return out
