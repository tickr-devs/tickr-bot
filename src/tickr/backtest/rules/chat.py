"""The chat with the AI as files: the API asks, the assistant (assistant.py) answers.

The API faces the internet, so it never holds the Anthropic key. The assistant holds it and
listens on no port. Between them, in `<backtest folder>/ai/`:

- `requests/<id>.json` (32 hex digits), written by the API: a question, a stop of the question
  being answered, or a new chat. The assistant deletes each when it takes it.
- `chat.json`, written by the assistant: every question with its answer so far, its steps and the
  rules it proposes. One chat, the same on every device.
- `state.json`, written by the assistant and touched while it runs: whether questions are
  answered, or the cause why not. Not touched for `ai_silent_seconds`: it has stopped.
- `spend.json`, written by the assistant: the money of the day.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from tickr.backtest.errors import BacktestRefused
from tickr.backtest.files import write_whole
from tickr.backtest.rules.book import RuleBook, Rules, parse_rules, rules_as_mapping
from tickr.backtest.rules.settings import AiSettings

FOLDER = "ai"
FORMAT = "tickr-backtest-chat-v1"
REQUEST_NAME = re.compile(r"[0-9a-f]{32}\.json")
SYMBOL = re.compile(r"[A-Z0-9]{1,10}([.-][A-Z0-9]{1,5})?")
STOP, CLEAR = "stop", "clear"
WORKING, DONE, STOPPED, FAILED = "working", "done", "stopped", "failed"
STATES = frozenset({WORKING, DONE, STOPPED, FAILED})
TOOLS = frozenset({"try_rules", "see_trades", "see_stock", "propose_rules"})
VERDICTS = frozenset({"no_buys", "loses", "lucky", "worse", "better"})
STARTING, SILENT, UNREADABLE = "ai_starting", "ai_silent", "chat_unreadable"


@dataclass(frozen=True)
class Question:
    """What the person asked, and what was on the screen."""

    id: str
    text: str
    rules: Rules
    first: date
    last: date
    day: date | None = None
    symbol: str | None = None
    """With `day`: the stock whose chart was open."""


@dataclass
class Step:
    kind: str
    """The tool, one of TOOLS."""
    count: int = 0
    """Variants calculated so far; 0 for the other tools."""
    done: bool = False


@dataclass(frozen=True)
class Brief:
    """What some days add up to, for a proposal."""

    days: int
    buys: int
    net_usd: float
    without_best_usd: float


@dataclass(frozen=True)
class Proposal:
    title: str
    about: str
    rules: dict[str, Any]
    """As `rules_as_mapping`."""
    tried: int
    """Variants calculated before it in this question: the best of many looks better than it is."""
    worked: Brief
    """On the days the model worked with."""
    worked_now: Brief
    """The rules on the screen on the same days."""
    fresh: Brief
    """On the last days of the period; the model never sees these two."""
    fresh_now: Brief
    verdict: str
    """By the fresh days: no_buys, loses, lucky (in plus only through the best trades), worse
    (in plus, below the rules on the screen) or better."""


@dataclass
class Answer:
    id: str
    asked_at: str
    question: str
    rules: dict[str, Any]
    """The rules on the screen when it was asked, as `rules_as_mapping`."""
    state: str = WORKING
    cause: str | None = None
    """Why it failed, or which limit ended the work early."""
    text: str = ""
    steps: list[Step] = field(default_factory=list)
    proposals: list[Proposal] = field(default_factory=list)


def _answer(raw: dict[str, Any]) -> Answer:
    answer = Answer(**{
        **raw, "steps": [Step(**s) for s in raw["steps"]],
        "proposals": [Proposal(**{**p, **{k: Brief(**p[k]) for k in (
            "worked", "worked_now", "fresh", "fresh_now")}}) for p in raw["proposals"]]})
    datetime.fromisoformat(answer.asked_at)
    if answer.state not in STATES or not TOOLS.issuperset(s.kind for s in answer.steps) \
            or not VERDICTS.issuperset(p.verdict for p in answer.proposals):
        raise ValueError("unknown word")
    return answer


class Chat:
    def __init__(self, folder: Path, settings: AiSettings, request_bytes: int,
                 book: RuleBook) -> None:
        """`folder` is the backtest's data folder, `request_bytes` the largest request read."""
        self.folder, self.settings, self.book = folder / FOLDER, settings, book
        self.request_bytes = request_bytes
        self.requests = self.folder / "requests"

    # ------------------------------------------------------------------ the API's side

    def _request(self, request_id: str, value: dict[str, Any]) -> str:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(text) > self.request_bytes:  # `_raw` would drop it, and the question with it
            raise BacktestRefused("question_invalid", f"at most {self.request_bytes} bytes")
        write_whole(self.requests / f"{request_id}.json", text)
        return request_id

    def ask(self, text: str, rules: Rules, first: date, last: date, day: date | None = None,
            symbol: str | None = None) -> str:
        """Refuses while there is no one to answer, or while another question is open."""
        self._listening()
        if self.pending() or any(a.state == WORKING for a in self.read()):
            raise BacktestRefused("ai_busy")
        raw = {"kind": "ask", "text": text, "rules": rules_as_mapping(rules, self.book),
               "first": first.isoformat(), "last": last.isoformat(),
               "day": day and day.isoformat(), "symbol": symbol}
        request_id = uuid.uuid4().hex
        self._question(request_id, raw)
        return self._request(request_id, raw)

    def _listening(self, *allowed: str) -> None:
        if (cause := self.cause()) and cause not in allowed:
            raise BacktestRefused(cause)

    def stop(self) -> None:
        self._listening()
        self._request(uuid.uuid4().hex, {"kind": STOP})

    def clear(self) -> None:
        """A new chat; also the way out of a chat that cannot be read."""
        self._listening(UNREADABLE)
        self._request(uuid.uuid4().hex, {"kind": CLEAR})

    def view(self) -> tuple[str | None, bool, list[Answer]]:
        """(why no question is answered now, whether a new chat can be started, the chat). A new
        chat needs something to forget, or a chat that cannot be read, and someone to take it."""
        cause = self.cause()
        try:
            answers = self.shown()
        except BacktestRefused as exc:  # broken since the assistant last looked
            cause, answers = cause or exc.cause, []
        return cause, cause == UNREADABLE or cause is None and bool(answers), answers

    def shown(self) -> list[Answer]:
        """The chat as it will be once the waiting requests are taken. Empty while `cause` says
        that it cannot be read."""
        if self.cause() == UNREADABLE:
            return []
        waiting = [(path, self._raw(path)) for path in self.pending()]  # before the answers: a
        answers = self.read()  # question taken between the two is in both, never in neither
        for path, raw in waiting:
            if raw == {"kind": CLEAR}:
                answers = []
            elif isinstance(raw, dict) and path.stem not in {a.id for a in answers}:
                try:
                    answers.append(self.answer(self._question(path.stem, raw),
                                               datetime.now(UTC)))
                except BacktestRefused:
                    continue
        return answers

    def cause(self) -> str | None:
        """Why no question is answered now; None when one would be."""
        path = self.folder / "state.json"
        try:
            silent = time.time() - path.stat().st_mtime > self.settings.ai_silent_seconds
            cause = json.loads(path.read_text("utf-8"))["cause"]
        except FileNotFoundError:
            return STARTING
        except (OSError, ValueError, KeyError, TypeError):
            return SILENT
        if not isinstance(cause, str | None):
            return SILENT
        return SILENT if cause is None and silent else cause

    # --------------------------------------------------------------- both sides

    def read(self) -> list[Answer]:
        """Oldest first."""
        try:
            raw = json.loads((self.folder / "chat.json").read_text("utf-8"))
            if raw["format"] != FORMAT:
                raise ValueError(FORMAT)
            return [_answer(a) for a in raw["answers"]]
        except FileNotFoundError:
            return []
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise BacktestRefused(UNREADABLE, type(exc).__name__) from exc

    def pending(self) -> list[Path]:
        """Requests not yet taken, oldest first."""
        found = []
        try:
            names = os.listdir(self.requests)
        except FileNotFoundError:
            return []
        for name in filter(REQUEST_NAME.fullmatch, names):
            path = self.requests / name
            try:
                found.append((path.stat().st_mtime_ns, name, path))
            except FileNotFoundError:  # taken meanwhile
                continue
        return [path for _, _, path in sorted(found)]

    def answer(self, question: Question, now: datetime) -> Answer:
        return Answer(question.id, now.isoformat(), question.text,
                      rules_as_mapping(question.rules, self.book))

    def _question(self, request_id: str, raw: Any) -> Question:
        keys = {"kind", "text", "rules", "first", "last", "day", "symbol"}
        if not isinstance(raw, dict) or set(raw) != keys:
            raise BacktestRefused("question_invalid", "fields")
        text, symbol = raw["text"], raw["symbol"]
        if not isinstance(text, str) or not text.strip() \
                or len(text) > self.settings.question_characters:
            raise BacktestRefused("question_invalid",
                                  f"1 to {self.settings.question_characters} characters")
        try:
            first, last = date.fromisoformat(raw["first"]), date.fromisoformat(raw["last"])
            day = None if raw["day"] is None else date.fromisoformat(raw["day"])
        except (TypeError, ValueError) as exc:
            raise BacktestRefused("question_invalid", "days") from exc
        if first > last or (day is None) != (symbol is None) \
                or symbol is not None and not (isinstance(symbol, str)
                                               and SYMBOL.fullmatch(symbol)):
            raise BacktestRefused("question_invalid", "days or stock")
        return Question(request_id, text.strip(), parse_rules(raw["rules"], self.book), first,
                        last, day, symbol)

    # --------------------------------------------------------------- the assistant's side

    def _raw(self, path: Path) -> Any:
        """A request file's content; None when it is a link, too large or not JSON."""
        try:
            if path.is_symlink() or path.stat().st_size > self.request_bytes:
                return None
            return json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            return None

    def take(self, path: Path) -> Question | str | None:
        """The request: a question, STOP or CLEAR; None when it is none of them (the API writes
        only what it has checked). Its file is deleted, a question's by `taken`."""
        raw = self._raw(path)
        if raw in ({"kind": STOP}, {"kind": CLEAR}):
            path.unlink(missing_ok=True)
            return raw["kind"]
        try:
            return self._question(path.stem, raw)
        except BacktestRefused:
            path.unlink(missing_ok=True)
            return None

    def taken(self, question: Question) -> None:
        """Once the question is in `chat.json`: it is never in neither file."""
        (self.requests / f"{question.id}.json").unlink(missing_ok=True)

    def ended(self) -> bool:
        """Whether a stop or a new chat waits. A stop is taken; a new chat stays for the turn
        after the question."""
        for path in self.pending():
            raw = self._raw(path)
            if raw == {"kind": STOP}:
                path.unlink(missing_ok=True)
            if raw in ({"kind": STOP}, {"kind": CLEAR}):
                return True
        return False

    def write(self, answers: list[Answer]) -> None:
        kept = answers[-self.settings.chat_questions:]
        text = json.dumps({"format": FORMAT, "answers": [asdict(a) for a in kept]},
                          ensure_ascii=False, separators=(",", ":"))
        write_whole(self.folder / "chat.json", text.encode("utf-8"))

    def write_state(self, cause: str | None) -> None:
        write_whole(self.folder / "state.json", json.dumps({"cause": cause}).encode())

    def touch(self) -> None:
        os.utime(self.folder / "state.json")

    def spent(self, now: datetime) -> float:
        """USD of the day `now` is in. An unreadable file is refused, never read as zero."""
        try:
            raw = json.loads((self.folder / "spend.json").read_text("utf-8"))
            day, usd = raw["day"], float(raw["usd"])
        except FileNotFoundError:
            return 0.0
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise BacktestRefused("spend_unreadable", type(exc).__name__) from exc
        return usd if day == now.date().isoformat() else 0.0

    def write_spent(self, now: datetime, usd: float) -> None:
        text = json.dumps({"day": now.date().isoformat(), "usd": usd})
        write_whole(self.folder / "spend.json", text.encode())
