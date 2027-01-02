"""What of the backtest the bot process loads: the replay engine, never the rest."""

from __future__ import annotations

import os
import subprocess
import sys

from .helpers import ROOT

LOADED = """
import sys
import tickr.runtime.entries, tickr.runtime.service
print(*sorted(m for m in sys.modules if m.startswith("tickr.backtest.")))
"""


def test_the_bot_process_loads_only_the_replay_engine():
    found = subprocess.run([sys.executable, "-c", LOADED], capture_output=True, text=True,
                           check=True, env={"PYTHONPATH": str(ROOT / "src"),
                                            "PATH": os.environ["PATH"]}).stdout.split()
    assert "tickr.backtest.replay.engine" in found
    assert [m for m in found if not m.startswith("tickr.backtest.replay")] == []
