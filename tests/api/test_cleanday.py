"""Clean-day verdicts of GET /days (api/cleanday.py): from journal rows only, never a guess."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from tickr.api import cleanday
from tickr.api import contract as api
from tickr.api.cleanday import clean_days
from tickr.calendar import NEW_YORK, SessionCalendar
from tickr.engine.core import Fence
from tickr.runtime import account, dayend, market, service, watch
from tickr.runtime.alerts import AlertKind
from tickr.store import Store

DAY = date(2026, 11, 16)
NEXT = date(2026, 11, 17)
TODAY = date(2026, 11, 20)
OPEN = datetime(2026, 11, 16, 9, 30, tzinfo=NEW_YORK)
Kind = api.CleanCauseKind
CALENDAR_DIR = Path(__file__).resolve().parents[2] / "config" / "calendar"
CALENDAR = SessionCalendar.load(CALENDAR_DIR)
MAX_GAP = Decimal(900)
EVERY = timedelta(minutes=5)


class Journal:
    def __init__(self, tmp_path, environment: str = "sandbox") -> None:
        self.now = OPEN
        self.store = Store.open(tmp_path / "db.sqlite3", busy_timeout_seconds=1,
                                now=lambda: self.now)
        self.run = self.store.start_run(environment=environment, config_digest="d",
                                        strategy="s", strategy_version="1", code_version="c")

    def at(self, when: datetime) -> Journal:
        self.now = when
        return self

    def row(self, kind: str, body: dict[str, Any], key: str | None = None) -> int:
        with self.store.transaction():
            return self.store.append(kind, body, key=key, run_id=self.run)

    def reconcile(self, matches: bool = True, mismatch: str | None = None) -> int:
        return self.row(account.RECONCILE_CHECKED, {"matches_records": matches,
                                                    "mismatch": mismatch})

    def day_end(self, day: date = DAY, day_clean: bool | None = True,
                open_trades: object = 0) -> int:
        self.now = datetime.combine(day, datetime.min.time(), NEW_YORK) + timedelta(hours=16)
        return self.row(dayend.DAY_END, {"day": day.isoformat(), "broker_flat": day_clean,
                                         "agree": day_clean, "open_trades": open_trades,
                                         "day_clean": day_clean}, key=day.isoformat())

    def session(self, day: date = DAY, skip: tuple[time, time] | None = None) -> None:
        """Agreeing rows every 5 minutes from 09:20 to 16:05 New York, as the bot writes them
        ([orders] reconcile_proof_seconds 300), none inside `skip`."""
        at = datetime.combine(day, time(9, 20), NEW_YORK)
        while at <= datetime.combine(day, time(16, 5), NEW_YORK):
            if skip is None or not skip[0] <= at.time() < skip[1]:
                self.at(at).reconcile()
            at += EVERY

    def verdict(self, day: date = DAY, today: date = TODAY,
                calendar: SessionCalendar | None = CALENDAR) -> api.CleanDay:
        return clean_days(self.store, "sandbox", [day], today, calendar, MAX_GAP)[day]


def _clean_day(tmp_path) -> Journal:
    journal = Journal(tmp_path)
    journal.session()
    journal.day_end()
    return journal


def test_the_names_read_are_the_names_the_bot_writes():
    assert cleanday.RECONCILE_CHECKED == account.RECONCILE_CHECKED
    assert cleanday.DAY_END == dayend.DAY_END
    assert cleanday.ALERT == watch.ALERT
    assert cleanday.COMMAND == service.COMMAND
    assert cleanday.UNPROTECTED_ALERT == AlertKind.UNPROTECTED_POSITION
    assert market.STREAM_LOST_EXIT in cleanday.SAFETY_EXITS
    assert cleanday.MISMATCH | cleanday.UNKNOWN_OUTCOME >= account.MISMATCH_FENCES


def test_agreeing_reconcile_rows_and_a_clean_day_end_are_clean(tmp_path):
    journal = _clean_day(tmp_path)
    verdict = journal.verdict()
    assert (verdict.verdict, verdict.cause, verdict.causes) == (api.CleanVerdict.CLEAN, None, ())
    assert verdict.reconcile_rows == 82
    assert verdict.first_reconcile_at == OPEN - timedelta(minutes=10)
    assert verdict.last_reconcile_at == datetime(2026, 11, 16, 16, 5, tzinfo=NEW_YORK)
    assert verdict.day_end_seq == journal.store.journal(dayend.DAY_END)[0].seq


def test_a_day_before_the_rows_were_recorded_is_unknown_not_recorded(tmp_path):
    journal = Journal(tmp_path)
    journal.day_end()
    verdict = journal.verdict()
    assert (verdict.verdict, verdict.cause) == (api.CleanVerdict.UNKNOWN, cleanday.NOT_RECORDED)
    assert verdict.reconcile_rows == 0 and verdict.day_end_seq is not None


@pytest.mark.parametrize(("day_clean", "verdict", "cause"), [
    (None, api.CleanVerdict.UNKNOWN, cleanday.DAY_END_UNKNOWN),
    ("missing", api.CleanVerdict.UNKNOWN, cleanday.NO_DAY_END),
    (False, api.CleanVerdict.NOT_CLEAN, None),
])
def test_the_day_end_row_decides_what_the_reconcile_rows_cannot(tmp_path, day_clean, verdict,
                                                                cause):
    journal = Journal(tmp_path)
    journal.reconcile()
    if day_clean != "missing":
        journal.day_end(day_clean=day_clean)
    found = journal.verdict()
    assert (found.verdict, found.cause) == (verdict, cause)
    if verdict is api.CleanVerdict.NOT_CLEAN:
        assert [c.kind for c in found.causes] == [Kind.DAY_END_NOT_CLEAN]
        assert found.causes[0].journal_seqs == (found.day_end_seq,)


def test_today_is_unknown_until_it_is_over(tmp_path):
    journal = _clean_day(tmp_path)
    assert journal.verdict(today=DAY).cause == cleanday.NOT_OVER
    assert journal.verdict(today=NEXT).verdict is api.CleanVerdict.CLEAN


def _trade(journal: Journal, trade_id: str, symbol: str) -> None:
    """A trade row, so an occurrence about the trade names its symbol."""
    with journal.store.transaction():
        journal.store.execute(
            "INSERT INTO trades(trade_id, run_id, symbol, state, entry_quantity, "
            "entry_limit_price, stop_price, planned_loss_usd, opened_at) "
            "VALUES (?, ?, ?, 'open', '1', '1', '1', '1', ?)",
            (trade_id, journal.run, symbol, OPEN.isoformat()))


def test_a_mismatch_fence_is_one_occurrence_with_its_symbol_rows_and_paused_time(tmp_path):
    journal = _clean_day(tmp_path)
    _trade(journal, "t1", "ABCD")
    name = f"{Fence.QUANTITY_MISMATCH}:t1"
    fence = journal.at(OPEN + timedelta(hours=1)).row(
        "fence-set", {"cause": "broker holds 3, Detail says 2"}, key=name)
    bad = journal.at(OPEN + timedelta(hours=1, seconds=5)).reconcile(
        False, f"{name}: broker holds 3, Detail says 2")
    again = journal.at(OPEN + timedelta(hours=1, minutes=2)).reconcile(
        False, f"{name}: broker holds 3, Detail says 2")
    journal.at(OPEN + timedelta(hours=1, minutes=4)).row("fence-cleared", {}, key=name)
    found = journal.verdict()
    assert found.verdict is api.CleanVerdict.NOT_CLEAN and found.cause is None
    (cause,) = found.causes
    assert cause.kind is Kind.RECONCILE_MISMATCH and cause.journal_seqs == (fence, bad, again)
    assert (cause.count, cause.symbols, cause.impact_seconds) == (1, ("ABCD",), 240)
    (occurrence,) = cause.occurrences
    assert (occurrence.at, occurrence.ended_at, occurrence.symbol) == (
        OPEN + timedelta(hours=1), OPEN + timedelta(hours=1, minutes=4), "ABCD")
    assert cause.first_at == cause.last_at == OPEN + timedelta(hours=1)


def test_the_owners_own_trades_are_no_cause_but_are_named(tmp_path):
    """A position or order the bot did not open is a manual trade (docs/decisions.md): rows
    written before the mismatch left foreign fences out still read as matching."""
    journal = _clean_day(tmp_path)
    journal.at(OPEN + timedelta(hours=1))
    journal.reconcile(False, "foreign-position:UK: position not opened by this bot; "
                             "foreign-order:m1: open order not in our records")
    journal.row("fence-set", {"cause": "open order not in our records"},
                key=f"{Fence.FOREIGN_ORDER}:m1")
    journal.row("fence-set", {"cause": "position not opened by this bot"},
                key=f"{Fence.FOREIGN_POSITION}:SOFI")
    found = journal.verdict()
    assert (found.verdict, found.causes) == (api.CleanVerdict.CLEAN, ())
    assert found.own_symbols == ("SOFI", "UK")


def test_reconcile_rows_that_disagree_with_no_fence_are_one_occurrence_per_run(tmp_path):
    journal = _clean_day(tmp_path)
    first = journal.at(OPEN + timedelta(hours=1)).reconcile(False, account.NOT_AGREED)
    second = journal.at(OPEN + timedelta(hours=1, minutes=1)).reconcile(False, account.NOT_AGREED)
    journal.at(OPEN + timedelta(hours=1, minutes=3)).reconcile()
    (cause,) = journal.verdict().causes
    assert (cause.count, cause.journal_seqs, cause.impact_seconds) == (1, (first, second), 180)
    assert cause.occurrences[0].symbol is None


def test_an_unknown_outcome_counts_only_while_unresolved_at_the_end_of_the_day(tmp_path):
    journal = _clean_day(tmp_path)
    key = f"{Fence.UNKNOWN_ORDER}:ap-1-e1"
    journal.at(OPEN + timedelta(hours=1)).row("fence-set", {"cause": "crashed during send"}, key)
    journal.at(OPEN + timedelta(hours=1, minutes=1)).row("fence-cleared", {}, key)
    assert journal.verdict().verdict is api.CleanVerdict.CLEAN
    later = journal.at(OPEN + timedelta(hours=5)).row("fence-set", {"cause": "again"}, key)
    found = journal.verdict()
    assert [(c.kind, c.journal_seqs) for c in found.causes] == [
        (Kind.UNKNOWN_ORDER_OUTCOME, (later,))]
    # Still set on the next day: that day is not clean either, until it is cleared.
    journal.session(NEXT)
    journal.day_end(NEXT)
    assert journal.verdict(NEXT).causes[0].journal_seqs == (later,)
    journal.at(datetime(2026, 11, 18, 9, 30, tzinfo=NEW_YORK)).row("fence-cleared", {}, key)
    assert journal.verdict(NEXT).verdict is api.CleanVerdict.NOT_CLEAN
    journal.session(date(2026, 11, 18))
    journal.day_end(date(2026, 11, 18))
    assert journal.verdict(date(2026, 11, 18)).verdict is api.CleanVerdict.CLEAN


def test_each_cause_counts_what_its_kind_is_about(tmp_path):
    journal = Journal(tmp_path)
    journal.session()
    # Two runs of disagreeing rows, an agreeing row between them.
    journal.at(OPEN + timedelta(hours=1)).reconcile(False, "a")
    journal.at(OPEN + timedelta(hours=1, minutes=1)).reconcile()
    journal.at(OPEN + timedelta(hours=1, minutes=2)).reconcile(False, "b")
    for order in ("ap-1-e1", "ap-2-e1"):
        journal.row("fence-set", {"cause": "crashed during send"},
                    f"{Fence.UNKNOWN_ORDER}:{order}")
    journal.day_end(day_clean=False, open_trades=3)
    counts = {c.kind: c.count for c in journal.verdict().causes}
    assert counts == {Kind.RECONCILE_MISMATCH: 2, Kind.UNKNOWN_ORDER_OUTCOME: 2,
                      Kind.DAY_END_NOT_CLEAN: 3}


@pytest.mark.parametrize("open_trades", [None, "2", True])
def test_a_day_end_row_without_a_whole_number_of_open_trades_counts_null(tmp_path,
                                                                         open_trades):
    journal = Journal(tmp_path)
    journal.reconcile()
    journal.day_end(day_clean=False, open_trades=open_trades)
    (cause,) = journal.verdict().causes
    assert cause.kind is Kind.DAY_END_NOT_CLEAN and cause.count is None


def test_unprotected_position_and_safety_exits_are_faults(tmp_path):
    journal = _clean_day(tmp_path)
    journal.at(OPEN + timedelta(hours=1))
    # The ordinary wait for a fresh fill's stop is no fault.
    journal.row("fence-set", {"cause": "verified stop covers 0 of 2"}, f"{Fence.UNPROTECTED}:t1")
    journal.row("exit-requested", {"cause": "session-flatten"}, "t1")
    journal.row("command", {"kind": "flatten", "outcome": "done"}, "c0")
    assert journal.verdict().verdict is api.CleanVerdict.CLEAN
    timeout = journal.row("fence-set", {"cause": "no verified stop for 30 s; exiting"},
                          f"{Fence.UNPROTECTED_TIMEOUT}:t1")
    alert = journal.row("alert", {"kind": "unprotected-position", "text": "t1"})
    stream = journal.row("exit-requested", {"cause": "stream-lost"}, "t1")
    emergency = journal.row("command", {"kind": "emergency", "outcome": "done"}, "c1")
    causes = {c.kind: c.journal_seqs for c in journal.verdict().causes}
    assert causes == {Kind.UNPROTECTED_POSITION: (timeout, alert),
                      Kind.SAFETY_EXIT: (stream, emergency)}


def test_a_fault_makes_a_day_not_clean_even_before_reconcile_rows_were_recorded(tmp_path):
    journal = Journal(tmp_path)
    seq = journal.row("exit-requested", {"cause": "stop-rejected"}, "t1")
    found = journal.verdict()
    assert found.verdict is api.CleanVerdict.NOT_CLEAN
    (cause,) = found.causes
    assert (cause.kind, cause.text, cause.journal_seqs, cause.count) == (
        Kind.SAFETY_EXIT, "exit stop-rejected for trade t1", (seq,), 1)


def test_another_environment_and_another_day_are_not_read(tmp_path):
    journal = _clean_day(tmp_path)
    journal.at(OPEN + timedelta(days=1)).reconcile(False, "x")
    other = Journal(tmp_path / "other", environment="production")
    other.reconcile(False, "x")
    assert journal.verdict().verdict is api.CleanVerdict.CLEAN
    assert other.verdict().cause == cleanday.NOT_RECORDED  # its rows are not "sandbox"


def test_an_unreadable_row_makes_every_day_unknown(tmp_path):
    journal = _clean_day(tmp_path)
    with journal.store.transaction():
        journal.store.execute(
            "INSERT INTO journal(at_utc, run_id, kind, key, body) VALUES (?, ?, ?, ?, ?)",
            ("not a time", journal.run, account.RECONCILE_CHECKED, None, "{}"))
    found = journal.verdict()
    assert found.verdict is api.CleanVerdict.UNKNOWN
    assert found.cause is not None and found.cause.startswith("journal unreadable: journal row")


def test_no_database_is_unknown(tmp_path):
    found = clean_days(None, "sandbox", [DAY, TODAY], TODAY, CALENDAR, MAX_GAP)
    assert found[DAY].cause == cleanday.NOT_RECORDED and found[TODAY].cause == cleanday.NOT_OVER


def test_days_carry_the_verdict(tmp_path):
    from tickr.api.history import History, HistoryPaths

    journal = _clean_day(tmp_path)
    journal.store.close()
    paths = HistoryPaths("sandbox", tmp_path / "db.sqlite3", tmp_path / "capture", CALENDAR_DIR,
                         MAX_GAP, tmp_path / "decisions")
    (summary,) = History(paths).days(TODAY).days
    assert summary.day == DAY and summary.clean.verdict is api.CleanVerdict.CLEAN
    assert api.loads(api.DaysV1, api.dumps(History(paths).days(TODAY))).days == (summary,)


@pytest.mark.parametrize(("skip", "gap"), [
    ((time(11, 0), time(13, 0)), ("15:55:00", "18:00:00")),  # hours of failed reads
    ((time(9, 0), time(10, 0)), ("14:30:00", "15:00:00")),  # no row near the open
    ((time(15, 30), time(17, 0)), ("20:25:00", "21:00:00")),  # none near the close
])
def test_a_long_gap_between_reconcile_rows_in_the_session_is_unknown(tmp_path, skip, gap):
    journal = Journal(tmp_path)
    journal.session(skip=skip)
    journal.day_end()
    found = journal.verdict()
    assert found.verdict is api.CleanVerdict.UNKNOWN
    assert found.cause is not None and found.cause.startswith(
        f"no reconcile-checked row from 2026-11-16T{gap[0]}.000Z to 2026-11-16T{gap[1]}.000Z")
    assert "reconcile_max_gap_seconds 900" in found.cause


def test_a_gap_up_to_the_largest_allowed_and_one_outside_the_session_stay_clean(tmp_path):
    journal = Journal(tmp_path)
    # 10:00 -> 10:15 is exactly 900 s; 16:05 -> 19:00 is after the close.
    journal.session(skip=(time(10, 1), time(10, 15)))
    journal.at(datetime(2026, 11, 16, 19, 0, tzinfo=NEW_YORK)).reconcile()
    journal.day_end()
    assert journal.verdict().verdict is api.CleanVerdict.CLEAN


def test_without_a_calendar_no_day_is_clean(tmp_path):
    journal = _clean_day(tmp_path)
    assert journal.verdict(calendar=None).cause == cleanday.NO_CALENDAR
    weekend = date(2026, 11, 14)
    journal.session(weekend)
    journal.day_end(weekend)
    assert journal.verdict(weekend).cause.startswith("calendar: ")


def test_a_kept_fold_reads_only_new_rows_and_agrees_with_a_full_read(tmp_path):
    """GET /days keeps one fold and extends it per request (backlog T17): every verdict equals
    the one a fold of the whole journal gives, and no row is decoded twice."""
    journal = Journal(tmp_path)
    fold = cleanday.JournalFold("sandbox")
    days = [DAY, NEXT]
    key = f"{Fence.UNKNOWN_ORDER}:ap-1-e1"

    def same() -> None:
        kept = clean_days(journal.store, "sandbox", days, TODAY, CALENDAR, MAX_GAP, fold)
        assert kept == clean_days(journal.store, "sandbox", days, TODAY, CALENDAR, MAX_GAP)
        again = clean_days(journal.store, "sandbox", days, TODAY, CALENDAR, MAX_GAP, fold)
        assert again == kept  # a verdict never adds to the fold's own rows

    same()
    journal.session()
    same()
    journal.at(OPEN + timedelta(hours=5)).row("fence-set", {"cause": "x"}, key)
    journal.day_end()
    same()
    journal.session(NEXT)
    journal.at(datetime(2026, 11, 17, 12, tzinfo=NEW_YORK)).row("fence-cleared", {}, key)
    journal.day_end(NEXT)
    same()
    read = fold.last_seq
    decoded: list[int] = []
    real = cleanday._read
    cleanday._read = lambda row: (decoded.append(row["seq"]), real(row))[1]
    try:
        same_rows = clean_days(journal.store, "sandbox", days, TODAY, CALENDAR, MAX_GAP, fold)
        assert decoded == [] and fold.last_seq == read
        seq = journal.at(OPEN + timedelta(hours=6)).reconcile()
        clean_days(journal.store, "sandbox", days, TODAY, CALENDAR, MAX_GAP, fold)
        assert decoded == [seq]
    finally:
        cleanday._read = real
    assert same_rows[NEXT].verdict is api.CleanVerdict.CLEAN


def test_a_kept_fold_starts_over_on_another_database_file(tmp_path):
    first = _clean_day(tmp_path / "a")
    fold = cleanday.JournalFold("sandbox")
    assert clean_days(first.store, "sandbox", [DAY], TODAY, CALENDAR, MAX_GAP,
                      fold)[DAY].verdict is api.CleanVerdict.CLEAN
    other = Journal(tmp_path / "b")  # a restored or replaced file: its rows differ
    other.at(OPEN).reconcile(False, "x")
    for _ in range(first.store.query("SELECT MAX(seq) AS n FROM journal")[0]["n"]):
        other.row("noise", {})
    found = clean_days(other.store, "sandbox", [DAY], TODAY, CALENDAR, MAX_GAP, fold)
    assert found == clean_days(other.store, "sandbox", [DAY], TODAY, CALENDAR, MAX_GAP)
    assert found[DAY].verdict is api.CleanVerdict.NOT_CLEAN


def test_an_unprotected_alert_is_one_occurrence_of_its_fence_with_the_time_without_a_stop(
        tmp_path):
    """The alert names the short `unprotected` fence it is about (runtime.watch); its rows,
    one per channel, and the fence's stretch are one occurrence."""
    journal = _clean_day(tmp_path)
    _trade(journal, "t1", "KLMN")
    name = f"{Fence.UNPROTECTED}:t1"
    journal.at(OPEN + timedelta(hours=1)).row("fence-set", {"cause": "verified stop covers 0 "
                                                            "of 2"}, key=name)
    journal.at(OPEN + timedelta(hours=1, seconds=30))
    alerts = [journal.row("alert", {"kind": "unprotected-position",
                                    "text": f"{name}: verified stop covers 0 of 2"})
              for _ in ("telegram", "push")]
    journal.at(OPEN + timedelta(hours=1, seconds=38)).row("fence-cleared", {}, key=name)
    (cause,) = journal.verdict().causes
    assert cause.kind is Kind.UNPROTECTED_POSITION and cause.journal_seqs == tuple(alerts)
    assert (cause.count, cause.symbols, cause.impact_seconds) == (1, ("KLMN",), 38)
    (occurrence,) = cause.occurrences
    assert occurrence.at == OPEN + timedelta(hours=1)


def test_a_channels_alert_row_journaled_after_the_clear_joins_its_fences_occurrence(tmp_path):
    journal = _clean_day(tmp_path)
    _trade(journal, "t1", "KLMN")
    name = f"{Fence.UNPROTECTED}:t1"
    journal.at(OPEN + timedelta(hours=1)).row("fence-set", {"cause": "x"}, key=name)
    text = f"{name}: verified stop covers 0 of 2"
    journal.at(OPEN + timedelta(hours=1, seconds=30)).row(
        "alert", {"kind": "unprotected-position", "text": text})
    journal.at(OPEN + timedelta(hours=1, seconds=38)).row("fence-cleared", {}, key=name)
    journal.at(OPEN + timedelta(hours=1, seconds=45)).row(  # the slower channel's send ended
        "alert", {"kind": "unprotected-position", "text": text})
    (cause,) = journal.verdict().causes
    assert (cause.count, cause.impact_seconds) == (1, 38)


def test_an_operator_fence_ends_with_its_trades_close_not_its_clear(tmp_path):
    """stop-rejected stays until the operator clears it: the time without a stop ends when the
    safety exit closed the trade."""
    journal = _clean_day(tmp_path)
    _trade(journal, "t1", "KLMN")
    name = f"{Fence.STOP_REJECTED}:t1"
    journal.at(OPEN + timedelta(hours=1)).row("fence-set", {"cause": "x"}, key=name)
    with journal.store.transaction():
        journal.store.execute("UPDATE trades SET closed_at = ? WHERE trade_id = 't1'",
                              ((OPEN + timedelta(hours=1, seconds=9)).isoformat(),))
    journal.at(OPEN + timedelta(hours=4)).row("fence-cleared", {"by": "operator"}, key=name)
    (cause,) = journal.verdict().causes
    assert cause.impact_seconds == 9
    assert cause.occurrences[0].ended_at == OPEN + timedelta(hours=1, seconds=9)


def test_a_manual_position_is_named_every_date_it_is_held(tmp_path):
    journal = _clean_day(tmp_path)
    name = f"{Fence.FOREIGN_POSITION}:UK"
    journal.at(OPEN + timedelta(hours=1)).row("fence-set", {"cause": "x"}, key=name)
    journal.session(NEXT)
    journal.day_end(NEXT)
    later = date(2026, 11, 18)
    journal.session(later)
    journal.at(datetime(2026, 11, 18, 11, tzinfo=NEW_YORK)).row("fence-cleared", {}, key=name)
    journal.day_end(later)
    after = date(2026, 11, 19)
    journal.session(after)
    journal.day_end(after)
    assert [journal.verdict(d).own_symbols for d in (DAY, NEXT, later, after)] == [
        ("UK",), ("UK",), ("UK",), ()]
    assert journal.verdict(NEXT).verdict is api.CleanVerdict.CLEAN


def test_an_unknown_outcome_named_by_reconcile_rows_ends_at_its_clear(tmp_path):
    journal = _clean_day(tmp_path)
    name = f"{Fence.UNKNOWN_ORDER}:ap-1-e1"
    journal.at(OPEN + timedelta(hours=1)).row("fence-set", {"cause": "crashed during send"},
                                              key=name)
    journal.at(OPEN + timedelta(hours=1, seconds=5)).reconcile(
        False, f"{name}: crashed during send")
    journal.at(OPEN + timedelta(hours=1, minutes=1)).row("fence-cleared", {}, key=name)
    (cause,) = journal.verdict().causes
    assert cause.kind is Kind.RECONCILE_MISMATCH
    assert (cause.count, cause.impact_seconds) == (1, 60)


def test_reconcile_rows_of_two_stretches_of_one_fence_are_two_occurrences(tmp_path):
    """The first stretch began the day before: no fence-set row this date names it."""
    journal = Journal(tmp_path)
    name = f"{Fence.QUANTITY_MISMATCH}:t1"
    journal.at(OPEN - timedelta(hours=12)).row("fence-set", {"cause": "x"}, key=name)
    journal.session()
    journal.at(OPEN + timedelta(minutes=1)).reconcile(False, f"{name}: x")
    journal.at(OPEN + timedelta(minutes=2)).row("fence-cleared", {}, key=name)
    journal.at(OPEN + timedelta(hours=2)).row("fence-set", {"cause": "x"}, key=name)
    journal.at(OPEN + timedelta(hours=2, minutes=1)).reconcile(False, f"{name}: x")
    journal.at(OPEN + timedelta(hours=2, minutes=3)).row("fence-cleared", {}, key=name)
    journal.day_end()
    (cause,) = journal.verdict().causes
    starts = [o.at for o in cause.occurrences]
    assert starts == [OPEN - timedelta(hours=12), OPEN + timedelta(hours=2)]
    # Of the first stretch only this date's part counts: midnight to 09:32.
    assert cause.impact_seconds == (9 * 3600 + 32 * 60) + 3 * 60
