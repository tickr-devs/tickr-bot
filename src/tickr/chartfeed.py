"""The chart feed: the one process that reads chart bars for GET /chart, from Massive's REST
aggregates (`[chart] massive_enabled`, tickr.data.massive_history, never a WebSocket) or from
Webull (`[chart] webull_enabled`).

The API is the internet-facing process, so it holds no market-data credential and no token: a
process that took it over could otherwise use the Massive key or sign any request of the Webull
account. The chart's client lives here instead, in a process that listens on no port. The API's
chart (api/chart.py) keeps its whole logic (sessions, aggregation, cache, pending) and reads raw
bars through `FeedSource`, which hands each `history_bars` read to this process through files in
`[chart] feed_dir` under the data folder:

- The API writes `requests/<id>.json` {symbol, span, end, count} (id: 32 hex digits) and waits
  up to `[chart] feed_answer_timeout_seconds` for `answers/<id>.json`, polling every
  `[chart] feed_poll_seconds`. No answer in time: the read fails as unavailable, nothing is
  retried; its request file is deleted.
- The feed takes requests oldest first, one at a time, checks every field strictly (a request it
  cannot read is answered `refused`, never guessed), reads Webull once through its own chart
  request budget, and writes the answer: bars, `rate_limited` with the budget's wait, or
  `unavailable` with a cause free of secrets. A request older than the answer timeout is dropped
  unread: the API has stopped waiting, so reading it would spend budget for nobody.
- `state.json` says whether the feed serves (`ready` with its provider) or not (`off` with the
  cause); the API answers 503 with that cause while it is not ready. A serving feed touches it
  after every request and every pass, so a `ready` older than the answer timeout means the feed
  has stopped (a crash leaves `ready` behind): the API refuses at once instead of waiting.

    python -m tickr.chartfeed --config config/bot.toml
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import stat
import sys
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from tickr import config as config_module
from tickr.api import contract
from tickr.api.causes import safe_cause
from tickr.broker.base import BrokerError, RateLimited
from tickr.data.base import (
    BarSpan,
    DelayedData,
    MarketData,
    MarketDataError,
    SessionBar,
    SourceRefused,
)
from tickr.types import Bar

REQUESTS = "requests"
ANSWERS = "answers"
STATE_FILE = "state.json"
REQUEST_NAME = re.compile(r"([0-9a-f]{32})\.json")
# Largest request file read, bytes: a request is four short fields (about 100 bytes).
MAX_REQUEST_BYTES = 4096
# Ticker letters and digits, one optional "." or "-" class suffix (BRK.B), as api/chart.py.
SYMBOL = re.compile(r"^[A-Z0-9]+([.-][A-Z0-9]+)?$")
REQUEST_KEYS = {"symbol", "span", "end", "count"}
READY, OFF = "ready", "off"
# The chart's `source` while the feed does not state its provider (never sent with bars).
PROVIDER_UNKNOWN = "chart-feed"
RATE_LIMITED, UNAVAILABLE, REFUSED = "rate_limited", "unavailable", "refused"
# While the feed has written no state yet (it starts, or builds its client): the API's long-
# standing wording, which the apps know (api/reasons.py chart_starting).
FEED_NOT_READY = "chart market data is starting: its Webull client is still being built"
# A `ready` state not touched within [chart] feed_answer_timeout_seconds: the feed stopped
# without removing it (api/reasons.py chart_client_failed).
FEED_SILENT = ("chart market data unavailable: FeedSilent: the chart feed has not shown it is "
               "serving within [chart] feed_answer_timeout_seconds")


class FeedRateLimited(RateLimited):
    """The feed's chart budget refused the read; `retry_after_seconds` as the budget said."""

    def __init__(self, cause: str, retry_after_seconds: float | None) -> None:
        super().__init__(cause)
        self.retry_after_seconds = retry_after_seconds


class FeedUnavailable(MarketDataError):
    """The feed did not answer in time, or its answer could not be read."""


@dataclass(frozen=True)
class FeedPaths:
    root: Path

    @classmethod
    def from_config(cls, cfg: config_module.Config) -> FeedPaths:
        return cls(cfg.root / cfg.run.data_dir / cfg.chart.feed_dir)

    @property
    def requests(self) -> Path:
        return self.root / REQUESTS

    @property
    def answers(self) -> Path:
        return self.root / ANSWERS

    @property
    def state(self) -> Path:
        return self.root / STATE_FILE


def _bar_json(row: SessionBar) -> dict[str, Any]:
    return {"start": contract.format_time(row.bar.start), "open": str(row.bar.open),
            "high": str(row.bar.high), "low": str(row.bar.low), "close": str(row.bar.close),
            "volume": str(row.bar.volume), "session": row.session}


def _write_json(path: Path, value: dict[str, Any]) -> None:
    contract.write_atomic(path, json.dumps(value, separators=(",", ":")) + "\n")


# ---------------------------------------------------------------- the API's side


class FeedSource:
    """`MarketData.history_bars` for api/chart.py, answered by the chart feed process. Only
    `history_bars` and `provider` are used by the chart; nothing else of MarketData exists."""

    def __init__(self, paths: FeedPaths, poll_seconds: float, timeout_seconds: float,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic,
                 wall: Callable[[], float] = time.time) -> None:
        self.paths = paths
        self.poll_seconds = poll_seconds
        self.timeout_seconds = timeout_seconds
        self._sleep = sleep
        self._clock = clock
        self._wall = wall  # the clock of file mtimes, for the state freshness check

    @classmethod
    def from_config(cls, cfg: config_module.Config) -> FeedSource:
        return cls(FeedPaths.from_config(cfg), float(cfg.chart.feed_poll_seconds),
                   float(cfg.chart.feed_answer_timeout_seconds))

    def state(self) -> tuple[str, str]:
        """(READY, provider) or (OFF, cause); a state file that cannot be read is
        FeedUnavailable."""
        try:
            touched = self.paths.state.stat().st_mtime
            raw = json.loads(self.paths.state.read_text("utf-8"))
            state, detail = raw["state"], raw["detail"]
        except FileNotFoundError:
            return OFF, FEED_NOT_READY
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise FeedUnavailable(f"chart feed: state not readable ({type(exc).__name__})") \
                from None
        if state not in (READY, OFF) or not isinstance(detail, str):
            raise FeedUnavailable("chart feed: state not one it writes")
        if state == READY and self._wall() - touched > self.timeout_seconds:
            return OFF, FEED_SILENT
        return state, detail

    @property
    def provider(self) -> str:
        try:
            state, detail = self.state()
        except FeedUnavailable:
            return PROVIDER_UNKNOWN
        return detail if state == READY else PROVIDER_UNKNOWN

    def history_bars(self, symbol: str, span: BarSpan, end: datetime,
                     count: int) -> list[SessionBar]:
        state, detail = self.state()
        if state != READY:
            raise SourceRefused(detail)
        name = f"{uuid.uuid4().hex}.json"
        request = self.paths.requests / name
        answer = self.paths.answers / name
        _write_json(request, {"symbol": symbol, "span": span.value,
                              "end": contract.format_time(end), "count": count})
        deadline = self._clock() + self.timeout_seconds
        while True:
            try:
                text = answer.read_text("utf-8")
            except FileNotFoundError:
                if self._clock() >= deadline:
                    request.unlink(missing_ok=True)
                    raise FeedUnavailable(f"chart feed: no answer within "
                                          f"{self.timeout_seconds:g} s") from None
                self._sleep(self.poll_seconds)
                continue
            answer.unlink(missing_ok=True)
            return read_answer(text, symbol)


def read_answer(text: str, symbol: str) -> list[SessionBar]:
    """The bars of an answer, or the typed failure it carries."""
    try:
        raw = json.loads(text)
        kind = raw["kind"]
        if kind == "bars":
            return [SessionBar(Bar(symbol, contract.parse_time(b["start"]), Decimal(b["open"]),
                                   Decimal(b["high"]), Decimal(b["low"]), Decimal(b["close"]),
                                   Decimal(b["volume"])), b["session"]) for b in raw["bars"]]
        cause = raw["cause"]
        if not isinstance(cause, str):
            raise TypeError("cause")
    except (ValueError, KeyError, TypeError, ArithmeticError, contract.ContractError) as exc:
        raise FeedUnavailable(f"chart feed: answer not readable ({type(exc).__name__})") from None
    if kind == RATE_LIMITED:
        wait = raw.get("retry_after_seconds")
        seconds = float(wait) if isinstance(wait, (int, float)) else None
        raise FeedRateLimited(cause, seconds)
    if kind == UNAVAILABLE:  # worded as api/chart.py words its own reads
        raise SourceRefused(cause)
    raise FeedUnavailable(f"chart feed: {cause}")


# ---------------------------------------------------------------- the feed's side


class RequestRefused(Exception):
    """A request file the feed does not read: one cause, answered as `refused`."""


def parse_request(text: str, bars_per_request: int) -> tuple[str, BarSpan, datetime, int]:
    """Every field checked; nothing defaulted."""
    try:
        raw = json.loads(text)
    except ValueError:
        raise RequestRefused("not JSON") from None
    if not isinstance(raw, dict) or set(raw) != REQUEST_KEYS:
        raise RequestRefused("keys are not symbol, span, end, count")
    symbol, span, end, count = raw["symbol"], raw["span"], raw["end"], raw["count"]
    if not isinstance(symbol, str) or not SYMBOL.fullmatch(symbol):
        raise RequestRefused("symbol is not a ticker")
    if span not in {s.value for s in BarSpan}:
        raise RequestRefused("span is not a bar size")
    if not isinstance(end, str):
        raise RequestRefused("end is not a time")
    try:
        when = contract.parse_time(end)
    except contract.ContractError:
        raise RequestRefused("end is not a time") from None
    if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= bars_per_request:
        raise RequestRefused("count is not 1 to [chart] bars_per_request")
    return symbol, BarSpan(span), when, count


# A handoff folder is opened once per use, never through a link (the feed's folder by its path,
# `requests` and `answers` relative to it), and every read, write, listing and delete of that use
# goes through the handle by name: the API, which can write in these folders, cannot swap one for
# a link and steer the feed elsewhere between a check and its use.
_FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
# The temporary name of an answer being written (as contract.write_atomic names its own).
TEMP_NAME = re.compile(r"\.[0-9a-f]{32}\.json\.[0-9a-f]{32}\.tmp")
# serve_one's result for a folder named like a request that is not empty: left where it is.
LEFT = "left"


def _open_folder(paths: FeedPaths, child: str, stack: ExitStack) -> int:
    """A handle on `requests` or `answers`, opened without following a link (OSError if not)."""
    root = os.open(paths.root, _FOLDER)
    try:
        fd = os.open(child, _FOLDER, dir_fd=root)
    finally:
        os.close(root)
    stack.callback(os.close, fd)
    return fd


def _lstat(folder: int, name: str) -> os.stat_result:
    return os.stat(name, dir_fd=folder, follow_symlinks=False)


def read_request(folder: int, name: str) -> str:
    """The request's text: a regular file opened by name in its folder without following a
    link, UTF-8, at most MAX_REQUEST_BYTES; anything else raises (OSError, UnicodeDecodeError,
    RequestRefused)."""
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise RequestRefused("not a regular file")
        data = os.read(fd, MAX_REQUEST_BYTES + 1)
    finally:
        os.close(fd)
    if len(data) > MAX_REQUEST_BYTES:
        raise RequestRefused("too long")
    return data.decode("utf-8")


def _remove_request(folder: int, name: str) -> bool:
    """Remove one request entry by name, never following it: a file or a link is unlinked, a
    folder only when empty (rmdir). False when it is still there."""
    try:
        if stat.S_ISDIR(_lstat(folder, name).st_mode):
            os.rmdir(name, dir_fd=folder)
        else:
            os.unlink(name, dir_fd=folder)
    except FileNotFoundError:
        return True
    except OSError:
        return False  # the next pass finds it again; the loop never ends on the handoff folder
    return True


def _write_in(folder: int, name: str, value: dict[str, Any]) -> None:
    """Write a file by name in a folder's handle (an answer, or the state): a new temporary file
    (never an existing entry, never through a link), synced, then renamed over the name."""
    data = (json.dumps(value, separators=(",", ":")) + "\n").encode("utf-8")
    temp = f".{name}.{uuid.uuid4().hex}.tmp"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666,
                 dir_fd=folder)
    try:
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temp, name, src_dir_fd=folder, dst_dir_fd=folder)
    except OSError:
        try:
            os.unlink(temp, dir_fd=folder)
        except OSError:
            pass
        raise


def _discard(requests: int, answers: int, name: str, cause: str) -> str:
    """A request the feed does not read: removed, answered `refused` so the API stops waiting.
    A non-empty folder named like a request stays (nothing under it is touched): LEFT."""
    removed = _remove_request(requests, name)
    try:
        _write_in(answers, name, {"kind": REFUSED, "cause": f"request refused: {cause}"})
    except OSError:
        pass
    if not removed:
        return f"{LEFT}: {cause}; it could not be removed"
    return f"refused: {cause}"


def serve_one(paths: FeedPaths, name: str, source: MarketData, bars_per_request: int,
              timeout_seconds: float) -> str:
    """Answer one request file; returns what was done (for the log, never a value)."""
    with ExitStack() as stack:
        try:
            requests = _open_folder(paths, REQUESTS, stack)
            answers = _open_folder(paths, ANSWERS, stack)
        except OSError as exc:
            return f"skipped: handoff folders not usable ({type(exc).__name__})"
        return _serve_in(requests, answers, name, source, bars_per_request, timeout_seconds)


def _serve_in(requests: int, answers: int, name: str, source: MarketData,
              bars_per_request: int, timeout_seconds: float) -> str:
    try:
        age = time.time() - _lstat(requests, name).st_mtime
    except FileNotFoundError:
        return "gone"
    except OSError as exc:
        return _discard(requests, answers, name, f"request not readable ({type(exc).__name__})")
    if age > timeout_seconds:
        if not _remove_request(requests, name):
            return f"{LEFT}: older than the answer timeout; it could not be removed"
        return "dropped: older than the answer timeout"
    try:
        text = read_request(requests, name)
    except FileNotFoundError:
        return "gone"
    except (OSError, RequestRefused, UnicodeDecodeError) as exc:
        cause = str(exc) if isinstance(exc, RequestRefused) else type(exc).__name__
        return _discard(requests, answers, name, f"request not readable ({cause})")
    try:
        symbol, span, end, count = parse_request(text, bars_per_request)
    except RequestRefused as exc:
        return _discard(requests, answers, name, str(exc))
    try:
        rows = source.history_bars(symbol, span, end, count)
        body: dict[str, Any] = {"kind": "bars", "bars": [_bar_json(r) for r in rows
                                                         if r.bar.symbol == symbol]}
        done = f"{symbol} {span.value} {len(body['bars'])} bars"
    # The causes as api/chart.py words them for a read of its own (api/reasons.py knows them);
    # the API answers them as given.
    except RateLimited as exc:
        wait = getattr(exc, "retry_after_seconds", None)
        body = {"kind": RATE_LIMITED, "cause": safe_cause(exc),
                "retry_after_seconds": wait if isinstance(wait, (int, float)) else None}
        done = f"{symbol} {span.value} rate limited"
    except DelayedData as exc:
        body = {"kind": UNAVAILABLE, "cause": f"market data is delayed: {safe_cause(exc)}"}
        done = f"{symbol} {span.value} delayed"
    except Exception as exc:  # noqa: BLE001 - one typed answer; safe_cause keeps SDK text out
        body = {"kind": UNAVAILABLE, "cause": f"market data read failed: {type(exc).__name__}: "
                                               f"{safe_cause(exc)}"}
        done = f"{symbol} {span.value} failed: {type(exc).__name__}"
    try:
        _write_in(answers, name, body)
    except OSError as exc:
        done = f"{done}; answer not written ({type(exc).__name__})"
    _remove_request(requests, name)
    return done


def sweep_answers(paths: FeedPaths, timeout_seconds: float) -> None:
    """Delete answers nobody fetched (the API gave up before they were written): only regular
    files named as an answer or as this module's temporary answer, older than the timeout, by
    name in the answers folder's handle. Never a folder, a link or any other name."""
    with ExitStack() as stack:
        try:
            folder = _open_folder(paths, ANSWERS, stack)
            names = os.listdir(folder)
        except OSError:
            return
        for name in names:
            if not (REQUEST_NAME.fullmatch(name) or TEMP_NAME.fullmatch(name)):
                continue
            try:
                found = _lstat(folder, name)
                if stat.S_ISREG(found.st_mode) and time.time() - found.st_mtime > timeout_seconds:
                    os.unlink(name, dir_fd=folder)
            except OSError:
                continue


def pending_requests(paths: FeedPaths) -> list[str]:
    """Request file names, oldest first, listed through the requests folder's handle; anything
    else in the folder is ignored, and a folder that cannot be opened gives none."""
    found = []
    with ExitStack() as stack:
        try:
            folder = _open_folder(paths, REQUESTS, stack)
            names = os.listdir(folder)
        except OSError:
            return []
        for name in names:
            if REQUEST_NAME.fullmatch(name):
                try:
                    found.append((_lstat(folder, name).st_mtime, name))
                except OSError:
                    continue
    return [name for _, name in sorted(found)]


def folder_problem(paths: FeedPaths) -> str | None:
    """Why the handoff folders cannot be served (a link or not a folder), or None. The API,
    which can write in them, must not steer the feed's reads, writes or deletes elsewhere."""
    for label, folder in (("feed_dir", paths.root), (REQUESTS, paths.requests),
                          (ANSWERS, paths.answers)):
        if folder.is_symlink():
            return f"the chart feed's {label} folder is a link"
        if not folder.is_dir():
            return f"the chart feed's {label} folder is missing or not a folder"
    return None


def _open_root(paths: FeedPaths, stack: ExitStack) -> int:
    fd = os.open(paths.root, _FOLDER)
    stack.callback(os.close, fd)
    return fd


def write_state(paths: FeedPaths, state: str, detail: str) -> None:
    """Write state.json through the feed folder's handle (OSError when it is a link)."""
    with ExitStack() as stack:
        _write_in(_open_root(paths, stack), STATE_FILE,
                  {"state": state, "detail": detail,
                   "at": contract.format_time(datetime.now(UTC))})


def touch_state(paths: FeedPaths) -> None:
    """Show the API the feed still serves: state.json's time set to now, by name through the
    feed folder's handle, never through a link. Nothing to touch is no error (the next write
    makes it)."""
    with ExitStack() as stack:
        try:
            os.utime(STATE_FILE, dir_fd=_open_root(paths, stack), follow_symlinks=False)
        except OSError:
            pass


def remove_state(paths: FeedPaths) -> None:
    with ExitStack() as stack:
        try:
            os.unlink(STATE_FILE, dir_fd=_open_root(paths, stack))
        except OSError:
            pass


def refuse_folders(paths: FeedPaths, problem: str, log: Callable[[str], None]) -> None:
    """Stop serving on a handoff folder the feed must not use: the state says why when the
    feed's own folder is a real folder (never written through a link)."""
    cause = f"chart market data is off: {problem}"
    try:
        write_state(paths, OFF, cause)  # never through a link: the handle refuses one
    except OSError:
        pass
    log(f"tickr chartfeed: {cause}")


def serve(paths: FeedPaths, source: MarketData, bars_per_request: int, poll_seconds: float,
          timeout_seconds: float, stop: threading.Event,
          log: Callable[[str], None] = print) -> None:
    """Serve until `stop`. A handoff folder that is a link or not a folder ends serving: the
    state says why and nothing more is read, written or deleted until a restart."""
    problem = folder_problem(paths)
    left: set[str] = set()
    if problem is None:
        write_state(paths, READY, source.provider)
    while problem is None and not stop.is_set():
        for name in pending_requests(paths):
            if stop.is_set():
                break
            if name in left:
                continue
            done = serve_one(paths, name, source, bars_per_request, timeout_seconds)
            if done.startswith(LEFT):
                left.add(name)  # reported once; it stays until someone removes it
            log(f"tickr chartfeed: {done}")
            touch_state(paths)
        sweep_answers(paths, timeout_seconds)
        touch_state(paths)
        stop.wait(poll_seconds)
        problem = folder_problem(paths)
    if problem is not None:
        refuse_folders(paths, problem, log)
        stop.wait()


def _webull_source(cfg: config_module.Config) -> MarketData:
    from tickr.broker.webull import chart_market_data_from_config

    return chart_market_data_from_config(cfg)


def _gate(cfg: config_module.Config) -> str | None:
    from tickr.probes import chart_client_gate

    return chart_client_gate(cfg)


def _massive_source(cfg: config_module.Config) -> MarketData:
    from tickr.data.massive_history import MassiveHistory

    return MassiveHistory(cfg)  # type: ignore[return-value]  # history_bars and provider only


def run(cfg: config_module.Config, stop: threading.Event,
        build: Callable[[config_module.Config], MarketData] = _webull_source,
        gate: Callable[[config_module.Config], str | None] = _gate,
        log: Callable[[str], None] = print,
        build_massive: Callable[[config_module.Config], MarketData] = _massive_source) -> int:
    """Serve until `stop`. With `[chart] massive_enabled` the bars come from Massive's REST
    aggregates (no Webull client, no gate). Otherwise off (state written, exit 0, nothing read)
    unless `[chart] webull_enabled` and the chart probe C1 has passed; a client that cannot be
    built is exit 1 with the cause in the state file."""
    paths = FeedPaths.from_config(cfg)
    try:
        paths.root.parent.mkdir(parents=True, exist_ok=True)  # the data folder
    except OSError:
        pass  # folder_problem below names it
    for folder in (paths.root, paths.requests, paths.answers):  # never created through a link
        if folder.is_symlink():
            break
        try:
            folder.mkdir(exist_ok=True)
        except OSError:
            break  # folder_problem below names it
    problem = folder_problem(paths)
    if problem is not None:
        refuse_folders(paths, problem, log)
        stop.wait()
        return 0
    if cfg.chart.massive_enabled:
        source = build_massive(cfg)  # builds nothing remote: the key is read at each request
        log("tickr chartfeed: serving chart bars from Massive aggregates")
        serve(paths, source, cfg.chart.bars_per_request, float(cfg.chart.feed_poll_seconds),
              float(cfg.chart.feed_answer_timeout_seconds), stop, log)
        remove_state(paths)
        return 0
    if not cfg.chart.webull_enabled:
        write_state(paths, OFF, "chart market data is off ([chart] webull_enabled = false)")
        log("tickr chartfeed: off ([chart] webull_enabled = false)")
        stop.wait()
        return 0
    try:
        refused = gate(cfg)
    except Exception as exc:  # noqa: BLE001 - a gate that fails is a gate not passed
        refused = f"the chart probe C1 gate failed ({type(exc).__name__})"
    if refused is not None:
        write_state(paths, OFF, f"chart market data is off: {refused}")
        log(f"tickr chartfeed: off: {refused}")
        stop.wait()
        return 0
    try:
        source = build(cfg)
    except (BrokerError, config_module.ConfigError) as exc:  # our own texts: no secrets
        cause = f"chart market data unavailable: {type(exc).__name__}: {exc}"
        write_state(paths, OFF, cause)
        log(f"tickr chartfeed: {cause}")
        return 1
    except Exception as exc:  # noqa: BLE001 - SDK text may carry a key or token: type only
        cause = f"chart market data unavailable: client build failed ({type(exc).__name__})"
        write_state(paths, OFF, cause)
        log(f"tickr chartfeed: {cause}")
        return 1
    log("tickr chartfeed: serving chart bars from Webull market data")
    serve(paths, source, cfg.chart.bars_per_request, float(cfg.chart.feed_poll_seconds),
          float(cfg.chart.feed_answer_timeout_seconds), stop, log)
    # Stopped (a restart or a deploy): no state, so the API answers "starting" until it is back.
    remove_state(paths)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tickr.chartfeed")
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args(argv)
    cfg = config_module.load(args.config)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    return run(cfg, stop, log=lambda line: print(line, file=sys.stderr, flush=True))


if __name__ == "__main__":
    sys.exit(main())
