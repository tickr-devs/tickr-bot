"""Feed-arrival measurement: when do Massive's minute bars actually reach the bot? Nothing here
trades, scores or decides.

`record` runs one trading day (`tickr probe-feed-arrival`): it subscribes to Massive's full-market
minute aggregates through the model's own `MinuteStream`. Everything goes, as received, to one gzip
JSONL capture per run under `[run] data_dir` / `[massive] arrival_dir` / <New York date>/. Every
record carries the local wall clock (`w`, ns since the epoch) and the monotonic clock (`m`, ns) of
its receipt:

- `start` / `stop`: the run's ends; `refused` / `failed`: why the stream ended the run.
- `bar`: one AM message exactly as the stream sent it (`msg`), stamped with the receipt of its
  batch. A later message for the same symbol and minute is a correction and is kept too.
- `gap`: the stream connection dropped (`down`) and the next connection started (`up`), both
  monotonic ns, with what ended it. Bars sent while it was down are lost.
- `down`: in the running bot's captures, the same drop when it began: one that no `gap` of the
  file ends lasted at least as long as the file.
- `list` / `list_skipped`: in captures written before the lists came from Massive, one read
  of a broker list; read back and ignored.

`report` reads the captures of a day with the day's flat file (the later reference) and answers,
per session, for each report point (`[massive] arrival_report_points_seconds` after a minute's
end, REPORT ONLY: no guard reads them): which reference symbol-minutes were present, late, lost
in a connection gap or never streamed. A minute without a trade has no row in the file, so it is
never counted as missing; a streamed bar the file does not hold is counted apart.
"""

from __future__ import annotations

import bisect
import datetime
import gzip
import json
import threading
import time
from array import array
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tickr.calendar import MarketDay
from tickr.config import Config
from tickr.model.errors import ModelRefused
from tickr.model.massive import NEW_YORK, MinuteStream, credential

NS = 10**9
NS_PER_MS = 10**6
MINUTE_NS = 60 * NS
CAPTURE_GLOB = "arrival-*.jsonl.gz"
SESSIONS = ("pre", "regular", "post")
PRICE_KEYS = ("o", "h", "l", "c", "v")  # AM keys compared with the file's open..volume
FILE_KEYS = ("open", "high", "low", "close", "volume")
QUANTILES = (0.5, 0.9, 0.99)


def capture_folder(cfg: Config, day: str) -> Path:
    rel = Path(cfg.massive.arrival_dir)
    if not rel.parts or rel.is_absolute() or ".." in rel.parts:
        raise ModelRefused("arrival_dir_outside", "[massive] arrival_dir must be relative")
    return cfg.root / cfg.run.data_dir / rel / day


class Capture:
    """One run's capture file: gzip JSONL, flushed every `[massive] arrival_flush_seconds`
    (a killed run leaves a readable file up to its last flush). Thread-safe."""

    def __init__(self, path: Path, flush_seconds: float, wall_ns: Callable[[], int],
                 mono_ns: Callable[[], int]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._raw = open(path, "xb")  # never over an earlier run's file
        self._gz = gzip.GzipFile(fileobj=self._raw, mode="wb")
        self._lock = threading.Lock()
        self._flush_ns = int(flush_seconds * NS)
        self.wall_ns, self.mono_ns = wall_ns, mono_ns
        self._flushed = mono_ns()
        self.counts: dict[str, int] = {}

    def write(self, kind: str, record: Mapping[str, Any], mono: int | None = None) -> None:
        """Append one record of `kind`, stamped with the wall and monotonic clocks now (or
        with the monotonic receipt `mono` the caller took, and the wall clock now)."""
        now_m = self.mono_ns()
        line = {"t": kind, "w": self.wall_ns(), "m": now_m if mono is None else mono, **record}
        data = (json.dumps(line, separators=(",", ":")) + "\n").encode()
        with self._lock:
            self._gz.write(data)
            self.counts[kind] = self.counts.get(kind, 0) + 1
            if now_m - self._flushed >= self._flush_ns:
                self._flush(now_m)

    def _flush(self, now_m: int) -> None:
        self._gz.flush()
        self._raw.flush()
        self._flushed = now_m

    def flush(self) -> None:
        """Everything written so far is in the file, readable if the run is killed now."""
        with self._lock:
            self._flush(self.mono_ns())

    def close(self) -> None:
        with self._lock:
            self._gz.close()
            self._raw.close()


class StreamRecorder:
    """The `BarSink` of the measurement: every AM message and every gap goes to the capture
    as received (nothing is merged, dropped or checked: the report reads the raw messages)."""

    def __init__(self, capture: Capture) -> None:
        self.capture = capture

    def add(self, message: Mapping[str, Any], arrived: int) -> None:
        self.capture.write("bar", {"msg": message}, mono=arrived)

    def gap(self, down: int, up: int, cause: str) -> None:
        self.capture.write("gap", {"down": down, "up": up, "cause": cause})


def record(cfg: Config, day: MarketDay, stop: threading.Event,
           say: Callable[[str], None], *, connect: Callable[..., Any] | None = None,
           wall_ns: Callable[[], int] = time.time_ns,
           mono_ns: Callable[[], int] = time.monotonic_ns,
           wait: Callable[[float], object] | None = None) -> int:
    """Record `day` until the calendar's extended close plus `[massive] arrival_tail_seconds`
    or until `stop`. Exit code: 0 recorded to the end (or stopped by the operator), 3 the
    stream refused (credential, login, a message it cannot read), 1 the stream failed."""
    m = cfg.massive
    credential(m.api_key_variable)  # refuses with the variable's NAME before anything starts
    wait = wait or stop.wait
    start = datetime.datetime.fromtimestamp(wall_ns() / NS, NEW_YORK)
    folder = capture_folder(cfg, day.ny_date.isoformat())
    capture = Capture(folder / f"arrival-{start:%H%M%S}.jsonl.gz",
                      float(m.arrival_flush_seconds), wall_ns, mono_ns)
    end = day.extended_close + datetime.timedelta(seconds=m.arrival_tail_seconds)
    capture.write("start", {"day": day.ny_date.isoformat(), "provider": "massive",
                            "stream": f"{m.stream_host}{m.stream_path}", "until": end.isoformat()})
    say(f"probe-feed-arrival {day.ny_date.isoformat()}: capture {capture.path}; "
        f"ends {end.isoformat()} or on Ctrl-C")
    outcome: list[tuple[str, str, str]] = []
    stream = MinuteStream(cfg, StreamRecorder(capture), connect, clock=mono_ns)

    def run_stream() -> None:
        try:
            stream.run(stop)
        except ModelRefused as exc:
            outcome.append(("refused", exc.cause, exc.detail))
        except Exception as exc:  # noqa: BLE001 - recorded and ends the run, never silent
            outcome.append(("failed", type(exc).__name__, ""))
        finally:
            stop.set()

    thread = threading.Thread(target=run_stream, name="feed-arrival-stream", daemon=True)
    thread.start()
    reached_end = False
    try:
        while not stop.is_set():
            now = datetime.datetime.fromtimestamp(wall_ns() / NS, NEW_YORK)
            if now >= end:
                reached_end = True
                break
            wait(float(m.arrival_loop_seconds))
    finally:
        stop.set()
        thread.join()
        for kind, cause, detail in outcome:
            capture.write(kind, {"cause": cause, "detail": detail})
        capture.write("stop", {"cause": outcome[0][0] if outcome else "end"})
        capture.close()
    counts = capture.counts
    say(f"recorded {counts.get('bar', 0)} bar messages, {counts.get('gap', 0)} "
        f"connection gaps: {capture.path}")
    for kind, cause, detail in outcome:
        say(f"stream {kind}: {cause}" + (f" ({detail})" if detail else ""))
    if reached_end and not outcome:  # the day's stream is over: keep the stream-built day
        from tickr.model import streamday

        try:
            say(f"stream-built day: {streamday.retain(cfg, day)}")
        except (ModelRefused, OSError) as exc:
            say(f"stream-built day not written: {exc}")
            return 1
    if outcome:
        return 3 if outcome[0][0] == "refused" else 1
    return 0


# --- reading a capture ------------------------------------------------------------------------


@dataclass
class Captured:
    """The day's captures, read back. Times are wall-clock ns; a monotonic time is put on the
    wall clock with the wall/monotonic pair of the record that carries it."""

    syms: list[str] = field(default_factory=list)
    starts_ms: array = field(default_factory=lambda: array("q"))  # bar start, ms
    received: array = field(default_factory=lambda: array("q"))  # receipt, wall ns
    values: dict[str, array] = field(
        default_factory=lambda: {k: array("d") for k in PRICE_KEYS})
    # Each run's (start, stop). The bot's own record starts when the connection that delivered its
    # first record was acknowledged: every bar sent since then was delivered to it.
    spans: list[tuple[int, int]] = field(default_factory=list)
    outages: list[tuple[int, int, str]] = field(default_factory=list)  # (from, to, cause)
    drops: list[tuple[int, int, str]] = field(default_factory=list)  # (down, reconnected, cause)
    unreadable: int = 0  # bar messages without the fields the report reads
    truncated: int = 0  # captures that end without a stop record (the run was killed)
    ends: list[str] = field(default_factory=list)  # each run's stop cause


def _lines(path: Path) -> Iterable[dict[str, Any]]:
    """The records of one capture; a file cut short (killed run) ends at its last whole line."""
    with gzip.open(path, "rt", encoding="utf-8") as f:
        while True:
            try:
                line = f.readline()
            except EOFError:
                return
            if not line:
                return
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                return


def read_captures(paths: Sequence[Path]) -> Captured:
    out = Captured()
    for path in paths:
        first = last = None
        open_drop: tuple[int, str] | None = None  # a drop not over yet: (down, cause)
        stopped = False
        bars_from = len(out.received)
        gaps: list[tuple[int, int, str]] = []
        for rec in _lines(path):
            w, m = rec["w"], rec["m"]
            if first is None:
                first = min(w, rec.get("live") or w)
            last = w
            kind = rec["t"]
            if kind == "bar":
                msg = rec.get("msg")
                try:
                    sym, start = str(msg["sym"]), int(msg["s"])
                    vals = [float(msg[k]) for k in PRICE_KEYS]
                except (KeyError, TypeError, ValueError):
                    out.unreadable += 1
                    continue
                out.syms.append(sym)
                out.starts_ms.append(start)
                out.received.append(w)
                for k, v in zip(PRICE_KEYS, vals, strict=True):
                    out.values[k].append(v)
            elif kind == "down":  # a failed reconnect adds one: the first says since when
                open_drop = open_drop or (w - (m - rec["down"]), rec["cause"])
            elif kind == "gap":
                open_drop = None
                gaps.append((w - (m - rec["down"]), w - (m - rec["up"]), rec["cause"]))
            elif kind == "stop":
                stopped = True
                out.ends.append(rec["cause"])
        if first is None:
            continue
        out.spans.append((first, last))
        out.truncated += not stopped
        # a gap ends when data flows again: at the first bar received after the reconnect
        got = sorted(out.received[bars_from:])
        out.drops += gaps
        for down, up, cause in gaps:
            after = bisect.bisect_left(got, up)
            out.outages.append((down, got[after] if after < len(got) else last, cause))
        if open_drop is not None:  # still down when the file ended
            out.outages.append((open_drop[0], last, open_drop[1]))
    out.spans.sort()
    for (_, stop), (start, _) in zip(out.spans, out.spans[1:], strict=False):
        if start > stop:  # the recorder was not running between two runs
            out.outages.append((stop, start, "not running"))
    out.outages.sort()
    return out


# --- the report -------------------------------------------------------------------------------


def _stats(seconds: Any) -> dict[str, float | None]:
    import numpy as np

    v = np.asarray(seconds, dtype=float)
    if not len(v):
        return {"n": 0, **{f"p{round(q * 100)}": None for q in QUANTILES}, "max": None}
    return {"n": int(len(v)), **{f"p{round(q * 100)}": float(np.quantile(v, q))
                                 for q in QUANTILES}, "max": float(v.max())}


def _overlaps(outages: Sequence[tuple[int, int, str]], lo: Any, hi: Any) -> Any:
    import numpy as np

    hit = np.zeros(len(lo), dtype=bool)
    for a, b, _ in outages:
        hit |= (lo < b) & (hi > a)
    return hit


def _session_bounds(day: MarketDay) -> dict[str, tuple[int, int]]:
    def ns(t: datetime.datetime) -> int:
        return int(t.timestamp()) * NS

    return {"pre": (ns(day.premarket_open), ns(day.regular_open)),
            "regular": (ns(day.regular_open), ns(day.regular_close)),
            "post": (ns(day.regular_close), ns(day.extended_close))}


def _session_of(bounds: Mapping[str, tuple[int, int]], t: Any) -> Any:
    import numpy as np

    out = np.full(len(t), "", dtype=object)
    for name, (a, b) in bounds.items():
        out[(t >= a) & (t < b)] = name
    return out


def report(cap: Captured, flat: Any, day: MarketDay,
           points: Sequence[float]) -> dict[str, Any]:
    """The measurement of one day, per session: see the module doc. `flat` is the day's
    minute_aggs frame (the reference), `points` the report points in seconds."""
    import numpy as np
    import pandas as pd

    bounds = _session_bounds(day)
    day_lo, day_hi = bounds["pre"][0], bounds["post"][1]
    pts = [int(float(p) * NS) for p in points]
    far = pts[-1]
    msgs = pd.DataFrame({"sym": cap.syms, "s": np.frombuffer(cap.starts_ms, dtype=np.int64),
                         "w": np.frombuffer(cap.received, dtype=np.int64),
                         **{k: np.frombuffer(v, dtype=np.float64)
                            for k, v in cap.values.items()}})
    msgs["start"] = msgs.s * NS_PER_MS
    other_day = int(((msgs.start < day_lo) | (msgs.start >= day_hi)).sum())
    msgs = msgs[(msgs.start >= day_lo) & (msgs.start < day_hi)]
    msgs = msgs.sort_values("w", kind="stable")
    count = msgs.groupby(["sym", "s"], sort=False).size().rename("n")
    first = msgs.drop_duplicates(["sym", "s"], keep="first").set_index(["sym", "s"])
    last = msgs.drop_duplicates(["sym", "s"], keep="last").set_index(["sym", "s"])
    streamed = first.join(count).join(last[["w", *PRICE_KEYS]], rsuffix="_last")
    changed = np.zeros(len(streamed), dtype=bool)
    for k in PRICE_KEYS:
        changed |= streamed[k].to_numpy() != streamed[f"{k}_last"].to_numpy()
    streamed["changed"] = changed
    streamed = streamed.reset_index()
    streamed["end"] = streamed.start + MINUTE_NS
    streamed["session"] = _session_of(bounds, streamed.start.to_numpy())

    ref = pd.DataFrame({"sym": flat.ticker.astype(str),
                        "s": flat.window_start.astype("int64") // NS_PER_MS,
                        **{f"f_{k}": flat[c].astype(float) for k, c in
                           zip(PRICE_KEYS, FILE_KEYS, strict=True)}})
    ref = ref[(ref.s * NS_PER_MS >= day_lo) & (ref.s * NS_PER_MS < day_hi)]
    both = streamed.merge(ref, on=["sym", "s"], how="outer", indicator=True)
    both["start"] = both.s * NS_PER_MS
    both["end"] = both.start + MINUTE_NS
    both["session"] = _session_of(bounds, both.start.to_numpy())
    cov_lo = cap.spans[0][0] if cap.spans else 0
    cov_hi = cap.spans[-1][1] if cap.spans else 0
    lost = _overlaps(cap.outages, both.end.to_numpy(), both.end.to_numpy() + far)

    sessions: dict[str, Any] = {}
    for name in SESSIONS:
        s_rows = both[both.session == name]
        s_lost = lost[(both.session == name).to_numpy()]
        in_file = (s_rows._merge != "left_only").to_numpy()
        got = (s_rows._merge != "right_only").to_numpy()
        inside = ((s_rows.end >= cov_lo) & (s_rows.end + far <= cov_hi)).to_numpy() & in_file
        delay = (s_rows.w - s_rows.end).to_numpy()  # first receipt after the minute's end
        at = []
        for p, secs in zip(pts, points, strict=True):
            present = inside & got & (delay <= p)
            late = inside & got & (delay > p)
            gap = inside & ~got & s_lost
            never = inside & ~got & ~s_lost
            total = int(inside.sum())
            at.append({"seconds": float(secs), "reference": total,
                       **{k: int(v.sum()) for k, v in (("present", present), ("late", late),
                                                        ("gap", gap), ("never", never))}})
        recv = s_rows[got]
        file_got = s_rows[got & in_file]
        same_first = np.ones(len(file_got), dtype=bool)
        same_last = np.ones(len(file_got), dtype=bool)
        for k in PRICE_KEYS:
            same_first &= file_got[k].to_numpy() == file_got[f"f_{k}"].to_numpy()
            same_last &= file_got[f"{k}_last"].to_numpy() == file_got[f"f_{k}"].to_numpy()
        corr = recv[recv.n > 1]
        lo, hi = bounds[name]
        gaps = [(a, b, c) for a, b, c in cap.outages if lo <= a < hi]
        sessions[name] = {
            "delay": _stats((recv.w - recv.end) / NS),
            "points": at,
            "outside_capture": int((in_file & ~inside).sum()),
            "late_after_last_point": int((delay[got] > far).sum()),
            "corrections": int(len(corr)), "corrections_changed": int(corr.changed.sum()),
            "correction_delay": _stats((corr.w_last - corr.end) / NS),
            "first_differs_from_file": int((~same_first).sum()),
            "last_differs_from_file": int((~same_last).sum()),
            "never_streamed": int((inside & ~got & ~s_lost).sum()),
            "lost_in_gaps": int((inside & ~got & s_lost).sum()),
            "stream_only": int((got & ~in_file).sum()),
            "gaps": len(gaps), "gap_seconds": sum((b - a) for a, b, _ in gaps) / NS,
        }
    return {"day": day.ny_date.isoformat(), "sessions": sessions, "other_day": other_day,
            "unreadable": cap.unreadable, "truncated": cap.truncated, "runs": len(cap.spans),
            "outages": [(a, b, c) for a, b, c in cap.outages]}


def _fmt(stats: Mapping[str, Any], unit: str = "s") -> str:
    if not stats["n"]:
        return "n=0"
    return (f"n={stats['n']} " + " ".join(
        f"{k}={stats[k]:.3f}{unit}" for k in ("p50", "p90", "p99", "max")))


def render(result: Mapping[str, Any]) -> list[str]:
    """The report as printed lines."""
    lines = [f"feed arrival {result['day']}: {result['runs']} run(s), "
             f"{result['truncated']} cut short, {result['unreadable']} unreadable bar messages, "
             f"{result['other_day']} bars of another day"]
    for name in SESSIONS:
        s = result["sessions"][name]
        lines += [f"[{name}]",
                  f"  bar delay after minute end: {_fmt(s['delay'])}",
                  "  at end+N s (reference symbol-minutes; present / late / gap / never):"]
        for p in s["points"]:
            total = p["reference"] or 1
            lines.append(f"    +{p['seconds']:g}s of {p['reference']}: " + " / ".join(
                f"{p[k]} ({100 * p[k] / total:.2f}%)"
                for k in ("present", "late", "gap", "never")))
        lines += [
            f"  late after the last point: {s['late_after_last_point']}; outside the capture: "
            f"{s['outside_capture']}",
            f"  corrections: {s['corrections']} ({s['corrections_changed']} changed values), "
            f"last at {_fmt(s['correction_delay'])}",
            f"  stream vs file: first message differs {s['first_differs_from_file']}, last "
            f"differs {s['last_differs_from_file']}; file minutes never streamed "
            f"{s['never_streamed']}, lost in gaps {s['lost_in_gaps']}; streamed but not in the "
            f"file {s['stream_only']}",
            f"  connection gaps: {s['gaps']} ({s['gap_seconds']:.1f} s)"]
    for a, b, cause in result["outages"]:
        lines.append(f"gap {_wall(a)} .. {_wall(b)} ({(b - a) / NS:.1f} s): {cause}")
    return lines


def _wall(ns: int) -> str:
    return datetime.datetime.fromtimestamp(ns / NS, NEW_YORK).strftime("%H:%M:%S.%f")[:-3]


def day_captures(cfg: Config, day: str) -> list[Path]:
    return sorted(capture_folder(cfg, day).glob(CAPTURE_GLOB))
