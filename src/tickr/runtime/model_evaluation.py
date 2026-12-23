"""The trained model's decisions in the trading loop: scores of a closed minute in, the entry desk
out.

`tickr run` builds it while `[model] enabled` is true (`runtime.model_start`), else the active
strategy's `runtime.evaluation.Evaluator`. `ModelEvaluator` has the same face for the loop
(`tick`, `desk`, `watch`, `contexts`, `evaluated_at`), so one of the two decides a run, never
both.

The scores are computed elsewhere, off the loop, and only taken here (`ScoreSource.take` never
waits). Each pass, while the loop may run strategy work (runtime/protection.py):

- A new minute's scores are put in order: the open positions first, a held symbol without a score
  with that cause, then the others from the highest entry score down, so when several cross in
  one minute the best is asked first. Each goes through `model.decide.ModelDecider` with the
  quote of that instant, the platform's sizing limits and the day's loss room, and to the desk:
  admission, the stop, the flatten and the exit path stay the platform's.
- A decision that leaves an order needing the loop (an entry sent, an exit asked) ends the pass;
  the rest goes on in the next pass that may run, while its minute is still the current one.
- A minute's scores are current until the next minute ends. Symbols left then, and scores that
  arrive later than that, are decided for the record only (`EntryDesk.record_late`): nothing is
  sent, no exit is asked, and a crossing is spent, because the rule is the first crossing of the
  day. The minute is journaled (`model-scores-late`).
- Every held symbol's decision and every crossing is recorded like a strategy's decision. The
  other symbols are not recorded one by one: a `model-minute` journal row counts them by cause.
- A day's crossings are journaled before their decision is acted on and read back at a restart,
  so a symbol never enters a second time in one day because the bot started again.
- A trade another version opened (`runtime.model_versions`) gets no exit by this version's rules,
  and while one is open a crossing becomes no entry; both are recorded with the cause. A
  change of these trades is journaled (`model-version-held`), and one more is told to the owner.
- An exception in one symbol's decision is journaled (`strategy-error`) and the next goes on; a
  source that failed is journaled once with its cause (`model-scores-failed`), told to the owner
  (`alert`) and gives no more scores that day: no entries, and positions stay under their stops
  and the flatten.
- An entry needs the symbol's quote at its first crossing, so the loop follows the
  quotes of every symbol the source computes on, from the moment it takes the symbol up.

The loop's lists and the discovery go on as they do beside a strategy (they feed the apps), and
decide nothing here. Observers get no contexts: they read bars the model path does not build."""

from __future__ import annotations

import collections
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Protocol

from tickr.calendar import NEW_YORK, CalendarRefused, MarketDay, SessionCalendar
from tickr.config import Config
from tickr.engine.core import Engine
from tickr.model.decide import ModelDecider, Score
from tickr.model.errors import ModelRefused
from tickr.observers.runner import ObserverFeed
from tickr.risk.timers import WindowKind, session_at, trading_windows, window_at
from tickr.runtime.entries import EntryDesk
from tickr.runtime.evaluation import (
    STRATEGY_ERROR,
    CandidateSource,
    loss_budget,
    open_positions,
)
from tickr.runtime.market import StreamInbox
from tickr.runtime.model_versions import WORDS
from tickr.runtime.protection import busy
from tickr.strategy.base import PositionView, SizingLimits, Verdict, usable_quote

M1 = timedelta(minutes=1)
MODEL_CROSSING = "model-crossing"
MODEL_MINUTE = "model-minute"
SCORES_LATE = "model-scores-late"
SCORES_FAILED = "model-scores-failed"
VERSION_HELD = "model-version-held"
OTHER_VERSION_OPEN = "other_model_version_open"  # why a crossing became no entry


@dataclass(frozen=True)
class ScoredMinute:
    """The scores of the minute that started at `bar_start`, one per symbol the model has a row
    for (or a refused row)."""

    bar_start: datetime
    scores: Mapping[str, Score]
    seconds: float | None = None  # how long they took to compute


class ScoreSource(Protocol):
    """Where the scores come from. `failed` is why it gives no more today, None while it works."""

    @property
    def failed(self) -> str | None: ...

    @property
    def symbols(self) -> frozenset[str]:
        """The day's symbols it computes on: a score comes only after the symbol is here."""
        ...

    def take(self) -> ScoredMinute | None:
        """The oldest scored minute not taken yet, or None. Never waits."""
        ...

    def hold(self, symbols: frozenset[str]) -> None:
        """The open positions: exits are scored for these symbols only. Never waits."""
        ...


@dataclass
class _Minute:
    """A minute being decided: what is left of it, in order, and what was counted so far."""

    bar_start: datetime
    left: collections.deque[Score]
    session: WindowKind | None  # the one of the minute by the calendar, enabled or not
    seconds: float | None = None
    counts: collections.Counter[str] = field(default_factory=collections.Counter)


class Versions(Protocol):
    """`runtime.model_versions.ModelVersions`."""

    def others(self) -> dict[str, str]:
        """symbol -> cause, for each open trade the running version did not open."""
        ...


class ModelCandidates(CandidateSource, Protocol):
    """What the model's evaluation needs of `runtime.market.MarketRuntime`."""

    model_symbols: frozenset[str]


class ModelEvaluator:
    """See the module docstring. `decider` makes the decider of one trading day."""

    def __init__(self, engine: Engine, config: Config, *,
                 scores: ScoreSource, decider: Callable[[], ModelDecider],
                 versions: Versions, desk: EntryDesk, inbox: StreamInbox, calendar: SessionCalendar,
                 now: Callable[[], datetime],
                 alert: Callable[[str], None] = lambda text: None) -> None:
        self.engine = engine
        self.config = config
        self.scores = scores
        self.desk = desk
        self.inbox = inbox
        self.calendar = calendar
        self.now = now
        self.alert = alert
        self.watch: set[str] = set()  # none: the score source follows its own symbols
        self.contexts: list[ObserverFeed] = []  # none: module text
        self.evaluated_at: datetime | None = None
        self.versions = versions
        self._others: dict[str, str] = {}  # `versions.others` of this pass
        self._make = decider
        self._decider: ModelDecider | None = None
        self._day: str | None = None  # New York date of `_decider`
        self._minute: _Minute | None = None
        self._discovered: datetime | None = None
        self._failed: str | None = None  # the last cause journaled of no scores or no decider
        self._refused: str | None = None  # why the day has no decider

    @property
    def no_scores(self) -> str | None:
        """Why the model gives no scores now, None while it works (for the status)."""
        return self.scores.failed or self._refused

    @property
    def other_version_open(self) -> tuple[str, ...]:
        """The symbols whose open trades stop the model's entries (for the status)."""
        return tuple(sorted(self._others))

    def _journal(self, kind: str, body: dict[str, object], key: str | None = None) -> None:
        with self.engine.store.transaction():
            self.engine.store.append(kind, body, key=key, run_id=self.engine.run_id)

    # --- the loop's pass --------------------------------------------------------------------

    def tick(self, market: ModelCandidates) -> None:
        now = self.now()
        self.evaluated_at = now
        self._lists(market, now)
        self.scores.hold(frozenset(open_positions(self.engine)))
        symbols = self.scores.symbols
        if symbols or self._minute is None:  # the last minute still needs its quotes
            market.model_symbols = symbols
        self._look_at_versions()
        failed = self.no_scores
        if failed is not None and failed != self._failed:
            self._journal(SCORES_FAILED, {"cause": failed})
            self.alert(f"the model gives no scores today, no entries: {failed}")
        self._failed = failed
        while True:
            if self._minute is None:
                scored = self.scores.take()
                if scored is None:
                    return
                try:
                    self._minute = self._ordered(scored)
                except ModelRefused as exc:  # told at the next pass; tried again at a new minute
                    self._refused = str(exc)
                    return
                self._refused = None
            if not self._decide(self._minute):
                return  # an order needs the loop; the rest of the minute waits
            self._minute = None
            if busy(self.engine) is not None:
                return  # the minute's last decision left an order: the next minute waits

    def _look_at_versions(self) -> None:
        others = self.versions.others()
        if others == self._others:
            return
        more, self._others = others.keys() - self._others.keys(), others
        self._journal(VERSION_HELD, {"trades": others})
        if more:
            trades = ", ".join(f"{s} ({WORDS[others[s]]})" for s in sorted(more))
            self.alert(f"no new entries by the model until these trades are closed: {trades}. "
                       "It asks no exit for them; their stops and the flatten stay.")

    def _lists(self, market: CandidateSource, now: datetime) -> None:
        """The lists' discovery once a minute, as beside a strategy; outside the regular session
        the screener round."""
        try:
            day = self.calendar.day_at(now)
        except CalendarRefused:
            return
        if not day.in_regular_session(now):
            market.record_screeners(day, now)
        minute = now.replace(second=0, microsecond=0)
        if minute != self._discovered and self._window_open(day, now):
            self._discovered = minute
            market.discover()
        market.collect()

    def _window_open(self, day: MarketDay, at: datetime) -> bool:
        try:
            return window_at(trading_windows(day, self.config.session), at) is not None
        except CalendarRefused:
            return False

    def _ordered(self, scored: ScoredMinute) -> _Minute:
        held = open_positions(self.engine)
        minute = self._table_minute(scored.bar_start)
        first = [scored.scores.get(s) or Score(s, minute, refused="no_row") for s in sorted(held)]
        day = scored.bar_start.astimezone(NEW_YORK).date().isoformat()
        if day != self._day:
            decider = self._make()
            for row in self.engine.store.journal(MODEL_CROSSING, day):
                decider.crossed[row.body["symbol"]] = row.body["minute"]
            # Only now: a failed read decides nothing and is tried again at the next minute.
            self._decider, self._day = decider, day
        assert self._decider is not None
        rank = self._decider.entry_score
        rest = sorted((s for s in scored.scores.values() if s.symbol not in held),
                      key=lambda s: (-(rank(s) or Decimal(0)), s.symbol))
        session = session_at(self.calendar.day_at(scored.bar_start), scored.bar_start)
        return _Minute(scored.bar_start, collections.deque([*first, *rest]),
                       session, scored.seconds)

    def _table_minute(self, bar_start: datetime) -> int:
        """The minute as the model counts it, from 04:00 New York."""
        opens = self.calendar.day_at(bar_start).premarket_open
        return (bar_start - opens) // M1

    # --- one minute -------------------------------------------------------------------------

    def _decide(self, minute: _Minute) -> bool:
        """Decide what is left of `minute`; False when an order now needs the loop."""
        positions = open_positions(self.engine)
        self.desk.refresh_equity(self.now())
        budget = loss_budget(self.engine, self.desk.in_force, self.now())
        left = len(minute.left)
        late = 0
        while minute.left:
            score = minute.left.popleft()
            is_late = self.now() >= minute.bar_start + 2 * M1
            late += is_late
            try:
                acted = self._symbol(score, minute, positions.get(score.symbol), budget, is_late)
            except Exception as exc:  # noqa: BLE001 - one symbol's bug never ends the loop
                self._journal(STRATEGY_ERROR, {"symbol": score.symbol,
                                               "error": type(exc).__name__, "detail": str(exc)})
                acted = True  # it may have sent before it failed
            if acted and busy(self.engine) is not None and minute.left:
                if late:
                    self._late(minute, late, left)
                return False
        if late:
            self._late(minute, late, left)
        self._journal(MODEL_MINUTE, {"bar_start": minute.bar_start.isoformat(),
                                     "seconds": minute.seconds,
                                     "symbols": dict(sorted(minute.counts.items()))})
        return True

    def _late(self, minute: _Minute, late: int, left: int) -> None:
        self._journal(SCORES_LATE, {"bar_start": minute.bar_start.isoformat(), "late": late,
                                    "of": left})

    def _symbol(self, score: Score, minute: _Minute, position: PositionView | None,
                budget: Decimal | None, late: bool) -> bool:
        """One symbol's decision, recorded when it is a held one or a crossing; True when it
        went to the desk."""
        assert self._decider is not None and self._day is not None
        quote = self.inbox.latest(score.symbol)
        if position is not None:  # no exit rests on an old quote
            risk = self.config.risk
            quote = usable_quote(quote, self.now(),
                                 timedelta(seconds=float(risk.max_quote_age_seconds)),
                                 timedelta(seconds=float(risk.max_clock_skew_seconds)))
        crossed = score.symbol in self._decider.crossed
        if not late:
            self.desk.refresh_equity(self.now())
        other = None if position is None else self._others.get(score.symbol)
        if other is not None:
            decision = self._decider.set_aside(score.symbol, Verdict.HOLD, other)
        else:
            decision = self._decider.decide(
                score, quote, position, SizingLimits.of(self.desk.in_force.risk), budget,
                session=minute.session,
                held_minutes=None if position is None or position.filled_at is None
                else score.minute - self._table_minute(position.filled_at))
            if decision.verdict is Verdict.ENTER and self._others:
                decision = self._decider.set_aside(score.symbol, Verdict.IGNORE,
                                                   OTHER_VERSION_OPEN)
        crossing = not crossed and score.symbol in self._decider.crossed
        decisive = decision.decisive
        minute.counts[str(decision.verdict) if decisive is None or decisive.passed
                      else decisive.note or decisive.rule] += 1
        if crossing:
            self._journal(MODEL_CROSSING, {"symbol": score.symbol, "minute": score.minute},
                          key=self._day)
        if position is None and not crossing:
            return False
        if late:
            self.desk.record_late(decision, bar_start=minute.bar_start, now=self.now())
            return False
        self.desk.on_decision(decision, bar_start=minute.bar_start, quote=quote, now=self.now())
        return True
