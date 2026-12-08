"""One-off check that the REST reads of `tickr.data.previous_closes` give the same per-session
closes as the minute-bar flat files the model trains on.

    python -m tickr.data.previous_closes_check --config config/bot.toml --day 2026-11-18

For one session it computes the model's close of every universe ticker twice: from the session's
flat file (`model.massive.History`, the model's rule on the checked frame) and from the REST reads
(`previous_closes.session_closes`). It prints counts only, never a price or a ticker: tickers
in both, equal closes, different closes, and tickers in only one of them. Needs the Massive API
key and the flat-file keys, pandas and numpy (the `model` extra). Days from `SEALED_FROM` on are
refused: they are kept out of every comparison.
"""

from __future__ import annotations

import argparse
import datetime
import json
from collections.abc import Sequence
from pathlib import Path

from tickr import config
from tickr.data import previous_closes
from tickr.model import features, massive

SEALED_FROM = datetime.date(2026, 11, 20)  # first day of the held-out period


def flat_closes(frame: object) -> dict[str, float]:
    """The model's close per ticker of one checked day frame (with `m`)."""
    ordered = frame.sort_values(["ticker", "m"], kind="stable")  # type: ignore[attr-defined]
    last = ordered.groupby("ticker", sort=False).close.last()
    lo, hi = previous_closes.REGULAR_MINUTES
    regular = ordered[(ordered.m >= lo) & (ordered.m <= hi)]
    last.update(regular.groupby("ticker", sort=False).close.last())
    return {str(t): float(c) for t, c in last.items()}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tickr.data.previous_closes_check")
    parser.add_argument("--config", type=Path, default=Path("config/bot.toml"))
    parser.add_argument("--day", type=datetime.date.fromisoformat, required=True)
    args = parser.parse_args(argv)
    if args.day >= SEALED_FROM:
        print(f"refused: {args.day} is in the held-out period (from {SEALED_FROM})")
        return 2
    cfg = config.load(args.config)
    session = args.day.isoformat()
    reference = massive.Reference(cfg)
    universe = reference.stock_tickers()
    rest = previous_closes.session_closes(cfg, reference, session, universe)
    frame = massive.read_day_file(massive.History(cfg).fetch(session).read_bytes(), session)
    flat = {t: c for t, c in flat_closes(features.bars_frame(frame, session)).items()
            if t in universe}
    both = rest.keys() & flat.keys()
    equal = sum(1 for t in both if rest[t] == flat[t])
    print(json.dumps({"day": session, "both": len(both), "equal": equal,
                      "different": len(both) - equal, "rest_only": len(rest.keys() - flat.keys()),
                      "flat_only": len(flat.keys() - rest.keys())}))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
