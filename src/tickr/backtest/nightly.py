"""`python -m tickr.backtest nightly`: add the newest completed sessions to a rolling folder of
backtest data, for the Lab's replay and later backtests. SIMULATED inputs only; the bot never
reads them. See docs/backtest.md, "Nightly".

A night fetches only what the new sessions add: their daily bars, their pool days, and the
minute bars those pool days need that the folder does not hold yet. Layout under `--out`:

- `current/`: the data the Lab reads (pool.csv, daily/, minutes/ ... as `fetch-all` writes)
  and `last_session.txt`, the last completed session the folder holds, which can be newer than
  its last pool day (a session without candidates is fetched once, never again);
- `staging/`: the copy being built (minute and daily files hard-linked from `current`, every
  file it changes rewritten under a new name, so `current` is never modified);
- `step/`: what the unfinished step has read so far (`step.json` names its sessions); a night
  that ends early leaves it, and the next one reads only the rest;
- `start/`: only while there is no `current` and no seed: the universe and an empty pool, the
  base of the first step;
- `nightly.lock`: held by the running night (`tickr.lock`); a second start is refused;
- `raw/`: first and failed responses, outside the swap;
- `nightly.json`: the last night's outcome (finished_at, first_day, last_day, new_sessions,
  requests, or cause).

The missing sessions are added oldest first in steps of at most `[backtest]
nightly_max_new_sessions`. Only when everything of a step is fetched is `staging` swapped in as
`current`, so a refused or interrupted night keeps its finished steps and the next night goes on
from there. The reads of an unfinished step are kept too, unless the disk is short or the data
itself was refused. Without `current` and without a seed the folder starts by itself, with the
newest `[backtest] nightly_start_sessions` sessions.

Refused during the bot's trading day (pre-market open to extended close). Stopped, before any
read, below the free disk floor and once the next session's pre-market open minus `[backtest]
nightly_stop_minutes_before_open` is reached. The job shares a small server with the bot: it
holds the bars of one wave of symbols in memory, never a whole folder's.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from tickr.backtest import fetch
from tickr.backtest.errors import BacktestError
from tickr.backtest.sessions import ONE_DAY, session_or_none, sessions_before, sessions_between
from tickr.backtest.settings import BacktestSettings
from tickr.backtest.universe import (
    CAP_FILE,
    POOL_FILE,
    active_screen,
    read_caps,
    read_pool,
    select_pool,
    write_caps,
    write_pool,
)
from tickr.calendar import NEW_YORK, MarketDay, SessionCalendar, ny_date_of
from tickr.config import Config
from tickr.runtime.jobtimes import NIGHTLY_CURRENT, NIGHTLY_OUTCOME_FILE

CURRENT = NIGHTLY_CURRENT
STAGING = "staging"
PREVIOUS = "previous"
START = "start"
STEP = "step"
STEP_FILE = "step.json"
RAW = "raw"
OUTCOME = NIGHTLY_OUTCOME_FILE
LINKED_DIRS = (fetch.DAILY_DIR, fetch.MINUTES_DIR)  # large, never rewritten in place
DAILY_PREFIX = "n"  # tonight's daily chunks: n<last day>-<chunk>.jsonl
BYTES_PER_MB = 1024 * 1024
SECONDS_PER_MINUTE = 60
LAST_SESSION_FILE = "last_session.txt"  # ISO date of the last session the folder holds


@dataclass(frozen=True)
class Outcome:
    finished_at: str
    first_day: str | None
    last_day: str | None
    new_sessions: int
    requests: int
    cause: str | None


class DeadlineReached(BacktestError):
    """The night's time is over; its finished steps and what it has read are kept."""


class InTradingDay(BacktestError):
    """Started inside the bot's trading day: nothing was read or changed."""


# A night that ends for one of these keeps `step/` and `start/` for the next one. After any other
# refusal the kept reads would take disk space that is short, or bring the same bad data back.
KEEPS_READS = (DeadlineReached, InTradingDay, fetch.HistoryReadFailed)


class Deadline:
    """Stops the night once the next session's pre-market open minus the margin is reached:
    checked before every request and around every wait between reads."""

    def __init__(self, at: datetime, now: Callable[[], datetime],
                 sleep: Callable[[float], None]) -> None:
        self.at, self.now, self._sleep = at, now, sleep

    def check(self) -> None:
        if self.now() >= self.at:
            raise DeadlineReached(f"stopped at {self.at.isoformat()}, before the next session "
                                  "([backtest] nightly_stop_minutes_before_open); current is "
                                  "unchanged")

    def sleep(self, seconds: float) -> None:
        self.check()
        self._sleep(seconds)
        self.check()


class _Guarded:
    """A HistorySource that checks the deadline and the free disk before each request."""

    def __init__(self, source: fetch.HistorySource, deadline: Deadline,
                 check_disk: Callable[[], None]) -> None:
        self._source, self._deadline, self._check_disk = source, deadline, check_disk

    def _check(self) -> None:
        self._deadline.check()
        self._check_disk()

    @property
    def requests(self) -> int:
        return self._source.requests

    def instruments(self, sub_category: str, pagination_key: str | None) -> Any:
        self._check()
        return self._source.instruments(sub_category, pagination_key)

    def daily_bars(self, symbols: Sequence[str], end: datetime, count: int) -> list[Any]:
        self._check()
        return self._source.daily_bars(symbols, end, count)

    def minute_bars(self, symbols: Sequence[str], end: datetime, count: int) -> list[Any]:
        self._check()
        return self._source.minute_bars(symbols, end, count)


def last_completed(calendar: SessionCalendar, now: datetime, lookback: int) -> MarketDay:
    """The newest session whose regular close has passed at `now`."""
    today = session_or_none(calendar, now.astimezone(NEW_YORK).date())
    if today is not None and now >= today.regular_close:
        return today
    return sessions_before(calendar, now.astimezone(NEW_YORK).date(), 1,
                           lookback)[0]


def next_open(calendar: SessionCalendar, now: datetime, lookback: int) -> datetime:
    """The pre-market open (the bot's start) of the first session whose trading day has not
    ended at `now`."""
    day = now.astimezone(NEW_YORK).date()
    for ahead in range(lookback + 1):
        found = session_or_none(calendar, day + timedelta(days=ahead))
        if found is not None and now < found.extended_close:
            return found.premarket_open
    raise BacktestError(f"no session within {lookback} days after {day.isoformat()}")


def _check_disk(root: Path, settings: BacktestSettings) -> None:
    free_mb = shutil.disk_usage(root).free // BYTES_PER_MB
    if free_mb < settings.nightly_min_free_disk_mb:
        raise BacktestError(f"{free_mb} MB free, below [backtest] nightly_min_free_disk_mb "
                            f"{settings.nightly_min_free_disk_mb}")


def refuse_unfit_settings(cfg: Config, settings: BacktestSettings, root: Path,
                          now: Callable[[], datetime]) -> None:
    """The limits backtest.toml shares with bot.toml, checked before a night: the folder must hold
    the sessions the Lab replays, and the night must stop above the free disk the bot needs to
    start. Writes `root/nightly.json` and raises BacktestError when one does not hold."""
    start, replay = settings.nightly_start_sessions, cfg.api.lab_replay_sessions
    floor, needed = settings.nightly_min_free_disk_mb, cfg.runtime.min_free_disk_mb
    if start < replay:
        pair = ("nightly_start_sessions", start, "lab_replay_sessions", replay)
    elif floor <= needed:
        pair = ("nightly_min_free_disk_mb", floor, "min_free_disk_mb", needed)
    else:
        return
    cause = "[backtest] {} {} does not fit {} {} of bot.toml".format(*pair)
    _write_outcome(root, _outcome(now(), (), None, 0, cause))
    raise BacktestError(cause)


def run_nightly(source: fetch.HistorySource, calendar: SessionCalendar, cfg: Config,
                settings: BacktestSettings, history_sessions: int, root: Path,
                seed: Path | None, now: Callable[[], datetime],
                sleep: Callable[[float], None] = time.sleep,
                log: Callable[[str], None] = print) -> Outcome:
    """One night: add the missing completed sessions to `root/current` (see the module doc).
    Writes `root/nightly.json` either way; raises BacktestError with the cause when refused.
    A night stopped by its deadline after at least one finished step is a success that ends at
    that step's last day."""
    guarded: fetch.HistorySource = source
    done: list[MarketDay] = []
    have: date | None = None
    try:
        lookback = cfg.market_data.history_max_lookback_days
        start = now()
        today = session_or_none(calendar, start.astimezone(NEW_YORK).date())
        if today is not None and today.in_trading_day(start):
            raise InTradingDay("refused during the bot's trading day")
        margin = timedelta(minutes=settings.nightly_stop_minutes_before_open)
        deadline = Deadline(next_open(calendar, start, lookback) - margin, now, sleep)
        deadline.check()
        root.mkdir(parents=True, exist_ok=True)
        _recover(root)
        _check_disk(root, settings)
        guarded = fetch.Steady(_Guarded(source, deadline, lambda: _check_disk(root, settings)),
                               settings, deadline.sleep, log)
        target = last_completed(calendar, start, lookback)
        base = root / CURRENT
        if not (base / POOL_FILE).exists():
            base = seed if seed is not None and (seed / POOL_FILE).exists() else \
                _start(guarded, calendar, cfg, settings, root, target, log)
        have = last_session(base)
        # A folder further behind than the window skips the sessions the window would drop again.
        oldest = _back(calendar, target.ny_date, settings.nightly_window_sessions - 1, cfg)
        missing = sessions_between(calendar, max(have + ONE_DAY, oldest), target.ny_date) \
            if have < target.ny_date else []
        if not missing:
            log(f"nightly: up to date, data ends {have.isoformat()}")
        try:
            while missing:
                step = _next_step(settings, root, base, missing, log)
                _add(guarded, calendar, cfg, settings, history_sessions, root, base, step, log)
                missing = missing[len(step):]
                done += step
                have, base = step[-1].ny_date, root / CURRENT
        except DeadlineReached as stopped:
            if not done:
                raise
            log(f"nightly: {stopped.args[0].partition(';')[0]}; {len(missing)} sessions left "
                "for the next night")
    except BacktestError as exc:
        _write_outcome(root, _outcome(now(), done, have if done else None, guarded.requests,
                                      str(exc)))
        if not isinstance(exc, KEEPS_READS):
            _drop(root / STEP)
            _drop(root / START)
        raise
    finally:
        _drop(root / STAGING)  # built again from the step's kept reads
        if (root / CURRENT).exists():
            _drop(root / START)
    outcome = _outcome(now(), done, have, guarded.requests, None)
    _write_outcome(root, outcome)
    return outcome


def _outcome(at: datetime, done: Sequence[MarketDay], last: date | None, requests: int,
             cause: str | None) -> Outcome:
    return Outcome(at.isoformat(), done[0].ny_date.isoformat() if done else None,
                   None if last is None else last.isoformat(), len(done), requests, cause)


def _start(source: fetch.HistorySource, calendar: SessionCalendar, cfg: Config,
           settings: BacktestSettings, root: Path, target: MarketDay,
           log: Callable[[str], None]) -> Path:
    """The base of a folder that does not exist yet: today's universe, no pool day, and the
    session before the newest `nightly_start_sessions` as the last one held. One that an earlier
    night left whole is used as it is."""
    folder = root / START
    if (folder / LAST_SESSION_FILE).exists():
        return folder
    folder.mkdir()
    log(f"nightly: no {CURRENT}/{POOL_FILE} yet, starting with the newest "
        f"{settings.nightly_start_sessions} sessions")
    fetch.fetch_universe(source, cfg, settings, folder, log)
    write_pool([], folder / POOL_FILE)
    write_caps([], folder / CAP_FILE)
    held = _back(calendar, target.ny_date, settings.nightly_start_sessions, cfg)
    (folder / LAST_SESSION_FILE).write_text(held.isoformat() + "\n", "utf-8")
    return folder


def _back(calendar: SessionCalendar, day: date, count: int, cfg: Config) -> date:
    """The session `count` sessions before the session `day`; `day` itself for 0.
    `[market_data] history_max_lookback_days` bounds the walk to each earlier session, so it
    holds however long the window is."""
    for _ in range(count):
        day = sessions_before(calendar, day, 1, cfg.market_data.history_max_lookback_days)[0] \
            .ny_date
    return day


def _next_step(settings: BacktestSettings, root: Path, base: Path, missing: Sequence[MarketDay],
               log: Callable[[str], None]) -> list[MarketDay]:
    """The next sessions to add, with `step/` ready for them: the step an earlier night left
    unfinished, when it starts at the oldest missing session and its daily files hold the same
    symbols (same universe, same chunk size), else a new one of at most
    `nightly_max_new_sessions` in an empty folder."""
    symbols = sorted(r["symbol"] for r in fetch.read_lines(base / fetch.UNIVERSE_FILE))
    daily_files = {"universe": hashlib.sha256("\n".join(symbols).encode()).hexdigest(),
                   "symbols_per_read": settings.symbols_per_read}
    folder = root / STEP
    days = [d.ny_date.isoformat() for d in missing]
    try:
        held = json.loads((folder / STEP_FILE).read_text("utf-8"))
        if held["daily_files"] == daily_files and held["first"] == days[0] \
                and held["last"] in days:
            log(f"nightly: going on with the unfinished step {held['first']} .. {held['last']}")
            return list(missing[:days.index(held["last"]) + 1])
    except (OSError, ValueError, KeyError, TypeError):
        pass  # no step, or one that cannot be read: a new one starts
    _drop(folder)
    step = list(missing[:settings.nightly_max_new_sessions])
    fetch._write_lines(folder / STEP_FILE, [
        {"first": days[0], "last": days[len(step) - 1], "daily_files": daily_files}])
    return step


def _add(source: fetch.HistorySource, calendar: SessionCalendar, cfg: Config,
         settings: BacktestSettings, history_sessions: int, root: Path, base: Path,
         new: Sequence[MarketDay], log: Callable[[str], None]) -> None:
    """One step: `base` plus the sessions `new`, read into step/, built in
    staging/ and swapped in."""
    lookback = cfg.market_data.history_max_lookback_days
    pool = read_pool(base / POOL_FILE)
    staging = _stage(root, base)
    first, last = new[0].ny_date, new[-1].ny_date
    log(f"nightly: adding {first.isoformat()} .. {last.isoformat()} ({len(new)} sessions)")

    # Daily bars of the new sessions (plus the one before, for its close), in their own chunks.
    symbols = [r["symbol"] for r in fetch.read_lines(staging / fetch.UNIVERSE_FILE)]
    scratch = root / STEP
    fetch.fetch_daily(source, calendar, cfg, settings, symbols, first, last, scratch, log)
    rows = fetch.load_daily(scratch / fetch.DAILY_DIR)
    window = fetch.daily_window(calendar, first, last, lookback)
    added, caps = select_pool(rows, [d.ny_date for d in window], settings.gainer_change_percent,
                              active_screen(cfg),
                              settings.max_pool_per_day)
    del rows
    _keep_new_daily(scratch / fetch.DAILY_DIR, staging / fetch.DAILY_DIR, first, last)

    # The rolling window: the newest `nightly_window_sessions` sessions.
    keep_from = _back(calendar, last, settings.nightly_window_sessions - 1, cfg)
    added = [e for e in added if e.session_date >= keep_from]
    # One row per session: the new sessions replace any rows the folder held for them.
    fresh = {c.session_date for c in caps}
    pool = [e for e in pool if e.session_date not in fresh] + added
    pool = [e for e in pool if e.session_date >= keep_from]
    old_caps = read_caps(staging / CAP_FILE) if (staging / CAP_FILE).exists() else []
    write_pool(pool, staging / POOL_FILE)
    kept_caps = [c for c in old_caps if c.session_date not in fresh] + caps
    write_caps([c for c in kept_caps if c.session_date >= keep_from], staging / CAP_FILE)
    (staging / LAST_SESSION_FILE).write_text(last.isoformat() + "\n", "utf-8")

    # Minute bars the new pool days need and the folder does not hold yet: fetched beside the
    # held ones, then merged one symbol at a time.
    runs = _missing_runs(calendar, added, staging, history_sessions, lookback)
    fetch.fetch_minutes(source, cfg, settings, runs, scratch, log)
    oldest = _back(calendar, keep_from, history_sessions, cfg)
    for symbol in runs:
        name = f"{symbol}.jsonl"
        _merge_minutes(staging / fetch.MINUTES_DIR / name, scratch / fetch.MINUTES_DIR / name,
                       oldest)
    fetch._write_lines(staging / fetch.MINUTES_STATUS_FILE,
                       [*fetch.load_statuses(staging), *fetch.load_statuses(scratch)])
    _trim(staging, {e.symbol for e in pool})
    _swap(root, staging)
    _drop(scratch)
    log(f"nightly: data ends {last.isoformat()}, {source.requests} requests")


def last_session(base: Path) -> date:
    """The last completed session `base` holds: `last_session.txt` when a night wrote it, else
    (a fetch-all seed) the newest session of pool_cap.csv, which has a row for every selected
    session, with or without candidates, or of the pool."""
    path = base / LAST_SESSION_FILE
    if path.exists():
        try:
            return date.fromisoformat(path.read_text("utf-8").strip())
        except (OSError, ValueError) as exc:
            raise BacktestError(f"cannot read {path}: {exc}") from exc
    return _pool_end(base)


def _pool_end(base: Path) -> date:
    pool = read_pool(base / POOL_FILE)
    if not pool:
        raise BacktestError(f"{base / POOL_FILE} is empty")
    caps = read_caps(base / CAP_FILE) if (base / CAP_FILE).exists() else []
    return max([c.session_date for c in caps] + [e.session_date for e in pool])


def _stage(root: Path, base: Path) -> Path:
    """A fresh `staging` copy of `base`: the large folders hard-linked, every other file copied
    (some are rewritten or appended in place by the fetch steps), raw/ left out."""
    staging = root / STAGING
    staging.mkdir()
    for item in base.iterdir():
        if item.name == RAW:
            continue
        if item.is_dir() and item.name in LINKED_DIRS:
            shutil.copytree(item, staging / item.name, copy_function=os.link)
        elif item.is_file():
            shutil.copy2(item, staging / item.name)
    return staging


def _keep_new_daily(scratch: Path, daily: Path, first: date, last: date) -> None:
    """Tonight's chunks into `daily/`, renamed, without the session before `first` (already in
    the folder)."""
    for chunk in sorted(scratch.glob("*.jsonl")):
        rows = [r for r in fetch.read_lines(chunk) if date.fromisoformat(r["date"]) >= first]
        fetch._write_lines(daily / f"{DAILY_PREFIX}{last.isoformat()}-{chunk.name}", rows)


def _missing_runs(calendar: SessionCalendar, added: Sequence[Any], staging: Path,
                  history_sessions: int, lookback: int) -> dict[str, list[tuple[MarketDay, ...]]]:
    """Per new pool symbol: contiguous runs of the sessions its new days need (each day and its
    `history_sessions` before) that its minute file has no bar on."""
    need: dict[str, set[date]] = {}
    sessions: dict[date, MarketDay] = {}
    for entry in added:
        days = sessions_before(calendar, entry.session_date, history_sessions, lookback) \
            if history_sessions else []
        day = session_or_none(calendar, entry.session_date)
        if day is None:
            raise BacktestError(f"pool day {entry.session_date} is not a session")
        for d in (*days, day):
            sessions[d.ny_date] = d
            need.setdefault(entry.symbol, set()).add(d.ny_date)
    runs: dict[str, list[tuple[MarketDay, ...]]] = {}
    for symbol, days in need.items():
        path = staging / fetch.MINUTES_DIR / f"{symbol}.jsonl"
        held = _days_with_bars(path) if path.exists() else set()
        missing = sorted(days - held)
        if missing:
            runs[symbol] = _contiguous([sessions[d] for d in missing], calendar, lookback)
    return runs


def _days_with_bars(path: Path) -> set[date]:
    return {ny_date_of(datetime.fromisoformat(r["start"])) for r in fetch.read_lines(path)}


def _contiguous(days: list[MarketDay], calendar: SessionCalendar,
                lookback: int) -> list[tuple[MarketDay, ...]]:
    """Group sessions into runs of consecutive calendar sessions."""
    runs: list[list[MarketDay]] = []
    for day in days:
        if runs and sessions_before(calendar, day.ny_date, 1, lookback)[0] == runs[-1][-1]:
            runs[-1].append(day)
        else:
            runs.append([day])
    return [tuple(run) for run in runs]


def _merge_minutes(path: Path, fetched: Path, oldest: date) -> None:
    """One symbol's held and fetched bars into `path` (written under a new name, so a hard link
    keeps its old content), one per start, oldest first; the fetched bar wins. Bars before
    `oldest`, which no pool day of the window needs, are dropped."""
    held = fetch.read_lines(path) if path.exists() else []
    bars = {datetime.fromisoformat(r["start"]): r for r in (*held, *fetch.read_lines(fetched))}
    fetch._write_lines(path, (bars[at] for at in sorted(bars) if ny_date_of(at) >= oldest))


def _trim(staging: Path, symbols: set[str]) -> None:
    """Drop minute files and statuses of symbols with no pool day left in the window."""
    for path in (staging / fetch.MINUTES_DIR).glob("*.jsonl"):
        if path.stem not in symbols:
            path.unlink()
    statuses = fetch.load_statuses(staging)
    fetch._write_lines(staging / fetch.MINUTES_STATUS_FILE,
                       (s for s in statuses if s["symbol"] in symbols))


def _recover(root: Path) -> None:
    """A night that stopped inside `_swap` (between moving current/ aside and moving staging/
    in) left only previous/: that is the last good data, so it becomes current/ again. A half
    built staging/ or start/ is removed before the free disk is measured; step/ stays, its files
    are each written whole."""
    current, previous = root / CURRENT, root / PREVIOUS
    if not current.exists() and previous.exists():
        previous.rename(current)
    _drop(root / STAGING)
    if not (root / START / LAST_SESSION_FILE).exists():
        _drop(root / START)


def _drop(folder: Path) -> None:
    if folder.exists():
        shutil.rmtree(folder)


def _swap(root: Path, staging: Path) -> None:
    current, previous = root / CURRENT, root / PREVIOUS
    if previous.exists():
        shutil.rmtree(previous)
    if current.exists():
        current.rename(previous)
    staging.rename(current)
    if previous.exists():
        shutil.rmtree(previous)


def _write_outcome(root: Path, outcome: Outcome) -> None:
    root.mkdir(parents=True, exist_ok=True)
    partial = root / (OUTCOME + ".partial")
    partial.write_text(json.dumps(outcome.__dict__, sort_keys=True) + "\n", "utf-8")
    os.replace(partial, root / OUTCOME)

