"""The rows of a symbol the bot holds: the training's second kind of row.

The table code gives a symbol a row at a minute only when it is a CANDIDATE: in a list this session,
with a bar at that minute. A position does not stop when its symbol has no bar for a minute or left
the lists, and the exit model was trained for that: its tables hold, after a stock-day's first
candidate row, a row in every later minute up to the last one before the day's flatten (09:27,
15:49 and 19:54 included, and the minutes between two sessions, which belong to the next one).

This module declares how the training made them, as exact replacements in the bot's pinned files:

- HELD_TABLE_RULE in wm2_l1f.py gives the very file the training ran (HELD_TABLE_MD5). Every
  column of a candidate row is the same in both live: the two that differ in the text, `gap` and
  `pmhic`, differ only while the whole day's file knows a later price, which a live day never does.
- HELD_TICK_RULE in wm2tk_l1.py: a candidate's kr_* place is among the candidates of the minute,
  as before; a held row's is among the candidates and itself (`l1top.place`).
- HELD_FEATURES: what the exit model reads besides the served groups. `has_bar`: 1 when the symbol
  has a bar at the minute. `bar_age`: minutes since its latest bar of the day (from 04:00).
  `q_age`: minutes since the latest minute with any quote record, valid or not, counted from New
  York midnight. All three are 0 minutes / 1 on a minute with a bar and a quote; an age is missing
  while there was none today.

`held_digests` names this code: a bundle trained on these tables carries it in its manifest."""

from __future__ import annotations

import hashlib

from tickr.model import features as base
from tickr.model.errors import ModelRefused

HELD_FEATURES = ("has_bar", "bar_age", "q_age")
ROWS_FILE = "l1top.py"  # the training's row rule and places, pinned beside the other files
ROWS_MD5 = "8c3e4ebf9fd9cb2d766f6c136c16850a"
# (name, exact old text, new text), each applied exactly once
HELD_TABLE_RULE = (
    ("the rows' helper module",
     "from wide import load, NM, SESS\n",
     "from wide import load, NM, SESS\n"
     "import l1top as _l1top\n"),
    ("the rows are the candidate rows and every later minute of a stock-day with one (l1top.topup)",
     "        R[:, a:fl] = anyw[:, None] & (cols >= first[:, None]) & has[:, a:fl]; FL[a"
     ":fl] = fl; SS[a:fl] = s\n"
     "    keep = R.any(axis=1)\n",
     "        R[:, a:fl] = anyw[:, None] & (cols >= first[:, None]) & has[:, a:fl]; FL[a"
     ":fl] = fl; SS[a:fl] = s\n"
     "    R, FL, SS, CANDM = _l1top.topup(R, FL, SS, SESS, NM)\n"
     "    keep = R.any(axis=1)\n"),
    ("the candidate matrix follows the kept stocks",
     "ki = np.where(keep)[0]; tick = tick[ki]; n = len(ki); R = R[ki];",
     "ki = np.where(keep)[0]; tick = tick[ki]; n = len(ki); R = R[ki]; CANDM = CANDM[ki]"
     ";"),
    ("the columns cand, has_bar and bar_age",
     "    t['sym'] = tick[ri]; ",
     "    t['cand'] = CANDM[ri, rq].astype(np.int8); t['has_bar'] = np.isfinite(C[ri, rq"
     "]).astype(np.int8); t['bar_age'] = (rq - pd.DataFrame(np.where(np.isnan(C), np.nan"
     ", np.arange(NM, dtype=np.float64)[None, :])).ffill(axis=1).values[ri, rq]).astype("
     "np.float32); t['sym'] = tick[ri]; "),
    ("the 2-minute cut applies to candidate rows only",
     "g = rq <= rf - 2;",
     "g = (rq <= rf - 2) | ~CANDM[ri, rq];"),
    ("gap and pmhic only from the minute they are known",
     "f['gap'] = np.where(s >= 1, o330[ri] / pc[ri] - 1, np.nan).astype(np.float32); f['"
     "pmhic'] = np.where((s >= 1) & np.isfinite(pmhi[ri]), C[ri, rq] / pmhi[ri] - 1, np."
     "nan).astype(np.float32)",
     "o330m = 330 + np.where(np.isnan(O[:, 330:720]).all(axis=1), NM, np.argmax(~np.isna"
     "n(O[:, 330:720]), axis=1)); f['gap'] = np.where((s >= 1) & (rq >= o330m[ri]), o330"
     "[ri] / pc[ri] - 1, np.nan).astype(np.float32); f['pmhic'] = np.where((s >= 1) & (r"
     "q >= 329) & np.isfinite(pmhi[ri]), C[ri, rq] / pmhi[ri] - 1, np.nan).astype(np.flo"
     "at32)"),
)
HELD_TABLE_MD5 = "f6f951f6b20446769bf40390b7abb3c8"
HELD_TICK_RULE = (
    ("the rows' helper module",
     "import os, numpy as np, pandas as pd\n",
     "import os, numpy as np, pandas as pd\n"
     "import l1top as _l1top\n"),
    ("a kr_ place among the candidate rows of the minute (and the row itself)",
     "        for c in RANKED: out['kr' + c[1:]] = pd.Series(out[c]).groupby(rq).rank(pc"
     "t=True).values",
     "        for c in RANKED: out['kr' + c[1:]] = _l1top.place(out[c], rq, t['cand'].va"
     "lues)"),
)
HELD_TICK_MD5 = "a52bc41f6704777407893e9f546fd7d6"


def replaced(src: str, patch: tuple[tuple[str, str, str], ...]) -> str:
    """`src` with every declared replacement applied, each old text exactly once."""
    new = src
    for name, old, replacement in patch:
        if src.count(old) != 1 or new.count(old) != 1:
            raise ModelRefused("table_code_replacement", name)
        new = new.replace(old, replacement)
    return new


def held_table_text(src: str) -> str:
    """The training's table code with the held rows, from the pinned wm2_l1f.py text."""
    text = replaced(src, HELD_TABLE_RULE)
    if hashlib.md5(text.encode("utf-8")).hexdigest() != HELD_TABLE_MD5:
        raise ModelRefused("table_code_replacement", "wm2_l1f.py with the held rows")
    return text


def held_digests() -> dict[str, str]:
    """The md5 of the table code, of the row rule and of the tick columns' code as the training
    with held rows ran them."""
    return {**base.PINS, "wm2_l1f.py": HELD_TABLE_MD5, ROWS_FILE: ROWS_MD5,
            "wm2tk_l1.py": HELD_TICK_MD5}
