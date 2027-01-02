"""Nightly: the sessions without files are added, each whole or not at all, and a night that ends
early loses nothing it has read."""

from __future__ import annotations

import json
import shutil
import tomllib
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import pytest

from tickr.backtest import nightly
from tickr.backtest.days import (
    BACKTEST_DAYS,
    each_with_before,
    read_header,
    strategy_days,
)
from tickr.backtest.errors import BacktestError
from tickr.backtest.massive import HistoryReadFailed, InstrumentPage
from tickr.backtest.rules.settings import load_settings as load_rule_settings
from tickr.backtest.settings import load_settings, settings_from_mapping
from tickr.lock import NIGHTLY_LOCK_FILE, AlreadyRunning, SingleInstanceLock

from .helpers import NY, ROOT, FakeHistory, calendar, cfg, daily_bar, flat_bars, row

SHIPPED = ROOT / "config" / "backtest.toml"
DAYS = load_rule_settings(SHIPPED).days
SESSIONS = [date(2026, 11, d) for d in (10, 11, 12, 13, 16)]  # the 16th is a Monday
FRIDAY, MONDAY = SESSIONS[-2:]
# Both of the two newest sessions are missing at first.
SETTINGS = replace(load_settings(SHIPPED), nightly_sessions=2, nightly_min_free_disk_mb=0)
HISTORY = 2


def at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), NY)


def source(**rises: dict[date, str]) -> FakeHistory:
    """FALL closes a dollar down every day, FLAT never moves.
    `rises`: a stock's daily high by day."""
    rises = rises or {"UPPER": {FRIDAY: "10.8", MONDAY: "11.2"}, "WICK": {MONDAY: "10.6"}}
    symbols = sorted({"FALL", "FLAT", *rises})
    traded: dict[date, dict] = {d: {} for d in SESSIONS}
    bars: dict[str, list] = {s: [] for s in symbols}
    for down, day in enumerate(SESSIONS):
        for symbol in symbols:
            opened = 20 - down if symbol == "FALL" else 10
            close = opened - (symbol == "FALL")
            high = rises.get(symbol, {}).get(day, str(opened))
            traded[day][symbol] = daily_bar(symbol, high=high, close=str(close))
            session = flat_bars(symbol, day, str(opened))
            session[-1] = replace(session[-1], high=Decimal(high), low=Decimal(close),
                                  close=Decimal(close))
            early = replace(session[0], start=at(day, 4, 5), volume=Decimal(7))
            bars[symbol] += [early, *session]
    return FakeHistory({None: InstrumentPage(tuple(map(row, symbols)), None)}, traded, bars)


def files(top):
    return {p.relative_to(top): p.read_bytes() for p in top.rglob("*") if p.is_file()}


def night(root, history, now, settings=SETTINGS):
    """One night whose clock stands still except for its waits."""
    clock = [now]

    def sleep(seconds: float) -> None:
        clock[0] += timedelta(seconds=seconds)

    return nightly.run_nightly(history, calendar(), cfg(), settings, DAYS, HISTORY, root,
                               lambda: clock[0], sleep, lambda _t: None)


def outcome_of(root) -> dict:
    return json.loads((root / nightly.OUTCOME).read_text())


def asked(history, kind: str) -> list:
    return [c[1] for c in history.calls if c[0] == kind]


def test_a_night_adds_the_sessions_that_have_no_files(tmp_path):
    history = source()
    outcome = night(tmp_path, history, at(MONDAY, 20))
    assert (outcome.first_day, outcome.last_day, outcome.new_sessions, outcome.cause) == (
        "2026-11-13", "2026-11-16", 2, None)
    folder = tmp_path / BACKTEST_DAYS
    assert strategy_days(folder, live=True) == [FRIDAY, MONDAY]
    found = list(each_with_before(folder, MONDAY, live=True))
    assert [stock.symbol for stock, _ in found] == ["UPPER", "WICK", "FALL"]
    upper, before = found[0]
    # The day whole, from 04:00; the sessions before it in regular hours only, as the bot's.
    assert (upper.bars[0].minute, upper.bars[0].volume, len(upper.bars)) == (245, 7, 391)
    assert (upper.previous_close, upper.close, max(b.high for b in upper.bars)) == (10, 10, 11.2)
    assert sorted(before) == SESSIONS[-3:-1]
    assert all((s[0].minute, len(s)) == (570, 390) for s in before.values())
    header = read_header(folder, MONDAY, live=True)
    assert (header.rose, header.fell, header.unchanged, header.stocks) == (0, 1, 3, 3)
    assert header.whole_day is False and header.previous_day == FRIDAY.isoformat()
    # Only the chosen stocks' minutes were read, and each market day once.
    assert asked(history, "minutes") == ["FALL", "UPPER", "FALL", "UPPER", "WICK"]
    assert sorted(set(asked(history, "daily"))) == SESSIONS[-3:]
    assert len(asked(history, "daily")) == 2 * 3  # as traded and adjusted
    assert sorted(p.name for p in tmp_path.iterdir()) == [BACKTEST_DAYS, nightly.OUTCOME]
    # Later the same evening there is nothing new: no request at all.
    again = source()
    assert night(tmp_path, again, at(MONDAY, 23)).new_sessions == 0 and again.requests == 0
    assert outcome_of(tmp_path)["last_day"] == MONDAY.isoformat()


def test_half_days_have_no_files_but_give_the_previous_close(tmp_path):
    days = [date(2026, 11, d) for d in (23, 24, 25, 27, 30)]  # the 27th closes at 13:00
    history = FakeHistory(
        {None: InstrumentPage((row("UPPER"),), None)},
        {d: {"UPPER": daily_bar("UPPER", high="11")} for d in days},
        {"UPPER": [replace(b, high=Decimal(11)) for d in days for b in flat_bars("UPPER", d)]})
    night(tmp_path, history, at(days[-1], 20), replace(SETTINGS, nightly_sessions=3))
    folder = tmp_path / BACKTEST_DAYS
    assert strategy_days(folder, live=True) == [days[2], days[4]]
    ((_, before),) = each_with_before(folder, days[4], live=True)
    assert {d: len(bars) for d, bars in before.items()} == {days[2]: 390, days[3]: 210}


def test_the_shipped_settings_start_a_folder(tmp_path):
    shipped = replace(load_settings(SHIPPED), nightly_min_free_disk_mb=0)
    history = source()

    class Always(dict):
        def __missing__(self, day):
            return history.traded[MONDAY]

    everyday = FakeHistory(history.pages, Always(), {"UPPER": [
        replace(b, high=Decimal(12)) for n in range(60) for d in [MONDAY - timedelta(days=n)]
        for b in flat_bars("UPPER", d, count=390)]})
    outcome = night(tmp_path, everyday, at(MONDAY, 20), shipped)
    assert outcome.new_sessions == shipped.nightly_sessions
    assert outcome.last_day == MONDAY.isoformat()


def market(**bars) -> nightly._Market:
    return nightly._Market(bars, dict(bars))


def test_a_day_is_chosen_from_the_daily_bars_of_the_whole_market():
    names = ("CALM", "CHEAP", "DEEP", "FELL", "FUND", "SPLIT", "THIN", "UPPER", "ZERO")
    before = market(**{s: daily_bar(s) for s in names})
    now = {"CALM": daily_bar("CALM", high="10.49", close="10.2"),
           "CHEAP": replace(daily_bar("CHEAP"), high=Decimal("0.9"), close=Decimal("0.5")),
           "DEEP": daily_bar("DEEP", close="5"), "FELL": daily_bar("FELL", close="9"),
           "FUND": daily_bar("FUND", high="20", close="20"),
           "NEW": daily_bar("NEW", high="20", close="20"),
           "SPLIT": daily_bar("SPLIT", high="100", close="100"),
           "THIN": daily_bar("THIN", high="20", close="20", volume="10"),
           "UPPER": daily_bar("UPPER", high="10.5"), "ZERO": daily_bar("ZERO", high="20")}
    before.adjusted["SPLIT"] = replace(daily_bar("SPLIT"), close=Decimal(100))
    listed = frozenset(now) - {"FUND"}
    today = market(**now)
    # A split-adjusted close of zero says nothing about a split: the stock is left out.
    today.adjusted["ZERO"] = replace(daily_bar("ZERO"), close=Decimal(0))
    found = nightly.choose(replace(DAYS, losers_kept=1), 2.0, listed, before, today)
    # A day's rise is measured at its high; the deepest fall is the one loser kept.
    assert found.symbols == ("DEEP", "UPPER")
    assert (found.rose, found.fell, found.unchanged, found.split_skipped) == (2, 3, 1, 1)


def test_a_stock_without_a_previous_session_or_with_an_impossible_price_is_left_out(tmp_path):
    history = source(UPPER={MONDAY: "11"}, GAP={MONDAY: "11"}, ZERO={MONDAY: "11"})
    history.minutes["GAP"] = [b for b in history.minutes["GAP"]
                              if b.start.astimezone(NY).date() != FRIDAY]
    history.minutes["ZERO"][-1] = replace(history.minutes["ZERO"][-1], low=Decimal(0))
    night(tmp_path, history, at(MONDAY, 20), replace(SETTINGS, nightly_sessions=1))
    kept = [s.symbol for s, _ in each_with_before(tmp_path / BACKTEST_DAYS, MONDAY, live=True)]
    assert kept == ["UPPER", "FALL"]


def test_refusals_read_and_change_nothing(tmp_path):
    night(tmp_path, source(), at(MONDAY, 20))
    kept = files(tmp_path / BACKTEST_DAYS)
    tuesday = MONDAY + timedelta(days=1)
    history = source()
    # The bot's trading day is 04:00 to 20:00; a night also stops 120 minutes before 04:00.
    for hour, minute, cause in ((4, 0, "trading day"), (10, 0, "trading day"),
                                (19, 59, "trading day"), (3, 59, "before the next session"),
                                (2, 30, "before the next session")):
        with pytest.raises(BacktestError, match=cause):
            night(tmp_path, history, at(tuesday, hour, minute))
        assert cause in outcome_of(tmp_path)["cause"]
    assert history.requests == 0 and files(tmp_path / BACKTEST_DAYS) == kept


class _Failing(FakeHistory):
    """Reads of one kind that fail after the first `allowed` were answered, `failures` times."""

    def __init__(self, base: FakeHistory, kind: str, allowed: int, failures: int,
                 failure: HistoryReadFailed) -> None:
        super().__init__(base.pages, base.traded, base.minutes, base.adjusted)
        self.kind, self.allowed, self.failures, self.failure = kind, allowed, failures, failure

    def _check(self, kind: str) -> None:
        if kind == self.kind and not self.allowed and self.failures:
            self.failures -= 1
            self.requests += 1
            raise self.failure
        self.allowed -= kind == self.kind and self.allowed > 0

    def market_day(self, day, adjusted):
        self._check("daily")
        return super().market_day(day, adjusted)

    def minute_bars(self, symbol, start, end):
        self._check("minutes")
        return super().minute_bars(symbol, start, end)


NO_ANSWER = HistoryReadFailed("daily", "no answer", True)
LIMITED = HistoryReadFailed("minutes", "HTTP 429", True, limited=True)


def test_a_read_with_no_answer_is_read_again_and_the_night_completes(tmp_path):
    history = _Failing(source(), "daily", 0, 1, NO_ANSWER)
    assert night(tmp_path, history, at(MONDAY, 20)).new_sessions == 2


def test_the_deadline_stops_the_wait_after_a_failed_read(tmp_path):
    long_wait = replace(SETTINGS, read_failure_wait_seconds=int(timedelta(hours=14)
                                                                .total_seconds()))
    history = _Failing(source(), "daily", 0, 1, NO_ANSWER)
    with pytest.raises(BacktestError, match="before the next session"):
        night(tmp_path, history, at(MONDAY, 20), long_wait)
    assert history.requests == 1 + len(cfg().massive.stock_types)
    assert strategy_days(tmp_path / BACKTEST_DAYS, live=True) == []


@pytest.mark.parametrize("allowed", [1, 3])  # in the first missing day, and in the second
def test_a_night_ended_by_the_request_limit_keeps_what_it_read(tmp_path, allowed):
    whole = source()
    night(tmp_path / "whole", whole, at(MONDAY, 20))
    root = tmp_path / "cut"
    with pytest.raises(BacktestError, match="HTTP 429"):
        night(root, _Failing(source(), "minutes", allowed, 99, LIMITED), at(MONDAY, 20))
    assert len(strategy_days(root / BACKTEST_DAYS, live=True)) == (allowed > 2)
    # A start inside the trading day is refused and loses nothing.
    with pytest.raises(BacktestError, match="trading day"):
        night(root, source(), at(MONDAY + timedelta(days=1), 10))
    # A line cut short by a kill is read again; the whole ones before it are not.
    (step,) = (root / nightly.STEP).iterdir()
    step.write_text(step.read_text() + 'UPPER\t{"2026-11-1')
    rest = source()
    night(root, rest, at(MONDAY, 23))
    assert asked(rest, "minutes") == asked(whole, "minutes")[allowed:]
    assert files(root / BACKTEST_DAYS) == files(tmp_path / "whole" / BACKTEST_DAYS)
    assert sorted(p.name for p in root.iterdir()) == [BACKTEST_DAYS, nightly.OUTCOME]


def test_a_night_out_of_time_keeps_its_finished_days_and_the_next_one_goes_on(tmp_path):
    clock = [at(MONDAY, 20)]

    class Slow(FakeHistory):
        """Each minute read takes two hours: the first day fits before 02:00, not the second."""

        def minute_bars(self, symbol, start, end):
            clock[0] += timedelta(hours=2)
            return super().minute_bars(symbol, start, end)

    def run(history):
        return nightly.run_nightly(history, calendar(), cfg(), SETTINGS, DAYS, HISTORY, tmp_path,
                                   lambda: clock[0], lambda _s: None, lambda _t: None)

    base = source()
    first = run(Slow(base.pages, base.traded, base.minutes))
    assert (first.first_day, first.last_day, first.new_sessions, first.cause) == (
        "2026-11-13", "2026-11-13", 1, None)
    clock[0] = at(MONDAY + timedelta(days=1), 0, 30)
    rest = source()
    second = run(rest)
    assert (second.first_day, second.last_day) == ("2026-11-16", "2026-11-16")
    assert asked(rest, "minutes") == ["UPPER", "WICK"]  # FALL was read before the stop


def test_a_day_with_only_one_of_its_files_is_read_again(tmp_path):
    night(tmp_path, source(), at(MONDAY, 20))
    folder = tmp_path / BACKTEST_DAYS
    kept = files(folder)
    (folder / f"{MONDAY}.jsonl.gz").unlink()
    assert night(tmp_path, source(), at(MONDAY, 23)).new_sessions == 1
    assert files(folder) == kept


@pytest.mark.parametrize(("key", "value", "cause"), [
    ("nightly_sessions", lambda c: c.api.lab_replay_sessions - 1, "lab_replay_sessions"),
    ("nightly_min_free_disk_mb", lambda c: c.runtime.min_free_disk_mb, "min_free_disk_mb"),
])
def test_settings_that_do_not_fit_the_bot_are_refused_with_their_cause(tmp_path, key, value,
                                                                       cause):
    shipped = load_settings(SHIPPED)
    nightly.refuse_unfit_settings(cfg(), shipped, tmp_path, lambda: at(MONDAY, 20))
    assert not (tmp_path / nightly.OUTCOME).exists()
    unfit = replace(shipped, **{key: value(cfg())})
    with pytest.raises(BacktestError, match=cause):
        nightly.refuse_unfit_settings(cfg(), unfit, tmp_path, lambda: at(MONDAY, 20))
    assert cause in json.loads((tmp_path / nightly.OUTCOME).read_text())["cause"]


def test_a_disk_that_fills_up_stops_the_night_and_frees_what_it_read(tmp_path, monkeypatch):
    history = source()
    usage = shutil.disk_usage(tmp_path)
    floor = replace(SETTINGS, nightly_min_free_disk_mb=5000)
    # Plenty until one stock of the second day is read.
    monkeypatch.setattr(nightly.shutil, "disk_usage", lambda _p: usage._replace(
        free=(4999 if len(asked(history, "minutes")) == 3 else 9000) * 1024 ** 2))
    with pytest.raises(BacktestError, match="4999 MB free"):
        night(tmp_path, history, at(MONDAY, 20), floor)
    assert sorted(p.name for p in tmp_path.iterdir()) == [BACKTEST_DAYS, nightly.OUTCOME]
    outcome = outcome_of(tmp_path)
    assert (outcome["last_day"], outcome["new_sessions"]) == ("2026-11-13", 1)
    assert "4999 MB free" in outcome["cause"]


def test_a_settings_file_with_a_table_missing_or_unknown_is_refused():
    with open(SHIPPED, "rb") as handle:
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
