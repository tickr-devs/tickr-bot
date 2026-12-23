"""Live layer-1 features: at the end of each minute m, the feature rows of the cohort.

Driven by the day's scoring process (`tickr.model.serve`) and by tests/model/test_live.py; the
bot's own loop never calls it.

It composes the pieces that already exist, each the training's own code or its file format,
in the live date context of the day (`full.LiveContext`, built by the caller from the bot's
calendar and the bundle's session policy: the date boundary, the feature-only table code, the
day's close). Each close takes the wall clock once (`clock`): that instant is the RECEIPT CUTOFF
of the minute (`full`, EACH MINUTE HAS TWO BOUNDS), the receipt of every bar and tick row the
close hands in, and the cutoff of the close's tick snapshot (`TickStore.snapshot`): the close
uses only what had arrived by that instant (a minute closed before its end refuses
`cutoff_before_mark`).

- bars: today's full-market minute bars, cut at m (bars of a later minute are left out, the
  prefix rule): either the bot's own bar tape (`StreamTape`, the stream's numbers per symbol,
  read with `DayTable.rows_tape`: no frame of the whole day is built or kept) or a
  `DayBars` from `MinuteStream` (its frame every close); and the 20-session `DayState`. The
  table code's rows of m (`incremental.DayTable`: the rows of `LiveContext.table_rows`, bit
  for bit, without rebuilding the whole market's day at every minute) are the COHORT: the
  training's row rule decides which symbols get a row. The screener lists (what the bot may
  trade) stay apart: a symbol the caller wants that has no row is refused `not_in_cohort`.
- held symbols (`close(held=...)`, only without the training folders): one that is no candidate
  at m but was earlier today gets the training's later row (`tickr.model.features.held`), apart
  from the cohort's rows (`MinuteResult.later`): the exit heads were trained on it, the entry's
  places never count it, and its own refusal refuses no peer. One that was never a candidate today
  has no row (`not_in_cohort`).
- ticks: `TickStream` / `TickStore` (every version of each trade and quote as flat-file rows)
  and `TickBackfill`. Each close reads the store's decision snapshot as of its cutoff
  (`TickSnapshot`): per key the version chosen by that instant, immutable, so
  a later arrival or REST correction never changes what an earlier close saw. A symbol is
  subscribed the first minute it has a row (it is TRACKED from then on, for the day). The
  snapshot says whether its ticks are proven complete from New York midnight to the cutoff
  (`TickSnapshot.refusal`: subscribed, a complete REST window from midnight reaching past the
  first stream row of each kind after the subscription, every stream gap filled, no unresolved
  conflict). While it says no initial state (or a closed gap is unfilled), the close backfills
  the symbol from midnight to now (`TickBackfill.initial`: sent once per such close, never
  retried); that window is received after the cutoff, so the next close's snapshot reads it.
  With `histories` (the bot's process; `tickr.model.histories`) the closes do not fetch: the
  histories run in threads of their own, the symbols near the lists (`[model]
  follow_ahead_rank`) are tracked before they have a row, and a close waits a little for the
  histories of its own rows, then takes the clock AGAIN: its ticks are those of this second
  instant, its bars those of the first. A failed history refuses its symbol at this close and
  is asked for again; without `histories` it refuses it for the day.
  The first close whose snapshot proves the symbol complete ENTERS it: its whole day so far is
  converted then, and it stays in the conversion for the day (its later rows need the earlier
  minutes: windows of `wm2tk`, the converter's carried events). Each close converts the events
  its snapshot holds before the end of its minute and then settles them (`TickStore.settle`):
  the store never holds a converted minute. An event of a converted minute that shows up in a
  later snapshot came late (`tick_late`), also when it only repeats a converted one: the store
  no longer has the first copy to compare it with.
- conversion: the frozen converter v11 once per close, on the incremental input of #820
  (`tail_carry` of every earlier event, plus the new events), together with the whole day so far
  of the symbols entering at this close; v11 partitions every column by symbol, so both give the
  rows of the whole-day file. `[model] live_marker_quote` adds the marker quote of #820 (off,
  the model is off; the parity experiment uses it): one copy of the
  latest real quote of every symbol that has a real quote among the events this close converts,
  stamped at the end of the closed minute. It exists only inside that one conversion (local to
  v11's weight `d`): it never enters the store (raw capture), the carry handed to the next
  close, any count (qn and the k_qn* columns stay those of the real quotes) or a delivered
  minute (its own rows, of the next minute, are dropped). On a one-minute close the symbols are
  those with a real quote in that minute. On a catch-up close (several minutes, or an entering
  symbol's whole day) a symbol whose latest quote lies in an earlier minute k of the span gets
  the same weight as a marker at the start of k + 1 (v11 caps a weight at its own minute end)
  without the marker entering minutes k + 1 .. m (the symbol has no quote there; trades join
  quotes strictly before them). The rows are appended to the day's tick table as one parquet
  part per close (`<tick_dir>/<day>/part-MMMM.parquet`, v11's schema: sym VARCHAR, m INTEGER,
  tn / qn BIGINT, 59 DOUBLE, then `full.RECEIPT_COLUMN`, the close's instant); `tick_file` is
  the glob of the parts, which the training's `l1feat.cut_inputs` reads with duckdb as it reads
  one day file.
- reference, Benzinga and fl: folders in the training's formats prepared before the session,
  through `TrainingInputs` (fetching them is not in scope), each record with its receipt as
  `full` INPUTS requires (a record received after the cutoff is left out; anything the
  training's cut would still remove refuses `future_input`).
- without those folders (`inputs` None): the rows carry `full.SERVED_GROUPS` only (bars, lists,
  market, cross, hist, tk, tk2: what the bot's own stream feeds), by `LiveContext.assemble_ticks`
  from the last minutes of the tick table (`features.tick_windows`),
  equal to the same columns of the full rows; nothing of the company, Benzinga or fl groups is
  read or looked for. This is the path of a model that reads none of them.
- features, with them: the training's `cut_inputs` and `assemble`
  (`LiveContext.assemble_rows`) on the rows of m.
  They read the whole tick table so far, the reference and Benzinga folders and the facts file
  at every minute (pinned code, not edited here): that cost is measured, not avoided.

REFUSALS (hard rule 7): every row of the cohort is either served with all its values or refused
with one cause, never filled. The tick causes are the snapshot's (`TickSnapshot.refusal`), named
as live.py names them: `tick_no_initial_state` and `tick_backfill_incomplete` are
`backfill_missing` (the snapshot's cause as the detail), `tick_gap` stays `tick_gap` (the
gap's cause as the detail), and `tick_not_subscribed`, `tick_coverage_unverified` and
`tick_conflict` keep #793's names. Before a symbol enters, its cause is the snapshot's at that
close (it can still enter later). Sticky causes hold for the rest of the day, because the lost
events stay in the converter's carry and in the 30-minute windows:
- `backfill_missing`: a REST backfill of the symbol failed or came back incomplete (sent once,
  never retried);
- any snapshot refusal of an entered symbol (`tick_gap`: a stream gap recorded by TickStream
  for the symbol or the whole market, open or unfilled at the cutoff; the others above);
- `tick_late`: a version of an event in a minute already converted arrived after that close;
- `bar_gap`: the minute-bar stream had a gap today (on the bot's tape: the stream refuses its
  bars, or a hole since 04:00 is not repaired by REST for the whole market).
With `histories` (the model's process) a stream gap is not sticky: `mend` fetches what was missed
before the next close, and a symbol it cannot prove complete leaves the conversion and enters
again with its whole day (`_leave`).
Per minute:
- `input_missing`: a training-format input folder or file is not there;
- `feature_code_refused` (or the training code's own cause): the pinned builder refused;
- `rank_peer_refused`: another row of the minute is refused for a tick cause; the kr_* columns
  rank each row among the minute's rows, so no row of that minute equals the training's.
A refusal of the whole minute before any tick is processed (bars that do not pass the
training's checks, a minute out of order) is raised as `ModelRefused` and changes nothing; one
while converting (the converter's own refusal) loses the day's tick state, and every later close
refuses `live_state_lost`.

WAITING: how long after the end of minute m its events are complete is not known; it awaits the
arrival measurement (#796). `[model] live_wait_after_minute_seconds` is empty until then and a
clock-driven close (`due`) refuses `feature_wait_unmeasured` instead of guessing; `close` itself
takes the minute the caller says is over. A restart mid-day refuses (`live_ticks_exist`): the
converter's carry is not persisted.
"""

from __future__ import annotations

import datetime
import logging
import os
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from tickr.config import Config, live_wait_seconds
from tickr.model import features
from tickr.model import ticks as feed
from tickr.model.errors import ModelRefused
from tickr.model.features import full, incremental, tick_windows, ticks
from tickr.model.histories import Histories

INPUT_NAMES = ("reference", "benzinga", "fl_facts")
# the snapshot's causes (TickSnapshot.refusal) that live.py names `backfill_missing`
BACKFILL_CAUSES = ("tick_no_initial_state", "tick_backfill_incomplete")
# the snapshot's causes a backfill from midnight can cure for a symbol not entered yet
BACKFILL_CURES = (*BACKFILL_CAUSES, "tick_gap")
# of these an entered symbol recovers with its whole day again, when `histories` fetch it
GAP_CAUSES = ("tick_gap", "tick_coverage_unverified", "backfill_missing")
TICK_CAUSES = ("backfill_missing", "tick_gap", "tick_late", "tick_not_subscribed",
               "tick_coverage_unverified", "tick_conflict")
PART_GLOB = "part-*.parquet"
QUOTE_SIDE_COLUMNS = ("bid_price", "bid_size", "ask_price", "ask_size")
NS_PER_SECOND = 10**9
NS_PER_MICROSECOND = 10**3
EPOCH = datetime.datetime(1970, 1, 1, tzinfo=datetime.UTC)

log = logging.getLogger(__name__)


class TrainingInputs(Protocol):
    """The day's reference folder, Benzinga folder and fl facts file in the training's formats
    (`tickr.model.features.full`, INPUTS), prepared before the session. None = not there."""

    def path(self, name: str, day: str) -> Path | None: ...


@dataclass(frozen=True)
class FolderInputs:
    """TrainingInputs from one folder per day: <root>/<day>/reference/, <root>/<day>/benzinga/
    and <root>/<day>/fl-facts.csv."""

    root: Path
    names: dict[str, str] = field(default_factory=lambda: {
        "reference": "reference", "benzinga": "benzinga", "fl_facts": "fl-facts.csv"})

    def path(self, name: str, day: str) -> Path | None:
        p = self.root / day / self.names[name]
        return p if p.exists() else None


@dataclass(frozen=True)
class Refusal:
    cause: str
    detail: str = ""


@dataclass
class MinuteResult:
    """One closed minute: the served rows (`sym` and the features, training order and types),
    the refused symbols with one cause each, the wall time of each step (seconds), and the served
    rows of held symbols that are no candidates of the minute (the same columns)."""

    minute: int
    rows: Any
    refused: dict[str, Refusal]
    seconds: dict[str, float]
    later: Any = None


@dataclass
class _Symbol:
    since: int  # wall-clock ns the subscription was asked (TickStream.add)
    entered: int | None = None  # the table minute whose close entered it in the conversion
    left: int | None = None  # the cutoff (ns) it left the conversion at: its day starts again


class BarStream(Protocol):
    """What the shared stream (`tickr.model.stream.SharedStream`) says about its bars."""

    def bars_refusal(self, cutoff_ns: int) -> str | None: ...

    def bars_live_since(self, cutoff_ns: int) -> int | None: ...


class StreamTape:
    """The bot's bar tape (`tickr.runtime.massive_bars.StreamBars`, read through
    `incremental.BarTape`) with the shared stream that fills it. The tape holds every bar of
    the day only when nothing waits in the stream's lanes and its bars subscription live at the
    cutoff was acknowledged at or before the day's 04:00, or every hole since then was repaired by
    REST for the whole market (`refusal`). `symbols`: that market, the stock types the table reads;
    without them a hole stays for the day."""

    def __init__(self, tape: Any, stream: BarStream,
                 symbols: Iterable[str] | None = None) -> None:
        self.tape, self.stream = tape, stream
        self.symbols = None if symbols is None else sorted(symbols)
        self._repair: threading.Thread | None = None

    def feature_read(self, day: str, first_ms: int, end_ms: int,
                     symbols: Sequence[str] | None = None) -> tuple[Any, int, int]:
        return self.tape.feature_read(day, first_ms, end_ms, symbols)

    def refusal(self, cutoff_ns: int, day_start_ns: int) -> str | None:
        """None when the tape holds the whole market's bars received by `cutoff_ns`, else the
        stream's cause, or `bars_gap` for a hole since `day_start_ns` that is not repaired."""
        cause = self.stream.bars_refusal(cutoff_ns)
        if cause is not None:
            return cause
        since = self.stream.bars_live_since(cutoff_ns)
        if since is not None and since <= day_start_ns:
            return None
        return "bars_gap" if self.symbols is None else self.tape.market_refusal()

    def mend(self, cutoff_ns: int, day_start_ns: int) -> bool:
        """Whether the bars are whole or cannot become so; if neither, the repair runs in a thread
        of its own: thousands of REST reads, sent as soon as the holes' last minutes are over."""
        if self._repair is not None and self._repair.is_alive():
            return False
        if self.symbols is not None and self.stream.bars_live_since(day_start_ns) is not None:
            self.tape.void_until(day_start_ns)  # a day without a bar yet has no hole either
        if self.refusal(cutoff_ns, day_start_ns) is None or self.symbols is None:
            return True
        if self.stream.bars_refusal(cutoff_ns) is None:
            self._repair = threading.Thread(target=self._mend, name="model-bars", daemon=True)
            self._repair.start()
        return False

    def _mend(self) -> None:
        cause = self.tape.repair_market(self.symbols)
        if cause != "bars_gap":  # that one: the hole's last minute is not over yet
            log.warning("model: the market's bars after the drop: %s", cause or "repaired")


class LiveFeatures:
    """See the module docstring. `context`: the live date context of the day
    (`full.live_context`). `state` / `types`: the DayState of the 20 earlier sessions and the
    training's stock types (None = no filter), as `features.minute_rows` takes them. `clock`
    gives wall-clock ns since the epoch (comparable with SIP stamps)."""

    def __init__(self, cfg: Config, context: full.LiveContext, state: features.DayState,
                 types: set[str] | None, bars: Any, store: feed.TickStore,
                 stream: feed.TickStream, backfill: feed.TickBackfill,
                 inputs: TrainingInputs | None, tick_dir: Path,
                 clock: Callable[[], int] = time.time_ns,
                 histories: Histories | None = None) -> None:
        if histories is not None:
            if inputs is not None:  # their rows are cut at a close's first instant, its ticks later
                raise ModelRefused("histories_with_folders", "the training folders have no "
                                   "histories fetched beside the closes")
            if cfg.model.follow_ahead_rank < context.code.w.TOPN:
                raise ModelRefused("follow_ahead_rank", f"{cfg.model.follow_ahead_rank} < "
                                   f"{context.code.w.TOPN}")
        day = context.day
        self.context = context
        self.day, self.state, self.types = day, state, types
        self.bars, self.store, self.stream, self.backfill = bars, store, stream, backfill
        self.inputs, self.clock = inputs, clock
        self.table = incremental.DayTable(context, state, types, cfg.model.live_table_workers)
        self.marker = cfg.model.live_marker_quote
        self.groups = cfg.model.tick_groups
        self.wait = live_wait_seconds(cfg.model)
        self.parts = Path(tick_dir) / day
        if self.parts.exists() and any(self.parts.glob(PART_GLOB)):
            raise ModelRefused("live_ticks_exist", str(self.parts))
        self.parts.mkdir(parents=True, exist_ok=True)
        if store.day != day:
            raise ModelRefused("live_day_mismatch", f"store {store.day}, day {day}")
        self.closed = -1  # last closed table minute
        self.symbols: dict[str, _Symbol] = {}  # tracked: subscribed for the day
        self.broken: dict[str, Refusal] = {}
        self.snapshot: feed.TickSnapshot | None = None  # the last close's
        self.carry: tuple[Any, Any] | None = None
        # the tick groups without `inputs`
        self.tail = tick_windows.windows(context.code, cfg.model.tick_enter_symbols)
        self.histories = histories
        self.ahead = cfg.model.follow_ahead_rank
        self.patience = float(cfg.model.backfill_wait_seconds)
        self.lost: str | None = None  # why the tick state is gone (every later close refuses)

    @property
    def tick_file(self) -> Path:
        """The day's tick table so far: the glob of its parts."""
        return self.parts / PART_GLOB

    def _end(self, minute: int) -> int:
        """SIP ns of the end of table minute `minute` (-1: 04:00)."""
        return ticks._bounds(self.day, minute + features.DAY_START_MINUTE)[1]

    def due(self, minute: int, now_ns: int) -> bool:
        """Whether a clock-driven runner may close `minute` at `now_ns`: its end plus the measured
        wait has passed. Refuses while the wait is not measured."""
        if self.wait is None:
            raise ModelRefused("feature_wait_unmeasured",
                               "[model] live_wait_after_minute_seconds is empty")
        return now_ns >= self._end(minute) + int(self.wait * NS_PER_SECOND)

    # --- one close ------------------------------------------------------------------------

    def close(self, minute: int, wanted: Iterable[str] = (),
              held: Iterable[str] = ()) -> MinuteResult:
        """Close table minute `minute` (from 04:00 New York): every minute after the last close
        up to it is converted; the rows of `minute` are computed. `wanted`: symbols the caller
        asks about (e.g. the screener lists), refused `not_in_cohort` without a row. `held`:
        the open positions, which also have a row at a minute they are no candidates of."""
        import pandas as pd

        if self.lost is not None:
            raise ModelRefused("live_state_lost", self.lost)
        ctx = self.context
        if not self.closed < minute < ctx.code.w.NM:
            raise ModelRefused("minute_order", f"{minute} after {self.closed}")
        received = self.clock() // NS_PER_MICROSECOND * NS_PER_MICROSECOND
        cutoff = EPOCH + datetime.timedelta(microseconds=received // NS_PER_MICROSECOND)
        held = sorted(set(held))
        extra = held if self.inputs is None else []  # the training folders have no held rows
        seconds: dict[str, float] = {}
        t0 = time.perf_counter()
        if isinstance(self.bars, StreamTape):  # the bot's tape: no frame of the day
            table = self.table.rows_tape(self.bars, minute, cutoff, held=extra)
        else:
            bars = self.bars.frame()
            bars = bars[bars.window_start < self._end(minute)]
            table = (None if bars.empty  # no bar yet today: no row (an empty frame has no types)
                     else self.table.rows(bars.assign(**{full.RECEIPT_COLUMN: received}),
                                          minute, cutoff, held=extra))
        cohort = [] if table is None else list(table.sym)
        after = self.table.held
        later = [] if after is None else list(after.sym)
        seconds["bars"] = time.perf_counter() - t0

        t0 = time.perf_counter()
        if self.histories is not None:
            fresh = self._track((*cohort, *later))
            ahead = self._track(self.table.near(self.ahead))
            waiting = [s for s in (*cohort, *later) if self.symbols[s].entered is None]
            self.histories.need = frozenset(waiting)
            self.histories.ask(fresh)
            self.histories.ask(ahead)
            self.histories.wait(waiting, fresh, self.patience)
            received = max(received, self.clock() // NS_PER_MICROSECOND * NS_PER_MICROSECOND)
        seconds["histories"] = time.perf_counter() - t0

        t0 = time.perf_counter()
        ended = {} if self.histories is None else self.histories.ended()
        snap = self.store.snapshot(received)  # what had arrived by the cutoff, frozen
        self.snapshot = snap
        if self.histories is None:  # subscribed after the cutoff: nothing of them is proven at it
            self._track((*cohort, *later))
        seconds["snapshot"] = time.perf_counter() - t0

        t0 = time.perf_counter()
        entering = [s for s, info in self.symbols.items() if info.entered is None
                    and s not in self.broken and self._waits(snap, s) is None]
        if self.histories is None:
            self._backfill(snap)
        else:
            self.histories.drop(entering)
            self.histories.ask([s for s in self._curable(snap)
                                if not self.histories.unread(s, ended, received)])
        seconds["backfill"] = time.perf_counter() - t0

        t0 = time.perf_counter()
        try:  # from here the snapshot's rows are consumed: a refusal loses the day's tick state
            self._check_entered(snap)
            self._check_late(snap)
            rows = self._convert(snap, minute, set(entering))
            self._settle(snap, minute, entering)
            seconds["convert"] = time.perf_counter() - t0
            t0 = time.perf_counter()
            self._append(minute, rows.assign(**{full.RECEIPT_COLUMN: received}))
            if self.inputs is None:
                self.tail.add(rows, minute, [s for s in entering if s not in self.broken])
        except ModelRefused as exc:
            self.lost = f"{exc.cause} at minute {minute}"
            raise
        if self.histories is not None:  # who left just now is fetched at once, for the next close
            self.histories.ask([s for s, i in self.symbols.items() if i.left == snap.cutoff_ns])
        self.closed = minute
        for s in entering:
            if s not in self.broken:
                self.symbols[s].entered = minute
        seconds["append"] = time.perf_counter() - t0

        t0 = time.perf_counter()
        refused = self._refusals(cohort, later, snap)
        paths = ({} if self.inputs is None
                 else {n: self.inputs.path(n, self.day) for n in INPUT_NAMES})
        absent = [n for n, p in paths.items() if p is None]
        served = [s for s in cohort if s not in refused]
        if absent:
            refused.update({s: Refusal("input_missing", ", ".join(absent)) for s in served})
            served = []
        kept = [s for s in later if s not in refused]
        out = pd.DataFrame(columns=["sym", *(full.scored_features() if self.inputs is None
                                             else ctx.names)])
        more = out.copy()
        if served or kept:
            try:
                if self.inputs is None:
                    out, more = ctx.assemble_ticks(
                        table if served else None, minute, self.tail,
                        after[after.sym.isin(kept)] if kept else None)
                else:
                    given = full.FullInputs(self.tick_file, paths["reference"],
                                            paths["benzinga"], paths["fl_facts"])
                    out = ctx.assemble_rows(table, minute, self.state, given, cutoff)
            except ModelRefused as exc:
                refused.update({s: Refusal(exc.cause, exc.detail) for s in (*served, *kept)})
                served = []
        out = out[out.sym.isin(served)].reset_index(drop=True)
        seconds["features"] = time.perf_counter() - t0
        for s in (*wanted, *held):
            if s not in cohort and s not in later:
                refused[s] = Refusal("not_in_cohort")
        return MinuteResult(minute, out, refused, seconds, more)

    def _track(self, symbols: Iterable[str]) -> list[str]:
        """Subscribe the symbols not tracked yet, for the day; which ones those were."""
        new = [s for s in dict.fromkeys(symbols) if s not in self.symbols]
        for s in new:
            self.stream.add(s)
            self.symbols[s] = _Symbol(since=self.clock())
        return new

    def tend(self) -> None:
        """Between two closes: send the histories whose first stream rows have come."""
        if self.histories is not None:
            self.histories.step()

    def _curable(self, snap: feed.TickSnapshot) -> list[str]:
        """The tracked symbols not entered yet whose snapshot lacks what a history from midnight
        gives: no initial state, a closed gap unfilled, or its day again (`_leave`)."""
        return [s for s, info in self.symbols.items()
                if s not in self.broken and info.entered is None
                and (snap.refusal(s) in BACKFILL_CURES
                     or (snap.refusal(s) is None and self._waits(snap, s) is not None))
                and not any(g.up_ns is None
                            for g in snap.gaps.get(s, ()) + snap.gaps.get(feed.MARKET, ()))]

    def bars_refusal(self) -> str | None:
        """Why the bot's tape does not hold the whole market's bars now, None when it does."""
        assert isinstance(self.bars, StreamTape)
        return self.bars.refusal(self.clock(), self._end(-1))

    def mend(self) -> bool:
        """Before a close: True when nothing the stream did not deliver can still be fetched for
        it, else False, and the fetches go on. The whole market's bars (`StreamTape.mend`), and of
        each converted symbol the ticks since the last ones before the drop. A symbol without a
        stream row of each kind since the drop, or whose fetch failed, is not waited for: it leaves
        the conversion at the close and comes back with its whole day (`_leave`)."""
        if self.histories is None or not isinstance(self.bars, StreamTape):
            return True
        now = self.clock()
        whole = self.bars.mend(now, self._end(-1))
        self.histories.step()
        ended = self.histories.ended()
        snap = self.store.snapshot(now, rows_too=False)
        if not snap.gaps:
            return whole
        for s, info in self.symbols.items():
            if info.entered is None or s in self.broken or s in self.histories.failed:
                continue
            down = any(g.up_ns is None for g in snap.gaps.get(s, ()))
            if down or self.histories.unread(s, ended, now):
                whole = False
                continue
            starts = snap.gap_starts(s)
            if starts:
                self.histories.ask_part(s, starts)
                whole = whole and not self.store.seen(s)
        return whole

    def _waits(self, snap: feed.TickSnapshot, symbol: str) -> Refusal | None:
        """Why `symbol`, not in the conversion, cannot enter it at this cutoff, None when it can:
        the snapshot's refusal, or its converted rows are gone and its day is not here again."""
        refusal = self._tick_refusal(snap, symbol)
        left = self.symbols[symbol].left
        if refusal is None and left is not None and not snap.whole_since(symbol, left):
            return Refusal("backfill_missing", "tick_gap")
        return refusal

    def _leave(self, symbol: str, snap: feed.TickSnapshot) -> None:
        """Take `symbol` out of the conversion: its rows so far are not proven complete, and those
        converted are gone from the store. It enters again with its whole day from midnight."""
        info = self.symbols[symbol]
        info.entered, info.left = None, snap.cutoff_ns

    def _break(self, symbol: str, cause: str, detail: str = "") -> None:
        if symbol not in self.broken:
            self.broken[symbol] = Refusal(cause, detail)

    def _backfill(self, snap: feed.TickSnapshot) -> None:
        """REST from New York midnight to now for every tracked symbol not entered yet whose
        snapshot lacks what a backfill can give (no initial state, or a closed gap unfilled).
        A failed or incomplete backfill is sent once, never retried: the symbol is refused for
        the day."""
        for s in self._curable(snap):
            try:
                windows = self.backfill.initial(s)
            except ModelRefused as exc:
                self._break(s, "backfill_missing", exc.cause)
                continue
            causes = [w.cause for w in windows.values() if w.cause is not None]
            if causes:
                self._break(s, "backfill_missing", causes[0])

    @staticmethod
    def _tick_refusal(snap: feed.TickSnapshot, symbol: str) -> Refusal | None:
        """The snapshot's refusal of `symbol` named as live.py names it (module text)."""
        cause = snap.refusal(symbol)
        if cause is None:
            return None
        if cause in BACKFILL_CAUSES:
            return Refusal("backfill_missing", cause)
        if cause == "tick_gap":
            gaps = snap.gaps.get(symbol, ()) + snap.gaps.get(feed.MARKET, ())
            return Refusal(cause, gaps[-1].cause if gaps else "")
        return Refusal(cause)

    def _check_entered(self, snap: feed.TickSnapshot) -> None:
        """The entered symbols the snapshot does not prove complete: refused for the day, or with
        `histories` out of the conversion until their day is here again after a gap."""
        for s, info in self.symbols.items():
            if info.entered is not None and s not in self.broken:
                refusal = self._tick_refusal(snap, s)
                if refusal is None:
                    continue
                if self.histories is not None and refusal.cause in GAP_CAUSES:
                    self._leave(s, snap)
                else:
                    self._break(s, refusal.cause, refusal.detail)

    def _check_late(self, snap: feed.TickSnapshot) -> None:
        """An event of an entered symbol in a minute already converted refuses it `tick_late`
        (the converted events themselves are settled: they are not in the snapshot). A gap's window
        starts at the last row the stream delivered: what it holds up to that row was converted
        already and is no late event; what it holds after it is one, and the symbol starts again
        (`_leave`). Another row of that same millisecond came with it: the close was later than the
        minute's end, and the drop later than the close."""
        done = self._end(self.closed)
        entered = {s for s, info in self.symbols.items() if info.entered is not None}
        for kind in feed.KINDS:
            ts = feed.columns(kind).index("sip_timestamp")
            late = {v[0]: False for v in snap.rows[kind] if v[ts] < done and v[0] in entered}
            known = {s: snap.delivered_ns(s, kind) for s in late}
            for v in snap.rows[kind]:
                if v[0] in late and v[ts] < done and (v[-1] != feed.REST or v[ts] >= known[v[0]]):
                    late[v[0]] = True
            for s in sorted(s for s, found in late.items() if found):
                if self.histories is not None and known[s]:
                    self._leave(s, snap)
                else:
                    self._break(s, "tick_late", kind)

    def _settle(self, snap: feed.TickSnapshot, minute: int, entering: list[str]) -> None:
        """Releases from the store what this close converted, and everything of the symbols
        refused for the day."""
        joining, end = set(entering), self._end(minute)
        self.store.settle({s: self.store.end_ns if s in self.broken else end
                           for s, info in self.symbols.items()
                           if s in self.broken or info.entered is not None or s in joining},
                          snap.cutoff_ns)

    @staticmethod
    def _take(snap: feed.TickSnapshot, kind: str, symbols: Iterable[str], end: int,
              done: Mapping[str, int]) -> Any:
        """The snapshot's events of `symbols` before `end`, and from `done[symbol]` on, as a
        flat-file frame; later events wait in the store for their minute."""
        import pandas as pd

        cols = feed.columns(kind)[:-len(feed.EXTRA_COLUMNS)]
        ts = cols.index("sip_timestamp")
        held: dict[str, list[tuple[Any, ...]]] = {s: [] for s in symbols}
        for v in snap.rows[kind]:
            if v[0] in held and done.get(v[0], 0) <= v[ts] < end:
                held[v[0]].append(v[:len(cols)])
        frame = pd.DataFrame([v for rows in held.values() for v in rows], columns=list(cols),
                             dtype=object)
        if kind == "quotes":
            # an empty side is absent on the stream and 0 in the flat file; v11 does NOT treat
            # them alike (qbid, qbsl, qofi, qbad read the raw NULL), so the converter gets the
            # file's encoding of "no bid / no ask". Only an absent value becomes 0.
            for c in QUOTE_SIDE_COLUMNS:
                frame[c] = frame[c].map(lambda v: 0 if v is None else v).astype(object)
        return frame

    def _convert(self, snap: feed.TickSnapshot, minute: int, joiners: set[str]) -> Any:
        """The converter's rows of every minute after the last close up to `minute` for the
        tracked symbols, and of the whole day so far for `joiners`."""
        import pandas as pd

        end = self._end(minute)
        alive = [s for s, info in self.symbols.items() if s not in self.broken
                 and (info.entered is not None or s in joiners)]
        done = {s: self._end(self.closed) for s in alive if s not in joiners}
        trades = self._take(snap, "trades", alive, end, done)
        quotes = self._take(snap, "quotes", alive, end, done)
        old_t, old_q = self.carry if self.carry is not None else (trades.iloc[:0],
                                                                  quotes.iloc[:0])
        old_t = old_t[old_t.ticker.isin(alive)]
        old_q = old_q[old_q.ticker.isin(alive)]
        all_t = pd.concat([old_t, trades], ignore_index=True)
        all_q = pd.concat([old_q, quotes], ignore_index=True)
        self.carry = ticks.tail_carry(all_t, all_q)
        through = minute + features.DAY_START_MINUTE
        conv_q = all_q
        if self.marker and len(quotes):
            conv_q = pd.concat([all_q, ticks.marker_quotes(quotes, end)], ignore_index=True)
        with tempfile.TemporaryDirectory(prefix="tickr-live-") as tmp:
            tf, qf = os.path.join(tmp, "trades.csv"), os.path.join(tmp, "quotes.csv")
            ticks.write_flat_file(all_t, tf, ticks.trade_columns())
            ticks.write_flat_file(conv_q, qf, ticks.quote_columns())
            rows = ticks.tick_rows(tf, qf, self.day, through + 1 if self.marker else through,
                                   groups=self.groups)
        first = self.closed + 1 + features.DAY_START_MINUTE
        keep = (rows.m <= through) & ((rows.m >= first) | rows.sym.isin(joiners))
        return rows[keep].reset_index(drop=True)

    def _append(self, minute: int, rows: Any) -> None:
        """One part of the day's tick table (v11's schema), written once."""
        import duckdb

        path = self.parts / f"part-{minute:04d}.parquet"
        if path.exists():
            raise ModelRefused("live_ticks_exist", str(path))
        con = duckdb.connect()
        try:
            con.register("tk", rows)
            con.execute(f"COPY (SELECT * REPLACE (CAST(sym AS VARCHAR) AS sym) FROM tk) TO "
                        f"'{path}' (FORMAT parquet)")
        finally:
            con.close()

    def _refusals(self, cohort: list[str], later: list[str],
                  snap: feed.TickSnapshot) -> dict[str, Refusal]:
        """The causes of the cohort's symbols and of the held rows (`later`), whose places also
        need every candidate: a refused candidate refuses them, they refuse no one else."""
        refused: dict[str, Refusal] = {}
        rows = [*cohort, *later]
        if isinstance(self.bars, StreamTape):
            gap = self.bars.refusal(snap.cutoff_ns, full._ns(self.context.mark(-1)))
        else:
            gap = str(len(self.bars.gaps)) if self.bars.gaps else None
        if gap is not None:
            refused = {s: Refusal("bar_gap", gap) for s in rows}
        for s in rows:
            if s in refused:
                continue
            if s in self.broken:
                refused[s] = self.broken[s]
            elif self.symbols[s].entered is None:  # not proven complete at this cutoff yet
                waiting = self._waits(snap, s)
                if waiting is not None:
                    refused[s] = waiting
        tick_bad = sorted(s for s in cohort if s in refused and refused[s].cause in TICK_CAUSES)
        if tick_bad:
            for s in rows:
                if s not in refused:
                    refused[s] = Refusal("rank_peer_refused", tick_bad[0])
        return refused
