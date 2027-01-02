"""Historical replay: run a strategy bar by bar over recorded M1 bars. Results are SIMULATED.

Entry points: `load_bars`, `load_settings`, `replay`, `write_all`; the command is
`python -m tickr.backtest replay`.
"""

from tickr.backtest.replay.engine import LABEL, ReplayResult, replay
from tickr.backtest.replay.report import summarize, write_all
from tickr.backtest.replay.settings import ReplaySettings, load_settings
from tickr.data.barfile import load_bars

__all__ = [
    "LABEL",
    "ReplayResult",
    "ReplaySettings",
    "load_bars",
    "load_settings",
    "replay",
    "summarize",
    "write_all",
]
