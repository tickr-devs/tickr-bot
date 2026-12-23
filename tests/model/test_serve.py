"""The model's process: which minutes it closes, and the day it builds (tickr.model.serve). Its
rows are compared with the training in test_live.py, the process itself runs in
tests/runtime/test_model_process.py."""

from __future__ import annotations

import dataclasses
import datetime
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from tickr import config
from tickr.calendar import SessionCalendar
from tickr.model import massive, serve
from tickr.model.errors import ModelRefused
from tickr.model.live import MinuteResult, Refusal
from tickr.runtime.bar_arrivals import BarArrivals

ROOT = Path(__file__).resolve().parents[2]
BASE = config.load(ROOT / "config" / "bot.toml")
CALENDAR = SessionCalendar.load((ROOT / BASE.session.calendar_file).parent)
MINUTE = 60 * 10**9
TODAY = datetime.date(2026, 11, 17)


def with_model(cfg=BASE, **changes):
    return dataclasses.replace(cfg, model=dataclasses.replace(cfg.model, **changes))


CFG = with_model(live_wait_after_minute_seconds="2")


class Live:
    """`LiveFeatures` as the closes use it: minutes end at whole multiples of a minute."""

    def __init__(self, rows=(), refused=None):
        self.closed = -1
        self.rows, self.refused = list(rows), refused or {}
        self.asked = []
        self.later = []
        self.tended = 0

    def tend(self):
        self.tended += 1

    def mend(self):
        return True  # the stream never dropped

    def _end(self, minute):
        return (minute + 1) * MINUTE

    def close(self, minute, wanted=(), held=()):
        self.closed = minute
        self.asked.append((minute, sorted(held)))
        later = [s for s in self.later if s in held]
        refused = {s: Refusal("not_in_cohort") for s in wanted if s not in (*self.rows, *later)}
        return MinuteResult(minute, pd.DataFrame({"sym": self.rows}), refused | self.refused, {},
                            pd.DataFrame({"sym": later}))


class Stream:
    """The bot's marks, one a wait."""

    def __init__(self, marks):
        self.marks, self.mark_ns, self.failed = list(marks), 0, None
        self.waits = []

    def wait_mark(self, at_ns, timeout_seconds):
        self.waits.append((at_ns, timeout_seconds))
        mark = self.marks.pop(0)
        if isinstance(mark, ModelRefused):
            self.failed = mark
        else:
            self.mark_ns = mark


def heads(name, held_rows=True):
    return SimpleNamespace(bundle=SimpleNamespace(held_rows=held_rows),
                           score=lambda rows: {name: [0.5] * len(rows)})


def closes(live, stream, end_minute=4, held=frozenset()):
    sent = []
    day = serve.DayScores(CFG, live, stream, heads("in"), heads("out"), end_minute, lambda: held)
    try:
        day.run(lambda start, scores, seconds: sent.append((start // MINUTE, scores)))
    except ModelRefused as exc:
        sent.append(exc.cause)
    return sent


def test_a_minute_closes_once_its_wait_passed_and_a_late_one_is_not_scored():
    """The marks reach minute 0's wait, then minutes 1 and 2 at once: 2 is closed and scored, 1
    only converted with it; the day ends with its last minute."""
    wait = 2 * 10**9
    live = Live(["A"])
    sent = closes(live, Stream([MINUTE + wait - 1, MINUTE + wait, 3 * MINUTE + wait, 9 * MINUTE]))
    assert [m for m, _ in sent] == [0, 2, 3] == [m for m, _ in live.asked]
    assert sent[0][1]["A"].p == {"in": 0.5}


def test_a_wake_that_closes_no_minute_still_tends_the_histories():
    wait = 2 * 10**9
    live, stream = Live(["A"]), Stream([0, MINUTE, MINUTE + wait])
    assert len(closes(live, stream, end_minute=1)) == 1 == len(live.asked)
    assert live.tended == 3
    assert stream.waits == [(MINUTE + wait, float(CFG.model.history_step_seconds))] * 3


def test_a_refused_symbol_has_its_cause_and_a_failed_stream_ends_the_day():
    live = Live([], {"B": Refusal("tick_gap", "x")})
    sent = closes(live, Stream([2 * MINUTE, ModelRefused("stream_consumer_failed")]),
                  held=frozenset({"C"}))
    assert sent[0][1]["B"].refused == "tick_gap" and not sent[0][1]["B"].p
    assert sent[1:] == ["stream_consumer_failed"] and live.asked == [(0, ["C"])]


def test_without_a_measured_wait_there_is_no_day():
    with pytest.raises(ModelRefused, match="feature_wait_unmeasured"):
        serve.DayScores(BASE, Live(), Stream([]), heads("in"), heads("out"), 4, frozenset)


# --- the earlier sessions -----------------------------------------------------------------------


@pytest.fixture
def published(monkeypatch, tmp_path):
    """Massive's day files: each published but those in `missing`; reads give the day's name."""
    missing = {}

    def fetch(self, day):
        if day in missing:
            raise ModelRefused(missing[day], day)
        file = tmp_path / day
        file.write_bytes(b"")
        return file

    monkeypatch.setattr(massive.History, "fetch", fetch)
    monkeypatch.setattr(massive, "read_day_file", lambda body, day: f"file {day}")
    return missing


def recorded(monkeypatch, gaps=(), unreadable=0):
    frame = pd.DataFrame({c: [1] for c in (*massive.FILE_COLUMNS, "corrections")})
    monkeypatch.setattr(serve.streamday, "build", lambda captures, day, tail: SimpleNamespace(
        rows=frame, gaps=list(gaps), unreadable=unreadable, captures=captures, day=day))


def test_yesterday_comes_from_the_bot_s_record_when_its_file_is_not_published(published,
                                                                             monkeypatch):
    recorded(monkeypatch)
    published["2026-11-16"] = "history_file_missing"
    days = list(serve.earlier_days(BASE, CALENDAR, TODAY))
    assert len(days) == 20 and [d for d, _ in days] == sorted(d for d, _ in days)
    assert days[-2] == ("2026-11-13", "file 2026-11-13")
    assert days[-1][0] == "2026-11-16"
    assert list(days[-1][1].columns) == list(massive.FILE_COLUMNS)


@pytest.mark.parametrize(("day", "cause", "gaps", "unreadable", "want"), [
    ("2026-11-16", "history_file_missing", [(1, 2, "closed")], 0, "previous_day_gaps"),
    ("2026-11-16", "history_file_missing", [], 1, "previous_day_gaps"),
    ("2026-11-16", "http_status", [], 0, "http_status"),
    ("2026-11-13", "history_file_missing", [], 0, "history_file_missing")])
def test_a_day_that_is_not_whole_refuses(published, monkeypatch, day, cause, gaps, unreadable,
                                         want):
    recorded(monkeypatch, gaps, unreadable)
    published[day] = cause
    with pytest.raises(ModelRefused) as exc:
        list(serve.earlier_days(BASE, CALENDAR, TODAY))
    assert exc.value.cause == want


YESTERDAY = CALENDAR.day(datetime.date(2026, 11, 16))
OPEN, CLOSE = (int(at.timestamp()) * 10**9
               for at in (YESTERDAY.premarket_open, YESTERDAY.extended_close))
SECOND = 10**9
TAIL = BASE.massive.arrival_tail_seconds * SECOND


def bot_record(root, acks, drops=(), last=CLOSE - MINUTE):
    """Yesterday as the running bot records it: its first bar a minute after the open, its last
    just after the close. `acks`: when the bars were acknowledged; `drops`: (down, up)."""
    cfg = dataclasses.replace(BASE, root=root)
    log = BarArrivals(cfg, lambda name, exc: pytest.fail(f"{name}: {exc!r}"),
                      clock=lambda: last + MINUTE + TAIL)
    log.live_since = lambda at: max((a for a in acks if a <= at), default=None)
    records = [(start + 61 * SECOND, start) for start in (OPEN, OPEN + 60 * MINUTE, last)]
    for at, start in sorted([*records, *((up, None) for _, up in drops)]):
        if start is None:
            log.gap(next(d for d, up in drops if up == at), at, "closed")
        else:
            log.add({"sym": "AAA", "s": start // 10**6, "o": 1.0, "c": 1.1, "h": 1.2, "l": 0.9,
                     "v": 10}, at)
    log.stop()
    return cfg


@pytest.mark.parametrize(("acks", "drops"), [
    ([OPEN - 600 * MINUTE], []),  # listening since the evening before
    ([OPEN - SECOND], []),
    ([OPEN - 90 * MINUTE, OPEN - 30 * MINUTE],  # two drops in the night, both over by the open
     [(OPEN - 95 * MINUTE, OPEN - 90 * MINUTE), (OPEN - 35 * MINUTE, OPEN - 30 * MINUTE)]),
])
def test_a_day_the_bot_listened_through_is_whole(published, tmp_path, acks, drops):
    published["2026-11-16"] = "history_file_missing"
    cfg = bot_record(tmp_path, acks, drops)
    day, frame = list(serve.earlier_days(cfg, CALENDAR, TODAY))[-1]
    assert day == "2026-11-16" and list(frame.window_start) == [OPEN, OPEN + 60 * MINUTE,
                                                                CLOSE - MINUTE]


@pytest.mark.parametrize(("acks", "drops", "last"), [
    ([OPEN + SECOND], [], CLOSE - MINUTE),  # the bot started late
    ([OPEN - 9 * MINUTE, OPEN + SECOND], [(OPEN - MINUTE, OPEN + SECOND)], CLOSE - MINUTE),
    ([OPEN - 9 * MINUTE, OPEN + 9 * MINUTE], [(OPEN + 8 * MINUTE, OPEN + 9 * MINUTE)],
     CLOSE - MINUTE),
    ([OPEN - 9 * MINUTE], [], CLOSE - 30 * MINUTE),  # it stopped before the close
])
def test_a_day_the_bot_did_not_listen_through_refuses(published, tmp_path, acks, drops, last):
    published["2026-11-16"] = "history_file_missing"
    cfg = bot_record(tmp_path, acks, drops, last)
    with pytest.raises(ModelRefused, match="previous_day_gaps"):
        list(serve.earlier_days(cfg, CALENDAR, TODAY))


@pytest.mark.parametrize("ended", ["the same day", "the next day", "never"])
@pytest.mark.parametrize("down", [CLOSE - 60 * MINUTE, CLOSE + 2 * SECOND, CLOSE + TAIL])
def test_a_drop_before_the_last_minute_s_bars_are_in_refuses(published, tmp_path, down, ended):
    """A drop is of the day until `arrival_tail_seconds` after the close, whenever it ends: its
    end is in the day's file, in the next day's, or nowhere."""
    published["2026-11-16"] = "history_file_missing"
    cfg = dataclasses.replace(BASE, root=tmp_path)
    log = BarArrivals(cfg, lambda *a: pytest.fail(str(a)), clock=lambda: CLOSE + 400 * MINUTE)
    log.live_since = lambda at: OPEN - MINUTE
    for start in (OPEN, min(down - 2 * MINUTE, CLOSE - MINUTE)):
        log.add({"sym": "AAA", "s": start // 10**6, "o": 1.0, "c": 1.1, "h": 1.2, "l": 0.9,
                 "v": 10}, start + 61 * SECOND)
    log.down(down, "closed")
    if ended != "never":
        log.gap(down, CLOSE + (30 if ended == "the same day" else 360) * MINUTE, "closed")
    log.stop()
    if down == CLOSE + TAIL:
        assert len(list(serve.earlier_days(cfg, CALENDAR, TODAY))[-1][1]) == 2
        return
    with pytest.raises(ModelRefused, match="previous_day_gaps"):
        list(serve.earlier_days(cfg, CALENDAR, TODAY))


@pytest.mark.parametrize("alive", [True, False])
def test_the_record_of_a_running_bot_is_whole_and_of_a_killed_one_is_not(published, tmp_path,
                                                                         alive):
    """No record comes after the last bar and nothing stops the bot: its writer ends the day's
    file after midnight. A bot killed after the last bar leaves the same bars without an end."""
    published["2026-11-16"] = "history_file_missing"
    cfg = dataclasses.replace(BASE, root=tmp_path)
    now = [CLOSE + 2 * SECOND]
    log = BarArrivals(cfg, lambda *a: pytest.fail(str(a)), clock=lambda: now[0])
    log.live_since = lambda at: OPEN - MINUTE
    for start in (OPEN, CLOSE - MINUTE):
        log.add({"sym": "AAA", "s": start // 10**6, "o": 1.0, "c": 1.1, "h": 1.2, "l": 0.9,
                 "v": 10}, start + 61 * SECOND)
    log.write()
    if alive:
        now[0] = CLOSE + 450 * MINUTE  # 03:30
        log.write()  # what the writer's thread does at each wake
        assert len(list(serve.earlier_days(cfg, CALENDAR, TODAY))[-1][1]) == 2
    else:
        with pytest.raises(ModelRefused, match="previous_day_gaps"):
            list(serve.earlier_days(cfg, CALENDAR, TODAY))
    log.stop()


def test_a_night_restart_of_the_bot_leaves_the_day_whole(published, tmp_path):
    """The run before it wrote a drop of the night into the day's folder and ended."""
    published["2026-11-16"] = "history_file_missing"
    cfg = dataclasses.replace(BASE, root=tmp_path)
    before = BarArrivals(cfg, lambda *a: pytest.fail(str(a)), clock=lambda: OPEN - 60 * MINUTE)
    before.gap(OPEN - 95 * MINUTE, OPEN - 90 * MINUTE, "closed")
    before.stop()
    bot_record(tmp_path, [OPEN - 50 * MINUTE])
    assert len(list(serve.earlier_days(cfg, CALENDAR, TODAY))[-1][1]) == 3


def test_two_bundles_of_two_session_policies_refuse(monkeypatch):
    monkeypatch.setattr(serve, "load_configured", lambda cfg, key="bundle": SimpleNamespace(
        bundle=SimpleNamespace(session_policy=key)))
    monkeypatch.setattr(serve, "entry_rules", lambda bundle: None)
    monkeypatch.setattr(serve, "exit_rules", lambda bundle, entry: None)
    with pytest.raises(ModelRefused, match="session_policies_differ"):
        serve.build(CFG, CALENDAR, CALENDAR.day(TODAY), None, None, None, frozenset)


@pytest.mark.parametrize("cause, entry, exits", [
    ("decision_missing", None, "l1-1"), ("bundles_not_a_pair", "l1-1", "l1-2")])
def test_bundles_without_rules_or_of_another_pair_refuse_before_the_day(
        monkeypatch, cause, entry, exits):
    given = {"bundle": entry and {
        "heads": ["in"], "level": "0.3", "stop_fraction": "0.1", "sessions": ["regular"],
        "evaluation": "report"}, serve.EXIT_BUNDLE: {
        "head": "in", "level": "0.2", "profit_target": None, "max_minutes": None, "entry": exits,
        "evaluation": "report"}}
    monkeypatch.setattr(serve, "load_configured", lambda cfg, key="bundle":
                        SimpleNamespace(bundle=SimpleNamespace(
                            identity="l1-1", decision=given[key],
                            heads=[SimpleNamespace(name="in")], session_policy="full_days")))
    with pytest.raises(ModelRefused) as exc:
        serve.build(CFG, CALENDAR, CALENDAR.day(TODAY), None, None, None, frozenset)
    assert exc.value.cause == cause


def test_only_the_models_own_tick_folder_is_emptied(tmp_path):
    cfg = with_model(dataclasses.replace(BASE, root=tmp_path), live_tick_dir="models")
    shared = tmp_path / cfg.run.data_dir / "models"  # a name that another folder has
    (shared / "l1-2026-12-01a").mkdir(parents=True)
    folder = shared / serve.TICK_FOLDER
    (folder / "2026-11-16").mkdir(parents=True)
    assert serve._tick_dir(cfg) == folder and not folder.exists()
    assert (shared / "l1-2026-12-01a").is_dir()


def test_a_held_symbol_that_is_no_candidate_gets_the_exit_heads_alone():
    live = Live(["A", "B"])
    live.later = ["H"]
    sent = closes(live, Stream([2 * MINUTE]), end_minute=1, held=frozenset({"B", "H"}))
    assert {s: set(score.p) for s, score in sent[0][1].items()} == {
        "A": {"in"}, "B": {"in", "out"}, "H": {"out"}}


def test_an_exit_bundle_trained_without_held_rows_is_not_asked_for_them():
    live = Live(["A", "B"])
    live.later = ["H"]
    live.closed = 0
    day = serve.DayScores(CFG, live, Stream([]), heads("in"), heads("out", held_rows=False), 4,
                          lambda: frozenset({"B", "H"}))
    got = day.score(1)
    assert set(got["B"].p) == {"in", "out"}
    assert got["H"].refused == "not_in_cohort" and not got["H"].p
