"""The `/backtest` routes: gainers and losers of past days, and what a set of rules would have
bought and sold on them (docs/backtest-rules.md). SIMULATED, and apart from the bot: the bot reads
none of these files, and nothing here changes its settings.

Files under `<data_dir>/<[api] backtest_dir>/`:
- `days/`: the day files, made elsewhere and copied to the server;
- `results/<key>/`: kept results of one set of rules (backtest/rules/store.py), with `rules.json`
  beside them, so a key alone says what was tested;
- `sets.json`: the saved sets; `run.log`: what the last calculation printed.

Days without a result are calculated by `python -m tickr.backtest rules-run`, a child process under
`nice`, one at a time: a new request ends the one before it, whose finished days stay. How far it is
= how many days have a result. Kept results are shown at any time.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any

from tickr.api import contract as api
from tickr.api.causes import safe_cause
from tickr.backtest.days import (
    BACKTEST_DAYS,
    DayHeader,
    Stock,
    day_path,
    each_stock,
    list_days,
    read_header,
    read_stock,
)
from tickr.backtest.errors import BacktestRefused
from tickr.backtest.files import write_whole
from tickr.backtest.rules.book import (
    GROUPS,
    RuleBook,
    Rules,
    in_words,
    load_book,
    parse_rules,
    parse_words,
    plain,
    rules_as_mapping,
)
from tickr.backtest.rules.chat import Answer, Brief, Chat, Proposal
from tickr.backtest.rules.engine import DayResult, Trade
from tickr.backtest.rules.hours import trading_until
from tickr.backtest.rules.lines import Condition, Lines, conditions
from tickr.backtest.rules.results import Summary, summarise
from tickr.backtest.rules.sets import SavedSets
from tickr.backtest.rules.settings import (
    MINUTES_PER_HOUR,
    AiSettings,
    RunSettings,
    load_settings,
)
from tickr.backtest.rules.store import KEY, ResultStore, rules_key
from tickr.calendar import NEW_YORK, CalendarRefused
from tickr.config import Config, beside, credential_variables, environ_without

RULES = "rules.json"
LOG = "run.log"
REFUSED_PREFIX = "refused: "
NO_CONFIG = "the API was started without its config file path"
CENT = Decimal("0.01")
PRICE_STEP = Decimal("0.0001")

Spawn = Callable[..., Any]  # subprocess.Popen, or a fake in tests


class BacktestUnavailable(Exception):
    """A calculation that cannot start now; the message is the single cause."""


@dataclass(frozen=True)
class BacktestSettings:
    config_path: Path
    root: Path  # the child's working directory
    folder: Path
    calendar: Path
    runs: RunSettings
    ai: AiSettings
    book: RuleBook
    scrub: frozenset[str]  # NAMES of the credential variables the child never gets

    @classmethod
    def from_config(cls, cfg: Config, config_path: Path | None) -> BacktestSettings:
        """`BacktestUnavailable` when its two settings files, which lie beside the bot's config,
        cannot be used: only these routes refuse then, the rest of the API works."""
        if config_path is None:
            raise BacktestUnavailable(NO_CONFIG)
        path = config_path.resolve()
        try:
            loaded = load_settings(beside(path, None, "backtest.toml"))
            runs = loaded.runs
            book = load_book(beside(path, None, "backtest-rules.toml"))
        except BacktestRefused as exc:
            raise BacktestUnavailable(safe_cause(exc)) from exc
        return cls(path, cfg.root, cfg.root / cfg.run.data_dir / cfg.api.backtest_dir,
                   (cfg.root / cfg.session.calendar_file).parent, runs, loaded.ai, book,
                   credential_variables(cfg))


@dataclass
class _Run:
    key: str
    days: frozenset[date]
    child: Any


def _money(value: float) -> Decimal:
    return Decimal(str(value)).quantize(CENT)


def _price(value: float) -> Decimal:
    return Decimal(str(value)).quantize(PRICE_STEP)


def _at(day: date, minute: int) -> datetime:
    return datetime.combine(day, time(*divmod(minute, MINUTES_PER_HOUR)), NEW_YORK)


def _rules(rules: Rules, book: RuleBook) -> tuple[api.BacktestRuleV1, ...]:
    return tuple(
        api.BacktestRuleV1(api.BacktestRuleGroup(group), name, in_words(limit.unit, value))
        for group in GROUPS for name, limit in book.limits[group].items()
        if (value := getattr(getattr(rules, group), name)) is not None)


def _trade(day: date, t: Trade, stops: bool) -> api.BacktestTradeV1:
    return api.BacktestTradeV1(
        day, t.symbol, _at(day, t.signal_minute), _at(day, t.buy_minute), _price(t.buy_price),
        t.shares, _at(day, t.sell_minute), _price(t.sell_price), api.BacktestExit(t.cause),
        _money(t.net_usd), _money(t.slippage_usd), _money(t.change_percent),
        _price(t.highest_price),
        tuple(api.BacktestStopV1(_at(day, m), _price(p)) for m, p in t.stops) if stops else ())


def _summary(s: Summary, best_left_out: int) -> api.BacktestSummaryV1:
    return api.BacktestSummaryV1(
        s.days, s.days_in_plus, s.buys, s.won,
        *map(_money, (s.net_usd, s.gained_usd, s.lost_usd, s.slippage_usd, s.deepest_fall_usd,
                      s.without_best_usd)), best_left_out)


def _picked(stock: Stock, points: int) -> Sequence[int]:
    """Evenly spaced bars of the day, the first and the last included."""
    last = len(stock.bars) - 1
    return range(last + 1) if last < points else [
        round(i * last / (points - 1)) for i in range(points)]


def _marks(day: date, stock: Stock, picked: Sequence[int], trades: Sequence[Trade]
           ) -> tuple[api.BacktestMarkV1, ...]:
    """The places in `picked` nearest to the bars of each trade's buy and sale. The rules trade only
    on a minute with a bar, so a minute without one means that the kept result is of other bars."""
    at = {b.minute: i for i, b in enumerate(stock.bars)} if trades else {}

    def place(minute: int) -> int:
        if minute not in at:
            raise BacktestRefused("day_unreadable", f"{day.isoformat()}: a trade without its bar")
        return min(range(len(picked)), key=lambda i: abs(picked[i] - at[minute]))

    return tuple(api.BacktestMarkV1(place(t.buy_minute), place(t.sell_minute)) for t in trades)


def _spans(day: date, minutes: Sequence[int], condition: Condition
           ) -> tuple[api.BacktestSpanV1, ...]:
    spans, since = [], None
    for i, minute in enumerate(minutes):
        if condition.holds(i):
            since = minute if since is None else since
        elif since is not None:
            spans.append((since, minutes[i - 1]))
            since = None
    if since is not None:
        spans.append((since, minutes[-1]))
    return tuple(api.BacktestSpanV1(_at(day, a), _at(day, b + 1)) for a, b in spans)


class Backtest:
    """One calculation at a time, shared by both listeners of the API."""

    def __init__(self, settings: BacktestSettings, clock: Callable[[], datetime],
                 spawn: Spawn = subprocess.Popen) -> None:
        self.settings, self.clock, self.spawn = settings, clock, spawn
        self.days_folder = settings.folder / BACKTEST_DAYS
        self.store = ResultStore(settings.folder / "results", settings.runs.results_mb)
        self.sets = SavedSets(settings.folder / "sets.json", settings.book, settings.runs)
        self.chat = Chat(settings.folder, settings.ai,
                         settings.runs.backtest_request_bytes, settings.book)
        self._lock = threading.Lock()
        self._running: _Run | None = None
        self._failed: dict[str, str] = {}
        """Cause by key, of calculations that ended without all their results."""
        self._headers: dict[date, tuple[int, DayHeader]] = {}
        self._results: tuple[str, dict[date, tuple[tuple[int, int], DayResult]]] = ("", {})
        """Results of the key read last, by the times of their two files: a run is asked for again
        and again while it calculates."""

    # ------------------------------------------------------------ what there is

    def _header(self, day: date) -> DayHeader:
        try:
            stamp = day_path(self.days_folder, day).stat().st_mtime_ns
        except OSError as exc:
            raise BacktestRefused("day_missing", day.isoformat()) from exc
        kept = self._headers.get(day)
        if kept is None or kept[0] != stamp:
            kept = self._headers[day] = (stamp, read_header(self.days_folder, day))
        return kept[1]

    def available_at(self) -> datetime | None:
        """The extended close a calculation waits for; None when one may start now, or when the
        calendar cannot say (a start then refuses with the calendar's own cause)."""
        if not self.settings.runs.backtest_outside_session_only:
            return None
        try:
            return trading_until(self.settings.calendar, self.clock())
        except (CalendarRefused, OSError):
            return None

    def state(self) -> api.BacktestV1:
        book = self.settings.book
        limits = tuple(
            api.BacktestLimitV1(
                api.BacktestRuleGroup(group), name, api.BacktestUnit(x.unit), x.optional,
                *([None] * 4 if x.unit == "flag" else
                  [in_words(x.unit, x.low), in_words(x.unit, x.high), plain(x.step),
                   in_words(x.unit, x.start)]))
            for group in GROUPS for name, x in book.limits[group].items())
        built_in = tuple(api.BacktestSetV1(s.key, s.title, s.about, True, False, None,
                                           _rules(s.rules, book)) for s in book.sets)
        saved = tuple(api.BacktestSetV1(
            s.id, s.title, s.about, False, s.from_ai, s.saved_at,
            None if s.rules is None else _rules(s.rules, book)) for s in self.sets.all())
        days = []
        for day in list_days(self.days_folder):
            h = self._header(day)
            days.append(api.BacktestHistoryDayV1(day, h.rose, h.fell, h.stocks))
        return api.BacktestV1(tuple(days), limits, built_in + saved, self.available_at())

    # ------------------------------------------------------------ sets

    def _now(self) -> datetime:
        """To the millisecond, as the API writes times, so a set's time can be sent back."""
        return api.parse_time(api.format_time(self.clock()))

    def save(self, title: str, about: str, from_ai: bool, set_id: str | None,
             seen: datetime | None, words: Iterable[tuple[str, str, str]]) -> api.BacktestV1:
        rules = parse_words(words, self.settings.book)
        self.sets.save(title, about, rules, self._now(), from_ai, set_id, seen)
        return self.state()

    def delete(self, set_id: str) -> api.BacktestV1:
        self.sets.delete(set_id)
        return self.state()

    # ------------------------------------------------------------ the AI

    def ai(self) -> api.BacktestAiV1:
        ai = self.settings.ai
        cause, renewable, answers = self.chat.view()
        if cause is None and self.available_at() is not None:
            cause = "trading_day"
        return api.BacktestAiV1(
            cause, renewable, tuple(map(self._answer, answers)),
            ai.question_characters, ai.worked_percent, ai.ai_min_days)

    def ask(self, text: str, words: Iterable[tuple[str, str, str]], first: date, last: date,
            day: date | None, symbol: str | None) -> api.BacktestAiV1:
        """Hands the question to the assistant's process, which has the key (rules/chat.py)."""
        self._refuse_in_session()
        with self._lock:
            self.chat.ask(text, parse_words(words, self.settings.book), first, last, day, symbol)
        return self.ai()

    def stop_answer(self) -> api.BacktestAiV1:
        self.chat.stop()
        return self.ai()

    def new_chat(self) -> api.BacktestAiV1:
        self.chat.clear()
        return self.ai()

    def _kept_rules(self, raw: dict[str, Any]) -> tuple[api.BacktestRuleV1, ...] | None:
        """Rules the chat holds; None when they no longer fit the limits."""
        try:
            return _rules(parse_rules(raw, self.settings.book), self.settings.book)
        except BacktestRefused:
            return None

    def _answer(self, a: Answer) -> api.BacktestAnswerV1:
        def brief(b: Brief) -> api.BacktestBriefV1:
            return api.BacktestBriefV1(b.days, b.buys, _money(b.net_usd),
                                       _money(b.without_best_usd))

        def proposal(p: Proposal) -> api.BacktestProposalV1:
            return api.BacktestProposalV1(
                p.title, p.about, self._kept_rules(p.rules), p.tried,
                *map(brief, (p.worked, p.worked_now, p.fresh, p.fresh_now)),
                api.BacktestVerdict(p.verdict))

        return api.BacktestAnswerV1(
            a.id, datetime.fromisoformat(a.asked_at), a.question, self._kept_rules(a.rules),
            api.BacktestAnswerState(a.state), a.cause, a.text,
            tuple(api.BacktestAnswerStepV1(api.BacktestAiStep(s.kind), s.count, s.done)
                  for s in a.steps), tuple(map(proposal, a.proposals)))

    # ------------------------------------------------------------ runs

    def _wanted(self, first: date, last: date) -> list[date]:
        days = [d for d in list_days(self.days_folder) if first <= d <= last]
        if not days:
            raise BacktestRefused("day_missing", f"{first.isoformat()}..{last.isoformat()}")
        return days

    def _rules_of(self, key: str) -> Rules:
        if not KEY.fullmatch(key):
            raise BacktestRefused("rules_missing")
        try:
            raw = json.loads((self.store.folder / key / RULES).read_text("utf-8"))
        except (OSError, ValueError) as exc:
            raise BacktestRefused("rules_missing") from exc
        try:
            rules = parse_rules(raw, self.settings.book)
        except BacktestRefused as exc:  # kept under other limits
            raise BacktestRefused("rules_missing") from exc
        if rules_key(rules, self.settings.book) != key:  # from another version of the engine
            raise BacktestRefused("rules_missing")
        return rules

    def _result(self, key: str, day: date) -> DayResult | None:
        try:
            stamp = (self.store.path(key, day).stat().st_mtime_ns,
                     day_path(self.days_folder, day).stat().st_mtime_ns)
        except OSError:
            return None
        if self._results[0] != key:
            self._results = (key, {})
        kept = self._results[1]
        if day not in kept or kept[day][0] != stamp:
            result = self.store.read(self.days_folder, key, day)
            if result is None:
                return None
            kept[day] = (stamp, result)
        return kept[day][1]

    def _done(self, key: str, days: Sequence[date]) -> list[tuple[date, DayResult]]:
        with self._lock:
            found = ((day, self._result(key, day)) for day in days)
            return [(day, result) for day, result in found if result is not None]

    def start(self, words: Iterable[tuple[str, str, str]], first: date, last: date
              ) -> api.BacktestRunV1:
        book = self.settings.book
        rules = parse_words(words, book)
        key, days = rules_key(rules, book), self._wanted(first, last)
        if len(self._done(key, days)) < len(days):
            self._refuse_in_session()
        write_whole(self.store.folder / key / RULES,
                    json.dumps(rules_as_mapping(rules, book)).encode("utf-8"))
        self.store.touch(key)
        if len(self._done(key, days)) < len(days):
            with self._lock:
                running = self._running
                if running is None or running.key != key or not running.days >= set(days):
                    self._end()
                    self._failed.pop(key, None)
                    self._spawn(key, days)
        return self.run(key, first, last)

    def cancel(self, key: str, first: date, last: date) -> api.BacktestRunV1:
        """Ends the calculation of these rules, if it is the one that runs."""
        with self._lock:
            if self._running is not None and self._running.key == key:
                self._end()
        return self.run(key, first, last)

    def _spawn(self, key: str, days: Sequence[date]) -> None:
        s = self.settings
        command = ["nice", "-n", str(s.runs.run_niceness), sys.executable, "-m",
                   "tickr.backtest", "--config", str(s.config_path), "rules-run",
                   "--days", str(self.days_folder), "--results", str(self.store.folder),
                   "--rules", str(self.store.folder / key / RULES),
                   "--from", days[0].isoformat(), "--to", days[-1].isoformat()]
        try:
            with open(s.folder / LOG, "w", encoding="utf-8") as log:
                child = self.spawn(command, cwd=s.root, stdout=log, stderr=subprocess.STDOUT,
                                   stdin=subprocess.DEVNULL, env=environ_without(s.scrub))
        except OSError as exc:
            raise BacktestUnavailable(f"cannot start ({type(exc).__name__})") from exc
        self._running = run = _Run(key, frozenset(days), child)
        threading.Thread(target=self._wait, args=(run,), daemon=True).start()

    def _end(self) -> None:
        """Ends the calculation that runs; with the lock held. Its finished days stay."""
        run, self._running = self._running, None
        if run is not None:
            run.child.terminate()

    def _wait(self, run: _Run) -> None:
        code = run.child.wait()
        with self._lock:
            if self._running is run:
                self._running = None
                if code:
                    self._failed[run.key] = self._cause()

    def _cause(self) -> str:
        try:
            lines = (self.settings.folder / LOG).read_text("utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            lines = []
        last = next((x for x in reversed(lines) if x.startswith(REFUSED_PREFIX)), None)
        return "the run ended without a report" if last is None \
            else last.removeprefix(REFUSED_PREFIX)

    def _refuse_in_session(self) -> None:
        if not self.settings.runs.backtest_outside_session_only:
            return
        try:
            until = trading_until(self.settings.calendar, self.clock())
        except CalendarRefused as exc:
            raise BacktestUnavailable(f"calendar: {safe_cause(exc)}") from exc
        if until is not None:
            raise BacktestUnavailable(f"refused during the bot's trading day until "
                                      f"{api.format_time(until)} "
                                      f"([runs] backtest_outside_session_only)")

    def run(self, key: str, first: date, last: date) -> api.BacktestRunV1:
        rules, days = self._rules_of(key), self._wanted(first, last)
        with self._lock:  # before the results: a run that ends meanwhile then reads as done
            running = self._running is not None and self._running.key == key
            cause = self._failed.get(key)
        done = self._done(key, days)
        State = api.BacktestRunState
        state = State.DONE if len(done) == len(days) else State.RUNNING if running \
            else State.FAILED if cause else State.IDLE
        results = [result for _, result in done]
        trades = [(day, t) for day, result in done for t in result.trades]
        exits: dict[str, list[float]] = defaultdict(list)
        for _, t in trades:
            exits[t.cause].append(t.net_usd)
        summary = summarise(results, self.settings.book.best_left_out)
        return api.BacktestRunV1(
            key=key, rules=_rules(rules, self.settings.book), first_day=first, last_day=last,
            state=state, days_total=len(days), days_done=len(done),
            available_at=self.available_at(), cause=cause if state is State.FAILED else None,
            summary=_summary(summary, self.settings.book.best_left_out),
            days=tuple(api.BacktestRunDayV1(day, len(r.trades), _money(r.net_usd))
                       for day, r in done),
            exits=tuple(api.BacktestExitTotalV1(e, len(nets), _money(sum(nets)))
                        for e in api.BacktestExit if (nets := exits.get(e.value))),
            closed_up_usd=_money(sum(t.net_usd for _, t in trades if t.change_percent > 0)),
            closed_down_usd=_money(sum(t.net_usd for _, t in trades if t.change_percent <= 0)),
            curve=self._curve(summary))

    def _curve(self, summary: Summary) -> tuple[api.BacktestPointV1, ...]:
        points = summary.curve
        if len(points) > self.settings.runs.curve_trades:
            points = tuple({p[0]: p for p in points}.values())  # the last of each day
        return tuple(api.BacktestPointV1(_at(date.fromisoformat(d), m), _money(total))
                     for d, m, total in points)

    def trades(self, key: str, first: date, last: date, order: api.BacktestOrder,
               limit: int | None) -> api.BacktestTradesV1:
        self._rules_of(key)
        found = [(day, t) for day, r in self._done(key, self._wanted(first, last))
                 for t in r.trades]
        if order is not api.BacktestOrder.TIME:
            best = order is api.BacktestOrder.BEST
            found.sort(key=lambda x: x[1].net_usd, reverse=best)
        most = self.settings.runs.trades_per_answer
        return api.BacktestTradesV1(
            key, first, last, order, len(found),
            tuple(_trade(day, t, False) for day, t in found[:min(limit or most, most)]))

    # ------------------------------------------------------------ one day, one stock

    def _of_day(self, key: str | None, day: date) -> DayResult | None:
        if key is None:
            return None
        self._rules_of(key)
        return next((r for _, r in self._done(key, [day])), None)

    def day(self, day: date, key: str | None) -> api.BacktestDayV1:
        header, result = self._header(day), self._of_day(key, day)
        trades: dict[str, list[Trade]] = defaultdict(list)
        refused: dict[str, str] = {}
        if result is not None:
            for t in result.trades:
                trades[t.symbol].append(t)
            refused = {n.symbol: n.cause for n in result.not_bought if n.cause}
        rows = []
        for s in each_stock(self.days_folder, day):
            picked, own = _picked(s, self.settings.runs.line_points), trades.get(s.symbol, [])
            rows.append(api.BacktestStockRowV1(
                s.symbol, _money(s.change_percent), _price(s.close),
                tuple(_price(s.bars[i].close) for i in picked),
                _marks(day, s, picked, own), len(own),
                _money(sum(t.net_usd for t in own)) if own else None,
                api.BacktestRefusal(refused[s.symbol]) if s.symbol in refused else None))
        rows.sort(key=lambda r: (-r.change_percent, r.symbol))
        return api.BacktestDayV1(
            day, key, result is not None, header.rose, header.fell, tuple(rows),
            tuple(_trade(day, t, True) for t in result.trades) if result else ())

    def stock(self, day: date, symbol: str, key: str | None) -> api.BacktestStockV1:
        header, result = self._header(day), self._of_day(key, day)
        stock = read_stock(self.days_folder, day, symbol)
        if stock is None:
            raise BacktestRefused("stock_missing", f"{symbol} {day.isoformat()}")
        rules = None if key is None else self._rules_of(key)
        x = Lines(stock, self.settings.book.lines, header.open_minute)
        trades = [t for t in result.trades if t.symbol == symbol] if result else []
        moments: list[tuple[int | None, str | None]] = [(t.signal_minute, None) for t in trades]
        if result and not trades:
            moments = [(n.minute, n.cause) for n in result.not_bought if n.symbol == symbol]
        checks = [] if rules is None else conditions(x, rules.entry)
        at = {minute: i for i, minute in enumerate(x.minute)}
        regular = range(header.open_minute, header.close_minute)
        return api.BacktestStockV1(
            day=day, symbol=symbol, key=key, counted=result is not None,
            regular_open=_at(day, header.open_minute), regular_close=_at(day, header.close_minute),
            previous_close=_price(stock.previous_close), close=_price(stock.close),
            change_percent=_money(stock.change_percent),
            bars=tuple(api.ChartBarV1(
                _at(day, b.minute), *map(_price, (b.open, b.high, b.low, b.close)),
                Decimal(b.volume),
                b.minute not in regular,
                api.ChartSession.REGULAR if b.minute in regular else
                api.ChartSession.PRE if b.minute < header.open_minute else api.ChartSession.AFTER)
                for b in stock.bars),
            vwap=tuple(map(_price, x.vwap)), fast_average=tuple(map(_price, x.fast)),
            slow_average=tuple(map(_price, x.slow)),
            trades=tuple(_trade(day, t, True) for t in trades),
            moments=tuple(api.BacktestMomentV1(
                _at(day, minute), None if cause is None else api.BacktestRefusal(cause),
                tuple(self._check(c, at[minute]) for c in checks))
                for minute, cause in moments if minute is not None),
            signals=self._signals(day, x, rules))

    @staticmethod
    def _check(c: Condition, i: int) -> api.BacktestCheckV1:
        value, limit = c.value(i), c.limit(i)
        return api.BacktestCheckV1(c.key, c.holds(i), None if value is None else _price(value),
                                   None if limit is None else _price(limit))

    def _signals(self, day: date, x: Lines, rules: Rules | None
                 ) -> tuple[api.BacktestSignalV1, ...]:
        """Every entry rule, so the chart can show one the set does not use."""
        book = self.settings.book
        limits = book.limits["entry"]
        given = book.sets[0].rules.entry if rules is None else rules.entry
        used = set() if rules is None else {k for k in limits if getattr(given, k) is not None}
        start = {k: True if v.unit == "flag" else v.start for k, v in limits.items()}
        every = replace(given, **{k: start[k] for k in limits if k not in used})
        return tuple(api.BacktestSignalV1(
            c.key, c.key in used, None if limits[c.key].unit == "flag" else
            in_words(limits[c.key].unit, getattr(every, c.key)), _spans(day, x.minute, c))
            for c in conditions(x, every))
