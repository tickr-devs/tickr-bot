"""`python -m tickr.probes`: the history probes against fakes. No Webull, no SDK."""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tickr import config, probes
from tickr.api import contract as api
from tickr.cli import data_paths

ROOT = Path(__file__).resolve().parents[1]
CFG = config.load(ROOT / "config" / "bot.toml")
ACCOUNT = ROOT / "tests" / "api" / "fixtures" / "account-v1.json"
EXAMPLE = ROOT / "tests" / "api" / "fixtures" / "status-v1.example.json"
T0 = datetime(2026, 11, 16, 13, 0, tzinfo=UTC)  # 08:00 New York


class Clock:
    """A clock that only moves when the probe sleeps."""

    def __init__(self) -> None:
        self.at = T0
        self.slept: list[float] = []

    def now(self) -> datetime:
        return self.at

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.at += timedelta(seconds=seconds)


def cfg_in(tmp_path: Path) -> config.Config:
    calendar = Path(CFG.session.calendar_file).parent
    if not (tmp_path / calendar).exists():
        shutil.copytree(ROOT / calendar, tmp_path / calendar)
    return replace(CFG, root=tmp_path)


def live_bot(cfg: config.Config) -> Path:
    """A lock that records a live process: this test's own."""
    _, lock = data_paths(cfg)
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(str(os.getpid()))
    return lock


# --- a bot next to the probes ------------------------------------------------------------------


class Bot:
    """Writes the status file the way a running bot does: a fresh one before every probe read."""

    def __init__(self, cfg: config.Config, clock: Clock, *, reads_broker: bool = True,
                 fence: str | None = None, exposed: str | None = None) -> None:
        self.cfg, self.clock, self.reads_broker, self.fence = cfg, clock, reads_broker, fence
        self.exposed = exposed
        self.path = cfg.root / cfg.run.data_dir / cfg.api.status_file
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.example = api.loads(api.StatusV1, EXAMPLE.read_bytes())
        self.account = api.loads(api.AccountV1, ACCOUNT.read_bytes())

    def write(self) -> None:
        at = self.clock.now()
        read_at = at if self.reads_broker else T0 - timedelta(minutes=5)
        fences = () if self.fence is None else (api.Fence(self.fence, at, "x"),)
        flat = replace(self.example, position=None, positions=(), entry_block=None)
        seen = replace(self.account, read_at=at, positions=(), orders=())
        order = self.account.orders[0]
        if self.exposed == "broker-position":
            seen = replace(seen, positions=self.account.positions[:1])
        elif self.exposed == "broker-order":
            seen = replace(seen, orders=(replace(order, ours=True),))
        elif self.exposed == "foreign-order":
            seen = replace(seen, orders=(replace(order, ours=False),))
        api.write_account(self.path.parent / self.cfg.api.account_file, seen)
        shown = {None: flat, "position": replace(flat, positions=self.example.positions),
                 "first-position": replace(flat, position=self.example.position),
                 "working-order": replace(flat, entry_block=self.example.entry_block)}
        api.write_status(self.path, replace(
            shown.get(self.exposed, flat), written_at=at, fences=fences,
            freshness=replace(self.example.freshness, last_broker_read_at=read_at)))


# --- history (H2) -------------------------------------------------------------------------


class Pages:
    """A broker whose history pages are scripted shapes."""

    def __init__(self, *pages: dict) -> None:
        self.pages, self.asked = list(pages), []

    def history_page_shapes(self, max_pages: int) -> list[dict]:
        self.asked.append(max_pages)
        return self.pages[:max_pages]


def page(times: list[str], more: bool) -> dict:
    return {"combos": len(times), "rows": len(times), "own_rows": len(times),
            "place_times": times, "next_page": more}


def test_history_probe_records_page_size_and_order(tmp_path):
    cfg, lines = cfg_in(tmp_path), []
    broker = Pages(page(["2026-11-17T15:03:00+00:00", "2026-11-17T15:02:00+00:00"], True),
                   page(["2026-11-17T15:01:00+00:00"], False))
    verdict, folder = probes.history(cfg, now=Clock().now, broker=lambda _: broker,
                                     out=lines.append)
    summary = json.loads((folder / probes.SUMMARY_FILE).read_text())
    assert verdict == probes.PASSED and broker.asked == [cfg.webull_probe.history_max_pages]
    assert (summary["paging"], summary["page_size"], summary["order"]) == (
        probes.PAGED, 2, probes.NEWEST_FIRST)
    assert summary["rows_per_page"] == [2, 1] and not summary["last_page_has_next"]
    assert lines[0].startswith("h2_history: 2 page(s)")
    assert len((folder / "pages.jsonl").read_text().splitlines()) == 2


def test_one_history_page_or_mixed_order_leaves_h2_open(tmp_path):
    cfg = cfg_in(tmp_path)
    one = Pages(page(["2026-11-17T15:01:00+00:00", "2026-11-17T15:02:00+00:00"], False))
    verdict, folder = probes.history(cfg, now=Clock().now, broker=lambda _: one,
                                     out=lambda _: None)
    summary = json.loads((folder / probes.SUMMARY_FILE).read_text())
    assert verdict == probes.UNFINISHED
    assert (summary["paging"], summary["order"]) == (probes.ONE_PAGE, probes.OLDEST_FIRST)
    assert probes.history_order(["2026-11-17T15:01:00+00:00", "2026-11-17T15:03:00+00:00",
                                 "2026-11-17T15:02:00+00:00"]) == probes.MIXED


class Windows:
    """A broker whose history answers each window as scripted (by `key`), else 417."""

    def __init__(self, answers: dict[str, dict]) -> None:
        self.answers, self.asked = answers, []

    def history_window_shape(self, window: dict[str, str]) -> dict:
        self.asked.append(window)
        return {"window": window, **self.answers.get(key(window), {
            "status": 417, "error_code": "OPENAPI_PARAM_ERR", "message": "bad time"})}


def key(window: dict[str, str]) -> str:
    return "|".join(f"{k}={v}" for k, v in sorted(window.items()))


def ny_midnight(days: int = 0) -> datetime:
    return datetime.combine(T0.astimezone(probes.NEW_YORK).date() + timedelta(days=days),
                            datetime.min.time(), probes.NEW_YORK)


def listed(n: int, oldest: datetime, newest: datetime) -> dict:
    return {"status": 200, "rows": n, "own_rows": n, "oldest": oldest.isoformat(),
            "newest": newest.isoformat(), "next_page": False}


def test_history_time_is_utc_milliseconds_with_a_z():
    at = datetime(2026, 11, 17, 0, 0, 0, 12345, tzinfo=probes.NEW_YORK)
    assert probes.history_time(at) == "2026-11-17T05:00:00.012Z"


def test_history_since_accepts_a_future_end_and_finds_the_placing_time_filter(tmp_path):
    cfg, lines = cfg_in(tmp_path), []
    first, last = ny_midnight() + timedelta(hours=4), ny_midnight() + timedelta(hours=7)
    win = probes.history_time
    broker = Windows({
        key({"start_time": win(ny_midnight()), "end_time": win(T0)}): listed(3, first, last),
        key({"start_time": win(ny_midnight()), "end_time": win(ny_midnight(1))}):
            listed(3, first, last),
        key({"start_time": win(first + timedelta(milliseconds=1)), "end_time": win(T0)}):
            listed(2, first + timedelta(minutes=5), last)})
    verdict, folder = probes.history_since(cfg, now=Clock().now, broker=lambda _: broker,
                                           out=lines.append)
    summary = json.loads((folder / probes.SUMMARY_FILE).read_text())
    assert verdict == probes.PASSED
    assert (summary["future_end_ok"], summary["filters_on_placing"]) == (True, True)
    assert [r["name"] for r in summary["reads"]] == ["to-now", "to-next-midnight",
                                                     "after-oldest"]
    assert len(lines) == 4 and "filters on placing time: True" in lines[-1]


def test_history_since_is_open_when_a_future_end_is_refused(tmp_path):
    cfg, lines = cfg_in(tmp_path), []
    first = ny_midnight() + timedelta(hours=4)
    win = probes.history_time
    broker = Windows({  # anything else: 417 with its message
        key({"start_time": win(ny_midnight()), "end_time": win(T0)}): listed(1, first, first),
        key({"start_time": win(first + timedelta(milliseconds=1)), "end_time": win(T0)}):
            listed(1, first, first)})
    verdict, folder = probes.history_since(cfg, now=Clock().now, broker=lambda _: broker,
                                           out=lines.append)
    summary = json.loads((folder / probes.SUMMARY_FILE).read_text())
    assert verdict == probes.UNFINISHED and summary["future_end_ok"] is False
    assert summary["filters_on_placing"] is False  # the oldest stayed: a later time filters
    assert "HTTP 417 OPENAPI_PARAM_ERR 'bad time'" in lines[1]


def test_history_probe_refuses_next_to_a_bot_with_a_trade_open(tmp_path):
    cfg = cfg_in(tmp_path)
    live_bot(cfg)
    Bot(cfg, Clock(), exposed="position").write()
    broker = Pages()
    with pytest.raises(probes.ProbeRefused, match="flat"):
        probes.history(cfg, now=Clock().now, broker=lambda _: broker)
    assert broker.asked == []
