"""The incremental table (`features.incremental.DayTable`) against the training's way: for every
tested minute, the rows of `LiveContext.table_rows` (the live context's feature-only day2 on the
whole market's day so far) and of the incremental path are the same frame, bit for bit
(check_exact), on a randomized market larger than the list depth (see model_market; one
market, seed 11: a second one was dropped for the suite's time)."""

from __future__ import annotations

import dataclasses
import datetime

import model_inputs as inputs
import model_market as synthetic
import model_shared
import numpy as np
import pandas as pd
import pytest

from tickr.model import features
from tickr.model.errors import ModelRefused
from tickr.model.features import full, incremental

TICKERS = 650  # more than the lists' depth (500): the lists churn
HISTORY_DAYS = 6  # the table code needs at least 5 earlier days (MINH) for the hist group
DAYS = [d.date().isoformat() for d in pd.bdate_range(end="2026-11-18", periods=HISTORY_DAYS + 1)]
# Closed minutes (from 04:00): pre-market, the regular open and its first lists, mid-day, a
# minute right before a session's last row minute, after a flatten (no rows), post-market.
MINUTES = (45, 335, 336, 480, 690, 708, 709, 721, 800, 953)
CUTOFF_LAG = datetime.timedelta(seconds=5)  # the receipt cutoff after the minute's mark


def _context(today):
    return full.live_context(inputs.market_day(today))


def _cutoff(today, m):
    return _context(today).mark(m) + CUTOFF_LAG


def _cut(bars, today, m):
    """The day's bars through `m`, each received one second after its minute ends."""
    return inputs.received_bars(synthetic.cut(bars, today, m))


def _whole(cut, today, m, state, types):
    """The whole-market call: the context's table rows of `m`."""
    return _context(today).table_rows(cut, m, state, types, _cutoff(today, m))


# One randomized market: a second one (seed 12) was dropped for the suite's time, each costs
# about 15 s to build and 30 s to check
SEED = 11


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    return model_shared.once(tmp_path_factory, f"incremental-{SEED}", lambda root: _world(SEED))


def _world(seed):
    days = synthetic.market(DAYS, TICKERS, seed)
    today, bars = days[-1]
    state = features.history(days[:-1], {}, today, None)
    want = {m: _whole(_cut(bars, today, m), today, m, state, None) for m in MINUTES}
    return today, bars, state, want


def _same(got, want):
    if want is None or not len(want):
        assert got is None or not len(got)
        return 0
    pd.testing.assert_frame_equal(got.reset_index(drop=True), want.reset_index(drop=True),
                                  check_exact=True)
    return len(want)


@pytest.mark.parametrize(("chunk", "workers"), [(None, 1), (97, 2)])
def test_every_minute_equals_the_whole_market_prefix(world, chunk, workers):
    """Part 2 in one chunk or in several (in worker processes too): the same rows."""
    today, bars, state, want = world
    table = incremental.DayTable(_context(today), state, None, workers)
    rows = 0
    try:
        for m in MINUTES:
            rows += _same(table.rows(_cut(bars, today, m), m, _cutoff(today, m), chunk),
                          want[m])
    finally:
        table.close()
    assert rows > 0 and table.rebuilds == 0


def test_minutes_one_by_one_and_a_types_filter(world):
    today, bars, state, _ = world
    types = set(bars.ticker.unique()[::3]) | {"SPY"}
    table = incremental.DayTable(_context(today), state, types)
    for m in range(331, 337):
        cut = _cut(bars, today, m)
        _same(table.rows(cut, m, _cutoff(today, m)), _whole(cut, today, m, state, types))


def test_a_changed_or_late_consumed_bar_starts_the_market_part_again(world):
    """A corrected bar of a consumed minute, then a bar that arrives after its minute was
    consumed: the rows are those of the bars handed in, as with the whole-day call."""
    today, bars, state, _ = world
    table = incremental.DayTable(_context(today), state, None)
    table.rows(_cut(bars, today, 340), 340, _cutoff(today, 340))
    cut = _cut(bars, today, 341).copy()
    early = cut.index[cut.window_start == cut.window_start.min()][0]
    cut.loc[early, "close"] *= 1.01
    _same(table.rows(cut, 341, _cutoff(today, 341)), _whole(cut, today, 341, state, None))
    assert table.rebuilds == 1
    late = _cut(bars, today, 343)
    first = late.index[late.window_start == late.window_start.max()][0]
    # the corrected close is back: started again
    table.rows(late.drop(index=first), 343, _cutoff(today, 343))
    assert table.rebuilds == 2
    cut = _cut(bars, today, 344)
    _same(table.rows(cut, 344, _cutoff(today, 344)), _whole(cut, today, 344, state, None))
    assert table.rebuilds == 3


def test_minutes_in_order_and_no_bar_after_the_minute(world):
    today, bars, state, _ = world
    table = incremental.DayTable(_context(today), state, None)
    with pytest.raises(ModelRefused) as e:
        table.rows(_cut(bars, today, 341), 340, _cutoff(today, 341))
    assert e.value.cause == "bar_after_minute"
    table.rows(_cut(bars, today, 340), 340, _cutoff(today, 340))
    with pytest.raises(ModelRefused) as e:
        table.rows(_cut(bars, today, 340), 340, _cutoff(today, 340))
    assert e.value.cause == "minute_order"


def test_the_minute_s_bounds_and_receipts_hold_as_in_the_context(world):
    """The live context's bounds refuse before anything is consumed; a bar received after the
    cutoff is left out, as `LiveContext.table_rows` leaves it out."""
    today, bars, state, _ = world
    ctx = _context(today)
    table = incremental.DayTable(ctx, state, None)
    cut = _cut(bars, today, 340)
    for when, cause in ((ctx.mark(340) - CUTOFF_LAG, "cutoff_before_mark"),
                        (_cutoff(today, 340).replace(tzinfo=None), "cutoff_not_aware")):
        with pytest.raises(ModelRefused) as e:
            table.rows(cut, 340, when)
        assert e.value.cause == cause
    with pytest.raises(ModelRefused) as e:
        table.rows(cut.drop(columns=[full.RECEIPT_COLUMN]), 340, _cutoff(today, 340))
    assert e.value.cause == "receipt_missing"
    assert table.closed == -1 and table.last == -1
    spy = cut.index[(cut.ticker == "SPY") & (cut.window_start == cut.window_start.max())][0]
    late = cut.copy()
    late.loc[spy, full.RECEIPT_COLUMN] += 10 * 60 * 10**9  # received ten minutes later
    got = table.rows(late, 340, _cutoff(today, 340))
    _same(got, _whole(late, today, 340, state, None))
    _same(_whole(late.drop(index=spy), today, 340, state, None), got)


# --- the bot's bar tape (rows_tape) ---------------------------------------------------------


def _tape(today):
    """The bot's bar tape of `today`, made before the day began."""
    from pathlib import Path

    from tickr import config
    from tickr.calendar import SessionCalendar
    from tickr.runtime.massive_bars import StreamBars

    root = Path(__file__).resolve().parents[2]
    cfg = config.load(root / "config" / "bot.toml")
    calendar = SessionCalendar.load(root / "config" / "calendar")
    begin = pd.Timestamp(today, tz=features.NEW_YORK) + pd.Timedelta(hours=3)  # 03:00

    class Clock:
        at = begin.value

        def __call__(self):
            return self.at

    clock = Clock()
    tape = StreamBars(cfg, calendar, lambda _s: True, reference=object(), clock=clock)
    clock.at = (begin + pd.Timedelta(hours=1)).value  # 04:00: the day's bars from here
    return tape, clock


def _feed(tape, clock, bars):
    """The bars as AM messages, in minute order (sym, v, o, c, h, l, s)."""
    for r in bars.sort_values("window_start", kind="stable").itertuples(index=False):
        tape.add({"sym": r.ticker, "v": r.volume.item() if hasattr(r.volume, "item")
                  else r.volume, "o": float(r.open), "c": float(r.close), "h": float(r.high),
                  "l": float(r.low), "s": int(r.window_start) // 10**6}, clock())


def _through(bars, today, a, b):
    """The bars of table minutes a+1 .. b."""
    start = pd.Timestamp(today, tz=features.NEW_YORK).value
    edge = [start + (features.DAY_START_MINUTE + m + 1) * features.NS_PER_MINUTE for m in (a, b)]
    return bars[(bars.window_start >= (edge[0] if a >= 0 else 0))
                & (bars.window_start < edge[1])]


def test_the_tape_gives_the_rows_of_the_whole_market_prefix(world):
    """Read from the bot's bar tape, minute after minute: the same rows as the whole-day call."""
    today, bars, state, want = world
    tape, clock = _tape(today)
    table = incremental.DayTable(_context(today), state, None)
    rows, last = 0, -1
    for m in MINUTES:
        _feed(tape, clock, _through(bars, today, last, m))
        rows += _same(table.rows_tape(tape, m, _cutoff(today, m)), want[m])
        last = m
    assert rows > 0 and table.rebuilds == 0
    with pytest.raises(ModelRefused) as e:
        table.rows(_cut(bars, today, 954), 954, _cutoff(today, 954))
    assert e.value.cause == "bar_source_mixed"


def test_the_tape_frame_is_the_flat_file_frame(world):
    today, bars, _, _ = world
    tape, clock = _tape(today)
    part = _through(bars, today, -1, 340)
    _feed(tape, clock, part)
    parts, before, _ = tape.feature_read(today, 0, 2**62)
    got = incremental.tape_frame(parts)
    key = ["ticker", "window_start"]
    want = part[list(features.BAR_COLUMNS)].sort_values(key).reset_index(drop=True)
    pd.testing.assert_frame_equal(got.sort_values(key).reset_index(drop=True), want,
                                  check_exact=True)
    assert before == 0 and tape.feature_read(today, 2**62, 2**62, [])[1] == len(part)


def test_a_late_or_corrected_bar_on_the_tape_starts_the_market_part_again(world):
    today, bars, state, _ = world
    tape, clock = _tape(today)
    table = incremental.DayTable(_context(today), state, None)
    _feed(tape, clock, _through(bars, today, -1, 340))
    table.rows_tape(tape, 340, _cutoff(today, 340))
    early = _through(bars, today, -1, 340).iloc[[0]].copy()
    early["close"] *= 1.01  # a corrected bar of a consumed minute
    _feed(tape, clock, early)
    _feed(tape, clock, _through(bars, today, 340, 341))
    cut = _cut(bars, today, 341).copy()
    hit = (cut.ticker == early.ticker.iloc[0]) & (cut.window_start == early.window_start.iloc[0])
    cut.loc[hit, "close"] = early.close.iloc[0]
    _same(table.rows_tape(tape, 341, _cutoff(today, 341)), _whole(cut, today, 341, state, None))
    assert table.rebuilds == 1


def test_a_bar_that_arrives_while_the_chunks_are_read_refuses_the_minute(world):
    today, bars, state, _ = world
    tape, clock = _tape(today)
    _feed(tape, clock, _through(bars, today, -1, 340))
    late = _through(bars, today, 340, 341)
    _feed(tape, clock, late.iloc[1:])

    class Arriving:
        """The tape, with the minute's last bar arriving during the first chunk read."""

        def feature_read(self, day, first, end, symbols=None):
            got = tape.feature_read(day, first, end, symbols)
            if symbols:  # a chunk read
                _feed(tape, clock, late.iloc[:1])
            return got

    table = incremental.DayTable(_context(today), state, None)
    table.rows_tape(tape, 340, _cutoff(today, 340))
    with pytest.raises(ModelRefused) as e:
        table.rows_tape(Arriving(), 341, _cutoff(today, 341))
    assert e.value.cause == "bars_changed_during_close"
    _feed(tape, clock, _through(bars, today, 341, 342))
    _same(table.rows_tape(tape, 342, _cutoff(today, 342)),
          _whole(_cut(bars, today, 342), today, 342, state, None))


def test_a_tape_with_no_bar_yet_has_no_row_and_another_day_refuses(world):
    today, bars, state, _ = world
    tape, clock = _tape(today)
    table = incremental.DayTable(_context(today), state, None)
    assert table.rows_tape(tape, 0, _cutoff(today, 0)) is None
    with pytest.raises(ModelRefused) as e:
        tape.feature_read(DAYS[0], 0, 2**62)
    assert e.value.cause == "live_day_mismatch"
    _feed(tape, clock, _through(bars, today, -1, 340))  # minute 0's bars came late: rebuilt
    _same(table.rows_tape(tape, 340, _cutoff(today, 340)),
          _whole(_cut(bars, today, 340), today, 340, state, None))
    assert table.rebuilds == 1


# Minutes of held rows: mid-day, between the sessions (09:29, 15:53: they belong to the next one),
# the last minute before a flatten (15:49), post-market, the day's last row (19:54)
HELD_MINUTES = (329, 480, 709, 713, 800, 954)


def test_the_held_rows_equal_the_training_s_whole_market_rows(world):
    """Every symbol held: the rows without a candidate row are the ones the training's own table
    code (`features.held`) makes on the whole market, value for value; its candidate rows are the
    bot's in every column, `gap` and `pmhic` included."""
    today, bars, state, _ = world
    ctx = _context(today)
    every = list(bars.ticker.unique())
    table = incremental.DayTable(ctx, state, None)
    seen = set()
    for m in HELD_MINUTES:
        cut = _cut(bars, today, m)
        rows = table.rows(cut, m, _cutoff(today, m), held=[*every, "NEVER"])
        frame = features.bars_frame(ctx.received_bars(cut, m, _cutoff(today, m)), today)
        whole = ctx.table(frame, state, None, held_rows=True)
        whole = whole[whole.m == m]
        assert _same(table.held, whole[whole.cand == 0]) > 0
        cand = whole[whole.cand == 1]
        assert (cand.has_bar == 1).all() and (cand.bar_age == 0).all()
        _same(rows, cand.drop(columns=["cand", "has_bar", "bar_age"]))
        seen |= set(table.held.has_bar)
    assert seen == {0, 1} and table.held.sess.unique().tolist() == [2]
    m = 955  # after the day's last flatten
    assert table.rows(_cut(bars, today, m), m, _cutoff(today, m), held=every) is None
    assert table.held is None


@pytest.mark.parametrize("minute", [340, 730])  # regular, and post-market with its own changes
def test_the_symbols_near_the_lists_are_the_lists_of_that_depth(world, minute):
    today, bars, state, _ = world
    table = incremental.DayTable(_context(today), state, None)
    table.rows(_cut(bars, today, minute), minute, _cutoff(today, minute))
    mk = table.market
    named = {str(mk.tick[i]) for i in range(len(mk.tick))
             if mk.out["in2"][i] and mk.p[i] >= mk.w.MINP}
    near = table.near(incremental.N2)
    assert set(near) == named and near == sorted(near)
    assert named < set(table.near(2 * incremental.N2))


def test_equal_changes_at_the_last_place_are_near_as_they_are_listed(world):
    today, bars, state, _ = world
    minute = 340
    table = incremental.DayTable(_context(today), state, None)
    table.rows(_cut(bars, today, minute), minute, _cutoff(today, minute))
    mk = table.market
    mk.cv = np.zeros_like(mk.cv)  # the changes alone
    mk.pc, mk.p = np.ones_like(mk.pc), np.full_like(mk.p, 2.0)  # every symbol +100%
    inl, in2 = np.zeros(len(mk.tick), np.bool_), np.zeros(len(mk.tick), np.bool_)
    mk._lists(mk.p / mk.pc - 1, inl, in2)
    assert 0 < in2.sum() < len(mk.tick)
    assert list(mk.near(incremental.N2)) == list(np.where(in2)[0])


def test_a_held_symbol_with_a_bar_and_in_no_list_of_the_session_is_no_candidate(world,
                                                                                monkeypatch):
    """Candidates of the premarket, when few had traded; later in no list: no previous close, so
    no change, and next to no volume. A chunk of the held rows is so small that its lists hold
    them all, and there are more held symbols than one chunk takes."""
    today, bars, state, _ = world
    early, m = 45, 480
    start = pd.Timestamp(today, tz=features.NEW_YORK).value
    minute = (bars.window_start - start) // features.NS_PER_MINUTE - features.DAY_START_MINUTE
    quiet = sorted(set(bars.ticker[minute <= early]) & set(bars.ticker[minute == m])
                   - {"SPY", "QQQ"})[:60]
    bars = bars.copy()
    bars.loc[bars.ticker.isin(quiet), "volume"] = 1
    state = dataclasses.replace(state, prev={s: p for s, p in state.prev.items()
                                             if s not in quiet})
    ctx = _context(today)
    table = incremental.DayTable(ctx, state, None)
    table.rows(_cut(bars, today, early), early, _cutoff(today, early))
    cut = _cut(bars, today, m)
    sizes, real = [], incremental.chunk_rows

    def chunk_rows(*args, held_rows=False):
        sizes.append((held_rows, len(args[5])))
        return real(*args, held_rows=held_rows)

    monkeypatch.setattr(incremental, "chunk_rows", chunk_rows)
    rows = table.rows(cut, m, _cutoff(today, m), chunk=20, held=quiet)
    assert max(n for _, n in sizes) == 18  # beside the two ETFs
    assert sum(late for late, _ in sizes) > 1
    whole = ctx.table(features.bars_frame(ctx.received_bars(cut, m, _cutoff(today, m)), today),
                      state, None, held_rows=True)
    whole = whole[(whole.m == m)]
    mine = whole[(whole.cand == 0) & whole.sym.isin(quiet)]
    assert len(mine) > 20 and (mine.has_bar == 1).any()
    _same(table.held, mine)
    _same(rows, whole[whole.cand == 1].drop(columns=["cand", "has_bar", "bar_age"]))
