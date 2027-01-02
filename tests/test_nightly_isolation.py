"""The nightly backtest data (data/backtest, the days the Lab replays) holds sessions of the model's
sealed exam period. Only the old strategy's Lab and what-if read it: no model, research,
replay or training code may name that folder, its reader or the settings that point at it."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GUARDED = [ROOT / "src" / "tickr" / "model", ROOT / "src" / "tickr" / "research",
           ROOT / "src" / "tickr" / "backtest" / "replay", ROOT / "ops" / "aws" / "training"]
# The folder's settings and names: [api] backtest_dir, [runtime] nightly_fetch_out, the
# job's outcome file, the reader of its days, and the folder name itself.
NAMES = re.compile(r"backtest_dir|nightly_fetch_out|NIGHTLY_OUTCOME_FILE|data/backtest"
                   r"|tickr\.backtest\.(nightly|days)|\bnightly\b", re.IGNORECASE)
SUFFIXES = {".py", ".sh", ".toml", ".json", ".yaml", ".yml"}


def _files():
    for root in GUARDED:
        assert root.exists(), f"guarded path moved: {root}"
        yield from ([root] if root.is_file() else
                    (p for p in sorted(root.rglob("*")) if p.suffix in SUFFIXES))


def test_no_model_research_replay_or_training_code_reads_the_nightly_folder():
    hits = [f"{path.relative_to(ROOT)}:{number}"
            for path in _files()
            for number, line in enumerate(path.read_text("utf-8").splitlines(), 1)
            if NAMES.search(line)]
    assert hits == []


def test_the_guard_sees_a_reader():
    assert NAMES.search('folder = cfg.root / cfg.api.backtest_dir')
    assert NAMES.search('Path("data/backtest/days")')
