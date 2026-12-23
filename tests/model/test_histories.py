"""The histories fetched beside the model's closes (tickr.model.histories), with real threads."""

from __future__ import annotations

import threading
import time
from concurrent.futures import Future
from types import SimpleNamespace

from tickr.model.errors import ModelRefused
from tickr.model.histories import Histories

WAIT = 30.0  # seconds a test waits before it fails
LOOK = 0.01  # seconds between two looks of a waiting close


class Rest:
    """Fetches that end when the test lets them; `refuse`: symbols whose next one fails."""

    def __init__(self):
        self.sent, self.parts, self.refuse, self.short = [], [], set(), None
        self.open = threading.Event()
        self.open.set()

    def __call__(self, symbol):
        self.sent.append(symbol)
        assert self.open.wait(WAIT)
        if symbol in self.refuse:
            self.refuse.discard(symbol)
            raise ModelRefused("http_status", "500")
        return {"trades": SimpleNamespace(recv_ns=5, cause=None),
                "quotes": SimpleNamespace(recv_ns=7, cause=self.short)}

    def part(self, symbol, starts):
        self.parts.append(starts)
        return self(symbol)


def make(workers=2, clock=lambda: 7):
    rest, seen = Rest(), set()
    return Histories(rest, rest.part, seen.__contains__, workers, LOOK, clock), rest, seen


def test_a_history_is_sent_once_and_only_after_the_first_stream_rows():
    h, rest, seen = make()
    h.ask(["A"])
    h.step()
    assert rest.sent == []
    seen.add("A")
    h.step()
    h.wait(["A"], [], WAIT)
    h.step()
    assert rest.sent == ["A"] and h.failed == {}


def test_what_a_close_needs_goes_first_and_no_more_run_than_workers():
    h, rest, seen = make(workers=1)
    rest.open.clear()
    seen |= {"A", "B", "C", "D"}
    h.ask(["A", "B", "C"])
    h.ask(["A", "B", "C"])  # the end of a close asks again for all that have no history
    h.need = frozenset({"D"})
    h.ask(["D"])
    assert rest.sent in ([], ["A"])  # one at a time: the others wait for its end
    rest.open.set()
    h.wait(["A", "B", "C", "D"], [], WAIT)
    assert rest.sent == ["A", "D", "B", "C"]


def test_a_failed_history_has_its_cause_and_is_sent_again_only_when_asked():
    h, rest, seen = make()
    seen.add("A")
    rest.refuse = {"A"}
    h.ask(["A"])
    h.wait(["A"], [], WAIT)
    h.step()
    assert h.failed == {"A": "http_status"} and rest.sent == ["A"]
    h.ask(["A"])
    h.wait(["A"], [], WAIT)
    assert h.failed == {} and rest.sent == ["A", "A"]


def test_a_close_waits_for_a_fresh_symbol_and_not_for_one_that_stays_silent():
    h, rest, seen = make()
    h.ask(["OLD", "NEW"])
    began = time.monotonic()
    h.wait(["OLD"], [], WAIT)
    assert time.monotonic() - began < WAIT / 2
    threading.Timer(0.1, seen.add, ["NEW"]).start()  # its first rows come during the wait
    h.wait(["OLD", "NEW"], ["NEW"], WAIT)
    assert rest.sent == ["NEW"]


def test_a_wait_ends_at_its_limit_and_only_once_the_closes_clock_has_the_last_page():
    clock = [6]
    h, rest, seen = make(clock=lambda: clock[0])
    seen.add("A")
    h.ask(["A"])
    threading.Timer(0.1, clock.__setitem__, [0, 7]).start()
    h.wait(["A"], [], WAIT)
    assert clock[0] == 7
    rest.open.clear()
    h.ask(["A"])
    h.wait(["A"], [], 0.05)
    assert rest.sent == ["A", "A"]  # still running: the close goes on without it
    rest.open.set()


def test_a_history_is_unread_until_a_snapshot_can_hold_it():
    h, rest, seen = make()
    seen.add("A")
    assert not h.unread("A", h.ended(), 7)  # never fetched
    rest.open.clear()
    h.ask(["A"])
    before = h.ended()
    assert h.unread("A", before, 7)  # it runs
    rest.open.set()
    h.wait(["A"], [], WAIT)
    assert h.unread("A", before, 7)  # it ended after the snapshot may have been taken
    assert h.unread("A", h.ended(), 6) and not h.unread("A", h.ended(), 7)
    rest.refuse = {"A"}
    h.ask(["A"])
    h.wait(["A"], [], WAIT)
    assert not h.unread("A", h.ended(), 7)  # a failed one is in no snapshot


def test_a_dropped_ask_is_not_sent():
    h, rest, seen = make()
    h.ask(["A", "B"])
    h.drop(["A", "C"])
    seen |= {"A", "B"}
    h.step()
    h.wait(["A", "B"], [], WAIT)
    assert rest.sent == ["B"]


def test_a_fetch_that_is_over_at_once_sends_the_next_ones():
    """Its end is then handled in the asking thread itself, while others still wait."""
    h, rest, seen = make(workers=1)
    h._pool = Immediate()
    seen |= {"A", "B", "C"}
    h.ask(["A", "B", "C"])
    assert rest.sent == ["A", "B", "C"] and h.failed == {}


class Immediate:
    """A pool whose work is done when `submit` returns."""

    def submit(self, fn, *args):
        done = Future()
        done.set_result(fn(*args))
        return done


def test_the_missed_part_is_fetched_from_its_starts_and_a_whole_day_replaces_the_ask():
    h, rest, seen = make()
    h.ask_part("A", {"trades": 3, "quotes": 4})
    h.ask_part("B", {"trades": 5, "quotes": 6})
    h.ask(["B"])
    seen |= {"A", "B"}
    h.step()
    h.wait(["A", "B"], [], WAIT)
    assert sorted(rest.sent) == ["A", "B"] and rest.parts == [{"trades": 3, "quotes": 4}]
    assert not any(h.unread(s, h.ended(), 7) for s in "AB")


def test_a_fetch_with_an_incomplete_window_failed_until_a_later_one_is_whole():
    h, rest, seen = make()
    seen |= {"A", "B"}
    rest.short = "backfill_no_progress"
    h.ask(["A"])
    h.ask_part("B", {"trades": 3, "quotes": 4})
    h.wait(["A", "B"], [], WAIT)
    assert h.failed == dict.fromkeys("AB", "backfill_no_progress") and not h.ended()
    assert not any(h.unread(s, h.ended(), 7) for s in "AB")  # asked for again, not waited for
    rest.short = None
    h.ask(["A", "B"])
    h.wait(["A", "B"], [], WAIT)
    assert not h.failed and set(h.ended()) == {"A", "B"}
