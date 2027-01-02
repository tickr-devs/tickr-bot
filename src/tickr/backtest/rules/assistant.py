"""The AI of the backtest of rules: answers the questions of the chat (chat.py), one at a time.

    python -m tickr.backtest --config config/bot.toml rules-assistant

It is the only process of the backtest with the Anthropic key, and listens on no port. Claude
gets the question, the rules on the screen and four tools (ai_tools.py); this process runs them on
the same engine and kept results as the screen. It changes nothing but the chat: rules it proposes
become a saved set only when the person saves them.

What the model works with is the first `worked_percent` of the period's days, or `trial_days` of
them spread evenly. The days after them are calculated only for a proposal, go only to the screen,
and are never told to the model, in this question or a later one: rules picked for the days they
were tried on look better than they are. The one exception is the stock and day the person has
open. Nothing of the account, the bot's trades or the keys is ever sent.

A question ends its work early, with the cause named, when it reaches `question_usd` or
`question_seconds` or when the bot's trading day begins: the model then answers with what it has.
The most a request can cost is set aside before it is sent, so a crash can never hide money spent.
"""

from __future__ import annotations

import json
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from tickr.backtest.days import BACKTEST_DAYS, list_days, read_header, read_stock
from tickr.backtest.errors import BacktestRefused
from tickr.backtest.rules import ai_tools
from tickr.backtest.rules.ai_client import AiClient, Call, Reply, Stopped
from tickr.backtest.rules.book import RuleBook, Rules, clock, rules_as_mapping
from tickr.backtest.rules.chat import (
    CLEAR,
    DONE,
    FAILED,
    STOPPED,
    WORKING,
    Brief,
    Chat,
    Proposal,
    Question,
    Step,
)
from tickr.backtest.rules.engine import DayResult, Trade
from tickr.backtest.rules.hours import trading_until
from tickr.backtest.rules.lines import Lines, conditions
from tickr.backtest.rules.results import summarise
from tickr.backtest.rules.settings import WHOLE_PERCENT, Settings
from tickr.backtest.rules.store import ResultStore, backtest, rules_key
from tickr.calendar import CalendarRefused

TOKENS_PER_PRICE = 1_000_000
THIRDS = 3
MONEY, TIME, TRADING_DAY, LENGTH = "question_usd", "question_seconds", "trading_day", "too_long"
RESTARTED = "ai_restarted"
# Refusals the model hears of, so that it can correct itself; any other ends the question.
TOLD = frozenset({"rules_invalid", "tool_invalid", "variants_limit", "proposals_limit",
                  "too_few_days", "stock_missing", "day_missing"})
CLOSING = ("No more tools: the limit of this question is reached. Answer now with what you have, "
           "and say that the search was cut short.")


def split(days: Sequence[date], worked_percent: int, most: int,
          least: int) -> tuple[list[date], list[date]]:
    """(the days the model works with, the days kept from it). Both empty below `least` days."""
    if len(days) < least:
        return [], []
    cut = len(days) * worked_percent // WHOLE_PERCENT
    worked, kept = days[:cut], min(cut, most)
    return [worked[i * cut // kept] for i in range(kept)], list(days[cut:])


def verdict(new: Brief, now: Brief) -> str:
    if new.buys == 0:
        return "no_buys"
    if new.net_usd <= 0:
        return "loses"
    if new.without_best_usd <= 0:
        return "lucky"
    return "better" if new.net_usd > now.net_usd else "worse"


class Assistant:
    def __init__(self, folder: Path, calendar: Path, settings: Settings, book: RuleBook,
                 client: AiClient, clock_: Callable[[], datetime] = lambda: datetime.now(UTC),
                 seconds: Callable[[], float] = time.monotonic) -> None:
        """`folder` is the backtest's data folder, `calendar` the folder of the sessions."""
        self.days, self.calendar = folder / BACKTEST_DAYS, calendar
        self.settings, self.book, self.client = settings, book, client
        self.store = ResultStore(folder / "results", settings.runs.results_mb)
        self.chat = Chat(folder, settings.ai, settings.runs.backtest_request_bytes, book)
        self.clock, self.seconds = clock_, seconds
        self.ended = threading.Event()

    def start(self) -> None:
        try:
            answers = self.chat.read()
        except BacktestRefused as exc:  # it stays up with the cause on record: see `step`
            self.chat.write_state(exc.cause)
            return
        for answer in answers:
            if answer.state == WORKING:
                answer.state, answer.cause = FAILED, RESTARTED
        self.chat.write(answers)
        self.chat.write_state(None)

    def serve(self) -> None:
        """Until `ended` is set."""
        self.start()
        while not self.ended.wait(self.settings.ai.ai_poll_seconds):
            self.chat.touch()
            self.step()

    def step(self) -> None:
        """Takes the oldest request, if there is one. While the chat cannot be read, only a new
        one is taken: it replaces the file."""
        for path in self.chat.pending()[:1]:
            request = self.chat.take(path)
            if request == CLEAR:
                self.chat.write([])
                self.chat.write_state(None)
            elif isinstance(request, Question):  # a stop has nothing to stop here
                try:
                    known = {a.id for a in self.chat.read()}
                except BacktestRefused as exc:
                    self.chat.write_state(exc.cause)
                    self.chat.taken(request)
                    continue
                if request.id in known:  # taken before a crash
                    self.chat.taken(request)
                else:
                    _Turn(self, request).run()

    def trading_day(self) -> bool:
        if not self.settings.runs.backtest_outside_session_only:
            return False
        try:
            return trading_until(self.calendar, self.clock()) is not None
        except CalendarRefused as exc:
            raise BacktestRefused("calendar") from exc


class _Turn:
    """One question."""

    def __init__(self, owner: Assistant, question: Question) -> None:
        self.owner, self.question = owner, question
        self.ai, self.book, self.chat = owner.settings.ai, owner.book, owner.chat
        self.before = self.chat.read()
        self.started, self.begun = owner.clock(), owner.seconds()
        self.answer = self.chat.answer(question, self.started)
        self.trial: list[date] = []
        self.fresh: list[date] = []
        self.usd = 0.0
        self.tried = 0
        self.system = ai_tools.system(self.book)
        self.tools = ai_tools.tools(self.ai)
        self.messages: list[dict[str, Any]] = []
        self.written = ""

    def run(self) -> None:
        self._show()
        self.chat.taken(self.question)
        try:
            self._work()
            self.answer.state = DONE
        except Stopped:
            self.answer.state = STOPPED
        except BacktestRefused as exc:
            self.answer.state, self.answer.cause = FAILED, exc.cause
        for step in self.answer.steps:
            step.done = True
        self._show()

    def _show(self) -> None:
        self.written = self.answer.text
        self.chat.write([*self.before, self.answer])

    def _tick(self) -> None:
        self.chat.touch()
        if self.answer.text != self.written:
            self._show()
        if self.owner.ended.is_set():
            raise BacktestRefused(RESTARTED)
        if self.chat.ended():
            raise Stopped

    # ------------------------------------------------------------------ the conversation

    def _work(self) -> None:
        if self.owner.trading_day():
            raise BacktestRefused(TRADING_DAY)
        if self.chat.spent(self.started) + self.ai.question_usd > self.ai.ai_day_usd:
            raise BacktestRefused("ai_day_usd")
        q = self.question
        found = [d for d in list_days(self.owner.days) if q.first <= d <= q.last]
        self.trial, self.fresh = split(found, self.ai.worked_percent, self.ai.trial_days,
                                       self.ai.ai_min_days)
        self.messages = [*self._history(), {"role": "user", "content": self._asked()}]
        parts: list[str] = []
        while True:
            limit = self._limit()
            reply = self._send(limit is None, parts)
            if reply.stop == "schema_enforcement_failed":
                if limit is not None:
                    raise BacktestRefused("ai_unusable")
                continue  # the answer is void; `_limit` ends the repeats
            if reply.stop == "refusal":
                raise BacktestRefused("ai_declined")
            if reply.text:
                parts.append(reply.text)
            self.answer.text = "\n\n".join(parts)
            if reply.stop != "tool_use" or limit is not None:
                self.answer.cause = LENGTH if reply.stop == "max_tokens" else limit
                return
            results = [self._call(call) for call in reply.calls]
            self.messages += [{"role": "assistant", "content": reply.content},
                              {"role": "user", "content": results}]
            if self._limit() is not None:
                results.append({"type": "text", "text": CLOSING})

    def _history(self) -> list[dict[str, Any]]:
        """Earlier questions as plain text, without the results on the days kept from the model."""
        out: list[dict[str, Any]] = []
        for old in [a for a in self.before if a.text][-self.ai.chat_questions_read:]:
            shown = [f"[Proposed {json.dumps(p.title, ensure_ascii=False)}: {json.dumps(p.rules)};"
                     f" on my days {p.worked.net_usd:.0f} USD in {p.worked.buys} buys]"
                     for p in old.proposals]
            out += [{"role": "user", "content": old.question},
                    {"role": "assistant", "content": "\n".join([old.text, *shown])}]
        return out

    def _asked(self) -> str:
        q = self.question
        data = {"rules_on_the_screen": rules_as_mapping(q.rules, self.book),
                "chosen_period": [q.first.isoformat(), q.last.isoformat()],
                "your_days": {"count": len(self.trial), "first": self.trial[0].isoformat(),
                              "last": self.trial[-1].isoformat()} if self.trial else
                f"none: the chosen period must hold at least {self.ai.ai_min_days} days to try "
                f"rules; tell the person when they want that",
                "stock_on_the_screen": None if q.day is None else
                {"symbol": q.symbol, "day": q.day.isoformat()}}
        return f"On the screen: {json.dumps(data)}\n\n{q.text}"

    def _limit(self) -> str | None:
        """Why the model gets no more tools."""
        if self.owner.trading_day():
            return TRADING_DAY
        if self.owner.seconds() - self.begun > self.ai.question_seconds:
            return TIME
        # Room for this request and for the closing one after it.
        return MONEY if self.usd + 2 * self._most() > self.ai.question_usd else None

    def _most(self) -> float:
        """USD the next request can cost."""
        text = json.dumps([self.system, self.tools, self.messages], ensure_ascii=False,
                          default=lambda block: block.model_dump(mode="json"))
        return (len(text) / self.ai.ai_token_characters
                * max(self.ai.ai_input_usd, self.ai.ai_cache_write_usd)
                + self.ai.ai_output_tokens * self.ai.ai_output_usd) / TOKENS_PER_PRICE

    def _spend(self, usd: float) -> None:
        self.usd += usd
        self.chat.write_spent(self.started, self.chat.spent(self.started) + usd)

    def _send(self, use_tools: bool, parts: list[str]) -> Reply:
        """One request, sent from a thread: the model can think for long without a word, and a
        stop must not wait for it. A stopped request keeps the money set aside for it."""
        most = self._most()
        if self.usd + most > self.ai.question_usd:
            raise BacktestRefused(MONEY)
        self._spend(most)
        stop, out = threading.Event(), []

        def on_text(text: str) -> None:
            self.answer.text = "\n\n".join([*parts, text])

        def work() -> None:
            try:
                out.append(self.owner.client.send(self.system, self.tools, self.messages,
                                                  use_tools, on_text, stop.is_set))
            except Exception as exc:
                out.append(exc)

        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        try:
            while thread.is_alive():
                thread.join(self.ai.ai_poll_seconds)
                self._tick()
        finally:
            stop.set()
        reply = out[0]
        if isinstance(reply, BacktestRefused) and reply.cause != "ai_unreachable":
            self._spend(-most)  # Anthropic answered with an error: nothing was written
        if isinstance(reply, Exception):
            raise reply
        u = reply.usage
        self._spend((u.input * self.ai.ai_input_usd + u.output * self.ai.ai_output_usd
                     + u.cache_write * self.ai.ai_cache_write_usd
                     + u.cache_read * self.ai.ai_cache_read_usd) / TOKENS_PER_PRICE - most)
        return reply

    # ------------------------------------------------------------------ the tools

    def _call(self, call: Call) -> dict[str, Any]:
        run = {"try_rules": self._try_rules, "see_trades": self._see_trades,
               "see_stock": self._see_stock, "propose_rules": self._propose}.get(call.name)
        result: dict[str, Any] = {"type": "tool_result", "tool_use_id": call.id}
        if run is None or not isinstance(call.input, dict):
            return {**result, "is_error": True, "content": "tool_invalid: no such tool"}
        step = Step(call.name)
        self.answer.steps.append(step)
        self._show()
        try:
            content = run(step, call.input)
        except BacktestRefused as exc:
            if exc.cause not in TOLD:
                raise
            self.answer.steps.remove(step)
            self._show()
            return {**result, "is_error": True, "content": str(exc)}
        step.done = True
        self._show()
        return {**result, "content": json.dumps(content, ensure_ascii=False)}

    def _results(self, rules: Rules, days: Sequence[date]) -> list[DayResult]:
        def ticking() -> Iterator[date]:
            for day in days:
                self._tick()
                yield day

        store, folder = self.owner.store, self.owner.days
        backtest(folder, store, rules, self.book, ticking())
        key = rules_key(rules, self.book)
        found = [store.read(folder, key, day) for day in days]
        if None in found:
            raise BacktestRefused("result_missing", "the days changed meanwhile, ask again")
        return found

    def _on_trial(self, rules: Rules) -> list[DayResult]:
        if not self.trial:
            raise BacktestRefused("too_few_days",
                                  f"the period needs {self.ai.ai_min_days} days or more")
        return self._results(rules, self.trial)

    def _sums(self, results: list[DayResult]) -> dict[str, Any]:
        s = summarise(results, self.book.best_left_out)
        causes: dict[str, list[float]] = defaultdict(list)
        for trade in (t for r in results for t in r.trades):
            causes[trade.cause].append(trade.net_usd)
        size = len(results)
        return {"net_usd": round(s.net_usd), "buys": s.buys, "buys_in_plus": s.won,
                "days": s.days, "days_in_plus": s.days_in_plus,
                "deepest_fall_usd": round(s.deepest_fall_usd),
                "net_usd_without_best": round(s.without_best_usd),
                "net_usd_by_third": [round(sum(r.net_usd for r in results[
                    i * size // THIRDS:(i + 1) * size // THIRDS])) for i in range(THIRDS)],
                "by_exit": {k: {"sales": len(v), "net_usd": round(sum(v))}
                            for k, v in sorted(causes.items())}}

    def _try_rules(self, step: Step, given: dict[str, Any]) -> dict[str, Any]:
        variants = given.get("variants")
        if not isinstance(variants, list) or not 0 < len(variants) <= self.ai.variants_at_once \
                or not all(isinstance(v, dict) for v in variants):
            raise BacktestRefused("tool_invalid", f"1 to {self.ai.variants_at_once} variants")
        if self.tried + len(variants) > self.ai.variants_per_question:
            left = self.ai.variants_per_question - self.tried
            raise BacktestRefused("variants_limit", f"{left} variants are left")
        now, out = self._sums(self._on_trial(self.question.rules)), []
        for variant in variants:
            try:
                rules = ai_tools.changed(self.question.rules, variant.get("changes"), self.book)
                result = self._sums(self._on_trial(rules))
            except BacktestRefused as exc:
                if exc.cause not in TOLD:
                    raise
                result = {"refused": str(exc)}
            self.tried += 1
            step.count += 1
            out.append({"label": str(variant.get("label")), **result})
            self._show()
        return {"rules_on_the_screen": now, "variants": out}

    def _see_trades(self, step: Step, given: dict[str, Any]) -> dict[str, Any]:
        rules = ai_tools.changed(self.question.rules, given.get("changes"), self.book)
        results = self._on_trial(rules)
        trades = sorted(((t, r.day) for r in results for t in r.trades),
                        key=lambda x: x[0].net_usd, reverse=True)
        shown, half = self.ai.ai_trades_shown, (len(trades) + 1) // 2  # a single trade is a best
        return {**self._sums(results),
                "best": [{"day": d, **_trade(t)} for t, d in trades[:half][:shown]],
                "worst": [{"day": d, **_trade(t)} for t, d in trades[half:][-shown:]]}

    def _see_stock(self, step: Step, given: dict[str, Any]) -> dict[str, Any]:
        q = self.question
        if q.day is None or q.symbol is None:
            raise BacktestRefused("stock_missing", "no stock is open on the screen")
        stock = read_stock(self.owner.days, q.day, q.symbol)
        if stock is None:
            raise BacktestRefused("stock_missing", f"{q.symbol} {q.day.isoformat()}")
        result = self._results(q.rules, [q.day])[0]
        trades = [t for t in result.trades if t.symbol == q.symbol]
        missed = next((n for n in result.not_bought if n.symbol == q.symbol), None)
        lines = Lines(stock, self.book.lines, read_header(self.owner.days, q.day).open_minute)
        checks = conditions(lines, q.rules.entry)
        at = {minute: i for i, minute in enumerate(lines.minute)}

        def rules_at(minute: int) -> list[dict[str, Any]]:
            i = at[minute]
            return [{"rule": f"entry.{c.key}", "holds": c.holds(i), "value": _round(c.value(i)),
                     "needed": _round(c.limit(i))} for c in checks]

        return {
            "symbol": q.symbol, "day": q.day.isoformat(), "previous_close": stock.previous_close,
            "close": stock.close, "change_percent": round(stock.change_percent, 1),
            "trades": [{**_trade(t), "signal": clock(t.signal_minute),
                        "stop_moves": [[clock(m), _round(p)] for m, p in t.stops][
                            -self.ai.ai_trades_shown:],
                        "entry_rules": rules_at(t.signal_minute)} for t in trades],
            "not_bought": None if trades or missed is None else {
                "cause": missed.cause or "entry_rules_not_met",
                "closest_minute": None if missed.minute is None else clock(missed.minute),
                "entry_rules": [] if missed.minute is None else rules_at(missed.minute)}}

    def _brief(self, results: list[DayResult]) -> Brief:
        s = summarise(results, self.book.best_left_out)
        return Brief(s.days, s.buys, s.net_usd, s.without_best_usd)

    def _propose(self, step: Step, given: dict[str, Any]) -> dict[str, Any]:
        runs = self.owner.settings.runs
        if len(self.answer.proposals) >= self.ai.proposals_per_question:
            raise BacktestRefused("proposals_limit", "no more proposals in this question")
        texts = []
        for name, most in (("title", runs.title_characters), ("about", runs.about_characters)):
            text = " ".join(str(given.get(name)).split())
            if not 0 < len(text) <= most:
                raise BacktestRefused("tool_invalid", f"{name}: 1 to {most} characters")
            texts.append(text)
        now = self.question.rules
        rules = ai_tools.changed(now, given.get("changes"), self.book)
        if rules == now:
            raise BacktestRefused("tool_invalid", "the same rules as on the screen")
        worked = self._on_trial(rules)
        sums = self._brief(worked), self._brief(self._on_trial(now)), \
            self._brief(self._results(rules, self.fresh)), \
            self._brief(self._results(now, self.fresh))
        self.answer.proposals.append(Proposal(
            *texts, rules_as_mapping(rules, self.book), self.tried, *sums,
            verdict(sums[2], sums[3])))
        return {"shown": True, "on_your_days": self._sums(worked)}


def _round(number: float | None) -> float | None:
    return None if number is None else float(f"{number:.5g}")


def _trade(t: Trade) -> dict[str, Any]:
    return {"symbol": t.symbol, "bought": clock(t.buy_minute), "buy_price": _round(t.buy_price),
            "sold": clock(t.sell_minute), "sell_price": _round(t.sell_price),
            "why_sold": t.cause, "net_usd": round(t.net_usd, 2),
            "stock_change_percent": round(t.change_percent, 1),
            "highest_after_buy": _round(t.highest_price)}
