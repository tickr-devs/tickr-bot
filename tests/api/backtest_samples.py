"""Two made-up past days and the real backtest of them, for the /backtest tests and fixtures."""

from __future__ import annotations

import dataclasses
import shutil
import tempfile
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from threading import Event
from typing import Any

from tickr import config
from tickr.api import contract
from tickr.api.backtest import Backtest, BacktestSettings
from tickr.backtest.__main__ import main
from tickr.backtest.days import FORMAT, Bar, DayHeader, Stock, write_day
from tickr.backtest.rules.book import GROUPS, load_book, rules_as_mapping
from tickr.backtest.rules.chat import DONE, WORKING, Answer, Brief, Proposal, Step

from .samples import T0

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "config" / "bot.toml"
FIRST, LAST = date(2024, 1, 4), date(2024, 1, 5)
SATURDAY = T0 + timedelta(days=5)  # no session, so a calculation may run
SYMBOLS = ("ABCD", "EFGH", "WXYZ")


class Finished:
    """A child that has done all its work by the time it is started."""

    def __init__(self, command: list[str], **_: Any) -> None:
        self.code = main(command[command.index("tickr.backtest") + 1:])

    def wait(self) -> int:
        return self.code

    def terminate(self) -> None:
        pass


def _stock(symbol: str, before: float, prices: list[float], shares: int) -> Stock:
    bars = [Bar(565 + i, a, max(a, b) + .02, min(a, b) - .02, b, shares * (3 if i == 12 else 1))
            for i, (a, b) in enumerate(zip([prices[0], *prices], prices, strict=False))]
    return Stock(symbol, before, bars[-1].close, tuple(bars))


def write_days(folder: Path) -> None:
    flat = [10.0] * 12
    rise = [*flat, *(round(11.2 + i * .1, 2) for i in range(12))]
    turn = [*flat, *(round(11.2 - i * .1, 2) for i in range(12))]
    fall = [round(10 - i * .05, 2) for i in range(24)]
    for day, moves in ((FIRST, (rise, turn, fall)), (LAST, (turn, rise, fall))):
        stocks = [_stock(s, 10, m, 200_000) for s, m in zip(SYMBOLS, moves, strict=True)]
        previous = (day - timedelta(days=1)).isoformat()
        write_day(folder, DayHeader(FORMAT, day.isoformat(), previous, 570, 960, 4210, 3980, 112,
                                    1, 5.0, 1.0, 1e6, True, len(stocks)), stocks)


def backtest(root: Path, now: datetime = SATURDAY, spawn: Callable[..., Any] = Finished
             ) -> Backtest:
    calendar = root / "config" / "calendar"
    if not calendar.exists():
        shutil.copytree(ROOT / "config" / "calendar", calendar)
    settings = BacktestSettings.from_config(config.load(CONFIG, root=root), CONFIG)
    made = Backtest(settings, lambda: now, spawn)
    if not made.days_folder.exists():
        write_days(made.days_folder)
    return made


def words(**changes: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Simple rules every sample stock can be judged by."""
    book = load_book(CONFIG.parent / "backtest-rules.toml")
    raw = rules_as_mapping(book.sets[0].rules, book)
    raw["entry"] = {"rise_percent": 10, "price_usd": 1, "traded_usd": 5_000_000,
                    "from_time": "09:35", "to_time": "15:30", "buys_per_stock": 1,
                    "volume_times": 2}
    raw["exit"] = {"stop_percent": 3, "flat_time": "15:55"}
    for group in GROUPS:
        raw[group].update(changes.get(group, {}))
    return [(group, name, "true" if value is True else str(value))
            for group in GROUPS for name, value in raw[group].items()]


def documents() -> dict[str, object]:
    """What the routes answer for the sample days, as the apps' fixtures."""
    with tempfile.TemporaryDirectory() as folder:
        made = backtest(Path(folder))
        empty = backtest(Path(folder), spawn=lambda *_, **__: _Waiting())
        running = empty.start(words(), FIRST, LAST)
        empty.cancel(running.key, FIRST, LAST)
        done = made.start(words(), FIRST, LAST)
        made.sets.save("My rules", "Volume with a close stop", made._rules_of(done.key), SATURDAY)
        state = made.state()
        saved = dataclasses.replace(state.sets[-1], id="3f0c9a1e5b7d4c2a8e6f1b0d9c7a5e3f")
        out_of_limits = dataclasses.replace(
            saved, id="8a6f1b0d9c7a5e3f3f0c9a1e5b7d4c2a", title="Older rules", from_ai=True,
            rules=None)
        return {
            "backtest-v1": dataclasses.replace(
                state, sets=(*state.sets[:-1], saved, out_of_limits)),
            "backtest-run-v1": done,
            "backtest-run-v1.running": running,
            "backtest-run-v1.failed": dataclasses.replace(
                running, state=contract.BacktestRunState.FAILED,
                cause="day_unreadable: 2024-01-05: stock"),
            "backtest-trades-v1": made.trades(done.key, FIRST, LAST,
                                              contract.BacktestOrder.BEST, 2),
            "backtest-day-v1": made.day(FIRST, done.key),
            "backtest-day-v1.no-rules": made.day(FIRST, None),
            "backtest-stock-v1": made.stock(FIRST, "ABCD", done.key),
            "backtest-stock-v1.not-bought": made.stock(FIRST, "WXYZ", done.key),
            "backtest-ai-v1": _chat(made),
        }


def _chat(made: Backtest) -> contract.BacktestAiV1:
    """A question with two proposals and one being answered."""
    now = rules_as_mapping(made.settings.book.sets[0].rules, made.settings.book)
    tighter = {**now, "exit": {**now["exit"], "stop_percent": 3.0}}
    later = {**now, "entry": {**now["entry"], "from_time": "10:00"}}
    worked_now, fresh_now = Brief(60, 412, -1840.4, -2466.1), Brief(75, 530, -2310.75, -3001.2)
    made.chat.write([
        Answer("0f" * 16, SATURDAY.isoformat(), "Why do these rules lose money?", now, DONE,
               "question_usd", "Most of the loss comes from stops in the first minutes.",
               [Step("see_trades", 0, True), Step("try_rules", 12, True),
                Step("propose_rules", 0, True), Step("propose_rules", 0, True)],
               [Proposal("Tighter stop", "Sells sooner when the price turns.", tighter, 12,
                         Brief(60, 418, 310.2, -95.5), worked_now,
                         Brief(75, 541, -120.35, -610.9), fresh_now, "loses"),
                Proposal("Later start", "Buys only after 10:00.", later, 12,
                         Brief(60, 201, 905.1, 240.8), worked_now,
                         Brief(75, 255, 388.6, 101.4), fresh_now, "better")]),
        Answer("1e" * 16, (SATURDAY + timedelta(minutes=5)).isoformat(), "Try a wider stop",
               now, WORKING, None, "", [Step("try_rules", 4)]),
    ])
    made.chat.write_state(None)
    return made.ai()


class _Waiting:
    """A child that works until it is ended."""

    def __init__(self) -> None:
        self.ended = Event()

    def wait(self) -> int:
        self.ended.wait()
        return 0

    def terminate(self) -> None:
        self.ended.set()
