"""The model's previous closes for a trading day, kept in one file and brought up to date the
evening before from Massive's REST minute aggregates, so the bot's lists
(`tickr.data.massive_lists`) measure change from the same price as the model's features without
building the model's whole 20-day state at start-up.

The rule is the model's (`features.history`, the pinned `wm.day` `lastc`): walking the
`TABLE_DEFAULTS["NDAYS"]` (20) trading sessions before the day, oldest first, each session's
splits are applied to the closes carried so far on its execution date, then every ticker with a
bar that session takes the close of its last regular-session minute bar (bars starting 09:30 to
15:59, minutes 330-719 from 04:00, whatever the day's hours), else the close of its last bar
from 04:00 to 19:59. A ticker whose last such session is older than the 20 has none. The day's
own splits are NOT in the file: `MassiveScreeners.load` reads and applies them when the bot
loads it, so a split executing that morning is never missed.

Incremental. The file keeps per ticker its close and the session it is from. `update` carries
the file forward one session at a time from the day it was made for (or builds the 20 sessions
from nothing when there is no usable file: missing, unreadable, another format, or a day
outside the 20): per session, Massive's grouped daily bars
(unadjusted) name the tickers of the universe (`[massive] stock_types`, active) that traded,
and one minute-aggregates read per such ticker (`sort=desc`, unadjusted, the regular minutes;
the whole 04:00-19:59 day only when it had no regular bar) gives its close. About one request
per traded ticker and session, `[massive] previous_closes_workers` at a time. A read that got no
answer, or a 429 or 5xx answer, is sent again after `[massive] previous_closes_resend_seconds`,
up to `[massive] previous_closes_read_attempts` sends in all (reads only: sending one again
changes nothing at Massive); any read that still fails, or fails otherwise, refuses the whole
update, and the file is replaced only by a complete one.

A carried file differs from one built from nothing only for a ticker that joined the universe
(type or active flag changed) between runs and has not traded in the sessions read since: the
carried file lacks it until it trades again. Such a ticker has no change to rank until then.
The evening run's file is not refreshed by the morning run (already for that day), so a minute
bar corrected after the evening run is not picked up.

`read(cfg, day)` returns the closes for `day` or refuses by name: `previous_closes_missing`,
`previous_closes_stale` (a file for another day), `previous_closes_unreadable`. Neither reads
nor writes need numpy or pandas.
"""

from __future__ import annotations

import datetime
import json
import math
import os
import time
import zoneinfo
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Protocol

from tickr.calendar import CalendarRefused, SessionCalendar
from tickr.config import Config
from tickr.model import features, massive
from tickr.model.errors import ModelRefused

NEW_YORK = zoneinfo.ZoneInfo("America/New_York")
DAY_START = datetime.time(4, 0)  # minute 0 of the model's day
# Minutes from 04:00 of the model's regular session (the pinned C[:, 330:720]) and of its whole
# day (NM = 960): bar starts in [first, last] inclusive.
REGULAR_MINUTES = (330, 719)
DAY_MINUTES = (0, 959)
MS_PER_MINUTE = 60_000  # unit factor
AGGS_PATH = "/v2/aggs/ticker/{ticker}/range/1/minute/{start}/{end}"  # Massive REST protocol
UNADJUSTED = {"adjusted": "false"}  # the flat files' prices: splits are applied here
FORMAT = 2  # version of the file's layout
HTTP_TOO_MANY_REQUESTS = 429  # HTTP protocol: a read Massive asks to be sent again later
HTTP_SERVER_ERROR_MIN = 500  # HTTP protocol: 5xx, the server's own failure


class PreviousClosesRefused(ModelRefused):
    """The previous closes cannot be given: `cause` names why."""


class Reads(Protocol):
    """Massive's REST reads (`tickr.model.massive.Reference`)."""

    def listing(self, path: str, query: Mapping[str, str]) -> list[dict[str, Any]]: ...

    def splits(self, first: str, last: str) -> dict[str, list[tuple[str, float]]]: ...

    def stock_tickers(self) -> set[str]: ...


def _transient(refused: ModelRefused) -> bool:
    """Whether a read failed without a usable answer that a later send can get: no answer at
    all, or HTTP 429 or 5xx."""
    if refused.cause == "http_failed":
        return True
    code = refused.detail.split(" ", 1)[0] if refused.cause == "http_status" else ""
    return code.isdigit() and (int(code) == HTTP_TOO_MANY_REQUESTS
                               or int(code) >= HTTP_SERVER_ERROR_MIN)


class Resending:
    """`reads` whose every call is sent again on a transient failure (module text)."""

    def __init__(self, reads: Reads, attempts: int, pause_seconds: float,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.reads, self.attempts, self.pause, self.sleep = reads, attempts, pause_seconds, sleep
        self.resent = 0  # sends after a transient failure, for the job's log

    def _call(self, read: Callable[[], Any]) -> Any:
        for attempt in range(1, self.attempts + 1):
            try:
                return read()
            except ModelRefused as exc:
                if attempt == self.attempts or not _transient(exc):
                    raise
            self.resent += 1
            self.sleep(self.pause)
        raise AssertionError("unreachable: the last attempt returns or raises")

    def listing(self, path: str, query: Mapping[str, str]) -> list[dict[str, Any]]:
        return self._call(lambda: self.reads.listing(path, query))  # type: ignore[no-any-return]

    def splits(self, first: str, last: str) -> dict[str, list[tuple[str, float]]]:
        return self._call(lambda: self.reads.splits(first, last))  # type: ignore[no-any-return]

    def stock_tickers(self) -> set[str]:
        return self._call(self.reads.stock_tickers)  # type: ignore[no-any-return]


def path(cfg: Config) -> Path:
    rel = Path(cfg.massive.previous_closes_file)
    if not rel.parts or rel.is_absolute() or ".." in rel.parts:
        raise PreviousClosesRefused("previous_closes_path", "[massive] previous_closes_file")
    return cfg.root / cfg.run.data_dir / rel


def _ms(session: str, minute: int) -> int:
    start = datetime.datetime.combine(datetime.date.fromisoformat(session), DAY_START, NEW_YORK)
    return int(start.timestamp() * 1000) + minute * MS_PER_MINUTE


def _last_close(reads: Reads, ticker: str, session: str, minutes: tuple[int, int]) -> float | None:
    first, last = _ms(session, minutes[0]), _ms(session, minutes[1])
    rows = reads.listing(AGGS_PATH.format(ticker=ticker, start=first, end=last),
                         {**UNADJUSTED, "sort": "desc"})
    best: tuple[int, float] | None = None
    for row in rows:
        start, close = (row.get("t"), row.get("c")) if isinstance(row, dict) else (None, None)
        if (isinstance(start, bool) or not isinstance(start, int) or isinstance(close, bool)
                or not isinstance(close, int | float) or not math.isfinite(close) or close <= 0):
            raise PreviousClosesRefused("previous_closes_unreadable", f"a bar of {ticker}")
        if first <= start <= last and (best is None or start > best[0]):
            best = (start, float(close))
    return None if best is None else best[1]


def session_closes(cfg: Config, reads: Reads, session: str,
                   universe: set[str]) -> dict[str, float]:
    """Per universe ticker that traded `session`: the model's close of that session."""
    rows = reads.listing(f"{cfg.massive.grouped_daily_path}/{session}", UNADJUSTED)
    traded = sorted({r["T"] for r in rows if isinstance(r, dict) and isinstance(r.get("T"), str)}
                    & universe)
    if not traded:
        raise PreviousClosesRefused("previous_closes_no_session_bars", session)

    def one(ticker: str) -> tuple[str, float | None]:
        close = _last_close(reads, ticker, session, REGULAR_MINUTES)
        if close is None:
            close = _last_close(reads, ticker, session, DAY_MINUTES)
        return ticker, close

    with ThreadPoolExecutor(max_workers=cfg.massive.previous_closes_workers) as pool:
        return {t: c for t, c in pool.map(one, traded) if c is not None}


def _load(cfg: Config) -> dict[str, Any] | None:
    try:
        body = json.loads(path(cfg).read_text("utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise PreviousClosesRefused("previous_closes_unreadable", type(exc).__name__) from exc
    if not isinstance(body, dict) or body.get("format") != FORMAT:
        raise PreviousClosesRefused("previous_closes_unreadable", "format")
    closes = body.get("closes")
    if not isinstance(body.get("day"), str) or not isinstance(closes, dict):
        raise PreviousClosesRefused("previous_closes_unreadable", "layout")
    for ticker, entry in closes.items():
        if (not isinstance(entry, list) or len(entry) != 2 or isinstance(entry[0], bool)
                or not isinstance(entry[0], int | float) or not math.isfinite(entry[0])
                or entry[0] <= 0 or not isinstance(entry[1], str)):
            raise PreviousClosesRefused("previous_closes_unreadable", f"close of {ticker}")
    return body


def update(cfg: Config, calendar: SessionCalendar, day: datetime.date,
           reads: Reads | None = None, sleep: Callable[[float], None] = time.sleep) -> Path:
    """Bring the file to `day` (module text): from the file's own day when it is one of the 20
    sessions before `day`, else from nothing. A file already for `day` is kept."""
    try:
        sessions = massive.previous_sessions(calendar, day, features.TABLE_DEFAULTS["NDAYS"],
                                             cfg.massive.calendar_lookback_days)
        reads = Resending(reads or massive.Reference(cfg),
                          cfg.massive.previous_closes_read_attempts,
                          float(cfg.massive.previous_closes_resend_seconds), sleep)
        try:
            body = _load(cfg)
        except PreviousClosesRefused:  # unusable for `read`, so rebuilt from nothing here
            body = None
        if body is not None and body["day"] == day.isoformat():
            return path(cfg)
        if body is not None and body["day"] in sessions:
            todo = sessions[sessions.index(body["day"]):]
            carried = {t: (float(c), s) for t, (c, s) in body["closes"].items()}
        else:
            todo, carried = sessions, {}
        universe = reads.stock_tickers()
        splits = reads.splits(todo[0], todo[-1])
        for session in todo:
            for ticker, factor in splits.get(session, ()):  # the model's apply_splits on prev
                if ticker in carried:
                    carried[ticker] = (carried[ticker][0] * factor, carried[ticker][1])
            for ticker, close in session_closes(cfg, reads, session, universe).items():
                carried[ticker] = (close, session)
    except PreviousClosesRefused:
        raise
    except ModelRefused as exc:
        raise PreviousClosesRefused(exc.cause, exc.detail) from exc
    kept = {t: [c, s] for t, (c, s) in carried.items() if s >= sessions[0]}
    target = path(cfg)
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_suffix(".part")
    part.write_text(json.dumps({"format": FORMAT, "day": day.isoformat(), "sessions": sessions,
                                "closes": kept}, sort_keys=True), "utf-8")
    os.replace(part, target)
    return target


def read(cfg: Config, day: datetime.date) -> dict[str, float]:
    """The closes for `day` (before `day`'s own splits), or a refusal by name."""
    body = _load(cfg)
    if body is None:
        raise PreviousClosesRefused("previous_closes_missing", str(path(cfg)))
    if body["day"] != day.isoformat():
        raise PreviousClosesRefused("previous_closes_stale",
                                    f"file for {body['day']}, wanted {day.isoformat()}")
    if not body["closes"]:
        raise PreviousClosesRefused("previous_closes_unreadable", "no closes")
    return {t: float(entry[0]) for t, entry in body["closes"].items()}


def target_day(calendar: SessionCalendar, now: datetime.datetime,
               lookahead_days: int) -> datetime.date:
    """The day the file is made for at `now`: today's session until its 20:00 (the file for
    today needs only the sessions before it, all complete, so a run inside the day repairs a
    missing file and is a no-op when it is there), the next session after today's 20:00 or on
    a day without a session."""
    today = now.astimezone(NEW_YORK).date()
    for offset in range(lookahead_days):
        day = today + datetime.timedelta(days=offset)
        try:
            hours = calendar.day(day)
        except CalendarRefused as exc:
            if exc.cause in ("WEEKEND", "HOLIDAY"):
                continue
            raise PreviousClosesRefused("calendar", exc.detail) from exc
        if day == today and now >= hours.extended_close:
            continue
        return day
    raise PreviousClosesRefused("calendar", f"no session within {lookahead_days} days")

