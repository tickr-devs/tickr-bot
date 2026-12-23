"""The tick features from a tail of the day equal the pinned code on the whole day, bit for bit,
however the symbols enter and however many minutes one close covers."""

from __future__ import annotations

import model_inputs as inputs
import numpy as np
import pandas as pd
import pytest

from tickr.model.errors import ModelRefused
from tickr.model.features import full, tick_windows

DAY = "2024-03-06"
SYMBOLS = ["NA", "AAA", "BBB", "CCC", "DDD", "EEE"]
ENTER = 4  # symbols a run: fewer than SYMBOLS, so an entry takes more than one
LAST = 140  # table minutes 0 .. 140
MINUTE_ZERO = inputs.DAY_MINUTE_ZERO


@pytest.fixture(scope="module")
def day(tmp_path_factory):
    """The day's tick table (with quote-less minutes, missing values and rows before 04:00) and
    the pinned code's features of every (symbol, minute) from the whole table."""
    import duckdb

    root = tmp_path_factory.mktemp("tk")
    source = inputs.tick_file(root / "made.parquet", SYMBOLS, range(-20, LAST + 1))
    con = duckdb.connect()
    rows = con.execute(f"SELECT * FROM read_parquet('{source}') ORDER BY sym, m").df()
    rs = np.random.RandomState(5)
    for c in ("qbid", "qask", "qbd", "qad", "tlast", "tburst", "qspr", "tbuy"):
        rows.loc[rs.rand(len(rows)) < 0.3, c] = np.nan
    rows.loc[rs.rand(len(rows)) < 0.3, "qn"] = 0
    # DDD has no trade or quote between minutes 20 and 80: longer than every window
    rows = rows[~((rows.sym == "DDD") & rows.m.between(MINUTE_ZERO + 20, MINUTE_ZERO + 80))]
    rows = rows.reset_index(drop=True)
    (root / DAY[:4]).mkdir()
    path = root / DAY[:4] / f"{DAY}.parquet"
    con.close()
    inputs.write_ticks(rows, path)
    code = full.live_context(inputs.market_day(DAY)).code
    want = pd.DataFrame([(s, m) for m in range(LAST + 1) for s in SYMBOLS], columns=["sym", "m"])
    code.tk.Tick(str(root)).add(want, DAY)
    code.tk2.add(want, str(path))
    return code, rows, want


def equal(day, tail, minute, symbols=SYMBOLS):
    code, _, want = day
    want = want[(want.m == minute) & want.sym.isin(symbols)].set_index("sym").loc[symbols]
    got = tail.values(symbols)
    assert set(got) == {*code.tk.TKCOLS, *code.tk2.TK2COLS, "q_age"}
    for c, values in got.items():
        if c == "q_age":
            continue  # the last test
        if symbols != SYMBOLS and c.startswith("kr_"):
            continue  # places among other symbols than the whole table's
        assert values.dtype == np.float32
        np.testing.assert_array_equal(values, want[c].to_numpy(), err_msg=f"{c} at {minute}")


def between(rows, after, minute):
    return rows[(rows.m > MINUTE_ZERO + after) & (rows.m <= MINUTE_ZERO + minute)]


def test_every_minute_equals_the_whole_day(day):
    code, rows, _ = day
    tail = tick_windows.windows(code, ENTER)
    tail.add(rows[rows.m <= MINUTE_ZERO], 0, SYMBOLS)
    equal(day, tail, 0)
    for m in range(1, LAST + 1):
        tail.add(between(rows, m - 1, m), m)
        equal(day, tail, m)
    assert len(tail.rows) <= len(SYMBOLS) * tick_windows.SPAN


@pytest.mark.parametrize("closes", [[3, 4, 60, 61], [31, 62, 93], [30, 100, 101, 140], [139]])
def test_a_close_of_many_minutes_and_late_entries_equal_the_whole_day(day, closes):
    code, rows, _ = day
    tail = tick_windows.windows(code, ENTER)
    before = -1
    waiting = list(SYMBOLS)
    for k, m in enumerate(closes):
        entering = waiting if k == len(closes) - 1 else waiting[:2]
        waiting = waiting[len(entering):]
        held = between(rows, before, m)
        held = held[held.sym.isin(tail.symbols)]
        whole = rows[rows.sym.isin(entering) & (rows.m <= MINUTE_ZERO + m)]
        tail.add(pd.concat([held, whole]), m, entering)
        equal(day, tail, m, [s for s in SYMBOLS if s not in waiting])
        before = m


def test_a_symbol_without_a_tick_row_is_as_the_whole_day_has_it(day):
    code, rows, want = day
    tail = tick_windows.windows(code, ENTER)
    tail.add(rows[(rows.m <= MINUTE_ZERO + 50) & (rows.sym != "ZZZ")], 50, [*SYMBOLS, "ZZZ"])
    got = tail.values(["ZZZ"])
    assert got["k_tn30"][0] == 0 and np.isnan(got["k_fl30"][0]) and np.isnan(got["k2_open"][0])
    equal(day, tail, 50)


def test_rows_it_does_not_await_refuse(day):
    code, rows, _ = day
    tail = tick_windows.windows(code, ENTER)
    first = rows[rows.m <= MINUTE_ZERO + 5]
    tail.add(first[first.sym != "EEE"], 5, SYMBOLS[:-1])

    def cause(given, minute, entering=()):
        with pytest.raises(ModelRefused) as exc:
            tail.add(given, minute, entering)
        return exc.value.cause

    six = between(rows, 5, 6)
    held = six[six.sym != "EEE"]
    assert len(held) and cause(held, 5) == "minute_order"
    assert cause(between(rows, 5, 9), 6) == "future_input"
    assert cause(first, 6) == "tick_rows_unexpected"  # minutes already added
    eee = rows[(rows.sym == "EEE") & (rows.m == rows.m[rows.sym == "EEE"].max())]
    assert cause(eee, LAST) == "tick_rows_unexpected"  # neither held nor entering
    assert cause(pd.concat([held, held]), 6) == "tick_key_twice"
    with pytest.raises(ModelRefused, match="tick_symbol_not_entered"):
        tail.values(["EEE"])
    assert tail.minute == 5
    tail.add(held, 6)  # nothing above changed it
    equal(day, tail, 6, SYMBOLS[:-1])


def test_the_replacement_is_checked():
    code = (full.base.PINNED_DIR / "wm2tk_l1.py").read_text("utf-8")
    assert tick_windows.window_text(code)
    for changed in (code + "\n", code.replace("np.float32)", "np.float16)")):
        with pytest.raises(ModelRefused, match="table_code_replacement"):
            tick_windows.window_text(changed)


def test_a_held_row_is_placed_among_the_candidates_and_itself(day, tmp_path):
    """The training's own text with the held rows (`features.held`) on the whole day: the same
    values, and `q_age` as `l1top.age` finds it on the day's quote minutes."""
    code, rows, _ = day
    cand = np.array([True, True, False, True, False, True])
    want = pd.DataFrame([(s, m, int(c)) for m in range(LAST + 1)
                         for s, c in zip(SYMBOLS, cand, strict=True)], columns=["sym", "m", "cand"])
    table = inputs.write_ticks(rows, tmp_path / "day.parquet")
    inputs.held_ticks(want, table, tmp_path / "days", DAY, code)
    tail = tick_windows.windows(code, ENTER)
    ages = set()
    for m, after in ((3, None), (60, 3), (LAST, 60)):
        tail.add(rows[rows.m <= MINUTE_ZERO + m] if after is None else between(rows, after, m), m,
                 SYMBOLS if after is None else ())
        got = tail.values(SYMBOLS, cand)
        now = want[want.m == m]
        for c in got:
            np.testing.assert_array_equal(got[c], now[c].to_numpy(), err_msg=f"{c} at {m}")
        ages |= set(got["q_age"])
    assert max(ages) > 20  # DDD, without a quote since minute 19
    nothing = tail.values(["DDD"], np.array([False]))
    assert all(np.isnan(v).all() for c, v in nothing.items() if c.startswith("kr_"))
