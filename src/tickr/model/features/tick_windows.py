"""The training's tick features (groups `tk` and `tk2`) of one minute, from a bounded tail of the
day's tick table instead of the whole day.

The pinned `wm2tk_l1.Tick.add` reads the day's tick table and builds about 60 arrays of
(symbols x 960 minutes) for the values of one minute: over a gigabyte and seconds at every
close. The values of minute q need less: window sums of at most SPAN - 1 minutes, the last known
bid and ask, and the minute's own row. `TickWindows` keeps that per symbol and runs the pinned
code itself on the last SPAN minutes.

Equal to the last bit, not only close. A window sum is the difference of two running totals of
the day, so its rounding depends on every earlier minute. The running totals are therefore
carried: WINDOW_RULE, the declared, md5-checked replacement in the pinned text, hands the
module's `ws` (a window sum) and `ff` (the last value so far) to `_Tail`, which continues each
running total from where the previous minute left it, in the pinned order of additions. Nothing
else of the text changes: the formulas, their denominators and missing-value rules are the
training's.

- `add(rows, minute, entering)` takes the converter's rows of the minutes since the last call
  for the symbols held, and the whole day so far of the symbols entering now (the converter's
  rows, `tickr.model.features.ticks`; a minute before 04:00 is left out, as the pinned read does).
- `values(symbols, cand)` gives the features of the last minute added for exactly these symbols,
  and `q_age` (`tickr.model.features.held`). The ranks (kr_*) are places among the candidates of
  them, a held row's among the candidates and itself: they are ranked here by the training's own
  `l1top.place`, from the values before their float32 cast.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Sequence
from types import SimpleNamespace
from typing import Any

from tickr.model.errors import ModelRefused

SPAN = 31  # minutes kept: the longest window of the pinned code (30) and the minute before it
# The declared replacement in the pinned wm2tk_l1.py (name, exact old text, new text).
WINDOW_RULE = (
    ("the rows of the tail, not a day file",
     """        import duckdb
        fn = os.path.join(self.d, date[:4], date + '.parquet')
        if not os.path.exists(fn): raise SystemExit('REFUSED: no tick file for ' + date + ' (' + fn + ')')
        k = duckdb.sql("SELECT sym, m - %d AS m, %s FROM read_parquet('%s') WHERE m >= %d AND m < %d" % (M0, ', '.join(RAW), fn, M0, M0 + NM)).df()
""",  # noqa: E501 - the pinned bytes
     "        k = self.d.rows\n"),
    ("arrays of the tail's minutes", "a = np.full((n, NM), fill)",
     "a = np.full((n, self.d.width), fill)"),
    ("running totals continued from the minutes before the tail",
     "c = np.cumsum(a, axis=1); o = c.copy(); o[:, w:] -= c[:, :-w]; return o",
     "return self.d.window_sum(a, w)"),
    ("the last value continued from the minutes before the tail",
     "ff = lambda c: pd.DataFrame(mat(c, np.nan)).ffill(axis=1).values",
     "ff = lambda c: self.d.last_value(mat(c, np.nan))"),
    ("tick columns before the float32 cast",
     "for c in TKCOLS: t[c] = np.asarray(out[c], dtype=np.float32)",
     "for c in TKCOLS: t[c] = np.asarray(out[c], dtype=np.float64)"),
)
WINDOW_MD5 = "838d0d6e1165eccee7947c016a6a4fbb"


def window_text(src: str) -> str:
    """The pinned wm2tk_l1.py text with WINDOW_RULE applied, each old text exactly once."""
    text = src
    for name, old, new in WINDOW_RULE:
        if src.count(old) != 1 or text.count(old) != 1:
            raise ModelRefused("table_code_replacement", name)
        text = text.replace(old, new)
    if hashlib.md5(text.encode("utf-8")).hexdigest() != WINDOW_MD5:
        raise ModelRefused("table_code_replacement", "wm2tk_l1.py on a tail")
    return text


class _Tail:
    """What one run of the pinned `add` reads and carries: `rows` of the minutes `start` ..
    `start + width - 1` (their `m` counted from `start`), and per call of `window_sum` and
    `last_value`, in the order the pinned code makes them, the running values per symbol at the
    minutes of the previous run (`before`; None: the run starts at the day's first minute)."""

    def __init__(self, rows: Any, width: int, before: list[Any] | None, shift: int) -> None:
        self.rows, self.width, self.before, self.shift = rows, width, before, shift
        self.after: list[Any] = []

    def _carried(self) -> Any:
        """The running value at the minute before `start`, one column, or None."""
        if self.before is None or self.shift == 0:
            return None
        return self.before[len(self.after)][:, self.shift - 1:self.shift]

    def window_sum(self, a: Any, w: int) -> Any:
        import numpy as np

        carried = self._carried()
        if carried is None:
            total = np.cumsum(a, axis=1)
        else:
            total = np.cumsum(np.concatenate([carried, a], axis=1), axis=1)[:, 1:]
        self.after.append(total[:, -SPAN:].copy())
        out = total.copy()
        out[:, w:] -= total[:, :-w]
        return out

    def last_value(self, a: Any) -> Any:
        import pandas as pd

        carried = self._carried()
        if carried is not None:
            a = a.copy()
            missing = a[:, 0] != a[:, 0]
            a[missing, 0] = carried[missing, 0]
        filled = pd.DataFrame(a).ffill(axis=1).values
        self.after.append(filled[:, -SPAN:].copy())
        return filled


class TickWindows:
    """See the module docstring. `tick`: the pinned wm2tk_l1 with WINDOW_RULE, `tk2`: the pinned
    l1tk2, both of the day's live context. `enter_symbols`: how many entering symbols one run of
    the pinned code takes (`[model] tick_enter_symbols`; no value depends on it)."""

    def __init__(self, tick: Any, tk2: Any, place: Any, enter_symbols: int) -> None:
        self.tick, self.tk2, self.place, self.enter_symbols = tick, tk2, place, enter_symbols
        self.columns = ["sym", "m", *sorted({*tick.RAW, *tk2.RAW})]
        self.minute = -1  # the last table minute added
        # symbol -> its latest table minute with a quote record (negative before 04:00)
        self.quoted: dict[str, int] = {}
        self.symbols: list[str] = []  # sorted, as the pinned code orders its arrays
        self.rows: Any = None  # the converter's rows of the last SPAN minutes
        self.running: list[Any] = []
        self.out: Any = None  # the features of `minute`, one row per symbol of `symbols`

    def _run(self, rows: Any, symbols: Sequence[str], start: int, minute: int,
             before: list[Any] | None, shift: int) -> tuple[Any, list[Any]]:
        """The pinned `add` for `symbols` at `minute` on `rows` from `start` on."""
        import pandas as pd

        width = minute - start + 1
        tail = _Tail(rows.assign(m=rows.m - start), width, before, shift)
        t = pd.DataFrame({"sym": list(symbols), "m": width - 1})
        try:
            self.tick.Tick(tail).add(t, "")
        except SystemExit as exc:
            raise ModelRefused("feature_code_refused", str(exc)) from None
        return t, tail.after

    def add(self, rows: Any, minute: int, entering: Iterable[str] = ()) -> None:
        """Move on to table minute `minute` (module text). A row after it, a row of a symbol
        that is neither held nor entering, or one twice refuses and changes nothing."""
        import pandas as pd

        if minute <= self.minute:
            raise ModelRefused("minute_order", f"{minute} after {self.minute}")
        joining = sorted(set(entering))
        quotes = rows[rows.qn > 0]
        quoted = quotes.groupby(quotes.sym.astype(str)).m.max() - self.tick.M0
        rows = rows[rows.m >= self.tick.M0][self.columns]
        rows = rows.assign(sym=rows.sym.astype(str), m=rows.m.astype("int64") - self.tick.M0)
        new = rows.sym.isin(joining)
        held = rows[~new]
        if len(rows) and rows.m.max() > minute:
            raise ModelRefused("future_input", "tick rows after the minute")
        if len(held) and (held.m.min() <= self.minute or not held.sym.isin(self.symbols).all()):
            raise ModelRefused("tick_rows_unexpected", "of a minute or a symbol not awaited")
        if rows.duplicated(["sym", "m"]).any():
            raise ModelRefused("tick_key_twice", f"minute {minute}")

        symbols = [s for s in self.symbols if s not in set(joining)]
        parts: list[tuple[list[str], Any, list[Any]]] = []
        kept = [rows[rows.m > minute - SPAN]]
        if symbols:
            keep = [i for i, s in enumerate(self.symbols) if s in set(symbols)]
            running = [a[keep] for a in self.running]
            tail = pd.concat([self.rows[self.rows.sym.isin(symbols)], held], ignore_index=True)
            at, out = self.minute, None
            while at < minute:  # at most SPAN minutes a step: the carried totals reach no further
                to = min(minute, at + SPAN)
                first, start = max(0, at - SPAN + 1), max(0, to - SPAN + 1)
                step = tail[(tail.m >= start) & (tail.m <= to)]
                out, running = self._run(step, symbols, start, to, running, start - first)
                at = to
            parts.append((symbols, out, running))
            kept.append(self.rows[self.rows.sym.isin(symbols) & (self.rows.m > minute - SPAN)])
        for i in range(0, len(joining), self.enter_symbols):
            names = joining[i:i + self.enter_symbols]
            parts.append((names, *self._run(rows[rows.sym.isin(names)], names, 0, minute,
                                            None, 0)))
        self._merge(parts)
        self.quoted.update({str(s): int(m) for s, m in quoted.items()})
        self.rows = pd.concat(kept, ignore_index=True)
        self.minute = minute

    def _merge(self, parts: list[tuple[list[str], Any, list[Any]]]) -> None:
        import numpy as np
        import pandas as pd

        if not parts:
            return
        names = [s for symbols, _, _ in parts for s in symbols]
        order = np.argsort(np.array(names))
        self.symbols = [names[i] for i in order]
        self.out = pd.concat([out for _, out, _ in parts], ignore_index=True).iloc[order]
        self.running = [np.concatenate(arrays)[order]
                        for arrays in zip(*(running for _, _, running in parts), strict=True)]

    def values(self, symbols: Sequence[str], cand: Any = None) -> dict[str, Any]:
        """Feature -> one float32 value per symbol, in the order given. `cand`: a mask of the
        candidates among them (None: all are)."""
        import numpy as np

        absent = sorted(set(symbols) - set(self.symbols))
        if absent:
            raise ModelRefused("tick_symbol_not_entered", ", ".join(absent))
        got = self.out.set_index("sym").loc[list(symbols)]
        out = {c: got[c].to_numpy(np.float64) for c in self.tick.TKCOLS}
        one = np.zeros(len(symbols), np.int64)  # all of one minute
        for c in self.tick.RANKED:
            out["kr" + c[1:]] = self.place(out[c], one, one == 0 if cand is None else cand)
        now = self.rows[self.rows.m == self.minute].set_index("sym").reindex(list(symbols))
        out.update(self.tk2.values({c: now[c].to_numpy(np.float64) for c in self.tk2.RAW}))
        out["q_age"] = np.array([self.minute - self.quoted.get(s, np.nan) for s in symbols])
        return {c: v.astype(np.float32) for c, v in out.items()}


def windows(code: SimpleNamespace, enter_symbols: int) -> TickWindows:
    """A fresh day of the live context's code (`tickr.model.features.full.LiveContext.code`)."""
    return TickWindows(code.tk_tail, code.tk2, code.place, enter_symbols)
