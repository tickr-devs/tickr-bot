"""Clean-day verdicts for GET /days, from the bot's journal only (docs/api.md, "Clean day").

A New York date is clean when the journal proves the broker and the bot's records agreed all
day: reconcile passes were recorded and none mismatched, no unknown order outcome was left
unresolved at the day's end, no position went unprotected, no exit was forced by a safety fault
and no emergency command ran, and the day-end check found nothing of the bot's left and its
records agreeing. A manual trade (a foreign position or order, the owner's) is never a fault.

Refuse, never guess: a fault proven by a row makes the date `not_clean` (each cause names its
rows); otherwise anything the journal does not prove makes it `unknown` with one cause (the day
is not over, no `reconcile-checked` row that date, no day-end row, unknown day-end reads, a gap
between reconcile rows in the regular session longer than `[orders] reconcile_max_gap_seconds`,
a row that cannot be read). Read-only and display only: nothing in the bot reads it.

The journal kinds read here are written by the runtime; `tests/api/test_cleanday.py` checks
that these names equal the writers' own constants.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from tickr.api import contract as api
from tickr.api.causes import safe_cause
from tickr.calendar import NEW_YORK, CalendarRefused, SessionCalendar, ny_date_of
from tickr.engine.core import LISTED_KEY, Fence
from tickr.store import Store

RECONCILE_CHECKED = "reconcile-checked"  # runtime.account.RECONCILE_CHECKED
DAY_END = "day-end"  # runtime.dayend.DAY_END
ALERT = "alert"  # runtime.watch.ALERT
COMMAND = "command"  # runtime.service.COMMAND
FENCE_SET, FENCE_CLEARED = "fence-set", "fence-cleared"  # engine.core
EXIT_REQUESTED = "exit-requested"  # engine.core.request_exit
KINDS = (RECONCILE_CHECKED, DAY_END, ALERT, COMMAND, FENCE_SET, FENCE_CLEARED, EXIT_REQUESTED)

# Fences whose setting proves the broker and the records differed (runtime.account
# MISMATCH_FENCES without the unknown-outcome ones below).
MISMATCH = frozenset({Fence.QUANTITY_MISMATCH, Fence.RESURRECTED, Fence.ORDER_MISSING,
                      Fence.OVER_PROTECTED})
# A position or open order the bot did not open: a manual trade, the owner's
# (docs/decisions.md). Never a fault; its symbols are the day's `own_symbols`.
FOREIGN = frozenset({Fence.FOREIGN_POSITION, Fence.FOREIGN_ORDER})
# Fences of an order (or cancel, or replace) whose outcome is not known; a fault when still set
# at the end of the date.
UNKNOWN_OUTCOME = frozenset({Fence.UNKNOWN_ORDER, Fence.STATUS_UNKNOWN, Fence.CANCEL_UNKNOWN,
                             Fence.REPLACE_UNRESOLVED, Fence.DETAIL_UNREADABLE,
                             Fence.ORDER_CONFLICT})
UNPROTECTED = frozenset({Fence.UNPROTECTED_TIMEOUT, Fence.STOP_REJECTED, Fence.WATCH_BLIND,
                         Fence.HELD_OUTSIDE_SESSIONS})
# Fences whose set and clear times the fold keeps, so an occurrence knows when it ended. The
# short `unprotected` fence is kept too: an unprotected-position alert names it, and its
# stretch is the time the position had no verified stop.
TIMED = MISMATCH | FOREIGN | UNPROTECTED | {Fence.UNPROTECTED}
FENCE_NAMES = frozenset(str(f) for f in Fence)
UNPROTECTED_ALERT = "unprotected-position"  # runtime.alerts.AlertKind.UNPROTECTED_POSITION
# Exit causes the engine and runtime give when a safety fault forces the close
# (engine.core: stop-rejected, unprotected-too-long, watched-stop-blind;
# runtime.market.STREAM_LOST_EXIT).
SAFETY_EXITS = frozenset({"stop-rejected", "unprotected-too-long", "stream-lost",
                          "watched-stop-blind"})
EMERGENCY = str(api.CommandKind.EMERGENCY)
ALERT_TEXT = "alert: "  # an unprotected-position alert's fault text (reasons: unprotected_alert)

NOT_OVER = "the day is not over"
NOT_RECORDED = ("not recorded: no reconcile-checked row that date (the bot records them since "
                "[orders] reconcile_proof_seconds was added)")
NO_DAY_END = "no day-end row that date (the bot was not running after the flatten time)"
DAY_END_UNKNOWN = "the day-end check had no broker reads (day_clean null)"
NO_CALENDAR = "the session calendar cannot be read"

# One `name: cause` part of a reconcile-checked `mismatch` (runtime.account._fence_causes):
# a fence name (`fence` or `fence:key`), then its cause.
_FENCE_PART = re.compile(r"(?P<fence>[a-z-]+)(?::(?P<key>[^\s:]*))?: (?P<cause>.+)")
# An unprotected-position alert's text starts with the fence it is about (runtime.watch).
_ALERT_FENCE = re.compile(r"(?P<fence>[a-z-]+):(?P<key>[^\s:]+): ")


class _Unreadable(ValueError):
    pass


@dataclass(frozen=True)
class _Hit:
    """One journal row of a fault: when, the fence or trade it is about (`subject`, a fence
    name `fence:key`, a trade id, or "" when the row names none) and its plain text."""

    seq: int
    at: datetime
    subject: str
    text: str


@dataclass(frozen=True)
class _Check:
    """A reconcile-checked row: `fences` the non-foreign fence names its mismatch names (with
    their causes), `disagree` when it does not match and names none (the records alone
    disagreed, or a part in no known shape)."""

    seq: int
    at: datetime
    matches: bool
    fences: tuple[tuple[str, str], ...]
    disagree: str | None


@dataclass
class _Day:
    reconcile: list[tuple[int, datetime]] = field(default_factory=list)
    checks: list[_Check] = field(default_factory=list)
    faults: dict[api.CleanCauseKind, list[_Hit]] = field(default_factory=dict)
    day_end: tuple[int, dict[str, Any]] | None = None
    own: set[str] = field(default_factory=set)  # symbols of foreign positions
    day_end_at: datetime | None = None

    def copy(self) -> _Day:
        """A copy a verdict may add its end-of-day faults to (the fold's own stays as read)."""
        return _Day(list(self.reconcile), list(self.checks),
                    {k: list(v) for k, v in self.faults.items()}, self.day_end, set(self.own),
                    self.day_end_at)

    def fault(self, kind: api.CleanCauseKind, seq: int, at: datetime, subject: str,
              text: str) -> None:
        self.faults.setdefault(kind, []).append(_Hit(seq, at, subject, text))


def _end_of(day: date) -> datetime:
    return datetime.combine(day + timedelta(days=1), time(), NEW_YORK)


def _read(row: Any) -> tuple[datetime, dict[str, Any]]:
    try:
        at = datetime.fromisoformat(row["at_utc"])
        body = json.loads(row["body"])
        if at.tzinfo is None or not isinstance(body, dict):
            raise ValueError("no UTC offset or not an object")
        return at, body
    except (ValueError, TypeError) as exc:
        raise _Unreadable(f"journal row {row['seq']} ({row['kind']}): "
                          f"{type(exc).__name__}") from exc


def _check(seq: int, at: datetime, matches: bool, mismatch: Any) -> _Check:
    """Split a reconcile-checked row's `mismatch` into its fence parts. A row whose every part
    names a foreign fence matches: the owner's own trades are no mismatch. Rows written before
    foreign fences were left out of the mismatch name them too, hence the parse."""
    if matches:
        return _Check(seq, at, True, (), None)
    text = mismatch if isinstance(mismatch, str) else ""
    parts = [_FENCE_PART.fullmatch(part) for part in text.split("; ")] if text else []
    if not parts or any(p is None or p["fence"] not in FENCE_NAMES for p in parts):
        return _Check(seq, at, False, (), text or "records differ")
    named = tuple((p["fence"] + (f":{p['key']}" if p["key"] is not None else ""), p["cause"])
                  for p in parts if p is not None and p["fence"] not in FOREIGN)
    return _Check(seq, at, not named, named, None)


class JournalFold:
    """The clean-day rows of one environment folded in journal order: rows bucketed by New
    York date, every unknown-outcome fence's (set seq, set at, cleared at) stretches, and the
    set and cleared times of the fences an occurrence's end is read from (`TIMED`).

    Extended with only the rows after the last one it read, so a long-running reader (the API
    server answering GET /days every few seconds) decodes each journal row once, not the whole
    journal per request (backlog T17). The journal is append-only and SQLite commits one
    writer at a time, so a row never appears below one already read. A database where the
    last row read is gone or differs is another file (restored from a backup, say): it is
    folded again from the start."""

    def __init__(self, environment: str) -> None:
        self.environment = environment
        self._reset()

    def _reset(self) -> None:
        self.days: dict[date, _Day] = {}
        self.stretches: dict[str, list[tuple[int, datetime, datetime | None]]] = {}
        self.spans: dict[str, list[tuple[int, datetime, datetime | None]]] = {}
        self.last_seq = 0
        self.last_at: str | None = None  # at_utc of row `last_seq` (same file check)
        self.unreadable: str | None = None  # the first row that could not be read

    def extend(self, store: Store) -> None:
        if self.last_seq:
            same = store.query("SELECT at_utc FROM journal WHERE seq = ?", (self.last_seq,))
            if not same or same[0]["at_utc"] != self.last_at:
                self._reset()
        if self.unreadable is not None:
            return  # every verdict is unknown with that cause until the file changes
        marks = ", ".join("?" for _ in KINDS)
        rows = store.query(
            f"SELECT seq, at_utc, kind, key, body FROM journal WHERE kind IN ({marks}) "
            "AND seq > ? AND run_id IN (SELECT run_id FROM runs WHERE environment = ?) "
            "ORDER BY seq", (*KINDS, self.last_seq, self.environment))
        try:
            for row in rows:
                self._add(row)
                self.last_seq, self.last_at = row["seq"], row["at_utc"]
        except _Unreadable as exc:
            self.unreadable = safe_cause(exc)

    @staticmethod
    def _close(spans: dict[str, list[tuple[int, datetime, datetime | None]]], key: str,
               at: datetime) -> None:
        if spans.get(key):
            first, since, cleared = spans[key][-1]
            if cleared is None:
                spans[key][-1] = (first, since, at)

    def _add(self, row: Any) -> None:
        at, body = _read(row)
        kind, key, seq = row["kind"], row["key"] or "", row["seq"]
        day = self.days.setdefault(ny_date_of(at), _Day())
        fence, _, fence_key = key.partition(":")
        if kind == FENCE_SET and fence in TIMED:
            self.spans.setdefault(key, []).append((seq, at, None))
        elif kind == FENCE_CLEARED and fence in TIMED:
            self._close(self.spans, key, at)
        if kind == RECONCILE_CHECKED:
            matches = body.get("matches_records")
            if not isinstance(matches, bool):
                raise _Unreadable(f"journal row {seq} ({kind}): no matches_records")
            day.reconcile.append((seq, at))
            check = _check(seq, at, matches, body.get("mismatch"))
            day.checks.append(check)
            if not matches:
                day.own.update(p["key"] for p in (_FENCE_PART.fullmatch(part) for part in
                                                  str(body.get("mismatch")).split("; "))
                               if p is not None and p["fence"] == Fence.FOREIGN_POSITION
                               and p["key"])
        elif kind == DAY_END:
            if key == ny_date_of(at).isoformat():
                day.day_end, day.day_end_at = (seq, body), at
        elif kind == FENCE_SET and fence == Fence.FOREIGN_POSITION and fence_key:
            day.own.add(fence_key)
        elif kind == FENCE_SET and fence in MISMATCH:
            day.fault(api.CleanCauseKind.RECONCILE_MISMATCH, seq, at, key,
                      f"{key}: {body.get('cause')}")
        elif kind == FENCE_SET and fence in UNPROTECTED:
            day.fault(api.CleanCauseKind.UNPROTECTED_POSITION, seq, at, key,
                      f"{key}: {body.get('cause')}")
        elif kind == FENCE_SET and fence in UNKNOWN_OUTCOME:
            self.stretches.setdefault(key, []).append((seq, at, None))
        elif kind == FENCE_CLEARED and fence in UNKNOWN_OUTCOME:
            self._close(self.stretches, key, at)
        elif kind == ALERT and body.get("kind") == UNPROTECTED_ALERT:
            text = str(body.get("text"))
            named = _ALERT_FENCE.match(text)
            day.fault(api.CleanCauseKind.UNPROTECTED_POSITION, seq, at,
                      f"{named['fence']}:{named['key']}" if named else "", ALERT_TEXT + text)
        elif kind == EXIT_REQUESTED and body.get("cause") in SAFETY_EXITS:
            day.fault(api.CleanCauseKind.SAFETY_EXIT, seq, at, key,
                      f"exit {body.get('cause')} for trade {key}")
        elif kind == COMMAND and body.get("kind") == EMERGENCY:
            day.fault(api.CleanCauseKind.SAFETY_EXIT, seq, at, "",
                      f"emergency command ({body.get('outcome')})")


def _gap(day: date, times: list[datetime], calendar: SessionCalendar | None,
         max_gap: Decimal) -> str | None:
    """Why the reconcile rows do not cover the regular session, or None when they do: every
    gap between the last row before the open (else the open), the rows inside the session and
    the first row after the close (else the close) is at most `max_gap` seconds."""
    if calendar is None:
        return NO_CALENDAR
    try:
        session = calendar.day(day)
    except CalendarRefused as exc:
        return f"calendar: {safe_cause(exc)}"
    start, end = session.regular_open, session.regular_close
    before = [t for t in times if t <= start]
    after = [t for t in times if t >= end]
    points = [max(before, default=start), *sorted(t for t in times if start < t < end),
              min(after, default=end)]
    for earlier, later in zip(points, points[1:], strict=False):
        seconds = (later - earlier).total_seconds()
        if seconds > max_gap:
            return (f"no reconcile-checked row from {api.format_time(earlier)} to "
                    f"{api.format_time(later)} ({seconds:.0f} s, more than [orders] "
                    f"reconcile_max_gap_seconds {max_gap})")
    return None


Spans = dict[str, list[tuple[int, datetime, datetime | None]]]


@dataclass
class _Occurrence:
    """One time a cause happened, before its symbol is looked up: `subject` is the fence name,
    trade id or order id it is about ("" when none), `seqs` the rows that show it."""

    at: datetime
    ended_at: datetime | None
    subject: str
    text: str
    seqs: list[int]


def _span(spans: Spans, name: str, at: datetime) -> tuple[datetime, datetime | None] | None:
    """The latest stretch of fence `name` that began at or before `at`, set or already cleared
    (an alert's per-channel row is journaled once its send ends, often after the clear); None
    when the journal holds none."""
    found = None
    for _, since, cleared in spans.get(name, ()):
        if since <= at:
            found = (since, cleared)
    return found


def _grouped(hits: list[_Hit], spans: Spans) -> list[_Occurrence]:
    """Rows of one fence's stretch are one occurrence (a fence row and the alerts about it, an
    alert journaled once per channel), from the stretch's start to its clear. Rows that name
    no fence are one occurrence per distinct text."""
    groups: dict[tuple[str, datetime | None], _Occurrence] = {}
    for hit in hits:
        span = _span(spans, hit.subject, hit.at) if hit.subject else None
        since, ended = span if span is not None else (hit.at, None)
        key = (hit.subject, since) if hit.subject else (hit.text, None)
        occurrence = groups.setdefault(key, _Occurrence(since, ended, hit.subject, hit.text, []))
        occurrence.seqs.append(hit.seq)
        if occurrence.text.startswith(ALERT_TEXT) and not hit.text.startswith(ALERT_TEXT):
            occurrence.text = hit.text  # the fence's own cause reads better than its alert
    return list(groups.values())


def _mismatches(hits: list[_Hit], checks: list[_Check], spans: Spans) -> list[_Occurrence]:
    """Mismatch fences each once per stretch (a reconcile row that names one adds its row);
    runs of reconcile rows that disagree with no fence named, from the first such row to the
    next row that does not."""
    occurrences = _grouped(hits, spans)
    by_stretch = {(o.subject, o.at): o for o in occurrences if o.subject}
    run: _Occurrence | None = None
    for check in checks:
        if check.disagree is not None:
            if run is None:
                run = _Occurrence(check.at, None, "", f"reconcile: {check.disagree}", [])
                occurrences.append(run)
            run.seqs.append(check.seq)
            continue
        if run is not None:
            run.ended_at, run = check.at, None
        for name, cause in check.fences:
            span = _span(spans, name, check.at)
            since, ended = span if span is not None else (check.at, None)
            if (name, since) not in by_stretch:
                by_stretch[name, since] = _Occurrence(since, ended, name, f"{name}: {cause}", [])
                occurrences.append(by_stretch[name, since])
            by_stretch[name, since].seqs.append(check.seq)
    return occurrences


def _impact(occurrences: list[_Occurrence], day: date) -> int | None:
    """Seconds of `day` covered by the occurrences (overlaps once); None when one has no known
    end, as how long it lasted is then not proven."""
    if any(o.ended_at is None for o in occurrences):
        return None
    start, end = _end_of(day) - timedelta(days=1), _end_of(day)
    total, reach = 0.0, start
    for since, until in sorted((max(o.at, start), min(o.ended_at, end)) for o in occurrences
                               if o.ended_at is not None):
        since = max(since, reach)
        if until > since:
            total += (until - since).total_seconds()
            reach = until
    return round(total)


def _occurrences(kind: api.CleanCauseKind, hits: list[_Hit], found: _Day,
                 spans: Spans) -> list[_Occurrence]:
    if kind is api.CleanCauseKind.RECONCILE_MISMATCH:
        return _mismatches(hits, found.checks, spans)
    if kind is api.CleanCauseKind.UNPROTECTED_POSITION:
        return _grouped(hits, spans)
    return [_Occurrence(h.at, None, h.subject, h.text, [h.seq]) for h in hits]


def _count(kind: api.CleanCauseKind, occurrences: list[_Occurrence], found: _Day) -> int | None:
    """`CleanCause.count`: the open trades the day-end row reports (None when it does not say
    with a whole number), else one per occurrence (for unknown_order_outcome one per order
    still unresolved at the day's end)."""
    if kind is api.CleanCauseKind.DAY_END_NOT_CLEAN:
        trades = None if found.day_end is None else found.day_end[1].get("open_trades")
        return trades if isinstance(trades, int) and not isinstance(trades, bool) else None
    return len(occurrences)


SymbolOf = Callable[[str], str | None]
ClosedOf = Callable[[str], datetime | None]


def _cause(kind: api.CleanCauseKind, occurrences: list[_Occurrence], found: _Day, day: date,
           symbol_of: SymbolOf) -> api.CleanCause:
    occurrences.sort(key=lambda o: o.at)
    shown = tuple(api.CleanOccurrence(o.at, o.ended_at, symbol_of(o.subject), o.text)
                  for o in occurrences)
    timed = kind in (api.CleanCauseKind.RECONCILE_MISMATCH,
                     api.CleanCauseKind.UNPROTECTED_POSITION)
    return api.CleanCause(
        kind, "; ".join(dict.fromkeys(o.text for o in occurrences)),
        tuple(sorted({seq for o in occurrences for seq in o.seqs})),
        _count(kind, occurrences, found),
        symbols=tuple(sorted({o.symbol for o in shown if o.symbol})),
        first_at=shown[0].at if shown else None, last_at=shown[-1].at if shown else None,
        impact_seconds=_impact(occurrences, day) if timed else None, occurrences=shown)


def _verdict(day: date, today: date, found: _Day, stretches: Spans, spans: Spans,
             calendar: SessionCalendar | None, max_gap: Decimal,
             symbol_of: SymbolOf, closed_of: ClosedOf) -> api.CleanDay:
    end = _end_of(day)
    start = end - timedelta(days=1)
    # Every fence's stretches: a reconcile row names unknown-outcome fences too.
    timed = {**stretches, **spans}
    mismatch = api.CleanCauseKind.RECONCILE_MISMATCH
    faults: dict[api.CleanCauseKind, list[_Occurrence]] = {
        kind: _occurrences(kind, hits, found, timed)
        for kind, hits in {mismatch: [], **found.faults}.items()}
    for occurrence in faults.get(api.CleanCauseKind.UNPROTECTED_POSITION, ()):
        # A position has a stop again, or none to protect, once its trade is closed: an
        # operator fence (stop-rejected, unprotected-timeout) stays until it is cleared by hand.
        closed = closed_of(occurrence.subject)
        if closed is not None and (occurrence.ended_at is None or closed < occurrence.ended_at):
            occurrence.ended_at = max(closed, occurrence.at)
    # A manual position held that date, whenever its fence was set.
    own = found.own | {name.partition(":")[2] for name, stretches_of in spans.items()
                       if name.startswith(f"{Fence.FOREIGN_POSITION}:")
                       and any(since < end and (cleared is None or cleared >= start)
                               for _, since, cleared in stretches_of)}
    for key, spans_of in sorted(stretches.items()):
        for seq, since, cleared in spans_of:
            if since < end and (cleared is None or cleared >= end):
                faults.setdefault(api.CleanCauseKind.UNKNOWN_ORDER_OUTCOME, []).append(
                    _Occurrence(since, cleared, key, f"{key}: still set at the end of the day",
                                [seq]))
    if found.day_end is not None and found.day_end[1].get("day_clean") is False:
        body = found.day_end[1]
        faults[api.CleanCauseKind.DAY_END_NOT_CLEAN] = [_Occurrence(
            found.day_end_at or end, None, "",
            f"day end: broker_flat {body.get('broker_flat')}, agree "
            f"{body.get('agree')}, open_trades {body.get('open_trades')}", [found.day_end[0]])]
    times = [at for _, at in found.reconcile]
    causes = tuple(_cause(kind, occurrences, found, day, symbol_of)
                   for kind, occurrences in sorted(faults.items()) if occurrences)
    day_end = None if found.day_end is None else found.day_end[0]
    cause = (NOT_OVER if day >= today
             else None if causes
             else NOT_RECORDED if not times
             else NO_DAY_END if found.day_end is None
             else DAY_END_UNKNOWN if found.day_end[1].get("day_clean") is not True
             else _gap(day, times, calendar, max_gap))
    verdict = (api.CleanVerdict.UNKNOWN if cause is not None
               else api.CleanVerdict.NOT_CLEAN if causes else api.CleanVerdict.CLEAN)
    return api.CleanDay(verdict, cause, causes if verdict is api.CleanVerdict.NOT_CLEAN else (),
                        len(times), min(times, default=None), max(times, default=None),
                        day_end, own_symbols=tuple(sorted(own - {""})))


def unknown(day_cause: str) -> api.CleanDay:
    return api.CleanDay(api.CleanVerdict.UNKNOWN, day_cause, (), 0, None, None, None)


def clean_days(store: Store | None, environment: str, days: Iterable[date], today: date,
               calendar: SessionCalendar | None, max_gap: Decimal,
               fold: JournalFold | None = None) -> dict[date, api.CleanDay]:
    """The verdict of each date. `store` None (no database yet): every date is unknown. A
    journal row that cannot be read makes every date unknown with that cause. `calendar` (None:
    it cannot be read) gives the regular session the reconcile rows must cover with no gap
    longer than `max_gap` seconds ([orders] reconcile_max_gap_seconds). `fold` (the caller's
    own, of `environment`, kept between calls) is extended with the new rows only; None folds
    the whole journal for this call."""
    wanted = list(days)
    if store is None:
        return {d: unknown(NOT_OVER if d >= today else NOT_RECORDED) for d in wanted}
    fold = fold if fold is not None else JournalFold(environment)
    fold.extend(store)
    if fold.unreadable is not None:
        return {d: unknown(f"journal unreadable: {fold.unreadable}") for d in wanted}
    symbols: dict[str, str | None] = {}

    def symbol_of(subject: str) -> str | None:
        """The symbol an occurrence is about: its trade's or its order's; None when the
        journal names neither."""
        key = subject.partition(":")[2] or subject
        key = key.removesuffix(LISTED_KEY)
        if not key:
            return None
        if key not in symbols:
            row = (store.query("SELECT symbol FROM trades WHERE trade_id = ?", (key,))
                   or store.query("SELECT symbol FROM orders WHERE client_order_id = ?", (key,)))
            symbols[key] = row[0]["symbol"] if row else None
        return symbols[key]

    closed: dict[str, datetime | None] = {}

    def closed_of(subject: str) -> datetime | None:
        """When the trade an occurrence is about was closed; None when it is open or the
        occurrence names no trade."""
        key = subject.partition(":")[2] or subject
        if key not in closed:
            row = store.query("SELECT closed_at FROM trades WHERE trade_id = ?", (key,))
            closed[key] = (datetime.fromisoformat(row[0]["closed_at"])
                           if row and row[0]["closed_at"] else None)
        return closed[key]

    return {d: _verdict(d, today, fold.days.get(d, _Day()).copy(), fold.stretches, fold.spans,
                        calendar, max_gap, symbol_of, closed_of)
            for d in wanted}
