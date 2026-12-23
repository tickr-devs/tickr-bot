"""The model's child of test_model_process.py: `tickr.model.serve.main` as the bot starts it, its
day scripted by the first argument and never the features."""

from __future__ import annotations

import functools
import os
import sys
import threading
import time
from multiprocessing.connection import Connection
from pathlib import Path

from tickr.model import serve
from tickr.model.decide import Score
from tickr.model.errors import ModelRefused

WAIT = 30.0  # seconds the child waits for the bot's word before it goes on without it


class Day:
    def __init__(self, what, cfg, market_day, stream, held):
        self.what, self.cfg, self.market_day = what, cfg, market_day
        self.stream, self.held = stream, held

    def run(self, send):
        if self.what == "dies":
            os._exit(1)
        if self.what == "refuses":
            raise ModelRefused("live_state_lost", "x")
        if self.what == "breaks":
            raise OSError("disk")
        if self.what == "deaf":  # its reader meets something it cannot apply
            self.stream.handle = lambda message: [][0]
            threading.Event().wait()
        if self.what == "garbles":
            send()
        self.stream.add("AAPL")
        self.stream.wait_mark(1, WAIT)
        deadline = time.monotonic() + WAIT
        while not self.held() and time.monotonic() < deadline:
            time.sleep(0.005)
        # what the kernel gave the process at its start, never the values
        born = {entry.partition(b"=")[0].decode()
                for entry in Path("/proc/self/environ").read_bytes().split(b"\0")}
        given = {name: name in born for name in sys.argv[2].split(",")}
        niced = os.nice(0) >= self.cfg.model.process_nice
        send(self.market_day.premarket_open.timestamp() * 10**9,
             {s: Score(s, 0, {"in": 0.5}) for s in self.held()}, 0.25)
        send(0, {f"{given} {niced}": Score("x", 0)}, 0.0)
        if self.what == "stays":
            threading.Event().wait()


def day(what, cfg, calendar, market_day, stream, tape, store, held):
    return Day(what, cfg, market_day, stream, held)


if __name__ == "__main__":
    serve.main(Connection(int(sys.argv[3]), writable=False),
               Connection(int(sys.argv[4]), readable=False),
               build_day=functools.partial(day, sys.argv[1]))
