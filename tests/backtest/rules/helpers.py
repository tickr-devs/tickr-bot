"""Made-up market days for the backtest tests, written in the minute files' format."""

from __future__ import annotations

import gzip
import json
from datetime import date, datetime, time
from pathlib import Path

from tickr.backtest.rules.book import load_book
from tickr.backtest.rules.settings import load_settings
from tickr.calendar import NEW_YORK

ROOT = Path(__file__).resolve().parents[3]
ALL_SETTINGS = load_settings(ROOT / "config" / "backtest.toml")
SETTINGS = ALL_SETTINGS.days
BEFORE, DAY, NEXT = date(2024, 1, 3), date(2024, 1, 4), date(2024, 1, 5)
# (minute, open, high, low, close, shares)
Row = tuple[int, float, float, float, float, int]


def flat(price: float, minutes: range = range(570, 575), shares: int = 300_000) -> list[Row]:
    return [(m, price, price, price, price, shares) for m in minutes]


def write_bars(folder: Path, day: date, stocks: dict[str, list[Row]], nested: bool = False,
               header: str = "ticker,volume,open,close,high,low,window_start,transactions",
               ) -> Path:
    midnight = int(datetime.combine(day, time(), NEW_YORK).timestamp())
    lines = [header] + [
        f"{s},{v},{o},{c},{h},{lo},{(midnight + m * 60) * 10**9},1"
        for s, rows in stocks.items() for m, o, h, lo, c, v in rows]
    if nested:
        folder = folder / f"{day:%Y}" / f"{day:%m}"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{day.isoformat()}.csv.gz"
    path.write_bytes(gzip.compress(("\n".join(lines) + "\n").encode()))
    return path


def write_lists(folder: Path, types: list[str], splits: list[tuple[str, date, int, int]] = (),
                ) -> tuple[Path, Path]:
    t, s = folder / "types.csv", folder / "splits.jsonl"
    t.write_text("ticker,type\n" + "".join(f"{x},CS\n" for x in types))
    s.write_text("".join(json.dumps({"ticker": x, "execution_date": d.isoformat(),
                                     "split_from": a, "split_to": b}) + "\n"
                         for x, d, a, b in splits))
    return t, s


BOOK_FILE = ROOT / "config" / "backtest-rules.toml"
BOOK = load_book(BOOK_FILE)
# A small set most engine tests start from: no slippage, so the prices in a test are exact.
RULES = {
    "entry": {"rise_percent": 10, "price_usd": 1, "traded_usd": 1_000_000, "from_time": "09:30",
              "to_time": "15:00", "buys_per_stock": 1},
    "exit": {"flat_time": "15:55"},
    "money": {"cash_usd": 20_000, "position_usd": 1000, "positions": 20, "slippage_percent": 0,
              "volume_share_percent": 10},
}
