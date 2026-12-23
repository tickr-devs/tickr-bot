"""The lists' previous closes (tickr.data.previous_closes) are the model's own: built from REST
reads of the same minute bars, they equal `features.history(...).prev` (with the day's splits
applied as `MassiveScreeners.load` does), from nothing and carried forward one session."""

from __future__ import annotations

import bisect
import datetime
import json
from pathlib import Path

import model_market as synthetic
import pytest

from tickr import config
from tickr.calendar import SessionCalendar
from tickr.data import previous_closes
from tickr.model import features, massive
from tickr.runtime import __main__ as runtime_main

ROOT = Path(__file__).resolve().parents[2]
CALENDAR = SessionCalendar.load(ROOT / "config" / "calendar")
TODAY = datetime.date(2026, 12, 7)
NEXT = datetime.date(2026, 12, 8)
TICKERS = 90


def _sessions(day):
    return massive.previous_sessions(CALENDAR, day, features.TABLE_DEFAULTS["NDAYS"], 60)


class Reads:
    """Massive's REST reads served from day frames: grouped daily, minute aggregates, splits."""

    def __init__(self, frames, splits, universe):
        self.frames, self.split_rows, self.universe = frames, splits, universe
        self.aggs = 0
        self.grouped: list[str] = []
        self._traded: dict[str, list[str]] = {}  # day -> its tickers

    def stock_tickers(self):
        return set(self.universe)

    def splits(self, first, last):
        return {d: r for d, r in self.split_rows.items() if first <= d <= last}

    def listing(self, path, query):
        assert query["adjusted"] == "false"
        parts = path.strip("/").split("/")
        if parts[1] == "aggs" and parts[2] == "grouped":
            day = parts[-1]
            self.grouped.append(day)
            if day not in self._traded:
                self._traded[day] = sorted(set(self.frames[day].ticker))
            return [{"T": t} for t in self._traded[day]]
        ticker, start, end = parts[3], int(parts[7]), int(parts[8])
        self.aggs += 1
        held = self._bars.get(ticker, [])  # oldest first
        bars = held[bisect.bisect_left(held, start, key=lambda b: b["t"]):
                    bisect.bisect_right(held, end, key=lambda b: b["t"])]
        return bars[::-1] if query["sort"] == "desc" else bars

    @property
    def _bars(self):
        if not hasattr(self, "_index"):
            self._index = {}
            for _day, frame in sorted(self.frames.items()):
                rows = frame.sort_values("window_start")
                for t, w, c in zip(rows.ticker, rows.window_start, rows.close, strict=True):
                    self._index.setdefault(t, []).append({"t": int(w // 10**6), "c": float(c)})
        return self._index


def _world():
    days = [*_sessions(TODAY), TODAY.isoformat()]  # TODAY's 20 sessions and TODAY
    market = dict(synthetic.market(days, TICKERS, 9))
    names = sorted({t for f in market.values() for t in f.ticker})
    splits = {days[3]: [(names[5], 0.1)], days[-1]: [(names[7], 2.0)],
              NEXT.isoformat(): [(names[9], 10.0)]}
    return days, market, names, splits


def _cfg(tmp_path):
    return config.load(ROOT / "config" / "bot.toml", root=tmp_path)


def _model_prev(market, sessions, splits, day, universe):
    state = features.history([(d, market[d]) for d in sessions], splits, day, None)
    return {t: c for t, c in state.prev.items() if t in universe}


def _loaded(closes, splits, day):
    out = dict(closes)
    for ticker, factor in splits.get(day, ()):
        if ticker in out:
            out[ticker] *= factor
    return out


def test_from_nothing_and_one_session_later_the_closes_are_the_model_s(tmp_path):
    days, market, names, splits = _world()
    universe = set(names[2:])  # SPY and QQQ are not stocks of the universe
    cfg = _cfg(tmp_path)
    reads = Reads(market, splits, universe)
    previous_closes.update(cfg, CALENDAR, TODAY, reads)
    got = _loaded(previous_closes.read(cfg, TODAY), splits, TODAY.isoformat())
    assert got == _model_prev(market, _sessions(TODAY), splits, TODAY.isoformat(), universe)
    assert len(got) > TICKERS // 2
    first = reads.aggs
    reads.grouped.clear()
    previous_closes.update(cfg, CALENDAR, NEXT, reads)  # carried forward: one session read
    assert reads.grouped == [TODAY.isoformat()]
    assert reads.aggs - first < first / 10
    got = _loaded(previous_closes.read(cfg, NEXT), splits, NEXT.isoformat())
    assert got == _model_prev(market, _sessions(NEXT), splits, NEXT.isoformat(), universe)
    previous_closes.update(cfg, CALENDAR, NEXT, reads)  # already for the day: no read
    assert reads.grouped == [TODAY.isoformat()]


def test_read_refuses_by_name(tmp_path):
    cfg = _cfg(tmp_path)
    with pytest.raises(previous_closes.PreviousClosesRefused, match="previous_closes_missing"):
        previous_closes.read(cfg, TODAY)
    days, market, names, splits = _world()
    previous_closes.update(cfg, CALENDAR, TODAY, Reads(market, splits, set(names)))
    with pytest.raises(previous_closes.PreviousClosesRefused, match="previous_closes_stale"):
        previous_closes.read(cfg, NEXT)
    previous_closes.path(cfg).write_text("{", "utf-8")
    with pytest.raises(previous_closes.PreviousClosesRefused, match="previous_closes_unreadable"):
        previous_closes.read(cfg, TODAY)


@pytest.mark.parametrize("text", ["", "{", '{"format": 1, "day": "x", "closes": {}}',
                                  None])
def test_update_rebuilds_an_unusable_file_from_nothing(tmp_path, text):
    cfg = _cfg(tmp_path)
    days, market, names, splits = _world()
    reads = Reads(market, splits, set(names))
    previous_closes.update(cfg, CALENDAR, TODAY, reads)
    good = previous_closes.read(cfg, TODAY)
    target = previous_closes.path(cfg)
    if text is None:  # one bad entry in an otherwise valid file
        body = json.loads(target.read_text("utf-8"))
        body["closes"][next(iter(body["closes"]))] = ["x", "y"]
        text = json.dumps(body)
    target.write_text(text, "utf-8")
    with pytest.raises(previous_closes.PreviousClosesRefused, match="previous_closes_unreadable"):
        previous_closes.read(cfg, TODAY)
    reads.grouped.clear()
    previous_closes.update(cfg, CALENDAR, TODAY, reads)
    assert len(reads.grouped) == len(_sessions(TODAY))  # all 20 sessions read again
    assert previous_closes.read(cfg, TODAY) == good


def test_a_failed_read_keeps_the_old_file(tmp_path):
    cfg = _cfg(tmp_path)
    days, market, names, splits = _world()
    previous_closes.update(cfg, CALENDAR, TODAY, Reads(market, splits, set(names)))
    before = previous_closes.path(cfg).read_text("utf-8")

    class Broken(Reads):
        def listing(self, path, query):
            raise massive.ModelRefused("http_failed", "TimeoutError")

    pauses: list[float] = []
    with pytest.raises(previous_closes.PreviousClosesRefused, match="http_failed"):
        previous_closes.update(cfg, CALENDAR, NEXT, Broken(market, splits, set(names)),
                               sleep=pauses.append)
    assert previous_closes.path(cfg).read_text("utf-8") == before
    attempts = cfg.massive.previous_closes_read_attempts
    assert pauses == [float(cfg.massive.previous_closes_resend_seconds)] * (attempts - 1)


class Flaky(Reads):
    """Every listing fails `fails` times with `refusal` before it is answered."""

    def __init__(self, *args, refusal, fails):
        super().__init__(*args)
        self.refusal, self.fails, self.seen = refusal, fails, {}

    def listing(self, path, query):
        key = (path, tuple(sorted(query.items())))
        self.seen[key] = self.seen.get(key, 0) + 1
        if self.seen[key] <= self.fails:
            raise massive.ModelRefused(*self.refusal)
        return super().listing(path, query)


@pytest.mark.parametrize("refusal", [("http_failed", "URLError"), ("http_status", "429 /v2"),
                                     ("http_status", "503 /v2")])
def test_a_read_without_an_answer_is_sent_again(tmp_path, refusal):
    cfg = _cfg(tmp_path)
    days, market, names, splits = _world()
    plain, pauses = tmp_path / "plain", []
    plain.mkdir()
    previous_closes.update(_cfg(plain), CALENDAR, TODAY, Reads(market, splits, set(names)))
    flaky = Flaky(market, splits, set(names), refusal=refusal,
                  fails=cfg.massive.previous_closes_read_attempts - 1)
    previous_closes.update(cfg, CALENDAR, TODAY, flaky, sleep=pauses.append)
    assert previous_closes.read(cfg, TODAY) == previous_closes.read(_cfg(plain), TODAY)
    assert len(pauses) == len(flaky.seen) * (cfg.massive.previous_closes_read_attempts - 1)


@pytest.mark.parametrize("refusal", [("http_status", "404 /v2"), ("not_found", "/v2"),
                                     ("reference_unreadable", "a row")])
def test_a_read_with_an_answer_is_not_sent_again(tmp_path, refusal):
    cfg = _cfg(tmp_path)
    days, market, names, splits = _world()
    flaky, pauses = Flaky(market, splits, set(names), refusal=refusal, fails=1), []
    with pytest.raises(previous_closes.PreviousClosesRefused, match=refusal[0]):
        previous_closes.update(cfg, CALENDAR, TODAY, flaky, sleep=pauses.append)
    assert pauses == [] and set(flaky.seen.values()) == {1}


def _et(day, hour, minute=0):
    return datetime.datetime.combine(day, datetime.time(hour, minute), previous_closes.NEW_YORK)


def test_the_day_the_file_is_made_for():
    friday, monday = datetime.date(2026, 12, 4), datetime.date(2026, 12, 7)
    assert previous_closes.target_day(CALENDAR, _et(monday, 3, 30), 10) == monday
    assert previous_closes.target_day(CALENDAR, _et(friday, 20, 0), 10) == monday
    assert previous_closes.target_day(CALENDAR, _et(datetime.date(2026, 12, 5), 12), 10) == monday
    assert previous_closes.target_day(CALENDAR, _et(monday, 4), 10) == monday  # inside the day
    assert previous_closes.target_day(CALENDAR, _et(monday, 19, 59), 10) == monday


def test_the_job_alerts_a_refusal_through_an_existing_kind(monkeypatch, tmp_path):
    alerts = []
    monkeypatch.setattr(runtime_main, "_alert", lambda path, env, kind, text: alerts.append(
        (kind, text)))
    monkeypatch.setattr(previous_closes, "target_day", lambda *a: TODAY)

    def refuse(*_a, **_k):
        raise previous_closes.PreviousClosesRefused("credential_missing", "MASSIVE_API_KEY")

    monkeypatch.setattr(previous_closes, "update", refuse)
    code = runtime_main.main(["--config", str(ROOT / "config" / "bot.toml"), "previous-closes"])
    assert code == 1
    assert [k for k, _t in alerts] == [runtime_main.AlertKind.PREFLIGHT_FAILED]
    assert "credential_missing" in alerts[0][1]


def test_the_check_s_flat_rule_is_the_model_s_and_held_out_days_are_refused(capsys):
    from tickr.data import previous_closes_check as check

    days, market, _names, _splits = _world()
    day = days[-2]
    state = features.history([(day, market[day])], {}, days[-1], None)
    assert check.flat_closes(features.bars_frame(market[day], day)) == state.prev
    assert check.main(["--day", "2026-11-20"]) == 2
    assert "held-out" in capsys.readouterr().out
