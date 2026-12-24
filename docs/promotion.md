# From a trained model version to real money (backlog R1, answers Q3)

A model version is a trained bundle (layer 1 and layer 2, one version name). It never sends orders
and never loosens platform risk (hard rule 8). This page says what is measured of a version before
it is used, and in which format it is reported.

**The owner decides every move.** No rung opens by itself. One gate stands before real money, R23
below; there is no staged climb to it: no number of Sandbox days, no small size to start with and no rule that moves a version up
or down. The owner turns live trading on and off in the app (`docs/live-control.md`), for the money
limits set there.

## The rungs

| Rung | Where the version runs | Money |
|---|---|---|
| 0. Exam | Sealed data (R20): 2026-07-01 to 2026-08-14 and every day from 2026-11-20 | none, simulated |
| 1. Sandbox | Webull Sandbox, regular session, ACTIVE (orders sent; no shadow run first) | none, paper |

Rung 1 may also run for a version that has passed rung 0 only in part; see the first-run rule below.

### Rung 0: exam on sealed data (R20)

- Evidence to enter: the second layer is rebuilt, then ONE exam on the sealed data. The first layer is
  judged by measures that need no trading settings. Dollars are reported only for the whole chain,
  under several setting sets, corrected for the number of trials (R20). The calibration table
  "70 means 70" (R29) is printed for both layers on months the model never saw.
- Sealed data is spent by use: the exam is run once per version, and a rerun is recorded as a rerun.
  A version that is changed after seeing the exam is a new version and needs new sealed days.
- Moves up to rung 1: the owner reads the exam report and says go. The Sandbox start does not need a
  profit threshold.
- Moves down: not applicable (a version that fails is not built further, or becomes a new version).

### Rung 1: Sandbox

- First run: it starts with a trained layer 2 and NO profit threshold and NO minimum number of days. Nothing on this page may be read as adding one.
- What it shows: the Sandbox report (below) for the version, over the days the owner chooses to look
  at, together with fill and slippage facts from the same days and the reconciliation or protection
  incidents attributed to the version.
- A Sandbox bug or a reconciliation conflict stops entries by platform rule, not by this page. The
  owner may stop the version at any time.

### Gate before real money (R23 Step 0)

Applied before real money (v4), not before the Sandbox start: a version that has not passed it does
not trade the real account. It is the backlog R23 text, not new
criteria: plus after costs on the sealed period, plus in 2 of 3 months, plus without the best 1% of
trades, every feature available live, stop and decision frequency chosen. Status today: decided, not
passed. R33 (live feature parity) must hold first. `python -m tickr.research gate`
(`docs/research.md`) reports the numbers as an offline DESCRIPTIVE report on both money lines: net
after costs, K of M months and without the best X% as named sensitivity checks, tail
concentration and a same-trade spread cost diagnostic (a paired baseline is reported as
unavailable), over a frozen start, end and session calendar.
Nothing is promoted from it automatically: binding promotion criteria are set with the owner on
open development evidence before any exam read, and portfolio dollars count only after a replay of
cash, slots, repeated symbols, protection, session limits and actual exits (not built yet). The
other items stay checked by hand.

### Real money

- Enabling Production is an owner decision plus the authorization file; the first barrier is
  `trading_gate()` in `src/tickr/config.py` (rule 5). Turning live trading on is the owner's switch in the
  app, never a code change.
- The size is what the owner's limits allow (`[risk]`: the position cap, the planned loss, the daily
  and weekly ceilings and the share-of-account limits), and changing one is a protection change
  (S5), not a step on this page.
- The same report is made on real fills, plus M4 (slippage and fill quality on real fills against the Sandbox and
  backtest assumptions) and the fee evidence left open in M2.

## Reporting format

Every report, for every rung, uses the same three numbers and the same two money lines. Reports on
Sandbox and real days use real recorded fills and fees; the exam report uses the exam's simulated
fills, labelled as such.

For each money line:

| Field | Meaning |
|---|---|
| Earned on winners | Sum of net results (after fees) of trades that closed in plus |
| Lost on losers | Sum of net results (after fees) of trades that closed in minus, shown as a loss |
| Net | Earned minus lost |
| Days in plus | Number of days with a net result above zero, out of the days counted |

The two money lines:

1. **Main session at 1,000 USD**: the regular session, each position at 1,000 USD (the per-position
   cap in force, `[risk] position_notional_cap_usd`).
2. **All sessions at 4,000 USD**: every session (regular, pre-market, post-market), each position at
   4,000 USD. The model does not trade the extended sessions yet (R27, after R26); until then this line
   shows the regular session only, labelled so, and never an estimate.

A report also states the period (first and last day), the model version name, the number of trades,
and which days were excluded and why (for example a day the bot was down). Both lines are shown side
by side; neither is dropped when it looks worse.

## Where the checklist shows

M1 (#776) adds the Production readiness view with `GET /readiness`: the authorization record form,
the readiness checklist (`docs/api-planned.md` section 3) and the enabling day. The view only informs; the barrier stays `trading_gate()`.

## Open owner decisions

- How the 4,000 USD all-sessions line is read until the model trades the extended sessions (R27).
