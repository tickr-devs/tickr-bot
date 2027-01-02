"""Nightly refresh: only the new sessions are fetched, then swapped in; current never changes
until the night succeeds."""

from __future__ import annotations

import json
import shutil
import tomllib
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import pytest

from tickr.backtest import fetch, nightly
from tickr.backtest.errors import BacktestError
from tickr.backtest.massive import HistoryReadFailed, InstrumentPage
from tickr.backtest.settings import load_settings, settings_from_mapping
from tickr.backtest.universe import PoolEntry, read_caps, read_pool, write_caps, write_pool
from tickr.lock import NIGHTLY_LOCK_FILE, AlreadyRunning, SingleInstanceLock

from .helpers import NY, ROOT, FakeHistory, calendar, cfg, daily_bar, flat_bars, row

HELD_DAYS = [date(2026, 11, d) for d in (6, 9, 10, 11, 12, 13)]
NEW_DAY = date(2026, 11, 16)  # a Monday
SETTINGS = replace(load_settings(ROOT / "config" / "backtest.toml"), nightly_window_sessions=5,
                   nightly_start_sessions=4, nightly_min_free_disk_mb=0)
HISTORY = 2


def at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), NY)


def entry(day: date, symbol: str) -> PoolEntry:
    return PoolEntry(day, 1, symbol, Decimal(10), Decimal(11), Decimal(12), Decimal(10**8))


def earlier(tmp_path):
    """A folder of earlier nights ending 2026-11-13: OLD gained on the 6th, UP on the 13th."""
    folder = tmp_path / "earlier"
    fetch._write_lines(folder / fetch.UNIVERSE_FILE,
                       [{"symbol": s} for s in ("NEW", "OLD", "UP")])
    fetch._write_lines(folder / fetch.DAILY_DIR / "00000.jsonl", [])
    write_pool([entry(date(2026, 11, 6), "OLD"), entry(date(2026, 11, 13), "UP")],
               folder / "pool.csv")
    write_caps([], folder / "pool_cap.csv")
    (folder / nightly.LAST_SESSION_FILE).write_text("2026-11-13\n")
    for symbol, days in (("OLD", HELD_DAYS[:1]), ("UP", HELD_DAYS[-3:])):
        fetch._write_lines(folder / fetch.MINUTES_DIR / f"{symbol}.jsonl",
                           [fetch_record(b) for d in days for b in flat_bars(symbol, d)])
    fetch._write_lines(folder / fetch.MINUTES_STATUS_FILE, [])
    (folder / "raw").mkdir()
    return folder


def fetch_record(bar):
    from tickr.data.capture import bar_record

    return bar_record(bar)


def source() -> FakeHistory:
    flat = {s: [daily_bar(s, d, "10", "10", "10", "10", "1000000") for d in HELD_DAYS]
            for s in ("NEW", "OLD", "UP")}
    daily = {s: bars + [daily_bar(s, NEW_DAY, "10", high, "10", "11", "1000000")]
             for (s, bars), high in zip(sorted(flat.items()), ("11.2", "10", "10.8"),
                                        strict=True)}
    days = [*HELD_DAYS, NEW_DAY]
    minutes = {s: [b for d in days for b in flat_bars(s, d)] for s in ("NEW", "UP")}
    return FakeHistory({}, daily, minutes)


def files(top):
    return {p.relative_to(top): p.read_bytes() for p in top.rglob("*") if p.is_file()}


def held(root, folder):
    """`folder` as the data the earlier nights left in `root`, unless a night went on since."""
    if folder is not None and not (root / nightly.CURRENT).exists():
        shutil.copytree(folder, root / nightly.CURRENT, ignore=shutil.ignore_patterns("raw"))


def night(tmp_path, history, now, settings=SETTINGS, held_folder=None):
    held(tmp_path / "nightly", held_folder)
    clock = iter([now] * 1000)
    return nightly.run_nightly(history, calendar(), cfg(), settings, HISTORY,
                               tmp_path / "nightly", lambda: next(clock),
                               lambda _s: None, lambda _t: None)


def test_a_night_adds_only_the_new_session_and_trims_the_window(tmp_path):
    folder = earlier(tmp_path)
    history = source()
    outcome = night(tmp_path, history, at(NEW_DAY, 20), held_folder=folder)
    assert (outcome.first_day, outcome.last_day, outcome.new_sessions) == (
        "2026-11-16", "2026-11-16", 1)
    current = tmp_path / "nightly" / nightly.CURRENT
    pool = {(e.symbol, e.session_date) for e in read_pool(current / "pool.csv")}
    # NEW +12% and UP +8% on the 16th; OLD's day is older than the 5-session window.
    assert pool == {("UP", date(2026, 11, 13)), ("UP", NEW_DAY), ("NEW", NEW_DAY)}
    assert not (current / fetch.MINUTES_DIR / "OLD.jsonl").exists()
    # UP already held the 12th and 13th: only the 16th was asked for it.
    up_days = {datetime.fromisoformat(json.loads(line)["start"]).astimezone(NY).date()
               for line in (current / fetch.MINUTES_DIR / "UP.jsonl").read_text().splitlines()}
    assert up_days == {*HELD_DAYS[-3:], NEW_DAY}
    asked = [c for c in history.calls if c[0] == "minutes" and "UP" in c[1]]
    assert asked and all(c[2] <= at(NEW_DAY, 16) for c in asked)
    new_days = {datetime.fromisoformat(json.loads(line)["start"]).astimezone(NY).date()
                for line in (current / fetch.MINUTES_DIR / "NEW.jsonl").read_text().splitlines()}
    assert new_days == {date(2026, 11, 12), date(2026, 11, 13), NEW_DAY}
    # Daily rows of the new day only, in their own chunk; raw/ never copied.
    daily = fetch.load_daily(current / fetch.DAILY_DIR)
    assert {r["date"] for r in daily} == {"2026-11-16"}
    assert not (current / "raw").exists() and not (tmp_path / "nightly" / "staging").exists()
    assert json.loads((tmp_path / "nightly" / "nightly.json").read_text())["cause"] is None
    # The next evening there is nothing new: no request at all.
    again = source()
    assert night(tmp_path, again, at(NEW_DAY, 23)).new_sessions == 0 and again.requests == 0


def test_a_night_that_fails_before_the_swap_leaves_current_as_it_was(tmp_path, monkeypatch):
    """staging/ starts as hard links to current/: no step may write through one of them."""
    folder = earlier(tmp_path)
    short = replace(SETTINGS, nightly_window_sessions=1, nightly_start_sessions=1)

    def cut(root, staging):  # the new day's bars are in and the oldest are out
        assert _days(staging / fetch.MINUTES_DIR / "UP.jsonl") == {*HELD_DAYS[-2:], NEW_DAY}
        raise OSError("no space left")

    monkeypatch.setattr(nightly, "_swap", cut)
    with pytest.raises(OSError, match="no space left"):
        night(tmp_path, source(), at(NEW_DAY, 20), short, folder)
    assert files(tmp_path / "nightly" / nightly.CURRENT) == files(folder)


def test_a_swap_cut_short_restores_the_last_good_data(tmp_path):
    folder = earlier(tmp_path)
    night(tmp_path, source(), at(NEW_DAY, 20), held_folder=folder)
    root = tmp_path / "nightly"
    (root / nightly.CURRENT).rename(root / nightly.PREVIOUS)  # stopped inside the swap
    again = source()
    assert night(tmp_path, again, at(NEW_DAY, 23)).new_sessions == 0
    assert again.requests == 0 and (root / nightly.CURRENT / "pool.csv").exists()
    assert not (root / nightly.PREVIOUS).exists()


def test_refusals_leave_current_as_it_was(tmp_path):
    folder = earlier(tmp_path)
    # The bot's trading day, 04:00 to 20:00, its edges included and excluded.
    for hour, minute in ((4, 0), (10, 0), (19, 59)):
        with pytest.raises(BacktestError, match="bot's trading day"):
            night(tmp_path, source(), at(NEW_DAY, hour, minute), held_folder=folder)
    # 03:59 is outside the day but past the stop (04:00 pre-market open minus 120 minutes).
    with pytest.raises(BacktestError, match="before the next session"):
        night(tmp_path, source(), at(NEW_DAY, 3, 59), held_folder=folder)
    # 02:30 Tuesday is past the stop as well: nothing is fetched.
    history = source()
    with pytest.raises(BacktestError, match="before the next session"):
        night(tmp_path, history, at(date(2026, 11, 17), 2, 30), held_folder=folder)
    assert history.requests == 0
    outcome = json.loads((tmp_path / "nightly" / "nightly.json").read_text())
    assert "before the next session" in outcome["cause"]
    assert files(tmp_path / "nightly" / nightly.CURRENT) == files(folder)


def test_a_session_without_candidates_is_fetched_once_and_has_one_row(tmp_path):
    folder = earlier(tmp_path)
    quiet = source()
    for symbol, bars in quiet.daily.items():  # no symbol gains on the new day
        quiet.daily[symbol] = [*bars[:-1], daily_bar(symbol, NEW_DAY, "10", "10", "10", "10",
                                                     "1000000")]
    first = night(tmp_path, quiet, at(NEW_DAY, 20), held_folder=folder)
    assert first.new_sessions == 1 and quiet.requests > 0
    current = tmp_path / "nightly" / nightly.CURRENT
    assert max(e.session_date for e in read_pool(current / "pool.csv")) < NEW_DAY
    assert (current / nightly.LAST_SESSION_FILE).read_text().strip() == NEW_DAY.isoformat()
    # The rerun the same evening knows the 16th is held although it had no candidate.
    again = source()
    assert night(tmp_path, again, at(NEW_DAY, 23)).new_sessions == 0 and again.requests == 0
    caps = read_caps(current / "pool_cap.csv")
    assert [c.session_date for c in caps] == [NEW_DAY] and caps[0].candidates == 0


class _FlakyDaily(FakeHistory):
    """Daily reads that get no answer the first `failures` times."""

    def __init__(self, base: FakeHistory, failures: int) -> None:
        super().__init__(base.pages, base.daily, base.minutes)
        self.failures = failures

    def daily_bars(self, symbols, end, count):
        if self.failures:
            self.failures -= 1
            self.requests += 1
            raise HistoryReadFailed("daily", "no answer", True)
        return super().daily_bars(symbols, end, count)


def _clocked_night(tmp_path, history, now, settings, held_folder):
    """A night whose clock moves on by each wait."""
    clock = [now]
    waits: list[float] = []
    held(tmp_path / "nightly", held_folder)

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        clock[0] += timedelta(seconds=seconds)

    return waits, lambda: nightly.run_nightly(
        history, calendar(), cfg(), settings, HISTORY, tmp_path / "nightly",
        lambda: clock[0], sleep, lambda _t: None)


def test_a_read_with_no_answer_is_read_again_and_the_night_completes(tmp_path):
    folder = earlier(tmp_path)
    history = _FlakyDaily(source(), 1)
    waits, run = _clocked_night(tmp_path, history, at(NEW_DAY, 20), SETTINGS, folder)
    assert run().new_sessions == 1
    assert waits == [SETTINGS.read_failure_wait_seconds]


def test_the_deadline_stops_the_wait_after_a_failed_read(tmp_path):
    folder = earlier(tmp_path)
    long_wait = replace(SETTINGS, read_failure_wait_seconds=int(timedelta(hours=14)
                                                                .total_seconds()))
    history = _FlakyDaily(source(), 1)
    waits, run = _clocked_night(tmp_path, history, at(NEW_DAY, 20), long_wait, folder)
    with pytest.raises(BacktestError, match="before the next session"):
        run()
    assert history.requests == 1 and len(waits) == 1
    outcome = json.loads((tmp_path / "nightly" / "nightly.json").read_text())
    assert "before the next session" in outcome["cause"]
    assert files(tmp_path / "nightly" / nightly.CURRENT) == files(folder)  # nothing swapped in


def _listed(history: FakeHistory) -> FakeHistory:
    """The same history with the instrument list a start without current/ needs."""
    history.pages = {None: InstrumentPage(tuple(row(s) for s in sorted(history.daily)), None)}
    return history


def _days(path) -> set[date]:
    return {datetime.fromisoformat(r["start"]).astimezone(NY).date()
            for r in fetch.read_lines(path)}


ONE_BY_ONE = replace(SETTINGS, nightly_max_new_sessions=1)


def test_without_current_the_folder_starts_with_the_newest_sessions(tmp_path):
    history = _listed(source())
    outcome = night(tmp_path, history, at(NEW_DAY, 20))
    assert (outcome.first_day, outcome.last_day, outcome.new_sessions) == (
        "2026-11-11", "2026-11-16", 4)
    root = tmp_path / "nightly"
    current = root / nightly.CURRENT
    assert {(e.symbol, e.session_date) for e in read_pool(current / "pool.csv")} == {
        ("NEW", NEW_DAY), ("UP", NEW_DAY)}
    assert [c.session_date for c in read_caps(current / "pool_cap.csv")] == [
        *HELD_DAYS[-3:], NEW_DAY]
    assert _days(current / fetch.MINUTES_DIR / "NEW.jsonl") == {*HELD_DAYS[-2:], NEW_DAY}
    assert sorted(p.name for p in root.iterdir()) == [nightly.CURRENT, nightly.OUTCOME]
    again = _listed(source())
    assert night(tmp_path, again, at(NEW_DAY, 23)).new_sessions == 0 and again.requests == 0


def test_the_shipped_settings_start_a_folder(tmp_path):
    """The window of config/backtest.toml is longer than one calendar walk
    ([market_data] history_max_lookback_days)."""
    shipped = replace(load_settings(ROOT / "config" / "backtest.toml"),
                      nightly_min_free_disk_mb=0)
    outcome = night(tmp_path, _listed(source()), at(NEW_DAY, 20), shipped)
    assert outcome.new_sessions == shipped.nightly_start_sessions
    assert outcome.last_day == NEW_DAY.isoformat()


def test_a_night_out_of_time_keeps_its_finished_steps_and_the_next_one_goes_on(tmp_path):
    clock = [at(NEW_DAY, 20)]

    class Slow(FakeHistory):
        """Each daily read takes two hours: three of the four steps fit before 02:00."""

        def daily_bars(self, symbols, end, count):
            clock[0] += timedelta(hours=2)
            return super().daily_bars(symbols, end, count)

    base = _listed(source())
    slow = Slow(base.pages, base.daily, base.minutes)

    def run(history):
        return nightly.run_nightly(history, calendar(), cfg(), ONE_BY_ONE, HISTORY,
                                   tmp_path / "nightly", lambda: clock[0],
                                   lambda _s: None, lambda _t: None)

    first = run(slow)
    assert (first.first_day, first.last_day, first.cause) == ("2026-11-11", "2026-11-13", None)
    assert not (tmp_path / "nightly" / nightly.STAGING).exists()
    clock[0] = at(date(2026, 11, 17), 0, 30)
    second = run(source())  # no instrument list needed: the folder goes on
    assert (second.first_day, second.last_day) == ("2026-11-16", "2026-11-16")


class _Limited(FakeHistory):
    """Minute reads refused with HTTP 429 once `allowed` were answered."""

    def __init__(self, base: FakeHistory, allowed: int) -> None:
        super().__init__(base.pages, base.daily, base.minutes)
        self.allowed = allowed

    def minute_bars(self, symbols, end, count):
        if not self.allowed:
            self.requests += 1
            raise HistoryReadFailed("minutes", "HTTP 429", True, limited=True)
        self.allowed -= 1
        return super().minute_bars(symbols, end, count)


# The whole start in one step, each symbol written as soon as it is read.
ONE_SYMBOL_WAVES = replace(SETTINGS, symbols_per_wave=1, nightly_max_new_sessions=4)


@pytest.mark.parametrize("held_before", [True, False])
def test_a_night_ended_by_the_request_limit_keeps_what_it_read(tmp_path, held_before):
    folder = earlier(tmp_path) if held_before else None
    root = tmp_path / "nightly"
    # One symbol (NEW) is read whole, the next is refused until the night gives up.
    whole = _listed(source())
    night(tmp_path / "whole", whole, at(NEW_DAY, 20), ONE_SYMBOL_WAVES, folder)
    new_reads = sum(c[:2] == ("minutes", ("NEW",)) for c in whole.calls)
    with pytest.raises(BacktestError, match="HTTP 429"):
        night(tmp_path, _Limited(_listed(source()), new_reads), at(NEW_DAY, 20),
              ONE_SYMBOL_WAVES, folder)
    assert (root / nightly.CURRENT).exists() == held_before
    assert not (root / nightly.STAGING).exists()
    # A start inside the trading day is refused and loses nothing.
    with pytest.raises(BacktestError, match="trading day"):
        night(tmp_path, source(), at(date(2026, 11, 17), 10), ONE_SYMBOL_WAVES, folder)
    # The next try, later that night, reads only the rest and ends with the same data.
    rest = _listed(source())
    outcome = night(tmp_path, rest, at(NEW_DAY, 23), ONE_SYMBOL_WAVES, folder)
    assert outcome.last_day == NEW_DAY.isoformat()
    assert {c[:2] for c in rest.calls if c[0] == "minutes"} == {("minutes", ("UP",))}
    assert not any(c[0] == "instruments" for c in rest.calls)
    assert sorted(p.name for p in root.iterdir()) == [nightly.CURRENT, nightly.OUTCOME]

    assert files(root / nightly.CURRENT) == files(tmp_path / "whole" / "nightly" /
                                                  nightly.CURRENT)


def test_an_unfinished_step_of_another_universe_is_read_anew(tmp_path):
    folder = earlier(tmp_path)
    with pytest.raises(BacktestError, match="HTTP 429"):
        night(tmp_path, _Limited(source(), 0), at(NEW_DAY, 20), held_folder=folder)
    # The folder holds another universe now, with a new listing.
    fetch._write_lines(tmp_path / "nightly" / nightly.CURRENT / fetch.UNIVERSE_FILE,
                       [{"symbol": s} for s in ("ADDED", "NEW", "OLD", "UP")])
    history = source()
    history.daily["ADDED"] = [replace(b, symbol="ADDED") for b in history.daily["NEW"]]
    history.minutes["ADDED"] = [replace(b, symbol="ADDED") for b in history.minutes["NEW"]]
    night(tmp_path, history, at(NEW_DAY, 23), held_folder=folder)
    pool = read_pool(tmp_path / "nightly" / nightly.CURRENT / "pool.csv")
    assert ("ADDED", NEW_DAY) in {(e.symbol, e.session_date) for e in pool}


def test_an_unfinished_step_is_finished_first_when_more_sessions_are_missing(tmp_path):
    folder = earlier(tmp_path)
    with pytest.raises(BacktestError, match="HTTP 429"):
        night(tmp_path, _Limited(source(), 0), at(NEW_DAY, 20), held_folder=folder)
    history = source()
    following = date(2026, 11, 17)
    for symbol, bars in history.daily.items():
        bars.append(daily_bar(symbol, following, "11", "11", "11", "11", "1000000"))
    outcome = night(tmp_path, history, at(following, 20), held_folder=folder)
    assert (outcome.first_day, outcome.last_day) == ("2026-11-16", "2026-11-17")
    # The daily bars of the 16th were kept: only the 17th's are read.
    assert [c[2] for c in history.calls if c[0] == "daily"] == [at(date(2026, 11, 18), 0)]


def test_a_long_gap_is_closed_in_steps(tmp_path):
    folder = earlier(tmp_path)
    write_pool([entry(date(2026, 11, 6), "OLD")], folder / "pool.csv")
    (folder / nightly.LAST_SESSION_FILE).write_text("2026-11-06\n")
    outcome = night(tmp_path, source(), at(NEW_DAY, 20),
                    replace(ONE_BY_ONE, nightly_window_sessions=6), folder)
    assert (outcome.first_day, outcome.last_day, outcome.new_sessions) == (
        "2026-11-09", "2026-11-16", 6)


def test_a_gap_longer_than_the_window_reads_only_the_window(tmp_path):
    folder = earlier(tmp_path)
    write_pool([entry(date(2026, 11, 6), "OLD")], folder / "pool.csv")
    (folder / nightly.LAST_SESSION_FILE).write_text("2026-11-06\n")
    history = source()
    short = replace(ONE_BY_ONE, nightly_window_sessions=2, nightly_start_sessions=1)
    outcome = night(tmp_path, history, at(NEW_DAY, 20), short, folder)
    assert (outcome.first_day, outcome.last_day, outcome.new_sessions) == (
        "2026-11-13", "2026-11-16", 2)
    # Each daily read ends the midnight after its session: none is for an older session.
    ends = [c[2] for c in history.calls if c[0] == "daily"]
    assert ends and min(ends) > at(date(2026, 11, 13), 0)


def test_a_night_after_a_killed_one_clears_what_it_left(tmp_path):
    root = tmp_path / "nightly"
    for left in (nightly.STAGING, nightly.START):
        (root / left / fetch.DAILY_DIR).mkdir(parents=True)
        (root / left / fetch.DAILY_DIR / "00000.jsonl").write_text("half a line", "utf-8")
        (root / left / "pool.csv").write_text("half a line", "utf-8")
    outcome = night(tmp_path, _listed(source()), at(NEW_DAY, 20))
    assert (outcome.last_day, outcome.new_sessions) == ("2026-11-16", 4)
    assert sorted(p.name for p in root.iterdir()) == [nightly.CURRENT, nightly.OUTCOME]


@pytest.mark.parametrize(("key", "value", "cause"), [
    ("nightly_start_sessions", lambda c: c.api.lab_replay_sessions - 1, "lab_replay_sessions"),
    ("nightly_min_free_disk_mb", lambda c: c.runtime.min_free_disk_mb, "min_free_disk_mb"),
])
def test_settings_that_do_not_fit_the_bot_are_refused_with_their_cause(tmp_path, key, value,
                                                                       cause):
    shipped = load_settings(ROOT / "config" / "backtest.toml")
    nightly.refuse_unfit_settings(cfg(), shipped, tmp_path, lambda: at(NEW_DAY, 20))
    assert not (tmp_path / nightly.OUTCOME).exists()
    unfit = replace(shipped, **{key: value(cfg())})
    with pytest.raises(BacktestError, match=cause):
        nightly.refuse_unfit_settings(cfg(), unfit, tmp_path, lambda: at(NEW_DAY, 20))
    assert cause in json.loads((tmp_path / nightly.OUTCOME).read_text())["cause"]


def test_a_disk_that_fills_up_stops_the_night_and_frees_the_unfinished_step(tmp_path,
                                                                            monkeypatch):
    history = _listed(source())
    usage = shutil.disk_usage(tmp_path)
    floor = replace(ONE_BY_ONE, nightly_min_free_disk_mb=5000)
    # Plenty until the daily read of the third step.
    monkeypatch.setattr(nightly.shutil, "disk_usage", lambda _p: usage._replace(
        free=(4999 if sum(c[0] == "daily" for c in history.calls) == 2 else 9000) * 1024 ** 2))
    with pytest.raises(BacktestError, match="4999 MB free"):
        night(tmp_path, history, at(NEW_DAY, 20), floor)
    root = tmp_path / "nightly"
    assert sorted(p.name for p in root.iterdir()) == [nightly.CURRENT, nightly.OUTCOME]
    outcome = json.loads((root / nightly.OUTCOME).read_text())
    assert (outcome["last_day"], outcome["new_sessions"]) == ("2026-11-12", 2)
    assert "4999 MB free" in outcome["cause"]


def test_minute_bars_older_than_the_window_needs_are_dropped(tmp_path):
    folder = earlier(tmp_path)
    short = replace(SETTINGS, nightly_window_sessions=1, nightly_start_sessions=1)
    night(tmp_path, source(), at(NEW_DAY, 20), short, folder)
    current = tmp_path / "nightly" / nightly.CURRENT
    # Held the 11th to the 13th; the 16th needs only the two sessions before it.
    assert _days(current / fetch.MINUTES_DIR / "UP.jsonl") == {*HELD_DAYS[-2:], NEW_DAY}


def test_a_start_longer_than_the_window_is_refused():
    with open(ROOT / "config" / "backtest.toml", "rb") as handle:
        table = tomllib.load(handle)
    table["backtest"]["nightly_start_sessions"] = table["backtest"]["nightly_window_sessions"] + 1
    with pytest.raises(BacktestError, match="nightly_start_sessions"):
        settings_from_mapping(table)


def test_a_settings_file_with_a_table_missing_or_unknown_is_refused():
    with open(ROOT / "config" / "backtest.toml", "rb") as handle:
        tables = tomllib.load(handle)
    settings_from_mapping(tables)
    for wrong in ({k: v for k, v in tables.items() if k != "runs"}, {**tables, "more": {}}):
        with pytest.raises(BacktestError, match="exactly the tables"):
            settings_from_mapping(wrong)


def test_a_second_nightly_start_is_refused_and_leaves_the_folder_alone(
        tmp_path, monkeypatch, capsys):
    from tickr.backtest import __main__ as cli

    runs = []

    def night(*args, **kwargs):
        with pytest.raises(AlreadyRunning):  # held while the night runs
            SingleInstanceLock(tmp_path / NIGHTLY_LOCK_FILE).acquire()
        runs.append(args)
        return nightly.Outcome("", "2026-11-16", "2026-11-16", 1, 7, None)

    monkeypatch.setattr(nightly, "refuse_unfit_settings", lambda *args: None)
    monkeypatch.setattr(nightly, "run_nightly", night)
    command = ["--config", str(ROOT / "config" / "bot.toml"), "nightly", "--out", str(tmp_path)]
    kept = tmp_path / "nightly.json"
    kept.write_text("the first run's")
    with SingleInstanceLock(tmp_path / NIGHTLY_LOCK_FILE):
        assert cli.main(command) == 2
    assert not runs
    assert "another nightly fetch" in capsys.readouterr().err
    assert kept.read_text() == "the first run's"
    assert cli.main(command) == 0  # the lock ends with its holder
    assert len(runs) == 1
