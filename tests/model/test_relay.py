"""The stream carried from the bot to the model's process (tickr.model.relay): what crosses, in
what order, and what happens to each side when the other is slow, gone or wrong."""

from __future__ import annotations

import dataclasses
import json
import threading
import time

import pytest
from test_shared_stream import (
    AUTH,
    CFG0,
    DAY,
    Server,
    bar,
    make,  # noqa: F401 - the stream fixture
    quote,
    trade,
    until,
)

from tickr.model import relay, ticks
from tickr.model.errors import ModelRefused
from tickr.model.massive import DayBars
from tickr.model.relay import FrameRelay, RelayedStream

FAST = dataclasses.replace(CFG0, model=dataclasses.replace(
    CFG0.model, relay_mark_seconds=type(CFG0.model.relay_mark_seconds)("0.001")))


class Sink:
    """The bot's sink: what its lanes were handed."""

    def __init__(self):
        self.rows, self.live, self.gone = [], [], []

    def add(self, kind, rows, recv_ns, source):
        self.rows += [(kind, r["ticker"]) for r in rows]
        return len(rows)

    def subscribe(self, keys, at_ns):
        self.live += keys

    def down(self, keys, down_ns, cause, mono_ns):
        self.gone += [(k, cause) for k in keys]

    def up(self, up_ns, mono_ns, keys=None):
        pass


def model_side(ask=lambda symbols: None):
    store = ticks.TickStore(DAY)
    return RelayedStream(DayBars(DAY), store, ask), store


def pair(stream, cfg=FAST):
    """A relay whose pipe is a list applied at once on the other side."""
    sent = []
    other, store = model_side(lambda symbols: link.follow(symbols))

    def send(item):
        sent.append(item)
        other.handle(item)

    link = FrameRelay(cfg, stream, send)
    return link, other, store, sent


def bot_stream(make, servers):  # noqa: F811
    """A stream as the bot runs it: the latest book of its symbols, trades only where asked."""
    stream, stop, bars, _, made = make(servers)
    sink = Sink()
    stream.ticks = sink
    stream.trades = set()
    return stream, stop, bars, sink, made


def run(stream, stop, *servers):
    """Run the stream; a failed check inside a server's hook ends it and fails the test (the
    stream itself would take it for a dropped connection and connect again)."""
    wrong = []

    def guarded(hook):
        def call():
            try:
                hook()
            except BaseException as exc:
                wrong.append(exc)
                stop.set()
        return call

    for server in servers:
        server.idle = Hooks(guarded, server.idle)
    stream.run(stop)
    if wrong:
        raise wrong[0]


class Hooks(list):
    def __init__(self, guarded, hooks):
        super().__init__(map(guarded, hooks))
        self.guarded = guarded

    def insert(self, i, hook):
        super().insert(i, self.guarded(hook))


def handed(link, sent):
    """Wait until a mark that says everything so far was sent has crossed."""
    n = len(sent)
    until(lambda: any(m[0] == relay.MARK for m in sent[n + 1:]) or link.failed)


def events(symbol):
    return [{**trade(), "sym": symbol}, {**quote(), "sym": symbol}]


def test_the_model_reads_every_event_and_the_bot_only_its_own(make):  # noqa: F811
    """AAPL is the bot's (quotes only), MSFT the model's alone, and the model follows both: one
    subscription a parameter, the bot's lanes get AAPL's quotes and no more."""
    server = Server([[AUTH]])
    stream, stop, bars, sink, _ = bot_stream(make, [server])
    stream.add("AAPL")
    link, other, store, sent = pair(stream)

    def model_asks():
        assert other.add("AAPL") and other.add("MSFT") and not other.add("MSFT")

    def deliver():
        server.incoming.append(json.dumps([bar(), *events("AAPL"), *events("MSFT")]))

    server.idle = [model_asks, deliver, lambda: handed(link, sent)]
    link.start()
    run(stream, stop, server)
    link.stop(5)
    assert [m["params"] for m in server.sent[1:] if m["action"] == "subscribe"] == [
        "AM.*,Q.AAPL", "T.AAPL", "T.MSFT,Q.MSFT"]
    assert sink.rows == [("quotes", "AAPL")] and sink.live == ["AAPL"]
    assert len(bars.rows) == 1 and len(other.bars.rows) == 1
    assert {k: sorted(s for s, _ in v) for k, v in store.versions.items()} == {
        "trades": ["AAPL", "MSFT"], "quotes": ["AAPL", "MSFT"]}
    # the receipt the bot stamped, not the time the other side read it
    frame = next(m for m in sent if m[0] == relay.FRAME and '"T"' in m[1])
    assert all(v[-1][-2] == frame[2] for v in store.versions["trades"].values())
    assert set(store.subscribed) == {"AAPL", "MSFT"}
    assert other.failed is None and link.failed is None


def test_a_parameter_leaves_only_when_neither_side_wants_it(make):  # noqa: F811
    server = Server([[AUTH]])
    stream, stop, _, sink, _ = bot_stream(make, [server])
    stream.add("AAPL")
    link, other, _, sent = pair(stream)

    def changes():
        other.add("AAPL")
        server.idle.insert(0, after)

    def after():
        n = len(server.sent)
        stream.set_trades({"AAPL"})  # the model has them already: nothing to send
        stream.set_trades(set())
        stream.remove("AAPL")
        assert sink.gone == [("AAPL", "unfollowed")]
        stream.add("AAPL")  # live at once: its quotes never stopped
        assert sink.live == ["AAPL", "AAPL"] and len(server.sent) == n
        stream.remove("AAPL")
        assert len(server.sent) == n
        link.stop(5)
        assert server.sent[n:] == [{"action": "unsubscribe", "params": "T.AAPL,Q.AAPL"}]

    server.idle = [changes]
    link.start()
    run(stream, stop, server)
    assert stream.tap is None and not stream.tapped


def test_a_drop_is_a_gap_on_both_sides_until_acknowledged_again(make):  # noqa: F811
    first, second = Server([[AUTH]], drop=True), Server([[AUTH]])
    stream, stop, _, _, _ = bot_stream(make, [first, second])
    link, other, store, sent = pair(stream)
    seen = {}

    first.idle = [lambda: other.add("MSFT"), lambda: handed(link, sent)]

    def in_second():
        handed(link, sent)
        seen["gap"] = store.gaps["MSFT"]
        seen["mark"] = other.mark_ns

    second.idle = [in_second]
    link.start()
    run(stream, stop, first, second)
    link.stop(5)
    [(_, down, _, cause)] = [m for m in sent if m[0] == relay.DROPPED]
    [gap] = seen["gap"]
    assert gap.down_ns == down and gap.cause == cause == "ConnectionError"
    acks = [m[2] for m in sent if m[0] == relay.ACKED and m[1] in ("T.MSFT", "Q.MSFT")]
    assert gap.up_ns == acks[-1] and len(acks) == 4  # both parameters, on both connections
    bars = [m[2] for m in sent if m[0] == relay.ACKED and m[1] == "AM.*"]
    assert other.bars_live_since(down - 1) == bars[0] and other.bars_live_since(down) is None
    assert other.bars_live_since(seen["mark"]) == bars[1]
    assert other.bars_refusal(seen["mark"]) == "bars_gap"
    assert other.bars_refusal(other.mark_ns + 1) == "stream_backlog"


def test_a_slow_model_is_cut_off_and_the_bot_reads_on(make):  # noqa: F811
    """The pipe blocks: the queue passes its bound, the relay forgets it and detaches; the bot's
    lanes got every event meanwhile."""
    raw = json.dumps([{**quote(), "q": i} for i in range(5)])
    cfg = dataclasses.replace(FAST, model=dataclasses.replace(
        FAST.model, relay_max_waiting_bytes=2 * len(raw)))
    server = Server([[AUTH]])
    stream, stop, _, sink, _ = bot_stream(make, [server])
    stream.add("AAPL")
    held = threading.Event()
    link = FrameRelay(cfg, stream, lambda item: held.wait(10))

    def flood():
        server.incoming += [raw] * 6
        server.idle.insert(0, lambda: until(lambda: link.failed))

    server.idle = [flood]
    link.start()
    run(stream, stop, server)
    assert link.failed == relay.FEED_BEHIND and not link._items
    assert link.max_waiting <= 3 * len(raw)
    assert len(sink.rows) == 30
    until(lambda: stream.tap is None)  # while the send is still blocked
    assert not held.is_set() and link._thread.is_alive()
    held.set()


def test_a_broken_pipe_fails_the_relay_and_detaches_it(make):  # noqa: F811
    server = Server([[AUTH]])
    stream, stop, _, _, _ = bot_stream(make, [server])

    def broken(item):
        raise BrokenPipeError

    link = FrameRelay(FAST, stream, broken)
    server.idle = [lambda: until(lambda: link.failed and stream.tap is None)]
    link.start()
    run(stream, stop, server)
    assert link.failed == relay.PIPE_CLOSED and stream.connected() is False


class BlockedPipe:
    """A pipe whose other side reads nothing until `held` is set; `entered`: a send waits in it."""

    def __init__(self):
        self.entered, self.held = threading.Event(), threading.Event()

    def __call__(self, item):
        self.entered.set()
        self.held.wait(10)


def test_a_stop_detaches_while_the_send_is_blocked(make):  # noqa: F811
    stream, *_ = bot_stream(make, [])
    pipe = BlockedPipe()
    link = FrameRelay(FAST, stream, pipe)
    link.start()
    until(pipe.entered.is_set)
    link.stop(0)
    assert stream.tap is None and link._thread.is_alive()
    pipe.held.set()


def test_a_message_that_cannot_be_sent_fails_the_relay(make):  # noqa: F811
    stream, *_ = bot_stream(make, [])

    def unpicklable(item):
        raise TypeError("cannot pickle")

    link = FrameRelay(FAST, stream, unpicklable)
    link.start()
    until(lambda: link.failed and stream.tap is None)
    assert link.failed == relay.SEND_FAILED
    link.tell(("held", []))
    assert not link._items


def test_a_mark_never_passes_a_frame_that_is_stamped_and_not_queued(make):  # noqa: F811
    server = Server([[AUTH]])
    stream, stop, _, _, _ = bot_stream(make, [server])
    link, other, _, sent = pair(stream)
    put = stream.router.put
    slow = json.dumps([{**bar(), "sym": "SLOW"}])

    def held(item, recv_ns, recv_mono):
        if item[1] == slow:
            time.sleep(50 * float(FAST.model.relay_mark_seconds))  # many marks are due
        put(item, recv_ns, recv_mono)

    stream.router.put = held
    server.idle = [lambda: handed(link, sent), lambda: server.incoming.append(slow),
                   lambda: handed(link, sent)]
    link.start()
    run(stream, stop, server)
    link.stop(5)
    at = next(i for i, m in enumerate(sent) if m[0] == relay.FRAME and m[1] == slow)
    marks = [m[1] for m in sent[:at] if m[0] == relay.MARK]
    assert marks and max(marks) < sent[at][2]


def test_a_symbol_the_bot_left_before_the_model_came_is_live_only_from_then(make):  # noqa: F811
    """The bot followed AAPL with its trades and left; what was missed until the model asks for it
    is no part of what the model holds as delivered."""
    server = Server([[AUTH]])
    stream, stop, _, _, _ = bot_stream(make, [server])
    stream.add("AAPL")
    stream.set_trades({"AAPL"})
    link, other, store, sent = pair(stream)

    def leave():
        assert not store.subscribed and not other._live
        stream.remove("AAPL")
        stream.add("AAPL")
        other.add("AAPL")

    server.idle = [lambda: handed(link, sent), leave, lambda: handed(link, sent)]
    link.start()
    run(stream, stop, server)
    link.stop(5)
    acks = {m[1]: m[2] for m in sent if m[0] == relay.ACKED}
    assert len([m for m in sent if m[0] == relay.ACKED]) == 3  # the bars, and AAPL's two once
    assert store.subscribed == {"AAPL": max(acks["T.AAPL"], acks["Q.AAPL"])}


def test_a_stream_that_ends_for_the_run_fails_the_relay_and_marks_nothing_more(make):  # noqa: F811
    server = Server([[AUTH]])
    stream, stop, _, _, _ = bot_stream(make, [server])
    link, other, _, sent = pair(stream)

    def unreadable():
        handed(link, sent)
        assert other.bars_refusal(other.mark_ns) is None
        server.incoming.append("not json")

    server.idle = [unreadable, lambda: until(lambda: stream.router.failed)]
    link.start()
    with pytest.raises(ModelRefused, match="stream_message_unreadable"):
        run(stream, stop, server)
    assert link.failed == "stream_message_unreadable" and stream.routed_until() is None
    until(lambda: stream.tap is None)
    link._thread.join(5)
    assert not link._thread.is_alive()
    # what the bot received after its last good frame is never called complete
    assert other.bars_refusal(stream.clock()) == "stream_backlog"


def test_a_tap_is_refused_beside_the_whole_market(make):  # noqa: F811
    stream, _, _, _, made = make([], cfg=dataclasses.replace(CFG0, massive=dataclasses.replace(
        CFG0.massive, tick_subscription="market")))
    link, *_ = pair(stream)
    link.start()
    with pytest.raises(ModelRefused, match="tick_subscription"):
        link.follow(["AAPL"])
    assert not stream.tapped and not stream.requests and not made
    link.stop(5)


def test_a_tap_attached_to_a_running_stream_is_told_what_is_already_live(make):  # noqa: F811
    server = Server([[AUTH]])
    stream, stop, _, _, _ = bot_stream(make, [server])
    stream.add("AAPL")
    stream.set_trades({"AAPL"})
    link, other, store, sent = pair(stream)

    def attach():
        n = len(server.sent)
        link.start()
        other.add("AAPL")
        handed(link, sent)
        assert len(server.sent) == n  # nothing new to ask Massive for
        assert other.bars_live_since(other.mark_ns) is not None
        assert set(store.subscribed) == {"AAPL"}

    server.idle = [attach]
    run(stream, stop, server)
    link.stop(5)
    assert len([m for m in sent if m[0] == relay.ACKED]) == 3


@pytest.mark.parametrize(("message", "cause"), [
    (("frame", "not json", 1), "stream_consumer_failed"),
    (("frame", '[{"ev": "AM", "sym": "A"}]', 1), "stream_message_unreadable"),
    (("other",), "relay_message_unknown")])
def test_what_cannot_be_read_ends_the_model_s_side(message, cause):
    other, _ = model_side()
    other.handle(("acked", "AM.*", 1, 1))
    other.handle(("mark", 5))
    assert other.bars_live_since(5) == 1
    other.handle(message)
    assert other.failed.cause == cause
    assert other.bars_refusal(5) == "stream_consumer_failed"
    other.handle(("mark", 9))
    assert other.mark_ns == 5
    start = time.monotonic()
    assert not other.wait_mark(9, 60) and time.monotonic() - start < 5  # it does not wait


def test_rows_before_the_acknowledgment_are_left_to_the_backfill():
    other, store = model_side()
    other.handle(("acked", "Q.MSFT", 1, 1))
    other.handle(("frame", json.dumps(events("MSFT")), 2))
    assert not store.versions["quotes"] and not store.subscribed
    other.handle(("acked", "T.MSFT", 3, 3))
    other.handle(("frame", json.dumps(events("MSFT")), 4))
    assert len(store.versions["quotes"]) == len(store.versions["trades"]) == 1
    assert store.subscribed == {"MSFT": 3}


def test_a_late_detach_leaves_the_next_tap_alone(make):  # noqa: F811
    """A stopped relay whose send was still blocked ends after its successor was attached."""
    stream, *_ = bot_stream(make, [])
    pipe = BlockedPipe()
    old = FrameRelay(FAST, stream, pipe)
    old.start()
    until(pipe.entered.is_set)
    old.stop(0)
    new, _, _, sent = pair(stream)
    new.start()
    pipe.held.set()
    old._thread.join(5)
    assert not old._thread.is_alive() and stream.tap is new
    new.tell(("other", 1))
    until(lambda: ("other", 1) in sent)
    new.stop(5)
    until(lambda: stream.tap is None)
