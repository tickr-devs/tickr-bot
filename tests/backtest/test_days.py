"""The sessions before a day: the second file, which only a strategy's replay reads."""

from __future__ import annotations

import gzip
import json
from datetime import date

import pytest

from tickr.backtest.days import (
    BACKTEST_DAYS,
    before_path,
    day_path,
    each_with_before,
    list_days,
    strategy_days,
    write_before,
)
from tickr.backtest.errors import BacktestRefused

from .helpers import flat_bars, packed, write_strategy_day

BEFORE, DAY = date(2026, 11, 12), date(2026, 11, 13)
SEALED = date(2026, 7, 1)


def bars(symbol: str) -> list:
    return [b for d in (BEFORE, DAY) for b in flat_bars(symbol, d, count=3)]


@pytest.fixture
def folder(tmp_path):
    write_strategy_day(tmp_path, DAY, {"AAA": bars("AAA"), "NEW": flat_bars("NEW", DAY, count=3)})
    return tmp_path / BACKTEST_DAYS


def test_each_stock_comes_back_with_its_sessions_before(folder):
    (first, before), (new, none) = each_with_before(folder, DAY)
    assert (first.symbol, before) == ("AAA", {BEFORE: packed(flat_bars("AAA", BEFORE, count=3))})
    assert (new.symbol, none) == ("NEW", {})


def test_a_strategy_needs_both_files_and_the_rules_only_the_day(folder):
    assert strategy_days(folder) == list_days(folder) == [DAY]
    before_path(folder, DAY).unlink()
    assert strategy_days(folder) == [] and list_days(folder) == [DAY]
    with pytest.raises(BacktestRefused, match="day_missing"):
        list(each_with_before(folder, DAY))
    assert strategy_days(folder / "nowhere") == []


def test_a_file_that_does_not_fit_its_day_is_refused(folder):
    path = before_path(folder, DAY)
    whole = gzip.decompress(path.read_bytes()).decode().splitlines()
    late = json.dumps({**json.loads(whole[0]), "sessions": {
        DAY.isoformat(): json.loads(whole[0])["sessions"][BEFORE.isoformat()]}})
    for lines in (whole[:1], whole[::-1], [*whole, whole[1]], [late, whole[1]], ["[]", whole[1]],
                  [whole[0].replace('":[', '":[1,'), whole[1]],
                  [whole[0].replace(BEFORE.isoformat(), "x"), whole[1]]):
        path.write_bytes(gzip.compress(("\n".join(lines) + "\n").encode()))
        with pytest.raises(BacktestRefused, match="day_unreadable"):
            list(each_with_before(folder, DAY))
    path.write_bytes(path.read_bytes()[:-9])
    with pytest.raises(BacktestRefused, match="day_unreadable"):
        list(each_with_before(folder, DAY))


def test_only_a_live_command_sees_sealed_days_and_sealed_sessions_before(tmp_path):
    after = date(2026, 8, 17)  # the first open day: its sessions before are sealed
    friday = date(2026, 8, 14)
    write_strategy_day(tmp_path, SEALED, {"AAA": flat_bars("AAA", SEALED, count=3)})
    write_strategy_day(tmp_path, after, {
        "AAA": [b for d in (friday, after) for b in flat_bars("AAA", d, count=3)]})
    folder = tmp_path / BACKTEST_DAYS
    assert strategy_days(folder) == [after]
    assert strategy_days(folder, live=True) == [SEALED, after]
    for day in (SEALED, after):
        assert list(each_with_before(folder, day, live=True))
        with pytest.raises(BacktestRefused, match="sealed_window"):
            list(each_with_before(folder, day))
    with pytest.raises(BacktestRefused, match="sealed_window"):
        write_before(folder, after, [("AAA", {friday: ()})])
    assert day_path(folder, after).exists()
