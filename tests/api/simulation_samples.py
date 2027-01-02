"""Two made-up past days and the real simulation of them, for the /simulation tests and fixtures."""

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
from tickr.api.simulation import Simulation, SimulationSettings
from tickr.simulation.__main__ import main
from tickr.simulation.days import FORMAT, Bar, DayHeader, Stock, write_day
from tickr.simulation.rules import GROUPS, load_book, rules_as_mapping

from .samples import T0

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "config" / "bot.toml"
FIRST, LAST = date(2024, 1, 4), date(2024, 1, 5)
SATURDAY = T0 + timedelta(days=5)  # no session, so a calculation may run
SYMBOLS = ("ABCD", "EFGH", "WXYZ")


class Finished:
    """A child that has done all its work by the time it is started."""

    def __init__(self, command: list[str], **_: Any) -> None:
        self.code = main(command[command.index("tickr.simulation") + 1:])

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
                                    1, 5.0, 1.0, 1e6, len(stocks)), stocks)


def simulation(root: Path, now: datetime = SATURDAY, spawn: Callable[..., Any] = Finished
               ) -> Simulation:
    calendar = root / "config" / "calendar"
    if not calendar.exists():
        shutil.copytree(ROOT / "config" / "calendar", calendar)
    settings = SimulationSettings.from_config(config.load(CONFIG, root=root), CONFIG)
    made = Simulation(settings, lambda: now, spawn)
    if not made.days_folder.exists():
        write_days(made.days_folder)
    return made


def words(**changes: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Simple rules every sample stock can be judged by."""
    book = load_book(CONFIG.parent / "simulation-rules.toml")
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
        made = simulation(Path(folder))
        empty = simulation(Path(folder), spawn=lambda *_, **__: _Waiting())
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
            "simulation-v1": dataclasses.replace(
                state, sets=(*state.sets[:-1], saved, out_of_limits)),
            "simulation-run-v1": done,
            "simulation-run-v1.running": running,
            "simulation-run-v1.failed": dataclasses.replace(
                running, state=contract.SimulationRunState.FAILED,
                cause="day_unreadable: 2024-01-05: stock"),
            "simulation-trades-v1": made.trades(done.key, FIRST, LAST,
                                                contract.SimulationOrder.BEST, 2),
            "simulation-day-v1": made.day(FIRST, done.key),
            "simulation-day-v1.no-rules": made.day(FIRST, None),
            "simulation-stock-v1": made.stock(FIRST, "ABCD", done.key),
            "simulation-stock-v1.not-bought": made.stock(FIRST, "WXYZ", done.key),
        }


class _Waiting:
    """A child that works until it is ended."""

    def __init__(self) -> None:
        self.ended = Event()

    def wait(self) -> int:
        self.ended.wait()
        return 0

    def terminate(self) -> None:
        self.ended.set()
