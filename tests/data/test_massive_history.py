"""Chart bars from Massive's REST aggregates; no network (a stand-in reference)."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from tickr import chartfeed, config
from tickr.calendar import SessionCalendar
from tickr.data.base import BarSpan
from tickr.data.massive_history import PROVIDER, HistoryUnavailable, MassiveHistory
from tickr.model.errors import ModelRefused

ROOT = Path(__file__).resolve().parents[2]
CFG = config.load(ROOT / "config" / "bot.toml")
CALENDAR = SessionCalendar.load((ROOT / CFG.session.calendar_file).parent)
# Monday 2026-12-07: pre-market 09:00Z, regular 14:30Z-21:00Z, post-market to 01:00Z.
END = datetime(2026, 12, 8, 1, 0, tzinfo=UTC)
MS = 1000


def ms(when: datetime) -> int:
    return int(when.timestamp() * MS)


def row(when: datetime, price: float = 1.5, volume: float = 100) -> dict:
    return {"t": ms(when), "o": price, "h": price + 0.1, "l": price - 0.1, "c": price,
            "v": volume, "vw": price, "n": 3}


class FakeReference:
    def __init__(self, rows=(), refusal=None):
        self.rows = list(rows)
        self.refusal = refusal
        self.calls = []

    def listing(self, path, query):
        self.calls.append((path, dict(query)))
        if self.refusal:
            raise ModelRefused(self.refusal, path)
        return self.rows


def source(ref: FakeReference) -> MassiveHistory:
    return MassiveHistory(CFG, ref, calendar=lambda: CALENDAR)


def test_minute_bars_are_unadjusted_labelled_by_the_calendar_and_before_end():
    pre = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
    rth = datetime(2026, 12, 7, 14, 30, tzinfo=UTC)
    post = datetime(2026, 12, 7, 21, 0, tzinfo=UTC)
    ref = FakeReference([row(rth), row(pre, 0.25, 12.5), row(post), row(END)])
    got = source(ref).history_bars("BRK.B", BarSpan.M1, END, 960)
    assert [(r.bar.start, r.session) for r in got] == [(pre, "PRE"), (rth, "RTH"), (post, "ATH")]
    assert got[0].bar.open == Decimal("0.25") and got[0].bar.volume == Decimal("12.5")
    assert got[0].bar.symbol == "BRK.B"
    path, query = ref.calls[0]
    first = END - timedelta(minutes=960)
    assert path == f"/v2/aggs/ticker/BRK.B/range/1/minute/{ms(first)}/{ms(END) - 1}"
    assert query == {"adjusted": "false", "sort": "asc"}
    assert source(FakeReference()).provider == PROVIDER


def test_at_most_count_newest_bars_and_bars_outside_the_sessions_are_left_out():
    start = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)
    rows = [row(start + timedelta(minutes=i)) for i in range(5)]
    rows.append(row(start - timedelta(minutes=10)))  # outside the window asked
    got = source(FakeReference(rows)).history_bars("ABCD", BarSpan.M1,
                                                   start + timedelta(minutes=5), 3)
    assert [r.bar.start for r in got] == [start + timedelta(minutes=i) for i in (2, 3, 4)]
    saturday = datetime(2026, 12, 5, 15, 0, tzinfo=UTC)
    early = datetime(2026, 12, 7, 8, 59, tzinfo=UTC)  # 03:59 ET, before the pre-market
    late = datetime(2026, 12, 8, 2, 0, tzinfo=UTC)  # 21:00 ET, after the post-market
    rth = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)
    got = source(FakeReference([row(saturday), row(early), row(rth), row(late)])).history_bars(
        "ABCD", BarSpan.M1, datetime(2026, 12, 8, 3, 0, tzinfo=UTC), 3 * 24 * 60)
    assert [(r.bar.start, r.session) for r in got] == [(rth, "RTH")]


def test_a_calendar_that_cannot_load_refuses_the_read():
    from tickr.calendar import CalendarCause, CalendarRefused

    def broken():
        raise CalendarRefused(CalendarCause.CALENDAR_INVALID, "x")

    start = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)
    with pytest.raises(HistoryUnavailable) as exc:
        MassiveHistory(CFG, FakeReference([row(start)]), calendar=broken).history_bars(
            "ABCD", BarSpan.M1, start + timedelta(minutes=5), 10)
    assert exc.value.cause == "calendar_unavailable"


def test_chart_reads_use_the_chart_timeout_and_one_page():
    reference = MassiveHistory(CFG).reference
    assert reference.m.http_timeout_seconds == CFG.chart.read_timeout_seconds
    assert reference.m.page_limit == CFG.chart.bars_per_request
    assert reference.m.max_pages == 1


def test_daily_bars_are_adjusted_and_unlabelled():
    days = [datetime(2026, 12, d, 5, 0, tzinfo=UTC) for d in (3, 4, 7)]
    ref = FakeReference([row(d) for d in days])
    got = source(ref).history_bars("ABCD", BarSpan.D, END, 400)
    assert [(r.bar.start, r.session) for r in got] == [(d, None) for d in days]
    path, query = ref.calls[0]
    assert "/range/1/day/" in path and query["adjusted"] == "true"


SETTLED = [datetime(2026, 12, d, 5, 0, tzinfo=UTC) for d in (3, 4)]
# Massive stamps the day in progress 21:00 ET of the day before: Monday's at Sunday 02:00Z.
OPEN_DAY = datetime(2026, 12, 7, 2, 0, tzinfo=UTC)
MONDAY_MIDNIGHT = datetime(2026, 12, 7, 5, 0, tzinfo=UTC)


def daily(rows, end=END):
    return [r.bar.start for r in source(FakeReference(rows)).history_bars("ABCD", BarSpan.D, end,
                                                                          400)]


def test_the_open_days_bar_is_moved_to_todays_midnight():
    assert daily([row(d) for d in [*SETTLED, OPEN_DAY]]) == [*SETTLED, MONDAY_MIDNIGHT]


TUESDAY = datetime(2026, 12, 8, 5, 0, tzinfo=UTC)


@pytest.mark.parametrize(("rows", "end", "kept"), [
    # 04:20 ET on Tuesday: Monday's bar still has its evening stamp and Tuesday has none yet
    ([*SETTLED, OPEN_DAY], datetime(2026, 12, 8, 9, 20, tzinfo=UTC), [*SETTLED, MONDAY_MIDNIGHT]),
    # later on Tuesday, before Monday's bar settles: both have an evening stamp
    ([*SETTLED, OPEN_DAY, datetime(2026, 12, 8, 2, 0, tzinfo=UTC)],
     datetime(2026, 12, 8, 15, 0, tzinfo=UTC), [*SETTLED, MONDAY_MIDNIGHT, TUESDAY]),
    # Monday's bar settled, Tuesday's fresh
    ([*SETTLED, MONDAY_MIDNIGHT, datetime(2026, 12, 8, 2, 0, tzinfo=UTC)],
     datetime(2026, 12, 8, 15, 0, tzinfo=UTC), [*SETTLED, MONDAY_MIDNIGHT, TUESDAY]),
    # on Saturday, Friday's bar still has its evening stamp
    ([SETTLED[0], datetime(2026, 12, 4, 2, 0, tzinfo=UTC)],
     datetime(2026, 12, 5, 15, 0, tzinfo=UTC), SETTLED),
    # summer time: 21:00 in New York is 01:00 UTC
    ([datetime(2026, 7, 14, 1, 0, tzinfo=UTC)], datetime(2026, 7, 15, 12, 0, tzinfo=UTC),
     [datetime(2026, 7, 14, 4, 0, tzinfo=UTC)]),
])
def test_a_bar_stamped_the_evening_before_is_dated_by_its_utc_date(rows, end, kept):
    assert daily([row(d) for d in rows], end) == kept


def test_two_bars_stamped_in_one_evening_are_both_kept_for_the_chart_to_refuse():
    rows = [row(OPEN_DAY), row(OPEN_DAY + timedelta(minutes=30))]
    assert daily(rows) == [MONDAY_MIDNIGHT, MONDAY_MIDNIGHT]


@pytest.mark.parametrize(("rows", "end", "kept"), [
    # stamped inside the trading day itself
    ([*SETTLED, datetime(2026, 12, 7, 14, 30, tzinfo=UTC)], END, SETTLED),
    # before Monday's pre-market opens (03:59 ET)
    ([*SETTLED, OPEN_DAY], datetime(2026, 12, 7, 8, 59, tzinfo=UTC), SETTLED),
    # end on Sunday: not a trading day
    ([*SETTLED, datetime(2026, 12, 6, 2, 0, tzinfo=UTC)], datetime(2026, 12, 6, 15, 0, tzinfo=UTC),
     SETTLED),
    # stamped two days back, not in the day before
    ([*SETTLED, datetime(2026, 12, 5, 2, 0, tzinfo=UTC)], END, SETTLED),
    # a settled midnight bar of the same date wins over the evening stamp, in either order
    ([SETTLED[0], OPEN_DAY, MONDAY_MIDNIGHT], END, [SETTLED[0], MONDAY_MIDNIGHT]),
    ([SETTLED[0], MONDAY_MIDNIGHT, OPEN_DAY], END, [SETTLED[0], MONDAY_MIDNIGHT]),
])
def test_a_daily_bar_not_at_new_york_midnight_is_otherwise_left_out(rows, end, kept):
    assert daily([row(d) for d in rows], end) == kept



@pytest.mark.parametrize("bad", [{"t": 1}, {"t": "x", "o": 1, "h": 1, "l": 1, "c": 1, "v": 1},
                                 {"t": 1, "o": True, "h": 1, "l": 1, "c": 1, "v": 1},
                                 {"t": 1, "o": float("nan"), "h": 1, "l": 1, "c": 1, "v": 1},
                                 "row"])
def test_an_unreadable_row_refuses_the_read(bad):
    with pytest.raises(HistoryUnavailable) as exc:
        source(FakeReference([bad])).history_bars("ABCD", BarSpan.M1, END, 10)
    assert exc.value.cause == "aggregates_unreadable"


def test_a_failed_read_is_one_typed_refusal():
    with pytest.raises(HistoryUnavailable) as exc:
        source(FakeReference(refusal="credential_missing")).history_bars(
            "ABCD", BarSpan.D, END, 10)
    assert exc.value.cause == "credential_missing"
    with pytest.raises(ValueError, match="naive"):
        source(FakeReference()).history_bars("ABCD", BarSpan.D, END.replace(tzinfo=None), 10)


def test_the_chart_feed_serves_massive(tmp_path):
    cfg = config.load(ROOT / "config" / "bot.toml", root=tmp_path)
    assert cfg.chart.massive_enabled
    built = []

    def massive(c):
        built.append(c)
        return source(FakeReference())

    stop = threading.Event()
    stop.set()
    code = chartfeed.run(cfg, stop, log=lambda line: None, build=massive)
    assert code == 0 and built == [cfg]
    assert not chartfeed.FeedPaths.from_config(cfg).state.exists()  # removed on stop
