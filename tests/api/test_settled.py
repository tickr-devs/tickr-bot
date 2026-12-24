"""Past days' answers built once and kept (api/settled.py): hits, misses, invalidation, today."""

from __future__ import annotations

import os
import subprocess
import threading
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from tickr import config
from tickr.api import contract, settled
from tickr.api import server as server_module
from tickr.api.__main__ import main as api_main
from tickr.api.history import History, HistoryUnavailable
from tickr.api.server import (
    PastDayBuildFailed,
    make_remote_server,
    make_server,
    settings_from_config,
)
from tickr.observers.log import DecisionLog
from tickr.strategy.base import Role

from .test_decisions import ACTIVE, DAY, _record, _serve, _write
from .test_server import request
from .test_skipped import _capture, _enter, api, cfg  # noqa: F401 - fixtures

NEXT = DAY + timedelta(days=1)
KEY = settled.DayKey("records", "release")
NEWER = settled.DayKey("records", "newer")


def _records(cfg):  # noqa: F811
    log = DecisionLog.from_config(cfg)
    _write(log, _record(), _record(minute=1, symbol="EFGH"),
           _enter(), _enter(ACTIVE, Role.ACTIVE, minute=6))
    _capture(cfg)
    return log


def _past(api):  # noqa: F811
    """Today is the day after DAY: DAY is settled."""
    api.clock.now = api.clock.now + timedelta(days=1)


def _body(api, route, day=DAY):  # noqa: F811
    resp, payload = request(api, "GET", f"{route}?date={day.isoformat()}")
    assert resp.status == 200, payload
    return payload


def _uncached(api, route, log, day=DAY, today=NEXT):  # noqa: F811
    document, _ = api.day_document(route, day, today, lambda role: log.records(day, role=role))
    return contract.dumps(document).encode("utf-8")


def _day_folder(api, day=DAY):  # noqa: F811
    return api.settings.settled_dir / day.isoformat()


def test_a_past_day_answers_as_built_and_keeps_every_route_on_disk(api, cfg):  # noqa: F811
    log = _records(cfg)
    _past(api)
    for route in settled.ROUTES:
        assert _body(api, route) == _uncached(api, route, log), route
    names = sorted(p.name.split(settled.KEY_SEPARATOR)[0] for p in _day_folder(api).iterdir())
    assert names == sorted(settled.route_name(r) for r in settled.ROUTES)


def test_a_kept_answer_is_served_without_building(api, cfg, monkeypatch):  # noqa: F811
    _records(cfg)
    _past(api)
    first = {route: _body(api, route) for route in settled.ROUTES}

    def refuse(*args, **kwargs):
        raise AssertionError("built again")

    monkeypatch.setattr(api, "day_document", refuse)
    assert {route: _body(api, route) for route in settled.ROUTES} == first
    # A new API process (a restart) reads them from disk.
    fresh = _serve(cfg)
    try:
        fresh.clock.now = api.clock.now
        monkeypatch.setattr(fresh, "day_document", refuse)
        assert {route: _body(fresh, route) for route in settled.ROUTES} == first
    finally:
        fresh.shutdown()
        fresh.server_close()


def test_a_changed_input_file_builds_the_day_again(api, cfg):  # noqa: F811
    log = _records(cfg)
    _past(api)
    before = _body(api, "/watching")
    _write(log, _record(minute=9, symbol="WXYZ"))  # a late line in the day's decision file
    after = _body(api, "/watching")
    assert after != before and b"WXYZ" in after
    assert after == _uncached(api, "/watching", log)
    # Only the newest key's file is kept for the route.
    assert len([p for p in _day_folder(api).iterdir() if p.name.startswith("watching-")]) == 1
    # A capture file of the day changing (here archived-like: rewritten) is a new key too.
    bars = _capture(cfg, tail="")
    stamp = bars.stat()
    os.utime(bars, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1))
    key = api.settled_key(DAY, NEXT)
    assert api.settled.get(DAY, key, "/skipped") is None
    assert _body(api, "/skipped") == _uncached(api, "/skipped", log)


def _release(api, code="another release"):  # noqa: F811
    """The same data under another release of the code."""
    api.code_key = code
    api.history.bars_index.code = code


def test_another_code_or_config_is_another_release_of_the_same_records(api, cfg):  # noqa: F811
    _records(cfg)
    key = api.settled_key(DAY, NEXT)
    assert key == api.settled_key(DAY, NEXT)
    api.code_key = "another release"
    other_code = api.settled_key(DAY, NEXT)
    api.code_key = settled.code_key()
    api.settings = replace(api.settings, config_digest="another config")
    other_config = api.settled_key(DAY, NEXT)
    assert {key.inputs} == {other_code.inputs, other_config.inputs}
    assert len({key.release, other_code.release, other_config.release}) == 3


def _shipped(api) -> list:  # noqa: F811
    """The files of the key that come with the release: every image build writes them anew."""
    settings = api.settings
    shown = (settings.shown.active_strategy, *settings.shown.observers)
    folders = [settings.simulation.calendar,
               *(settings.strategies_root / "strategies" / name for name in shown)]
    return [settings.simulation.replay_settings, *(p for f in folders for p in f.iterdir())]


def test_shipped_files_count_by_content_not_by_the_time_of_the_image(api, cfg):  # noqa: F811
    _records(cfg)
    key = api.settled_key(DAY, NEXT)
    shipped = _shipped(api)
    assert len(shipped) >= 3 and all(p.is_file() for p in shipped)
    for path in shipped:
        os.utime(path, (0, 0))
    assert api.settled_key(DAY, NEXT) == key
    for path in shipped:
        before = path.read_bytes()
        path.write_bytes(before + b"\n")
        assert api.settled_key(DAY, NEXT).inputs != key.inputs, path.name
        path.write_bytes(before)
    assert api.settled_key(DAY, NEXT) == key


def test_after_a_release_a_past_day_opens_without_a_build(api, cfg, monkeypatch):  # noqa: F811
    _records(cfg)
    _past(api)
    api.warm_past_day(DAY, NEXT)
    first = {route: _body(api, route) for route in settled.ROUTES}
    trades, bars = api.history.day(DAY, NEXT), api.history.bars("ABCD", DAY, NEXT)
    assert bars.bars
    _release(api)
    for path in _shipped(api):
        os.utime(path, (0, 0))
    api.settled._memory.clear()  # the new release's process starts empty
    built = []
    original = api.day_document
    monkeypatch.setattr(api, "day_document", lambda *a: built.append(a[0]) or original(*a))
    with api.settled.build_lock:  # another day being built does not hold these up either
        assert {route: _body(api, route) for route in settled.ROUTES} == first
        assert api.history.day(DAY, NEXT) == trades
        assert api.history.bars("ABCD", DAY, NEXT) == bars
    assert built == []
    # Its turn ahead of a pick still comes, and replaces every kept file.
    before = {p.name for p in _day_folder(api).iterdir()}
    assert not api.past_day_kept(DAY, NEXT) and not api.past_day_done(DAY, NEXT)
    api.build_past_day_ahead(DAY, NEXT)
    assert built == list(settled.ROUTES) and api.past_day_kept(DAY, NEXT)
    after = {p.name for p in _day_folder(api).iterdir()}
    assert len(after) == len(before) and not after & before
    assert _body(api, "/flow") == first["/flow"]


def test_a_new_release_serves_its_own_answer_once_built(api, cfg):  # noqa: F811
    _records(cfg)
    _past(api)
    old = _body(api, "/flow")
    _release(api)
    assert _body(api, "/flow") == old
    api.settled.put(DAY, api.settled_key(DAY, NEXT), {"/flow": b"{}"})
    assert _body(api, "/flow") == b"{}"


def test_an_older_release_never_answers_for_changed_records(api, cfg):  # noqa: F811
    log = _records(cfg)
    _past(api)
    _body(api, "/watching")
    _release(api)
    _write(log, _record(minute=9, symbol="WXYZ"))
    assert b"WXYZ" in _body(api, "/watching")


def test_an_older_answer_in_another_format_is_built_again(api, cfg, monkeypatch):  # noqa: F811
    _records(cfg)
    _past(api)
    _body(api, "/flow")
    _release(api)
    key = api.settled_key(DAY, NEXT)
    monkeypatch.setitem(settled.ANSWER_FORMATS, "/skipped", "another schema")
    assert api.settled.older(DAY, key, "/skipped") is None
    assert api.settled.older(DAY, key, "/flow") is not None
    _body(api, "/skipped")
    assert api.settled.get(DAY, key, "/skipped") is not None


def test_an_older_bars_index_in_another_format_is_built_again(api, cfg, monkeypatch):  # noqa: F811
    _records(cfg)
    _past(api)
    good = api.history.bars("ABCD", DAY, NEXT)
    _release(api)
    builds = []
    original = History._bars_v1_on
    monkeypatch.setattr(History, "_bars_v1_on",
                        lambda self, *a: builds.append(a) or original(self, *a))
    assert api.history.bars("ABCD", DAY, NEXT) == good
    assert builds == []
    monkeypatch.setattr(settled, "INDEX_FORMAT", "another layout")
    assert api.history.bars("ABCD", DAY, NEXT) == good
    assert len(builds) == 1


def test_a_kept_day_without_bars_is_built_again_after_a_release(api, cfg):  # noqa: F811
    """The warm's list comes from the days with bars; a day without any that was picked has
    kept answers too, and must not stay with an old release's."""
    _write(DecisionLog.from_config(cfg), _record())
    _past(api)
    assert api.past_days_to_keep(NEXT) == []
    _body(api, "/flow")
    _release(api)
    key = api.settled_key(DAY, NEXT)
    assert not api.settled.kept(DAY, key)
    assert api.past_days_to_keep(NEXT) == [DAY] and api.past_days_to_keep(DAY) == []
    api.warmer.enabled = True
    api.warmer.on_request(NEXT)
    api.warmer.thread.join()
    assert api.settled.kept(DAY, key)
    assert api.past_day_done(DAY, NEXT)


def test_a_bars_index_deleted_while_it_is_read_is_read_again(api, cfg, monkeypatch):  # noqa: F811
    """A newer build deletes the older index a request may be reading: the missing symbol file
    must not read as a symbol without bars."""
    _records(cfg)
    _past(api)
    good = api.history.bars("ABCD", DAY, NEXT)
    _release(api)
    original = settled._read_whole

    def replaced(path):
        monkeypatch.setattr(settled, "_read_whole", original)
        api.history.index_bars(DAY, NEXT)
        return original(path)

    monkeypatch.setattr(settled, "_read_whole", replaced)
    assert api.history.bars("ABCD", DAY, NEXT) == good


def test_today_is_never_kept(api, cfg):  # noqa: F811
    log = _records(cfg)
    assert api.settled_key(DAY, DAY) is None
    assert api.settled_key(NEXT, DAY) is None
    for route in settled.ROUTES:
        assert _body(api, route) == _uncached(api, route, log, today=DAY), route
    assert not api.settings.settled_dir.exists()


def test_an_answer_a_transient_failure_decided_is_not_kept(api, cfg):  # noqa: F811
    log = _records(cfg)
    _past(api)
    paths = api.observer_results.paths
    api.observer_results.paths = replace(paths, calendar=paths.calendar.parent / "missing")
    failed = _body(api, "/observers")
    assert b"session calendar unreadable" in failed
    kept = {p.name.split(settled.KEY_SEPARATOR)[0] for p in _day_folder(api).iterdir()}
    assert "observers" not in kept and "watching" in kept
    api.observer_results.paths = paths  # the calendar is back, no input file changed
    again = _body(api, "/observers")
    assert b"session calendar unreadable" not in again
    assert again == _uncached(api, "/observers", log)


def test_a_refused_route_is_answered_and_not_kept_while_the_others_are(api, cfg):  # noqa: F811
    log = _records(cfg)
    _past(api)
    with open(log.path(DAY), "a", encoding="utf-8") as handle:
        handle.write('{"role": "active", broken\n')  # malformed, matched by the active filter
    resp, _ = request(api, "GET", f"/watching?date={DAY.isoformat()}")
    assert resp.status == 503
    assert not _day_folder(api).exists() or not any(
        p.name.startswith("watching-") for p in _day_folder(api).iterdir())


def test_parallel_reads_of_one_day_build_each_route_once(api, cfg, monkeypatch):  # noqa: F811
    _records(cfg)
    _past(api)
    built: list[str] = []
    original = api.day_document

    def counted(path, day, today, records):
        built.append(path)
        return original(path, day, today, records)

    monkeypatch.setattr(api, "day_document", counted)
    bodies: dict[str, bytes] = {}
    # As the apps read a pick: every route at once (called directly: six connections at once
    # would exceed the test server's listen backlog).
    threads = [threading.Thread(
        target=lambda r=route: bodies.__setitem__(r, api.settled_body(r, DAY, NEXT)))
        for route in settled.ROUTES]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert set(bodies) == set(settled.ROUTES)
    assert sorted(built) == sorted(settled.ROUTES)  # one build of the day serves every request


def test_two_past_days_are_never_built_side_by_side(api, cfg, monkeypatch):  # noqa: F811
    """The build lock is one for every past day: a build of another day, or of the bars index,
    waits until the running one ends, so two days' files are never parsed at once."""
    _records(cfg)
    _past(api)
    api.clock.now = api.clock.now + timedelta(days=1)  # DAY and NEXT are both past now
    today = NEXT + timedelta(days=1)
    inside = threading.Event()
    release = threading.Event()
    running: list[date] = []
    overlap: list[tuple[date, date]] = []
    original = api.day_document

    def slow(path, day, today_, records):
        if running and running[-1] != day:
            overlap.append((running[-1], day))
        running.append(day)
        if day == DAY:
            inside.set()
            release.wait(5)
        try:
            return original(path, day, today_, records)
        finally:
            running.pop()

    monkeypatch.setattr(api, "day_document", slow)
    first = threading.Thread(target=lambda: api.settled_body("/flow", DAY, today))
    first.start()
    assert inside.wait(5)
    second = threading.Thread(target=lambda: api.settled_body("/flow", NEXT, today))
    index = threading.Thread(target=lambda: api.history.day(NEXT, today))
    second.start()
    index.start()
    second.join(0.2)
    assert second.is_alive()  # waits for DAY's build
    assert api.settled.build_lock is api.history.bars_index.build_lock
    release.set()
    for thread in (first, second, index):
        thread.join(5)
    assert overlap == []


def test_warming_holds_the_build_lock_for_the_whole_day(api, cfg, monkeypatch):  # noqa: F811
    _records(cfg)
    _past(api)
    seen: list[bool] = []
    original = api.history.index_bars

    def index_bars(day, today):
        seen.append(api.settled.build_lock._is_owned())
        original(day, today)

    monkeypatch.setattr(api.history, "index_bars", index_bars)
    api.warm_past_day(DAY, NEXT)
    assert seen == [True]


def test_a_past_day_build_keeps_no_parse_of_that_day(api, cfg):  # noqa: F811
    """Once a past day's answers and bars index are on disk, no reader holds its files: the
    API returns that memory instead of carrying a past day between picks."""
    _records(cfg)
    _past(api)
    api.warm_past_day(DAY, NEXT)
    assert api.captured_bars._closed is None
    assert api.decisions._past is None
    assert api.screener_chips._identity is None and api.discovery_day._identity is None
    _body(api, "/flow")  # served from the kept answers: nothing parsed again
    assert api.captured_bars._closed is None and api.decisions._past is None


def test_a_request_built_past_day_is_released_too(api, cfg):  # noqa: F811
    _records(cfg)
    _past(api)
    _body(api, "/symbols")
    assert api.captured_bars._closed is None and api.decisions._past is None
    api.history.day(DAY, NEXT)  # the bars index, built by GET /days/<date>
    assert api.captured_bars._closed is None


def test_the_phone_listener_shares_the_kept_answers(api, cfg):  # noqa: F811
    api.settings = replace(api.settings, remote_port=0)
    remote = make_remote_server(api)
    try:
        assert remote.settled is api.settled and remote.captured_bars is api.captured_bars
    finally:
        remote.server_close()


def test_warming_the_latest_past_day_builds_and_keeps_it(api, cfg):  # noqa: F811
    _records(cfg)
    _past(api)
    api.warm_past_day(DAY, NEXT)
    key = api.settled_key(DAY, NEXT)
    assert all(api.settled.get(DAY, key, route) is not None for route in settled.ROUTES)
    assert list(_day_folder(api).glob(f"{settled.BARS_FOLDER}-*/{settled.SYMBOLS_FILE}"))


# ---------------------------------------------------------------- a past day's bars index


def _plain(api):  # noqa: F811
    """The same history without the index: what GET /days/<date> answered before it."""
    return History(api.settings.history, api.settings.after)


def test_a_past_days_trades_and_bars_read_through_the_index_are_unchanged(api, cfg):  # noqa: F811
    _records(cfg)
    _past(api)
    assert contract.dumps(api.history.day(DAY, NEXT)) == contract.dumps(_plain(api).day(DAY, NEXT))
    assert api.history.bars("ABCD", DAY, NEXT) == _plain(api).bars("ABCD", DAY, NEXT)
    assert api.history.bars("ABCD", DAY, NEXT).bars  # the fixture's bars, not an empty index
    assert api.history.bars("NONE", DAY, NEXT).bars == ()
    resp, _ = request(api, "GET", f"/days/{DAY.isoformat()}")
    assert resp.status == 200


def test_the_index_is_built_once_and_again_for_another_bars_file(api, cfg, monkeypatch):  # noqa: F811
    _records(cfg)
    builds = []
    original = History._bars_v1_on

    def counted(self, day, today):
        builds.append(day)
        return original(self, day, today)

    monkeypatch.setattr(History, "_bars_v1_on", counted)
    api.history.day(DAY, NEXT)
    api.history.day(DAY, NEXT)
    api.history.bars("ABCD", DAY, NEXT)
    assert builds == [DAY]
    path = _capture(cfg, symbol="WXYZ")  # the bars file rewritten: another stamp
    stamp = path.stat()
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1))
    assert api.history.day(DAY, NEXT).bar_symbols == _plain(api).day(DAY, NEXT).bar_symbols
    assert builds == [DAY, DAY]
    assert len(list(_day_folder(api).glob(f"{settled.BARS_FOLDER}-*"))) == 1


def test_todays_bars_never_go_through_the_index(api, cfg, monkeypatch):  # noqa: F811
    _records(cfg)
    monkeypatch.setattr(History, "_bars_v1_on", lambda *a: pytest.fail("indexed today"))
    assert api.history.day(DAY, DAY).bar_symbols == ("ABCD",)
    assert not api.settings.settled_dir.exists()


# ---------------------------------------------------------------- the store


def test_memory_keeps_the_most_recently_read_days(tmp_path):
    store = settled.SettledAnswers(tmp_path, memory_days=2, disk_days=5)
    days = [date(2026, 11, d) for d in (10, 11, 12)]
    for day in days:
        store.put(day, KEY, {"/flow": day.isoformat().encode()})
    assert list(store._memory) == days[1:]
    # The dropped day still comes from disk, and is remembered again.
    assert store.get(days[0], KEY, "/flow") == b"2026-11-10"
    assert list(store._memory) == [days[2], days[0]]


def test_disk_keeps_the_newest_days_and_one_key_per_route(tmp_path):
    store = settled.SettledAnswers(tmp_path, memory_days=1, disk_days=2)
    (tmp_path / "notes").mkdir()  # not a day folder: never deleted
    for d in (10, 12, 11):
        store.put(date(2026, 11, d), KEY, {"/flow": b"1"})
    assert sorted(p.name for p in tmp_path.iterdir()) == ["2026-11-11", "2026-11-12", "notes"]
    store.put(date(2026, 11, 12), NEWER, {"/flow": b"2"})
    assert [p.name for p in (tmp_path / "2026-11-12").iterdir()] == [
        store._file(date(2026, 11, 12), NEWER, "/flow").name]
    assert store.get(date(2026, 11, 12), KEY, "/flow") is None
    assert store.get(date(2026, 11, 12), NEWER, "/flow") == b"2"


def test_a_day_older_than_the_kept_ones_is_answered_and_deleted_by_the_next_build(tmp_path):
    """With the disk full of newer days, an older day's answers were deleted by their own
    write, and the request that built them found nothing."""
    store = settled.SettledAnswers(tmp_path, memory_days=1, disk_days=2)
    days = [date(2026, 11, d) for d in (10, 11, 12, 13)]
    for day in (days[2], days[3], days[1]):
        store.put(day, KEY, {"/flow": b"1"})
    fresh = settled.SettledAnswers(tmp_path, memory_days=1, disk_days=2)
    assert fresh.get(days[1], KEY, "/flow") == b"1"
    store.put(days[0], KEY, {"/flow": b"2"})
    assert sorted(p.name for p in tmp_path.iterdir()) == ["2026-11-10", "2026-11-12", "2026-11-13"]


def test_a_damaged_kept_answer_is_built_again(tmp_path):
    store = settled.SettledAnswers(tmp_path, memory_days=1, disk_days=1)
    store.put(DAY, KEY, {"/flow": b"answer"})
    (path,) = (tmp_path / DAY.isoformat()).iterdir()
    path.write_bytes(path.read_bytes()[:12])
    store = settled.SettledAnswers(tmp_path, memory_days=1, disk_days=1)
    assert store.get(DAY, KEY, "/flow") is None
    store.put(DAY, KEY, {"/flow": b"answer"})
    assert settled.SettledAnswers(tmp_path, memory_days=1, disk_days=1).get(
        DAY, KEY, "/flow") == b"answer"


@pytest.mark.parametrize("damaged", [settled.SYMBOLS_FILE, settled._symbol_file("ABCD")])
def test_a_damaged_bars_index_is_built_once_more(api, cfg, monkeypatch, damaged):  # noqa: F811
    _records(cfg)
    builds = []
    original = History._bars_v1_on
    monkeypatch.setattr(History, "_bars_v1_on",
                        lambda self, *a: builds.append(a) or original(self, *a))
    good = api.history.bars("ABCD", DAY, NEXT), api.history.day(DAY, NEXT)
    (path,) = _day_folder(api).glob(f"{settled.BARS_FOLDER}-*/{damaged}")
    path.write_bytes(path.read_bytes()[:12])
    for _ in range(2):
        assert (api.history.bars("ABCD", DAY, NEXT), api.history.day(DAY, NEXT)) == good
    assert len(builds) == 2


# ---------------------------------------------------------------- days built ahead


def _failing_movers(api, monkeypatch):  # noqa: F811
    """GET /movers cannot be built; returns the routes built, in order."""
    built = []
    original = api.day_document

    def document(route, *args):
        built.append(route)
        if route == "/movers":
            raise OSError("capture file unreadable")
        return original(route, *args)

    monkeypatch.setattr(api, "day_document", document)
    return built


def test_a_day_that_cannot_be_kept_whole_is_built_ahead_once(api, cfg, monkeypatch, capsys):  # noqa: F811
    log = _records(cfg)
    _past(api)
    built = _failing_movers(api, monkeypatch)
    api.warmer.enabled = True
    for later in range(3):  # the first request of three New York dates
        api.warmer.on_request(NEXT + timedelta(days=later))
        api.warmer.thread.join()
    assert built == list(settled.ROUTES)  # one build, each route once
    assert not api.past_day_kept(DAY, NEXT) and api.past_day_done(DAY, NEXT)
    err = capsys.readouterr().err
    assert err.count("/movers not kept: OSError") == 1 and "file unreadable" not in err
    _write(log, _record(minute=9, symbol="WXYZ"))  # an input changed: worth another build
    api.warmer.on_request(NEXT + timedelta(days=3))
    api.warmer.thread.join()
    assert built == list(settled.ROUTES) * 2
    assert len(list(_day_folder(api).glob(f"{settled.TRIED}-*"))) == 1


def test_a_child_that_fails_marks_the_day_and_a_pick_still_builds_it(api, cfg):  # noqa: F811
    _records(cfg)
    _past(api)
    _elsewhere(api, cfg, config="missing.toml")
    with pytest.raises(PastDayBuildFailed):
        api.build_past_day_ahead(DAY, NEXT)
    assert api.past_day_done(DAY, NEXT) and not api.past_day_kept(DAY, NEXT)
    resp, _ = request(api, "GET", f"/flow?date={DAY.isoformat()}")
    assert resp.status == 503  # a pick still tries the build and says why it failed
    _elsewhere(api, cfg)
    _body(api, "/flow")
    assert api.past_day_kept(DAY, NEXT)


def test_a_damaged_answer_of_a_whole_day_is_built_again_by_the_child(api, cfg):  # noqa: F811
    _records(cfg)
    _past(api)
    _elsewhere(api, cfg)
    good = _body(api, "/flow")
    (path,) = _day_folder(api).glob("flow-*")
    path.write_bytes(path.read_bytes()[:12])
    api.settled._memory.clear()
    assert _body(api, "/flow") == good


def test_a_day_counts_as_kept_only_with_every_answer_and_its_bars_index(api, cfg):  # noqa: F811
    log = _records(cfg)
    _past(api)
    assert not api.past_day_kept(DAY, NEXT)
    _body(api, "/flow")  # every route is kept, the bars index is not
    assert not api.past_day_kept(DAY, NEXT)
    api.warm_past_day(DAY, NEXT)
    assert api.past_day_kept(DAY, NEXT)
    _write(log, _record(minute=9, symbol="WXYZ"))
    assert not api.past_day_kept(DAY, NEXT)
    assert not api.past_day_kept(DAY, DAY)  # today never is


def test_the_days_built_ahead_are_the_newest_with_bars(api, cfg):  # noqa: F811
    _records(cfg)
    capture = api.settings.history.capture
    for name in ("2026-11-12", "2026-11-13"):
        (capture / name).mkdir()
        (capture / name / "bars.jsonl").write_text("", "utf-8")
    (capture / "2026-11-15").mkdir()  # a Sunday start: no bars
    assert api.past_days_to_keep(NEXT) == [DAY, date(2026, 11, 13), date(2026, 11, 12)]
    assert api.past_days_to_keep(DAY) == [date(2026, 11, 13), date(2026, 11, 12)]
    api.settings = replace(api.settings, settled_disk_days=1)
    assert api.past_days_to_keep(NEXT) == [DAY]


def test_no_day_is_built_ahead_that_the_disk_would_not_keep(api, cfg):  # noqa: F811
    """Weekend days that were picked take places on disk: a list of the days with bars alone
    built the oldest one every night, and the next build deleted it."""
    _records(cfg)
    capture = api.settings.history.capture
    for name in ("2026-11-12", "2026-11-13"):
        (capture / name).mkdir()
        (capture / name / "bars.jsonl").write_text("", "utf-8")
    sunday = date(2026, 11, 15)
    (api.settings.settled_dir / sunday.isoformat()).mkdir(parents=True)
    api.settings = replace(api.settings, settled_disk_days=3)
    assert api.past_days_to_keep(NEXT) == [DAY, date(2026, 11, 13), sunday]


def test_quiet_hours_are_outside_the_trading_day_with_disk_to_spare(api, monkeypatch):  # noqa: F811
    api.settings.history.database.parent.mkdir(parents=True, exist_ok=True)
    assert not api.quiet()  # 10:30 in New York on a trading day
    for clock in (datetime(2026, 11, 16, 8, 59, tzinfo=UTC),  # 03:59
                  datetime(2026, 11, 17, 1, 0, tzinfo=UTC),  # 20:00
                  datetime(2026, 11, 15, 17, 0, tzinfo=UTC)):  # a Sunday
        api.clock.now = clock
        assert api.quiet(), clock
    floor = api.settings.warm_min_free_disk_mb * 1024 * 1024
    for free, quiet in ((floor, True), (floor - 1, False)):
        monkeypatch.setattr(server_module.shutil, "disk_usage",
                            lambda path, free=free: SimpleNamespace(free=free))
        assert api.quiet() is quiet
    monkeypatch.setattr(api.history, "_calendar", lambda: None)
    assert not api.quiet()


@pytest.mark.parametrize("key", ["settled_memory_days", "settled_disk_days"])
def test_counts_must_be_positive(cfg, key):  # noqa: F811
    path = cfg.root / "config" / "bot.toml"
    text = path.read_text("utf-8")
    line = next(x for x in text.splitlines() if x.startswith(f"{key} = "))
    path.write_text(text.replace(line, f"{key} = 0"), "utf-8")
    with pytest.raises(config.ConfigError, match=key):
        settings_from_config(config.load(path))


def test_the_cache_folder_must_be_a_plain_subfolder(cfg):  # noqa: F811
    path = cfg.root / "config" / "bot.toml"
    text = path.read_text("utf-8")
    path.write_text(text.replace('settled_cache_dir = "api-settled"',
                                 'settled_cache_dir = "../elsewhere"'), "utf-8")
    with pytest.raises(config.ConfigError, match="settled_cache_dir"):
        settings_from_config(config.load(path))


def test_a_child_process_builds_the_past_day_and_this_one_parses_nothing(api, cfg):  # noqa: F811
    """The warm runs `python -m tickr.api build-day` (`build_past_day_in_child`): the day's
    answers and bars index reach the disk and the serving process holds no parse of the day,
    so the memory of that parse goes back to the system with the child."""
    _records(cfg)
    _past(api)
    api.settings = replace(api.settings, config_file=cfg.root / "config" / "bot.toml")
    api.build_past_day_in_child(DAY, NEXT)
    assert api.captured_bars._closed is None and api.decisions._past is None
    key = api.settled_key(DAY, NEXT)
    assert all(api.settled.get(DAY, key, route) is not None for route in settled.ROUTES)
    assert list(_day_folder(api).glob(f"{settled.BARS_FOLDER}-*/{settled.SYMBOLS_FILE}"))
    assert api.captured_bars._closed is None and api.decisions._past is None


def test_a_failed_child_build_is_refused_with_its_exit_code(api, cfg):  # noqa: F811
    _past(api)
    api.settings = replace(api.settings, config_file=cfg.root / "config" / "missing.toml")
    with pytest.raises(PastDayBuildFailed, match="exit code 2"):
        api.build_past_day_in_child(DAY, NEXT)


def test_a_child_build_that_does_not_end_is_stopped(api, cfg, monkeypatch):  # noqa: F811
    _past(api)
    api.settings = replace(api.settings, config_file=cfg.root / "config" / "bot.toml")

    def hangs(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(server_module.subprocess, "run", hangs)
    with pytest.raises(PastDayBuildFailed, match="past_day_build_timeout_seconds"):
        api.build_past_day_in_child(DAY, NEXT)


def test_build_day_refuses_a_day_that_is_not_past(cfg, capsys):  # noqa: F811
    path = str(cfg.root / "config" / "bot.toml")
    with pytest.raises(SystemExit):
        api_main(["--config", path, "build-day", "--day", NEXT.isoformat(),
                  "--today", NEXT.isoformat()])
    assert "--day before --today" in capsys.readouterr().err


def _elsewhere(api, cfg, config="bot.toml"):  # noqa: F811
    """The serving API's setup (make_server(warm=True)): past days are built by a child."""
    api.settings = replace(api.settings, config_file=cfg.root / "config" / config)
    api.past_days_elsewhere = True
    api.history.bars_index.elsewhere = api.build_past_day_elsewhere


def test_a_request_for_a_past_day_is_built_by_the_child_too(api, cfg):  # noqa: F811
    _records(cfg)
    _past(api)
    _elsewhere(api, cfg)
    _body(api, "/flow")
    api.history.day(DAY, NEXT)  # the bars index: already built by the same child
    assert api.captured_bars._closed is None and api.decisions._past is None
    assert list(_day_folder(api).glob(f"{settled.BARS_FOLDER}-*/{settled.SYMBOLS_FILE}"))


def test_a_past_day_the_child_could_not_build_is_refused_not_parsed_here(api, cfg):  # noqa: F811
    _records(cfg)
    _past(api)
    _elsewhere(api, cfg, config="missing.toml")
    resp, payload = request(api, "GET", f"/flow?date={DAY.isoformat()}")
    assert resp.status == 503 and "exit code 2" in contract.parse_json(payload)["cause"]
    with pytest.raises(HistoryUnavailable, match="exit code 2"):
        api.history.day(DAY, NEXT)
    assert api.captured_bars._closed is None and api.decisions._past is None


def test_a_child_killed_by_a_signal_is_named_so(api, cfg, monkeypatch):  # noqa: F811
    _past(api)
    _elsewhere(api, cfg)
    monkeypatch.setattr(server_module.subprocess, "run",
                        lambda command, **kw: subprocess.CompletedProcess(command, -9))
    with pytest.raises(PastDayBuildFailed, match="killed by signal 9"):
        api.build_past_day_in_child(DAY, NEXT)


def test_the_serving_api_builds_every_past_day_in_a_child(cfg):  # noqa: F811
    server = make_server(replace(settings_from_config(cfg), port=0), warm=True)
    try:
        assert server.past_days_elsewhere and server.warmer.enabled
        assert server.warmer.warm == server.build_past_day_ahead
        assert server.history.bars_index.elsewhere == server.build_past_day_elsewhere
    finally:
        server.server_close()
