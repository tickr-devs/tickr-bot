"""Live features end to end: a synthetic day through a stand-in Massive stream (trades and quotes
over the real TickStream, minute bars as AM messages into DayBars) and a stand-in REST backfill
into LiveFeatures, compared with the training's own whole-day run on the same events (the
converter's `local` mode, `wm2_l1f.day2` on the bar files, `l1feat.assemble`), as in the #818
parity harness; then every refusal. No network, no credentials."""

from __future__ import annotations

import dataclasses
import json
import queue
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace

import model_bars as bars_maker
import model_inputs as inputs
import model_shared
import model_ticks as tick_maker
import pandas as pd
import pytest
import test_parity as tp

from tickr import config
from tickr.model import features, live, massive, parity, relay, serve
from tickr.model import ticks as feed
from tickr.model.errors import ModelRefused
from tickr.model.features import full, ticks
from tickr.model.histories import Histories
from tickr.runtime.massive_bars import StreamBars

ROOT = Path(__file__).resolve().parents[2]
CFG = config.load(ROOT / "config" / "bot.toml")
DAY = tp.DAY
MS = 10**6
# The live parity minutes are checked on three days, each warmed up once: 09:44 and 09:45 in
# test_a_close_uses_only_what_had_arrived_by_its_cutoff, 12:00 (QUIET's stale quote) in
# test_the_marker_stays_inside_the_weighting, 15:30 here; pre-market (04:30) only by the replay
# (test_parity, test_parity_fast), for time: its cohort needs 21 closes
MINUTES = ["15:30"]
LATER_RECORDS = (10, 11, 12)  # correction codes the stream is not documented to send
# Every cohort symbol has ticks here: a symbol enters the conversion only once its snapshot
# proves a stream row of each kind after its subscription (TickSnapshot.refusal), so the day is
# denser than test_parity's (events per symbol-day).
TRADES, QUOTES = 1500, 2500


def _names(frame):
    """day_events' names as the bar tickers (S0000 -> T000 ...), its last symbol NO_BARS."""
    n = len(bars_maker.TICKERS) - 2
    names = {f"S{i:04d}": f"T{i:03d}" for i in range(n)}
    names[f"S{n:04d}"] = tp.NO_BARS
    return frame.assign(ticker=frame.ticker.map(lambda t: names.get(t, t)))


def with_model(**changes) -> config.Config:
    return dataclasses.replace(CFG, model=dataclasses.replace(CFG.model, **changes))


@pytest.fixture(autouse=True)
def one_thread_and_a_key(monkeypatch):
    monkeypatch.setenv("TICK_THREADS", "1")
    monkeypatch.setenv(CFG.massive.api_key_variable, "api-canary-2")


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    """The parity day of test_parity with events a live reader can hold exactly: stamps on the
    millisecond (the stream's unit) and no later cancel / error / correction records."""
    w = model_shared.once(tmp_path_factory, "live-world", _world)
    return SimpleNamespace(**vars(w), context=full.live_context(inputs.market_day(DAY)))


def _world(root):
    labels = inputs.research().labels
    cal = labels.calendar()
    i = cal.index(DAY)
    folder = root / "bars"
    folder.mkdir()
    closes: dict[str, float] = {}
    for k, d in enumerate(cal[i - labels.HIST:i + 1]):
        bars_maker.day_bars(d, k, closes, d == DAY).to_csv(  # level 1: same text, faster setup
            folder / f"{d}.csv.gz", index=False, compression={"method": "gzip", "compresslevel": 1})
    trades, quotes = tick_maker.day_events(DAY, len(bars_maker.TICKERS) + 1, TRADES, QUOTES)
    trades, quotes = _names(trades), _names(quotes)
    quiet = ((quotes.ticker == tp.QUIET)
             & (quotes.sip_timestamp >= tick_maker.stamp(DAY, "11:55:00"))
             & (quotes.sip_timestamp < tick_maker.stamp(DAY, "12:01:00")))
    quotes = quotes[~quiet]
    trades = trades[~trades.correction.isin(LATER_RECORDS)]
    trades, quotes = (f.assign(sip_timestamp=f.sip_timestamp // MS * MS).reset_index(drop=True)
                      for f in (trades, quotes))
    tf, qf = root / "trades.csv.gz", root / "quotes.csv.gz"
    ticks.write_flat_file(trades, tf, tick_maker.TRADE_FILE_COLUMNS)
    ticks.write_flat_file(quotes, qf, tick_maker.QUOTE_FILE_COLUMNS)
    whole = root / "tk-whole.parquet"
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("TICK_THREADS", "1")
        subprocess.run([sys.executable, str(ticks.PINNED_DIR / ticks.CONVERTER_FILE), "local",
                        str(tf), str(qf), str(whole)], check=True, capture_output=True)
    source = root / "source"
    source.mkdir()
    given = parity.ReplayInputs(
        bars=folder, types=None, trades=tf, quotes=qf,
        reference=inputs.reference(source / "reference", DAY, tp.SYMBOLS, tp.NEWS_MINUTES),
        benzinga=inputs.benzinga(source / "benzinga", DAY, tp.SYMBOLS, tp.NEWS_MINUTES,
                                 "2023-01-02"),
        fl_facts=inputs.fl_facts(source / "fl-facts.csv", DAY, tp.SYMBOLS), table=root / "x")
    table = parity.reference_table(tp._training_table(root, given, whole), DAY)
    # the prepared folders as the capture holds them: every record with its receipt, a news
    # record of the day received one second after it was published
    (root / "prepared").mkdir()
    inputs.capture(full.FullInputs(whole, given.reference, given.benzinga, given.fl_facts), DAY,
                   root / "prepared" / DAY, late=inputs.published_receipts(DAY))
    need = parity.day_files(DAY, folder)
    frames = [(d, massive.read_day_file((folder / f"{d}.csv.gz").read_bytes(), d)) for d in need]
    state = features.history(frames[:-1], parity._splits(given.reference), DAY, None)
    return SimpleNamespace(trades=trades, quotes=quotes, whole=whole, table=table, state=state,
                           bars=frames[-1][1], prepared=root / "prepared")


PREPARED = inputs.CAPTURED


def _minute(hm):
    return parity.table_minutes([hm])[0]


def _label(m):
    """Table minute `m` (from 04:00) as HH:MM New York."""
    t = m + features.DAY_START_MINUTE
    return f"{t // 60:02d}:{t % 60:02d}"


# --- stand-ins ----------------------------------------------------------------------------


class QueueSocket:
    """The stream's socket: the test puts a batch and waits until the stream has read it (the
    next recv marks the previous batch done)."""

    def __init__(self):
        self.q: queue.Queue = queue.Queue()
        self.sent: list = []
        self._open = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def send(self, text):
        self.sent.append(json.loads(text))

    def recv(self, timeout):
        if self._open:
            self.q.task_done()
            self._open = False
        try:
            item = self.q.get(timeout=timeout)
        except queue.Empty:
            raise TimeoutError from None
        self._open = True
        return item

    def push(self, batch):
        self.q.put(json.dumps(batch))
        self.q.join()


class Response:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.body


def _codes(text):
    return [int(c) for c in str(text).split(",")] if isinstance(text, str) and text else None


def _value(v):
    if v is None or v is pd.NA or (isinstance(v, float) and v != v):
        return None
    return v.item() if hasattr(v, "item") else v


class Rest:
    """/v3/trades/{t} and /v3/quotes/{t} served from the day's events (flat-file names), one page;
    a symbol in `fail` answers 500 once."""

    def __init__(self, w, fail=()):
        self.w, self.fail, self.requests = w, set(fail), []

    def __call__(self, request, timeout):
        self.requests.append(request.full_url)
        parts = urllib.parse.urlsplit(request.full_url)
        kind, sym = parts.path.split("/")[2:4]
        if sym in self.fail:
            self.fail.discard(sym)
            raise urllib.error.HTTPError(request.full_url, 500, "x", {}, None)
        q = urllib.parse.parse_qs(parts.query)
        lo, hi = int(q["timestamp.gte"][0]), int(q["timestamp.lt"][0])
        f = self.w.trades if kind == "trades" else self.w.quotes
        f = f[(f.ticker == sym) & (f.sip_timestamp >= lo) & (f.sip_timestamp < hi)]
        cols = [c for c in feed.columns(kind)[1:-2]]
        results = []
        for r in f.to_dict("records"):
            row = {c: _value(r[c]) for c in cols}
            for c in feed.CODE_COLUMNS:
                if c in row:
                    row[c] = _codes(row[c])
            results.append({k: v for k, v in row.items() if v is not None})
        return Response(json.dumps({"status": "OK", "results": results}).encode())


def _message(kind, r):
    if kind == "trades":
        m = {"ev": "T", "sym": r["ticker"], "x": int(r["exchange"]), "p": r["price"],
             "s": int(r["size"]), "t": int(r["sip_timestamp"]) // MS,
             "q": int(r["sequence_number"]), "c": _codes(r["conditions"]),
             "trfi": _value(r["trf_id"]), "pt": int(r["participant_timestamp"]) // MS}
    else:
        m = {"ev": "Q", "sym": r["ticker"], "ap": r["ask_price"], "as": r["ask_size"],
             "t": int(r["sip_timestamp"]) // MS, "q": int(r["sequence_number"]),
             "c": (_codes(r["conditions"]) or [None])[0], "i": _codes(r["indicators"])}
        if r["bid_price"] or r["bid_size"]:  # an empty side is absent on the stream
            m.update(bp=r["bid_price"], bs=r["bid_size"])
    return {k: v for k, v in m.items() if v is not None}


class _Days:
    """The bot's calendar for the test's archive day (the shipped calendar starts later)."""

    def day(self, d):
        return inputs.market_day(d.isoformat())


class _BarStream:
    """The shared stream's word on its bars (`live.BarStream`): live since `since`, no refusal."""

    def __init__(self, since):
        self.since, self.cause = since, None

    def bars_refusal(self, cutoff_ns):
        return self.cause

    def bars_live_since(self, cutoff_ns):
        return self.since


class Harness:
    """One live day: the stream thread, the stores, the backfill and LiveFeatures, with a wall
    clock the test moves to just after each minute's end."""

    def __init__(self, w, tmp, cfg=CFG, fail=(), inputs_root=None, tape=False,
                 ticks_only=False):
        self.w = w
        self.now = feed.day_bounds_ns(DAY)[0]
        clock = lambda: self.now  # noqa: E731
        # tape: the bot's own bar tape behind a stream whose bars are live since before 04:00
        self.bar_stream = _BarStream(self.now)
        self.feed = (StreamBars(cfg, _Days(), lambda _s: True, reference=object(), clock=clock)
                     if tape else massive.DayBars(DAY))  # what the stream's bars are added to
        self.bars = live.StreamTape(self.feed, self.bar_stream) if tape else self.feed
        self.store = feed.TickStore(DAY)
        self.sock = QueueSocket()
        self.stream = feed.TickStream(cfg, self.store, lambda url, max_size: self.sock, clock)
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.stream.session, args=(self.stop,),
                                       daemon=True)
        self.thread.start()
        self.sock.push([{"ev": "status", "status": "auth_success"}])
        self.rest = Rest(w, fail)
        back = feed.TickBackfill(cfg, self.store, self.rest, clock=clock)
        self.live = live.LiveFeatures(cfg, w.context, w.state, None, self.bars, self.store,
                                      self.stream, back,
                                      None if ticks_only else
                                      live.FolderInputs(inputs_root or w.prepared, PREPARED),
                                      tmp / "ticks", clock)
        self.fed = self.now

    def feed_to(self, minute):
        """Bars and stream events up to the end of `minute`, as the server would send them:
        events of a subscribed symbol stamped after its subscription."""
        end = self.live._end(minute)
        b = self.w.bars
        for r in b[(b.window_start >= self.fed) & (b.window_start < end)].to_dict("records"):
            self.feed.add({"ev": "AM", "sym": r["ticker"], "v": r["volume"], "o": r["open"],
                           "c": r["close"], "h": r["high"], "l": r["low"],
                           "s": r["window_start"] // MS}, self.now)
        batch = []
        for kind, f in (("trades", self.w.trades), ("quotes", self.w.quotes)):
            f = f[(f.sip_timestamp >= self.fed) & (f.sip_timestamp < end)]
            for r in f.to_dict("records"):
                info = self.live.symbols.get(r["ticker"])
                if r["ticker"] in self.stream.symbols and r["sip_timestamp"] >= info.since:
                    batch.append(_message(kind, r))
        self.fed = end
        self.now = end + MS  # received just after the minute's end, before its close
        if batch and self.thread.is_alive():  # a closed connection receives nothing
            self.sock.push(batch)

    def close(self, minute, wanted=(), held=()):
        self.feed_to(minute)
        return self.live.close(minute, wanted, held)

    def warm(self, first, last):
        """Close every minute from `first` to `last` (HH:MM): a cohort symbol is subscribed at
        the first close it has a row, backfilled at the next, and enters at the one after."""
        return [self.close(m) for m in range(_minute(first), _minute(last) + 1)]

    def entered(self):
        return {s for s, i in self.live.symbols.items() if i.entered is not None}

    def shut(self):
        if not self.thread.is_alive():
            return
        self.stop.set()
        self.sock.q.put("[]")
        self.thread.join()


@pytest.fixture
def harness(world, tmp_path):
    made = []

    def make(**kw):
        h = Harness(world, tmp_path / f"h{len(made)}", **kw)
        made.append(h)
        return h

    yield make
    for h in made:
        h.shut()


# --- parity -------------------------------------------------------------------------------


# each parity minute closes after the closes that let its cohort enter (Harness.warm): on this
# day the cohort's symbols join until 09:43 and 11:50 when the closes start at 09:35 and 11:40.
# Each start here is the latest measured on this day with no refused row in the checked minutes
# (15:30: 15:22, not 15:23; 11:58 to 12:01: 11:48, not 11:49): each close runs the pinned
# converter, so a warm-up close costs most of a second
OPEN_WARM = ("09:35", "09:44")  # a fresh day's closes before a 09:45 with every symbol entered
NOON_START = "11:48"  # the first close of a fresh day whose cohort is all entered from 11:58
LATE_START = "15:22"  # the first close of a fresh day whose cohort is all entered at 15:30
WARM = {"15:30": LATE_START}


def _equals_training(world, got, m, ticks_only=False):
    """A close of table minute `m` (with `wanted=[tp.NO_BARS]`) gives the training's rows."""
    hm = _label(m)
    want = world.table[world.table.m == m]
    assert got.refused == {tp.NO_BARS: live.Refusal("not_in_cohort")}, hm
    if ticks_only:
        names = ["sym", *full.served_features()]
        assert len(want) > 0
        assert list(got.rows.columns) == ["sym", *full.scored_features()]
        pd.testing.assert_frame_equal(got.rows.sort_values("sym", ignore_index=True)[names],
                                      want.sort_values("sym", ignore_index=True)[names],
                                      check_exact=True)
        return
    r = parity.compare(got.rows, want, full.full_groups(), None)
    assert r["rows_compared"] == len(want) == len(got.rows) > 0, hm
    assert r["columns"] == {} and r["bar_groups_exact"], hm
    assert list(got.rows.columns) == ["sym", *full.full_features()]


@pytest.mark.parametrize(("tape", "ticks_only"), [(False, False), (True, False), (True, True)],
                         ids=["day_bars", "bar_tape", "bar_tape_ticks_only"])
def test_a_live_day_equals_the_training_run_with_the_marker(world, harness, tape, ticks_only):
    """15:30 on a day whose closes start at LATE_START; 09:44 and 09:45 are checked the same way
    in test_a_close_uses_only_what_had_arrived_by_its_cutoff, 12:00 in
    test_the_marker_stays_inside_the_weighting (one warm-up per day). The bars come from a
    DayBars or from the bot's bar tape: the same rows. The last case runs without the
    company, Benzinga and fl folders (the served groups alone, equal to the training's columns)."""
    h = harness(cfg=with_model(live_marker_quote=True), tape=tape, ticks_only=ticks_only)
    closed = []
    for hm in MINUTES:
        m = parity.table_minutes([hm])[0]
        if WARM[hm] != hm:
            h.warm(WARM[hm], _label(m - 1))
        closed.extend(range(_minute(WARM[hm]), m + 1))
        _equals_training(world, h.close(m, wanted=[tp.NO_BARS]), m, ticks_only=ticks_only)
    # the parts are the training's whole-day tick file up to the last close, row for row, each
    # with the receipt of the close that wrote it (the instant that close took the clock)
    import duckdb

    con = duckdb.connect()
    parts = con.execute(f"SELECT * FROM read_parquet('{h.live.tick_file}') ORDER BY sym, m").df()
    whole = con.execute(f"SELECT * FROM read_parquet('{world.whole}') ORDER BY sym, m").df()
    con.close()
    last = parity.table_minutes([MINUTES[-1]])[0] + features.DAY_START_MINUTE
    whole = whole[whole.sym.isin(h.entered()) & (whole.m <= last)]
    closes = {h.live._end(m) + MS for m in closed}
    assert set(parts.pop(full.RECEIPT_COLUMN)) <= closes  # a close with no tick row: no part row
    pd.testing.assert_frame_equal(parts, whole.reset_index(drop=True), check_exact=True)
    assert tp.NO_BARS not in h.stream.symbols
    # every backfill is a symbol's day from New York midnight (TickBackfill.initial), of an
    # entered symbol, and sent only by a close whose snapshot lacked it
    start = f"timestamp.gte={feed.day_bounds_ns(DAY)[0]}"
    assert all(start in u for u in h.rest.requests)
    asked = {urllib.parse.urlsplit(u).path.split("/")[3] for u in h.rest.requests}
    assert asked == h.entered() == set(h.live.symbols)


# the converter's columns whose value weighs a quote by how long it stood (v11's `d`)
WEIGHTED = ("qspr", "qbs", "qas", "qimb", "qbad", "qbd", "qad")


def _parts(h):
    import duckdb

    con = duckdb.connect()
    try:
        return con.execute(f"SELECT * FROM read_parquet('{h.live.tick_file}') "
                           "ORDER BY sym, m").df()
    finally:
        con.close()


def test_the_marker_stays_inside_the_weighting(world, harness, monkeypatch):
    """The marker is added only for a symbol with a real quote among the
    events a close converts (on a one-minute close: in that minute), at the start of the next
    minute, and stays out of the raw capture, the carry, every count and the next minute.
    Without it (the default, off with the model) only the tick groups differ from training."""
    assert CFG.model.live_marker_quote is False
    plain, mark = harness(), harness(cfg=with_model(live_marker_quote=True))
    made = []
    real = ticks.marker_quotes

    def spy(quotes, at_ns):
        made.append((set(quotes.ticker), at_ns))
        return real(quotes, at_ns)

    monkeypatch.setattr(ticks, "marker_quotes", spy)
    q = world.quotes
    served = {}
    for m in range(_minute(NOON_START), _minute("12:01") + 1):
        hm = _label(m)
        before = mark.entered()
        got = {"plain": plain.close(m), "marker": mark.close(m)}
        entering = mark.entered() - before
        assert plain.entered() == mark.entered(), hm
        start, end = mark.live._end(m - 1), mark.live._end(m)
        if made:
            symbols, at = made.pop()
            assert not made and at == end, hm  # once per close, at the start of the next minute
        else:  # no quote among the converted events: no marker
            symbols = set()
        quoted = set(q[q.ticker.isin(before) & (q.sip_timestamp >= start)
                       & (q.sip_timestamp < end)].ticker)
        # an entered symbol: a real quote in the minute; an entering one (its day so far is
        # converted at this close): a real quote today
        assert symbols == quoted | (entering & set(q[q.sip_timestamp < end].ticker)), hm
        assert symbols - entering == quoted, hm
        # raw capture and carry: identical with and without the marker
        assert plain.store.versions == mark.store.versions, hm
        if mark.live.carry is not None:
            for a, b in zip(plain.live.carry, mark.live.carry, strict=True):
                pd.testing.assert_frame_equal(a, b, check_exact=True)
            assert not (mark.live.carry[1].sip_timestamp >= end).any(), hm
        if hm < "11:58":
            continue  # the cohort enters (Harness.warm)
        assert not got["plain"].refused and not got["marker"].refused, hm
        served[hm] = got
        if hm == "12:00":  # entered, no quote in the minute: no marker (11:54 keeps weight 0)
            assert tp.QUIET in before and tp.QUIET not in symbols
            r = parity.compare(got["plain"].rows, world.table[world.table.m == m],
                               full.full_groups(), None)
            assert r["bar_groups_exact"] and r["columns"] and tp.QUIET in r["symbols"]
            assert {c["group"] for c in r["columns"].values()} <= tp.TICK_GROUPS
            # with the marker: the training's rows, exactly
            want = world.table[world.table.m == m]
            r = parity.compare(got["marker"].rows, want, full.full_groups(), None)
            assert r["rows_compared"] == len(want) == len(got["marker"].rows) > 0
            assert r["columns"] == {} and r["bar_groups_exact"]
            assert list(got["marker"].rows.columns) == ["sym", *full.full_features()]
    # counts and the next minute: the stored parts differ only in the weighted columns, and
    # nothing after the last closed minute is stored
    a, b = _parts(plain), _parts(mark)
    last = _minute("12:01") + features.DAY_START_MINUTE
    assert a.m.max() == b.m.max() == last
    pd.testing.assert_frame_equal(a[["sym", "m"]], b[["sym", "m"]])
    same = [c for c in a.columns if c not in WEIGHTED]
    pd.testing.assert_frame_equal(a[same], b[same], check_exact=True)
    assert not a[list(WEIGHTED)].equals(b[list(WEIGHTED)])  # the marker did act
    for hm, got in served.items():
        x, y = got["plain"].rows, got["marker"].rows
        assert list(x.sym) == list(y.sym), hm
        counts = ["k_tn1", "k_tn5", "k_tn30", "k_qn1", "k_qn5", "k_qn30"]
        pd.testing.assert_frame_equal(x[counts], y[counts], check_exact=True)


# --- the cutoff -----------------------------------------------------------------------------


def _store_row(snap, kind, symbol, lo, hi):
    """One chosen version of `symbol` with SIP time in [lo, hi) as flat-file columns."""
    f = snap.frame(kind, symbol)
    r = f[(f.sip_timestamp >= lo) & (f.sip_timestamp < hi)].iloc[0].to_dict()
    return {c: r[c] for c in feed.columns(kind)[:-2]}


def test_a_close_uses_only_what_had_arrived_by_its_cutoff(world, harness, monkeypatch):
    """A close reads the store's snapshot as of its own instant. A stream row
    that arrives while the close runs and a later REST correction of a print it converted stay
    out of it, the snapshot it read never changes, and the next close refuses the symbols whose
    converted minute they would change (`tick_late`)."""
    h = harness(cfg=with_model(live_marker_quote=True))
    h.warm(OPEN_WARM[0], "09:43")
    for hm in ("09:44", "09:45"):  # the training's rows (test_a_live_day_equals_...)
        _equals_training(world, h.close(_minute(hm), wanted=[tp.NO_BARS]), _minute(hm))
    m = _minute("09:46")
    lo, hi = h.live._end(m - 1), h.live._end(m)
    h.feed_to(m)
    held = h.store.snapshot(h.now)  # what is in hand at the close's instant
    extra = {**_store_row(held, "trades", "T002", lo, hi), "sequence_number": 10**9}
    fixed = _store_row(held, "trades", "T003", lo, hi)
    fixed["price"] = fixed["price"] * 1.01
    real = h.bars.frame

    def during(*a, **k):  # the stream thread keeps adding after the close took the clock
        h.bars.frame = real
        h.now += MS
        h.sock.push([_message("trades", extra)])
        return real(*a, **k)

    monkeypatch.setattr(h.bars, "frame", during)
    got = h.live.close(m)
    snap = h.live.snapshot
    assert not got.refused and snap.cutoff_ns == hi + MS
    keys = {(r[0], r[TRADE_SEQ]) for r in snap.rows["trades"]}
    assert ("T002", 10**9) not in keys
    assert snap.rows == held.rows  # exactly what had arrived by the cutoff
    frozen = dict(snap.rows)
    h.store.add("trades", [fixed], h.now + MS, feed.REST)  # a REST correction, received later
    got = h.close(m + 1)
    assert dict(snap.rows) == frozen  # the earlier snapshot is immutable
    assert got.refused["T002"] == live.Refusal("tick_late", "trades")
    # the converted print is settled: its correction is an event of a converted minute
    assert got.refused["T003"] == live.Refusal("tick_late", "trades")
    assert h.live.snapshot.frame("trades", "T003").price.isin([fixed["price"]]).any()
    assert not snap.frame("trades", "T003").price.isin([fixed["price"]]).any()


TRADE_SEQ = feed.columns("trades").index("sequence_number")


# --- refusals -----------------------------------------------------------------------------


def test_tick_refusals_are_typed_sticky_and_refuse_the_rank_peers(world, harness):
    h = harness()
    # with the training folders a held symbol has no row of its own, and is refused as any other
    got = h.close(_minute(OPEN_WARM[0]), wanted=["ZZZZ"], held=["YYYY"])
    assert got.refused.pop("YYYY") == live.Refusal("not_in_cohort")
    cohort = set(got.refused) - {"ZZZZ"}
    assert got.refused.pop("ZZZZ") == live.Refusal("not_in_cohort") and got.rows.empty
    # subscribed after the cutoff: nothing proven at it
    assert set(got.refused.values()) == {live.Refusal("tick_not_subscribed")}
    # three symbols with a row (the training table's) at every minute this test closes
    minutes = [_minute(OPEN_WARM[0]) + k for k in (0, 1)] + [_minute(x) for x in (
        "09:45", "09:46", "09:47", "09:48")]
    a, b, c = sorted(set.intersection(
        cohort, *(set(world.table[world.table.m == x].sym) for x in minutes)))[:3]
    h.rest.fail = {a}  # its first backfill fails: sent once, never retried
    # a stream gap before the symbol enters: its backfill from midnight covers it
    h.store.down([c], h.now, "ConnectionError", 0)
    h.store.up(h.now + 1, 1)
    got = h.close(_minute(OPEN_WARM[0]) + 1)
    assert got.refused[a] == live.Refusal("backfill_missing", "http_status")
    assert got.refused[b] == live.Refusal("backfill_missing", "tick_no_initial_state")
    h.warm(_label(_minute(OPEN_WARM[0]) + 2), OPEN_WARM[1])
    got = h.close(_minute("09:45"))
    assert got.refused[a] == live.Refusal("backfill_missing", "http_status")  # sticky
    assert {b, c} <= h.entered() and a not in h.entered()
    assert all(got.refused[s] == live.Refusal("rank_peer_refused", a)
               for s in set(got.refused) - {a})
    # a gap after it entered refuses it for the rest of the day (here still open; a closed one
    # stays refused too: test_missing_inputs_receipts_stream_and_bar_gaps_refuse_every_row)
    h.store.down([b], h.now, "ConnectionError", 0)
    got = h.close(_minute("09:46"))
    assert got.refused[b] == live.Refusal("tick_gap", "ConnectionError")
    # an event that arrives after its minute was converted
    end = h.live._end(_minute("09:46"))
    h.close(_minute("09:47"))
    late = world.quotes[world.quotes.ticker == c].iloc[0].to_dict()
    late.update(sip_timestamp=end - 5 * MS, sequence_number=10**9)
    h.sock.push([_message("quotes", late)])
    got = h.close(_minute("09:48"))
    assert got.refused[c] == live.Refusal("tick_late", "quotes")
    assert got.refused[b] == live.Refusal("tick_gap", "ConnectionError")
    assert got.refused[a].cause == "backfill_missing"


def test_missing_inputs_receipts_stream_and_bar_gaps_refuse_every_row(world, harness, tmp_path):
    """A missing training-format input, prepared inputs without their receipts (`full`
    INPUTS), a tick stream that is down and a bar-stream gap each refuse every row of the
    minute. One day in that order (a bar gap refuses every later row first; the stream gap stays
    once the symbols entered), so the cohort warms up once."""
    bare = tmp_path / "bare" / DAY
    bare.mkdir(parents=True)
    for name in ("reference", "benzinga"):
        (bare / PREPARED[name]).symlink_to(world.prepared / DAY / PREPARED[name])
    h = harness(cfg=with_model(live_marker_quote=True), inputs_root=bare.parent)
    h.warm(*OPEN_WARM)
    got = h.close(_minute("09:45"))
    assert got.rows.empty and set(got.refused.values()) == {live.Refusal("input_missing",
                                                                         "fl_facts")}
    fl = bare / PREPARED["fl_facts"]
    head, *body = (world.prepared / DAY / PREPARED["fl_facts"]).read_text().splitlines()
    cut = head.rsplit(",", 1)[0]
    fl.write_text("\n".join([cut, *(x.rsplit(",", 1)[0] for x in body)]) + "\n")
    got = h.close(_minute("09:46"))
    assert got.rows.empty and got.refused
    assert set(got.refused.values()) == {live.Refusal("receipt_missing", "fl facts")}
    fl.unlink()
    fl.symlink_to(world.prepared / DAY / PREPARED["fl_facts"])
    assert not h.close(_minute("09:47")).refused  # the inputs are whole again
    # the stream: the connection ends, TickStream.run records the drop of every subscribed key
    h.shut()
    h.store.down(sorted(h.stream.symbols), h.now, "ConnectionError", 0)
    got = h.close(_minute("09:48"))
    assert got.rows.empty and got.refused
    assert set(got.refused.values()) == {live.Refusal("tick_gap", "ConnectionError")}
    h.store.up(h.now, 1)  # subscribed again: the gap is not filled, the refusal stays
    got = h.close(_minute("09:49"))
    assert set(got.refused.values()) == {live.Refusal("tick_gap", "ConnectionError")}
    h.bars.gap(1.0, 2.0, "ConnectionError")
    got = h.close(_minute("09:50"))
    assert got.rows.empty and {r.cause for r in got.refused.values()} == {"bar_gap"}


def test_the_wait_is_unmeasured_and_a_restart_or_a_repeat_refuses(world, harness, tmp_path):
    h = harness()
    with pytest.raises(ModelRefused) as exc:
        h.live.due(_minute("09:45"), 0)
    assert exc.value.cause == "feature_wait_unmeasured"
    h.close(_minute("04:30"))
    with pytest.raises(ModelRefused) as exc:
        h.live.close(_minute("04:30"))
    assert exc.value.cause == "minute_order"
    with pytest.raises(ModelRefused) as exc:
        live.LiveFeatures(CFG, world.context, world.state, None, h.bars, h.store, h.stream,
                          h.live.backfill, h.live.inputs, h.live.parts.parent)
    assert exc.value.cause == "live_ticks_exist"
    h.live.wait = config.live_wait_seconds(with_model(live_wait_after_minute_seconds="2.5")
                                           .model)
    end = h.live._end(_minute("09:45"))
    assert not h.live.due(_minute("09:45"), end + 2 * 10**9)
    assert h.live.due(_minute("09:45"), end + 25 * 10**8)


def test_a_converted_minute_leaves_the_store(world, harness):
    """After a close the store holds no event of an entered symbol before the minute's end and
    nothing at all of a symbol refused for the day; a repeated copy of a settled event is late."""
    h = harness()
    h.warm(OPEN_WARM[0], "09:43")
    m = _minute("09:44")
    assert not h.close(m, wanted=[tp.NO_BARS]).refused.get("T002")
    print_ = _store_row(h.live.snapshot, "trades", "T002", h.live._end(m - 1), h.live._end(m))
    assert h.entered()
    for kind in feed.KINDS:
        at = feed.columns(kind).index("sip_timestamp")
        assert not [k for k, v in h.store.versions[kind].items()
                    if k[0] in h.entered() and v[0][at] < h.live._end(m)]
    h.store.add("trades", [print_], h.now + MS, feed.STREAM)
    got = h.close(m + 1)
    assert got.refused["T002"] == live.Refusal("tick_late", "trades")
    assert not [k for kind in feed.KINDS for k in h.store.versions[kind] if k[0] == "T002"]


def test_a_converter_refusal_loses_the_day_and_says_so(world, harness, monkeypatch):
    h = harness()

    def refuse(*a, **k):
        raise ModelRefused("tick_converter_refused", "x")

    with monkeypatch.context() as mp, pytest.raises(ModelRefused):
        mp.setattr(ticks, "tick_rows", refuse)
        h.close(_minute("09:44"))
    with pytest.raises(ModelRefused) as exc:
        h.close(_minute("09:45"))
    assert exc.value.cause == "live_state_lost" and "tick_converter_refused" in exc.value.detail


def test_without_the_folders_a_refused_close_has_the_served_columns_and_no_row(world, harness):
    h = harness(ticks_only=True)
    got = h.close(_minute("09:44"))  # the first close: nothing has entered yet
    assert {r.cause for r in got.refused.values()} == {"tick_not_subscribed"}
    assert got.rows.empty and list(got.rows.columns) == ["sym", *full.scored_features()]


def test_without_the_folders_a_refusal_of_the_tick_tail_loses_the_day(world, harness,
                                                                      monkeypatch):
    h = harness(ticks_only=True)

    def refuse(*a, **k):
        raise ModelRefused("tick_rows_unexpected", "x")

    with monkeypatch.context() as mp, pytest.raises(ModelRefused):
        mp.setattr(h.live.tail, "add", refuse)
        h.close(_minute("09:44"))
    with pytest.raises(ModelRefused) as exc:
        h.close(_minute("09:45"))
    assert exc.value.cause == "live_state_lost" and "tick_rows_unexpected" in exc.value.detail


def test_a_minute_closed_before_its_end_refuses_and_changes_nothing(world, harness):
    """The close's instant is the minute's receipt cutoff: before the minute's mark it refuses
    (`cutoff_before_mark`) before anything is consumed; the same minute closes once it is over."""
    h = harness()
    m = _minute("09:45")
    h.feed_to(m)
    h.now = h.live._end(m) - MS
    with pytest.raises(ModelRefused) as exc:
        h.live.close(m)
    assert exc.value.cause == "cutoff_before_mark"
    assert h.live.closed == -1 and not h.live.symbols and h.live.lost is None
    assert h.store.counts["late"] == 0 and h.live.snapshot is None
    h.now = h.live._end(m) + MS
    got = h.live.close(m)
    assert h.live.closed == m and got.refused and h.live.symbols
    assert {r.cause for r in got.refused.values()} == {"tick_not_subscribed"}


def test_the_tape_refuses_every_row_while_its_stream_is_not_whole(world, harness):
    """On the bot's own bar tape the stream decides the hole: a stream refusal (a lane backlog,
    a dropped connection) and bars that went live only after the day began each refuse every row
    `bar_gap`; bars live since before 04:00 give rows."""
    h = harness(cfg=with_model(live_marker_quote=True), tape=True)
    h.warm(*OPEN_WARM)
    assert not h.close(_minute("09:45")).refused
    h.bar_stream.cause = "stream_not_acknowledged"
    got = h.close(_minute("09:46"))
    assert got.rows.empty and set(got.refused.values()) == {
        live.Refusal("bar_gap", "stream_not_acknowledged")}
    h.bar_stream.cause, h.bar_stream.since = None, h.now
    got = h.close(_minute("09:47"))
    assert got.rows.empty and set(got.refused.values()) == {live.Refusal("bar_gap", "bars_gap")}


# --- the model's process, its day fed through the relay's messages -----------------------------


NO_BAR_1530 = ("T009", "T012", "T031")  # candidates earlier that day, without a bar at 15:30


class Immediate:
    """A pool whose work is done when `submit` returns: each close then finds what it asked for."""

    def submit(self, fn, *args):
        done = Future()
        try:
            done.set_result(fn(*args))
        except ModelRefused as exc:
            done.set_exception(exc)
        return done


def beside(h, ahead_ns=0):
    """The harness's day with histories; the pages are stamped `ahead_ns` after the closes'
    clock, as a wall clock that runs ahead of the bot's marks."""
    lf = h.live
    lf.backfill.clock = lambda: h.now + ahead_ns
    lf.histories = Histories(lf.backfill.initial, lf.backfill.since, h.store.seen, 4, 0.01,
                             clock=lf.clock)
    lf.histories._pool = Immediate()
    lf.patience = 0.0
    return lf


def _fetched(h, symbol):
    return sum(urllib.parse.urlsplit(u).path.endswith(f"/{symbol}") for u in h.rest.requests)


def test_a_history_that_ends_after_a_close_s_cutoff_is_fetched_once_and_served_later(world,
                                                                                    harness):
    h = harness(ticks_only=True)
    lf = beside(h, ahead_ns=10 * MS)
    first = _minute(LATE_START)
    cohort = set(h.close(first).refused)
    got = h.close(first + 1)  # the first rows came: fetched, and stamped after this cutoff
    s = sorted(s for s in cohort & set(got.refused) if _fetched(h, s))[0]
    assert got.refused[s] == live.Refusal("backfill_missing", "tick_no_initial_state")
    h.close(first + 2)
    assert s in h.entered()
    h.close(first + 3)
    assert _fetched(h, s) == 2 and not lf.broken  # trades and quotes, once; nothing came late


def test_a_failed_history_refuses_its_symbol_at_that_close_and_is_asked_for_again(world, harness):
    h = harness(ticks_only=True)
    beside(h)
    first = _minute(LATE_START)
    seen = [set(world.table[world.table.m == first + k].sym) for k in range(4)]
    s = sorted(set.intersection(*seen))[0]
    h.close(first)
    h.rest.fail = {s}
    causes = [h.close(first + k).refused.get(s) for k in (1, 2, 3)]
    assert causes[0] == live.Refusal("backfill_missing", "tick_backfill_incomplete")
    assert s in h.entered() and _fetched(h, s) == 3  # the failed request, then both kinds
    assert causes[-1] is None or causes[-1].cause == "rank_peer_refused"


@pytest.mark.parametrize(("folders", "rank", "cause"), [
    (False, 499, "follow_ahead_rank"), (True, 750, "histories_with_folders")])
def test_histories_need_the_whole_lists_and_no_training_folders(world, harness, tmp_path, folders,
                                                                rank, cause):
    h = harness(ticks_only=True)
    inputs_ = live.FolderInputs(world.prepared, PREPARED) if folders else None
    with pytest.raises(ModelRefused, match=cause):
        live.LiveFeatures(with_model(follow_ahead_rank=rank), world.context, world.state, None,
                          h.bars, h.store, h.stream, h.live.backfill, inputs_,
                          tmp_path / "other", histories=object())
    assert not (tmp_path / "other").exists()


class Heads:
    """A bundle's place: it keeps the rows it was asked to score."""

    def __init__(self, name):
        self.name, self.asked = name, []
        self.bundle = SimpleNamespace(held_rows=True)

    def score(self, rows):
        self.asked.append(rows)
        return {self.name: rows.c.to_numpy()}


def _process(harness, held, first):
    """The day of the model's process on the relay's messages: (harness, stream, LiveFeatures,
    entry heads, exit heads, DayScores), the closes of `first` on next."""
    cfg = with_model(live_marker_quote=True, live_wait_after_minute_seconds="0.5")
    h = harness(cfg=cfg, tape=True, ticks_only=True)
    h.shut()  # only its store, backfill and REST stand-in serve here
    stream = relay.RelayedStream(h.feed, h.store, lambda symbols: _ack(h, stream, symbols))
    lf = h.live
    lf.stream, lf.bars = stream, live.StreamTape(h.feed, stream, set(h.w.bars.ticker))
    lf.clock = lambda: stream.mark_ns
    lf.histories = Histories(lf.backfill.initial, lf.backfill.since, h.store.seen, 4, 0.01,
                             clock=lf.clock)
    lf.patience = 0.5
    entry, exits = Heads("enthit"), Heads("exdn")
    day = serve.DayScores(cfg, lf, stream, entry, exits, _minute("15:31"), lambda: held)
    stream.handle(("acked", "AM.*", h.now, h.now))
    lf.closed = first - 1
    h.sock.push = lambda batch: stream.handle(("frame", json.dumps(batch), h.now))
    h.stream.symbols = stream.symbols
    h.thread = SimpleNamespace(is_alive=lambda: True)
    return h, stream, lf, entry, exits, day


def _ack(h, stream, symbols):
    for s in symbols:
        for c in "TQ":
            stream.handle(("acked", f"{c}.{s}", h.now, h.now))


def test_the_process_s_day_equals_the_training_from_the_relay_s_messages(world, harness,
                                                                        tmp_path):
    """What crosses from the bot (frames as text, acknowledgments, marks) gives the training's
    rows: the same day as above, applied by RelayedStream and closed by DayScores at each mark,
    with the histories in their own threads: one fetch a symbol, once its first rows came, so the
    day may start later than LATE_START, the latest start when the closes fetch.
    The exit heads are asked for the held symbols alone: one a candidate at 15:30, three that
    have no bar then, whose rows are the training's later rows (`features.held`)."""
    first = _minute(LATE_START) + 1
    held = frozenset({tp.SYMBOLS[0], *NO_BAR_1530, "NEVER"})
    h, stream, lf, entry, exits, day = _process(harness, held, first)
    got = {}
    for m in range(first, _minute("15:30") + 1):
        h.feed_to(m)
        stream.handle(("mark", lf._end(m) + 499 * MS))
        assert day.due() is None  # the wait has not passed
        h.now = lf._end(m) + 500 * MS
        stream.handle(("mark", h.now))
        assert day.due() == m
        got[m] = day.score(m)
    want = world.table[world.table.m == m].sort_values("sym", ignore_index=True)
    names = ["sym", *full.served_features()]
    rows = entry.asked[-1].sort_values("sym", ignore_index=True)
    pd.testing.assert_frame_equal(rows[names], want[names], check_exact=True)
    assert list(exits.asked[-2].sym) == [tp.SYMBOLS[0]]
    whole = world.context.table(features.bars_frame(world.bars, DAY), world.state, None,
                                held_rows=True)
    trained = whole[whole.m == m].reset_index(drop=True)
    inputs.held_ticks(trained, world.whole, tmp_path / "days", DAY, world.context.code)
    trained = trained[trained.sym.isin(NO_BAR_1530)].reset_index(drop=True)
    names = ["sym", *full.scored_features()]
    assert not trained.has_bar.any() and (trained.bar_age > 0).all()
    pd.testing.assert_frame_equal(exits.asked[-1], trained[names], check_exact=True,
                                  check_dtype=False)
    last = got[m]
    assert last["NEVER"].refused == "not_in_cohort" and not last["NEVER"].p
    assert set(last) == {*want.sym, *held}
    assert all(set(last[s].p) == {"exdn"} for s in NO_BAR_1530)
    mine, other = last[tp.SYMBOLS[0]], last[want.sym[want.sym != tp.SYMBOLS[0]].iloc[0]]
    assert set(mine.p) == {"enthit", "exdn"} and set(other.p) == {"enthit"}
    assert mine.minute == m and mine.refused is None
    fetched = [urllib.parse.urlsplit(u).path for u in h.rest.requests]
    assert len(fetched) == len(set(fetched)) == 2 * len(lf.symbols)  # trades and quotes, once
    h.thread = SimpleNamespace(is_alive=lambda: False)


FAILS, LATE = "T002", "T003"  # symbols of every list, with rows each minute


class Aggregates:
    """The REST minute aggregates of the day's bars; `asked` keeps each symbol read."""

    def __init__(self, bars):
        self.bars, self.asked = bars, []

    def listing(self, path, _query):
        *_, symbol, _range, _one, _minute, lo, hi = path.split("/")
        self.asked.append(symbol)
        b = self.bars[self.bars.ticker == symbol]
        at = b.window_start // MS
        return [{"t": r["window_start"] // MS, "o": r["open"], "h": r["high"], "l": r["low"],
                 "c": r["close"], "v": r["volume"]}
                for r in b[(at >= int(lo)) & (at <= int(hi))].to_dict("records")]


def _without_last_trade(batch, symbol):
    last = [r for r in batch if r["ev"] == "T" and r["sym"] == symbol][-1]
    return [r for r in batch if r is not last]


def test_after_a_drop_the_closes_wait_for_the_repair_and_then_equal_the_training(world, harness):
    """A minute and a half without the stream: no close before the whole market's bars and the
    symbols' ticks of the hole are fetched, then one close catches up. The rows of 15:30 are the
    training's. No converted symbol's day is fetched again except those without a stream row of
    each kind since the drop: they left the conversion and came back with their whole day."""
    first = _minute(LATE_START) + 1
    h, stream, lf, entry, _, day = _process(harness, frozenset(), first)
    h.feed.reference = rest = Aggregates(world.bars)
    down, up = _minute("15:26"), _minute("15:27")  # nothing of 15:26 comes
    push, add, left = h.sock.push, h.feed.add, set()
    closed = []
    for m in range(first, _minute("15:30") + 1):
        if m == down:
            entered = h.entered()
            before = len(h.rest.requests)
            stream.handle(("dropped", h.now, h.now, "ConnectionError"))
            h.sock.push = h.feed.add = lambda *_: None
        elif m == up:
            stream.handle(("acked", "AM.*", h.now, h.now))
            _ack(h, stream, sorted(stream.symbols))
            h.sock.push, h.feed.add = push, add
            h.rest.fail = {FAILS}  # its missed part answers an error once
            lf.backfill.clock = lambda: h.now + 1  # an answer comes after the mark it is asked at
        if m == down - 1:  # the last trade before the drop is not delivered
            h.sock.push = lambda batch: push(_without_last_trade(batch, LATE))
        h.feed_to(m)
        h.now = lf._end(m) + 500 * MS
        stream.handle(("mark", h.now))
        assert day.due() == m
        while held := day._hold():
            if m <= up + 1:  # down, no bar since, or the hole's last minute not settled
                break
            h.now += MS
            stream.handle(("mark", h.now))
        if held:
            continue
        scores = day.score(m)
        closed.append(m)
        if m == up + 2:  # the hole's window has a trade of a minute converted without it
            assert lf.symbols[LATE].left and scores[LATE].refused == "backfill_missing"
        while lf.histories._running:  # a real minute is longer than a fetch
            time.sleep(0.001)
        left |= {s for s, i in lf.symbols.items() if i.left is not None}
    assert closed == [*range(first, down), *range(up + 2, m + 1)]
    assert set(rest.asked) == set(world.bars.ticker) and len(rest.asked) == len(set(rest.asked))
    asked = [urllib.parse.urlsplit(u) for u in h.rest.requests[before:]]
    midnight = str(h.store.start_ns)
    again = {u.path.split("/")[3] for u in asked
             if urllib.parse.parse_qs(u.query)["timestamp.gte"] == [midnight]}
    assert again & entered == left & again and entered - left  # most only needed the hole
    assert {FAILS, LATE} <= again & entered and not h.rest.fail  # the whole day instead
    assert len([u for u in asked if u.path.endswith(f"/{LATE}")]) == 4  # the part, then the day
    want = world.table[world.table.m == m].sort_values("sym", ignore_index=True)
    names = ["sym", *full.served_features()]
    rows = entry.asked[-1].sort_values("sym", ignore_index=True)
    pd.testing.assert_frame_equal(rows[names], want[names], check_exact=True)
    h.thread = SimpleNamespace(is_alive=lambda: False)


def test_a_day_whose_first_bar_is_late_has_no_hole(world, harness):
    """The stream was live at 04:00 and no stock has traded yet: the closes go on without rows."""
    h, stream, lf, _, _, day = _process(harness, frozenset(), 0)
    day.patience = 0.0
    h.now = lf._end(0) + 500 * MS
    stream.handle(("mark", h.now))
    assert day.due() == 0 and not day._hold() and day.score(0) == {}
    h.feed_to(1)
    h.now = lf._end(1) + 500 * MS
    stream.handle(("mark", h.now))
    assert day.due() == 1 and not day._hold() and day._holding is None
    h.thread = SimpleNamespace(is_alive=lambda: False)


def test_ticks_alone_never_hold_the_closes_beyond_the_time_for_the_repair(world, harness):
    """The market's bars are whole, a symbol's ticks still are not: the close goes on without it
    instead of ending the day."""
    h, _, lf, _, _, day = _process(harness, frozenset(), _minute(LATE_START) + 1)
    lf.mend, lf.bars_refusal = lambda: False, lambda: None
    assert day._hold()  # within the time
    day.patience = 0.0
    assert not day._hold() and day._holding is None
    h.thread = SimpleNamespace(is_alive=lambda: False)


def test_a_hole_that_is_not_repaired_in_time_ends_the_day(world, harness):
    first = _minute(LATE_START) + 1
    h, stream, lf, _, _, day = _process(harness, frozenset(), first)
    day.patience = 0.0
    h.feed_to(first)
    stream.handle(("dropped", h.now, h.now, "ConnectionError"))
    h.now = lf._end(first) + 500 * MS
    stream.handle(("mark", h.now))
    with pytest.raises(ModelRefused) as exc:
        day._hold()
    assert exc.value.cause == "stream_gap_unrepaired" and lf.closed == first - 1
    h.thread = SimpleNamespace(is_alive=lambda: False)
