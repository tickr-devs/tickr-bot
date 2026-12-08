"""The lists' previous closes (tickr.data.previous_closes) are the model's own: the same values
as `features.history(...).prev` on the same day files and splits, and a split executing on
the day is applied at load, not in the file."""

from __future__ import annotations

import datetime
import gzip
import io
from pathlib import Path

import model_market as synthetic
import pandas as pd
import pytest

from tickr import config
from tickr.calendar import SessionCalendar
from tickr.data import previous_closes
from tickr.model import features

ROOT = Path(__file__).resolve().parents[2]
TODAY = datetime.date(2026, 12, 7)
CALENDAR = SessionCalendar.load(ROOT / "config" / "calendar")


def _sessions():
    return [datetime.date.fromisoformat(d) for d in previous_closes.massive.previous_sessions(
        CALENDAR, TODAY, features.TABLE_DEFAULTS["NDAYS"], 60)]


def test_the_carried_closes_equal_the_model_s_previous_closes():
    days = [d.isoformat() for d in pd.bdate_range(end="2026-11-18", periods=6)]
    market = synthetic.market(days, 700, 5)
    history, today = market[:-1], days[-1]
    splits = {days[2]: [("S0003", 0.1), ("S0010", 2.0)], today: [("S0004", 10.0)]}
    model = features.history(history, splits, today, None)
    ours = previous_closes.carry(history, splits)
    features.apply_splits(state := features.DayState(prev=ours), splits[today])
    assert state.prev == model.prev
    assert len(ours) > 600


class FakeHistory:
    def __init__(self, folder: Path, frames: dict[str, pd.DataFrame]) -> None:
        self.folder, self.frames = folder, frames
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "2020-01-02.csv.gz").write_bytes(b"old")

    def path(self, day):
        return self.folder / f"{day}.csv.gz"

    def fetch(self, day):
        buffer = io.BytesIO()
        self.frames[day].to_csv(buffer, index=False)
        self.path(day).write_bytes(gzip.compress(buffer.getvalue()))
        return self.path(day)


class FakeReference:
    def __init__(self, splits):
        self.rows = splits

    def splits(self, first, last):
        return {d: r for d, r in self.rows.items() if first <= d <= last}


def test_write_then_read_for_the_day_and_refusals(tmp_path):
    cfg = config.load(ROOT / "config" / "bot.toml", root=tmp_path)
    sessions = [d.isoformat() for d in _sessions()]
    market = dict(synthetic.market(sessions, 60, 3))
    splits = {sessions[5]: [("S0007", 0.5)]}
    history = FakeHistory(tmp_path / "hist", market)
    with pytest.raises(previous_closes.PreviousClosesRefused, match="previous_closes_missing"):
        previous_closes.read(cfg, TODAY)
    previous_closes.write(cfg, CALENDAR, TODAY, history, FakeReference(splits))
    got = previous_closes.read(cfg, TODAY)
    assert got == previous_closes.carry(list(market.items()), splits)
    assert (tmp_path / "hist" / "2020-01-02.csv.gz").exists()  # other day files are kept
    with pytest.raises(previous_closes.PreviousClosesRefused, match="previous_closes_stale"):
        previous_closes.read(cfg, TODAY + datetime.timedelta(days=1))
    previous_closes.path(cfg).write_text("{", "utf-8")
    with pytest.raises(previous_closes.PreviousClosesRefused, match="previous_closes_unreadable"):
        previous_closes.read(cfg, TODAY)
