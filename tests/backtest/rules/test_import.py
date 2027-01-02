"""Day files: what goes in, what is refused, and that a day reads back as it was written."""

from __future__ import annotations

import gzip
import json
import tomllib
from datetime import date
from pathlib import Path

import pytest

from tickr.backtest import __main__ as cli
from tickr.backtest.days import (
    Bar,
    each_stock,
    each_with_before,
    list_days,
    read_day,
    read_header,
    strategy_days,
)
from tickr.backtest.errors import BacktestRefused
from tickr.backtest.rules import importer
from tickr.backtest.rules.importer import Inputs, import_days, plan
from tickr.backtest.rules.settings import settings_from_mapping
from tickr.research.errors import ResearchError

from .helpers import BEFORE, DAY, NEXT, ROOT, SETTINGS, flat, write_bars, write_lists

NAN, INF = float("nan"), float("inf")


def spike(low: float, high: float) -> list:
    return [(575, low, high, low, low, 300_000)]


@pytest.fixture
def market(tmp_path) -> Inputs:
    """UP closes +20%, WICK only touches +6%, CALM +2%, DOWN -10%, SMALL +50% on few shares,
    PENNY +100% under a dollar, FUND is not in the types, SPLIT splits on the day, NEW has no
    previous close."""
    bars = tmp_path / "bars"
    before = {s: flat(10.0) for s in ("UP", "WICK", "CALM", "DOWN", "SMALL", "FUND", "SPLIT")}
    before["PENNY"] = flat(0.2)
    # A late trade is not the previous close.
    before["UP"] += [(1000, 50.0, 50.0, 50.0, 50.0, 100)]
    write_bars(bars, BEFORE, before)
    write_bars(bars, DAY, {
        "CALM": flat(10.2), "WICK": flat(10.0) + spike(10.0, 10.6), "DOWN": flat(9.0),
        "UP": [(200, 1.0, 1.0, 1.0, 1.0, 5), (240, 11.0, 11.5, 10.9, 11.2507, 7)] + flat(12.0)
        + [(1199, 12.5, 12.5, 12.5, 12.5, 9), (1200, 99.0, 99.0, 99.0, 99.0, 9)],
        "SMALL": flat(15.0, shares=10), "PENNY": flat(0.4, shares=9_000_000), "FUND": flat(20.0),
        "SPLIT": flat(100.0), "NEW": flat(30.0)}, nested=True)
    types, splits = write_lists(
        tmp_path, ["UP", "WICK", "CALM", "DOWN", "SMALL", "PENNY", "SPLIT", "NEW"],
        [("SPLIT", DAY, 10, 1), ("UP", NEXT, 1, 2), ("WICK", DAY, 1, 1)])
    return Inputs(bars, splits, types)


def run(market: Inputs, out: Path, first: date = DAY, last: date = DAY,
        sessions: int = 2) -> int:
    return import_days(SETTINGS, market, first, last, out, sessions, lambda line: None)


def test_a_day_keeps_the_risers_and_the_losers_and_counts_the_rest(market, tmp_path):
    out = tmp_path / "days"
    assert run(market, out) == 1
    header, stocks = read_day(out, DAY)
    assert [s.symbol for s in stocks] == ["UP", "WICK", "DOWN"]
    assert [round(s.change_percent, 6) for s in stocks] == [20, 0, -10]
    assert (header.rose, header.fell, header.unchanged, header.split_skipped) == (4, 1, 1, 1)
    assert header == read_header(out, DAY) and header.previous_day == BEFORE.isoformat()
    assert list_days(out) == [DAY]


def test_bars_come_back_as_they_were_within_the_hours_of_the_file(market, tmp_path):
    run(market, tmp_path / "days")
    bars = read_day(tmp_path / "days", DAY)[1][0].bars
    assert bars[0] == Bar(240, 11.0, 11.5, 10.9, 11.2507, 7)
    assert [b.minute for b in bars] == [240, *range(570, 575), 1199]


def test_prices_are_rounded_once_before_anything_is_computed(market, tmp_path):
    write_bars(market.bars, BEFORE, {"UP": flat(10.00004)})
    write_bars(market.bars, DAY, {"UP": flat(10.49996)}, nested=True)
    run(market, tmp_path / "days")
    (stock,) = read_day(tmp_path / "days", DAY)[1]
    assert (stock.previous_close, stock.close) == (10.0, 10.5)
    assert stock.bars[-1].close == stock.close == stock.bars[-1].high


def test_a_stock_halted_through_regular_hours_is_kept_with_its_last_trade(market, tmp_path):
    write_bars(market.bars, DAY, {"UP": flat(13.0, range(240, 245)), "CALM": flat(10.2)},
               nested=True)
    write_bars(market.bars, NEXT, {"UP": flat(14.0), "CALM": flat(11.0)})
    run(market, tmp_path / "days", DAY, NEXT)
    header, stocks = read_day(tmp_path / "days", DAY)
    assert [(s.symbol, s.close) for s in stocks] == [("UP", 13.0)]
    assert (header.rose, header.fell) == (2, 0)
    # It had no regular close, so the next day has nothing to measure it from.
    assert [s.symbol for s in read_day(tmp_path / "days", NEXT)[1]] == ["CALM"]


def test_the_sessions_before_a_day_go_beside_it_in_regular_hours_only(market, tmp_path):
    first = date(2024, 1, 2)
    write_bars(market.bars, first, {"UP": [(300, 9.0, 9.0, 9.0, 9.0, 1)] + flat(9.5),
                                    "WICK": flat(10.0)})
    out = tmp_path / "days"
    run(market, out)
    assert strategy_days(out) == [DAY]
    found = {stock.symbol: before for stock, before in each_with_before(out, DAY)}
    assert set(found) == {"UP", "WICK", "DOWN"}
    assert {d: (len(b), b[-1].close) for d, b in found["UP"].items()} == {
        first: (5, 9.5), BEFORE: (5, 10.0)}
    assert set(found["DOWN"]) == {BEFORE}  # it did not trade on the first


def test_a_split_hides_the_sessions_before_it(market, tmp_path):
    first = date(2024, 1, 2)
    write_bars(market.bars, first, {"UP": flat(100.0)})
    types, splits = write_lists(tmp_path, ["UP", "DOWN"], [("UP", BEFORE, 1, 10)])
    run(Inputs(market.bars, splits, types), tmp_path / "days")
    found = {s.symbol: set(b) for s, b in each_with_before(tmp_path / "days", DAY)}
    assert found == {"UP": {BEFORE}, "DOWN": {BEFORE}}


def test_a_day_without_every_session_before_it_is_for_rules_only(market, tmp_path):
    out, said = tmp_path / "days", []
    import_days(SETTINGS, market, DAY, DAY, out, 2, said.append)
    assert list_days(out) == [DAY] and strategy_days(out) == []
    assert said[0].endswith("no sessions before it: for rules only")


def test_a_sealed_session_before_a_day_is_not_opened(tmp_path):
    """The Friday before is the last day of a sealed range."""
    friday, monday, tuesday = date(2026, 8, 14), date(2026, 8, 17), date(2026, 8, 18)
    for day, price in ((friday, 9.0), (monday, 10.0), (tuesday, 12.0)):
        write_bars(tmp_path / "bars", day, {"UP": flat(price)})
    types, splits = write_lists(tmp_path, ["UP"])
    inputs, out = Inputs(tmp_path / "bars", splits, types), tmp_path / "days"
    run(inputs, out, tuesday, tuesday)
    assert list_days(out) == [tuesday] and strategy_days(out) == []
    run(inputs, out, tuesday, tuesday, sessions=1)
    assert strategy_days(out) == [tuesday]


def test_a_session_older_than_the_list_of_early_closes_is_not_used(market, tmp_path):
    for day in (date(2023, 12, 29), date(2024, 1, 2)):
        write_bars(market.bars, day, {"UP": flat(9.5)})
    run(market, tmp_path / "days", sessions=3)
    assert list_days(tmp_path / "days") == [DAY] and strategy_days(tmp_path / "days") == []


def test_the_next_day_takes_the_sessions_already_read(market, tmp_path):
    write_bars(market.bars, date(2024, 1, 2), {"WICK": flat(9.5)})
    write_bars(market.bars, NEXT, {"WICK": flat(11.0), "DOWN": flat(8.0)})
    out = tmp_path / "days"
    assert run(market, out, DAY, NEXT) == 2
    assert strategy_days(out) == [DAY, NEXT]
    found = {s.symbol: {d: [b.close for b in bars] for d, bars in before.items()}
             for s, before in each_with_before(out, NEXT)}
    assert found == {"WICK": {BEFORE: [10.0] * 5, DAY: [10.0] * 6},
                     "DOWN": {BEFORE: [10.0] * 5, DAY: [9.0] * 5}}


def test_without_sessions_asked_for_a_day_still_gets_the_one_before(market, tmp_path):
    run(market, tmp_path / "days", sessions=0)
    found = [set(before) for _, before in each_with_before(tmp_path / "days", DAY)]
    assert found == [{BEFORE}] * 3


def test_a_day_built_again_without_its_sessions_keeps_no_old_ones(market, tmp_path):
    older = write_bars(market.bars, date(2024, 1, 2), {"UP": flat(9.5)})
    out = tmp_path / "days"
    run(market, out)
    (out / f"{DAY}.jsonl.gz").unlink()
    older.unlink()
    run(market, out)
    assert list_days(out) == [DAY] and strategy_days(out) == []


def test_a_day_gets_its_sessions_once_they_are_there(market, tmp_path):
    out = tmp_path / "days"
    assert (run(market, out), run(market, out)) == (1, 0)
    write_bars(market.bars, date(2024, 1, 2), {"UP": flat(9.5)})
    assert (run(market, out), run(market, out)) == (1, 0)
    assert strategy_days(out) == [DAY]


def test_a_stop_between_the_two_files_leaves_the_day_to_be_built_again(
        market, tmp_path, monkeypatch):
    out = tmp_path / "days"
    run(market, out)
    write_bars(market.bars, date(2024, 1, 2), {"UP": flat(9.5)})

    def full_disk(*_):
        raise OSError("no space")

    with monkeypatch.context() as broken, pytest.raises(OSError, match="no space"):
        broken.setattr(importer, "write_day", full_disk)
        run(market, out)
    assert list_days(out) == strategy_days(out) == []
    assert run(market, out) == 1
    assert strategy_days(out) == [DAY]
    assert [stock.symbol for stock, _ in each_with_before(out, DAY)] \
        == [stock.symbol for stock in each_stock(out, DAY)]


def test_only_the_deepest_falls_are_kept(market, tmp_path):
    fewer = {**_file(), "days": {**_table(), "losers_kept": 0}}
    import_days(settings_from_mapping(fewer).days, market, DAY, DAY, tmp_path / "d", 1,
                lambda line: None)
    assert [s.symbol for s in read_day(tmp_path / "d", DAY)[1]] == ["UP", "WICK"]


def test_a_second_import_writes_only_what_is_missing_and_the_same_bytes(market, tmp_path):
    out = tmp_path / "days"
    run(market, out)
    path = next(out.iterdir())
    first = path.read_bytes()
    assert run(market, out) == 0
    path.unlink()
    assert run(market, out) == 1 and path.read_bytes() == first


def test_the_previous_close_after_an_early_close_is_the_thirteen_oclock_one(tmp_path):
    early, day = date(2024, 7, 3), date(2024, 7, 5)
    bars = tmp_path / "bars"
    write_bars(bars, early, {"UP": flat(10.0) + [(800, 20.0, 20.0, 20.0, 20.0, 5)]})
    write_bars(bars, day, {"UP": flat(12.0)})
    types, splits = write_lists(tmp_path, ["UP"])
    assert plan(SETTINGS, early, day) == [(early, day)]
    import_days(SETTINGS, Inputs(bars, splits, types), early, day, tmp_path / "d", 1,
                lambda line: None)
    assert read_day(tmp_path / "d", day)[1][0].previous_close == 10.0


def test_a_missing_session_file_stops_the_import(market, tmp_path):
    with pytest.raises(BacktestRefused, match="bars_missing: 2024-01-05"):
        run(market, tmp_path / "days", DAY, NEXT)
    (market.bars / f"{BEFORE}.csv.gz").unlink()
    with pytest.raises(BacktestRefused, match="bars_missing: 2024-01-03"):
        run(market, tmp_path / "other")


@pytest.mark.parametrize("row", [
    (575, 10.0, 9.0, 8.0, 10.0, 5), (575, 10.0, 10.0, 0.0, 10.0, 5),
    (575, 10.0, 10.0, 10.0, 10.0, -5), (574, 10.0, 10.0, 10.0, 10.0, 5),
    (1500, 10.0, 10.0, 10.0, 10.0, 5), (575.5, 10.0, 10.0, 10.0, 10.0, 5),
    *[(575, *[NAN if i == at else 10.0 for i in range(4)], 5) for at in range(4)],
    (575, 10.0, INF, 10.0, 10.0, 5), (575, 10.0, 10.0, 10.0, 10.0, INF),
    (575, 10.0, 10.0, 10.0, 10.0, NAN), (575, 10.0, 10.0, 0.00004, 10.0, 5)])
def test_a_bar_that_cannot_be_refuses_the_file(market, tmp_path, row):
    if row[0] == 575.5:
        path = write_bars(market.bars, BEFORE, {"UP": flat(10.0)})
        text = gzip.decompress(path.read_bytes()).decode().replace("0000000000,1", "0000000001,1")
        path.write_bytes(gzip.compress(text.encode()))
    else:
        write_bars(market.bars, BEFORE, {"UP": flat(10.0) + [row]})
    with pytest.raises(BacktestRefused, match="bars_unreadable"):
        run(market, tmp_path / "days")


def test_a_cut_or_foreign_minute_file_is_refused(market, tmp_path):
    path = market.bars / f"{BEFORE}.csv.gz"
    path.write_bytes(path.read_bytes()[:-20])
    with pytest.raises(BacktestRefused, match="bars_unreadable"):
        run(market, tmp_path / "days")
    write_bars(market.bars, BEFORE, {}, header="ticker,price")
    with pytest.raises(BacktestRefused, match="columns"):
        run(market, tmp_path / "days")


def test_a_damaged_day_file_is_refused_never_read_as_a_smaller_day(market, tmp_path):
    out = tmp_path / "days"
    run(market, out)
    path = next(out.iterdir())
    whole = path.read_bytes()
    lines = gzip.decompress(whole).decode().splitlines()
    for broken in (whole[:-12], gzip.compress("\n".join(lines[:-1]).encode()),
                   gzip.compress(b""), gzip.compress(b"{}\n"), b"text",
                   gzip.compress("\n".join([*lines[:-1], lines[-2]]).encode()),
                   gzip.compress("\n".join([*lines, lines[-1]]).encode()),
                   gzip.compress("\n".join(lines).replace('"bars":[', '"bars":[1,').encode())):
        path.write_bytes(broken)
        with pytest.raises(BacktestRefused, match="day_unreadable"):
            read_day(out, DAY)
        with pytest.raises(BacktestRefused, match="day_unreadable"):
            list(each_stock(out, DAY))

    def changed(line: int, **values: object) -> bytes:
        new = {k: v for k, v in {**json.loads(lines[line]), **values}.items() if v is not ...}
        return gzip.compress("\n".join(
            [*lines[:line], json.dumps(new), *lines[line + 1:]]).encode())
    for line, values in [
            *[(0, {k: v}) for k, v in (("rose", "many"), ("fell", True), ("unchanged", -1),
                                       ("min_price_usd", NAN), ("previous_day", "x"),
                                       ("previous_day", DAY.isoformat()))],
            *[(1, {"close": v}) for v in (None, "x", 0, NAN, INF, True, ...)],
            (1, {"symbol": ["A"]}), (1, {"symbol": ""}), (1, {"previous_close": True}),
            (1, {"extra": 1}), (1, {"bars": []}), (1, {"bars": {}}),
            (1, {"bars": [1500, 100000, 0, 0, 0, 1]}), (1, {"bars": [600, 100000, 5, 0, 0, 1]})]:
        path.write_bytes(changed(line, **values))
        with pytest.raises(BacktestRefused, match="day_unreadable"):
            read_day(out, DAY)
    with pytest.raises(BacktestRefused, match="day_missing"):
        read_day(out, NEXT)


def test_sealed_days_are_refused_and_never_listed(market, tmp_path):
    out = tmp_path / "days"
    run(market, out)
    sealed = date(2026, 7, 1)
    (out / f"{sealed}.jsonl.gz").write_bytes(next(out.iterdir()).read_bytes())
    assert list_days(out) == [DAY]
    for read in (read_day, read_header):
        with pytest.raises(BacktestRefused, match="sealed_window"):
            read(out, sealed)
    assert list_days(tmp_path / "nowhere") == []


def test_the_command_refuses_a_range_it_may_not_build(market, tmp_path, capsys):
    def command(first: str, last: str) -> int:
        return cli.main(["--config", str(ROOT / "config" / "bot.toml"), "rules-import",
                         "--bars", str(market.bars), "--splits", str(market.splits),
                         "--types", str(market.types), "--from", first, "--to", last,
                         "--out", str(tmp_path / "days")])
    assert command("2024-01-04", "2024-01-04") == 0
    assert "2024-01-04: 3 stocks, 4 rose, 1 fell" in capsys.readouterr().out
    for first, last, cause in (("2026-06-29", "2026-07-02", "sealed_window"),
                               ("2023-12-29", "2024-01-03", "range_invalid"),
                               ("2024-01-05", "2024-01-04", "range_invalid")):
        assert command(first, last) == 2
        assert cause in capsys.readouterr().err


def test_a_day_whose_previous_session_is_sealed_is_refused():
    after = date(2026, 8, 17)
    assert plan(SETTINGS, date(2026, 8, 18), date(2026, 8, 18)) == [(after, date(2026, 8, 18))]
    with pytest.raises(ResearchError, match="sealed_window"):
        plan(SETTINGS, after, after)


def _file() -> dict:
    return tomllib.loads((ROOT / "config" / "backtest.toml").read_text("utf-8"))


def _table() -> dict:
    return _file()["days"]


@pytest.mark.parametrize("change", [
    {"min_price_usd": 0}, {"min_high_percent": True}, {"losers_kept": -1}, {"losers_kept": 1.5},
    {"first_minute": "4:00"}, {"first_minute": "24:00"}, {"regular_open": "20:30"},
    {"early_closes": ["2024-07-03"]}, {"first_day": "2024-01-01"}, {"surprise": 1}])
def test_wrong_settings_are_refused(change):
    with pytest.raises(BacktestRefused, match="settings_invalid"):
        settings_from_mapping({**_file(), "days": {**_table(), **change}})


@pytest.mark.parametrize("change", [
    {"results_mb": 0}, {"results_mb": -1}, {"results_mb": 1.5}, {"results_mb": True},
    {"results_mb": "1"}, {"surprise": 1}, {"run_niceness": 20}, {"run_niceness": 0},
    {"line_points": 1}, {"backtest_outside_session_only": 1}])
def test_wrong_settings_of_runs_are_refused(change):
    with pytest.raises(BacktestRefused, match="settings_invalid"):
        settings_from_mapping({**_file(), "runs": {**_file()["runs"], **change}})


def test_a_missing_key_and_a_missing_or_extra_table_are_refused():
    file = _file()
    short = {k: v for k, v in file["runs"].items() if k != "results_mb"}
    for data in ({**file, "runs": short}, {**file, "more": {}},
                 {k: v for k, v in file.items() if k != "runs"}):
        with pytest.raises(BacktestRefused, match="settings_invalid"):
            settings_from_mapping(data)
