# Backtest over past gainers (simulated)

The backtest runs in two ways: a strategy of the bot over past gainers (this page), or a set of rules
chosen in the apps (`docs/backtest-rules.md`).

`tickr.backtest` answers "does the strategy have an edge?" before the first trade: it rebuilds
which symbols were gainers on each past session, replays the strategy on them minute by minute
with the replay engine (`docs/replay.md`), and reports the result twice: every signal on its
own, and what the bot could have taken under its risk limits. Everything is `simulated`; it is
an evaluation tool, never an acceptance gate (decisions.md, 2026-11-14). The bot process
imports only the replay engine, for what its history shows beside a past trade; never the rest.

## Steps

```
# Where the Massive API key is set ([massive] api_key_variable; read-only market data):
python -m tickr.backtest nightly --out data/backtest
# Offline:
python -m tickr.backtest run --out data/backtest --results out/backtest \
  --strategy tickr.strategy.price_action_v1 --values strategies/price-action-v1/strategy.toml
```

`--out` is the backtest's folder (`[api] backtest_dir`), the same one the apps' backtest of rules
reads. Both ways to run share its past days.

`run` writes `trades.csv`, `signals.csv`, `summary.json`, `skipped.csv`, `report.json` and
`report.md` into `--results` (see below). `--last-sessions N` replays only the days of the latest N
calendar sessions, ending at the last day of the folder (the Lab's "replay the last days");
`--end-day D` ends the window at day D instead (`--last-sessions 1 --end-day D` is the Lab's "replay
one day"). The report then has `last_sessions`: the count asked for, the first and last day of the
window, and how many of its sessions had no replayed day (no file, no gainer, or no complete
history). With few sessions, the interval and the hold-out are wide by construction, and report.md
says so.

## Past days

`days/` holds one pair of files per session (`src/tickr/backtest/days.py`):

- `YYYY-MM-DD.jsonl.gz`: every stock that rose at least `[days] min_high_percent` and the deepest
  falls, with their minute bars from 04:00 to 20:00 New York. The backtest of rules needs only
  this one; `docs/backtest-rules.md` says what it holds and what it leaves out.
- `YYYY-MM-DD.before.jsonl.gz`: for the same stocks, the regular sessions before the day, as many as
  the bot keeps as a stock's history (`[market_data] history_sessions`). A strategy needs them, so
  only a day with both files can be replayed with one.

Two commands write them: `nightly` adds the newest sessions (below), and `rules-import` builds older
ones from whole-market minute files (`docs/backtest-rules.md`), without the second file where a
session before the day is sealed or has no minute file. The header's `whole_day` tells them apart: an
imported day is chosen from every minute of the day, a nightly one by the daily bar, whose high knows
the regular session only, so a stock that rose only before or after it is missing.

## Sealed exam window

`run` refuses the whole step when a day it reads is sealed (`docs/research.md`, "Sealed exam
window"). Sealed days are never listed, whatever lies in the folder; a sealed `--end-day`, a window
that spans a sealed session and a day with a sealed session before it are refused. So after a sealed
range the first day `run` can use is `[market_data] history_sessions` sessions later (2026-08-24,
with 5). `lab` takes the same arguments as `run` and is what the API starts for the app's Lab: it
replays any day. `nightly` stores any day.

## Nightly

`python -m tickr.backtest nightly --out data/backtest` adds the newest completed sessions. Its timer
runs it half an hour after the extended close (`tickr-nightly-fetch.timer`, `[runtime]
nightly_fetch_*`, docs/operations.md): the bot's trading day is over, and Massive has opened the
day's bars, by its own word at 20:15 ET for a key without a paid stocks plan (HTTP 403 before;
[Massive knowledge base](https://massive.com/knowledge-base/article/on-the-free-basic-plan-when-can-i-pull-the-previous-trading-days-data)).
A night started earlier ends with that 403 and keeps what it read.

Each of the newest `[backtest] nightly_sessions` sessions without files gets them, oldest first, so a
new folder starts with that many days and a gap that long closes by itself. Half days, which the bot
does not trade, get none. Days stay in the folder. All reads go to Massive REST
(`backtest/massive.py`), never to the broker:

1. **Stocks**: Massive's active tickers (`/v3/reference/tickers`, paged by cursor) of the model's
   types (bot.toml `[massive] stock_types`), filtered by the primary exchanges of `[backtest]
   exchanges` and bot.toml `allowed_currencies`. Read once a night, and only when a day is missing.
2. **Choice**: the daily bars of the whole market (`/v2/aggs/grouped/...`, one read per session) of
   the day and the session before it, as traded and split-adjusted. A stock whose two prices moved
   apart by more than `split_tolerance_percent` was split and is left out. Of the rest, every stock
   whose high is `[days] min_high_percent` above the previous close, and the `losers_kept` deepest
   falls, above the floors of price and money traded.
3. **Minute bars** (`/v2/aggs/ticker/<symbol>/range/1/minute/...`, as traded): one read per chosen
   stock, from the first session of its history to the end of the day.
4. **Files**: the same choice made again from the minute bars, as the import makes it, then the
   sessions before the day, then the day itself, each written whole.

A night that ends early (the vendor's request limit, no answer, its time) leaves what it read of the
unfinished day in `step/<day>.jsonl`, and the next night reads only the rest. It is removed when the
disk is short or the data itself was refused.

One night at a time: the job holds `nightly.lock` for its whole run. A second start (the unit started
again while its first container went on, e.g. when an update restarts containerd) is refused
before it reads or writes anything, and `nightly.json` stays the first run's.

Refused, with the cause in `nightly.json`: during the bot's trading day (pre-market open to
extended close), and when `nightly_sessions` or `nightly_min_free_disk_mb` does not fit
`[api] lab_replay_sessions` or `[runtime] min_free_disk_mb` of `bot.toml`. Checked before every read:
the free disk (`nightly_min_free_disk_mb`) and the time (the next session's pre-market open minus
`nightly_stop_minutes_before_open`, so the job never shares the CPU with the trading day). A
night that runs out of time after a finished day is no failure: `nightly.json` then says the
day its data ends. GET /jobs shows the last outcome. The first answer of each kind and every failed
one are kept in `raw/`.

Failures: a read that gets no answer or a 5xx is sent again after `read_failure_wait_seconds`, up to
`read_failures_in_a_row` failures of the same read; then the night refuses and the next one goes on.

Request limit: Massive answers HTTP 429 when a key without a paid stocks plan sends more than 5
requests a minute (paid plans have no limit). The job then waits a minute, sends the refused read
again and, for the rest of the run, waits after each read as long as its requests take at
`limited_reads_per_minute`; without a 429 it never pauses.

## How a day is replayed

- Every stock of the day whose highest price reached `gainer_change_percent` above the previous
  close. The day's high is look-ahead, but only the gate below decides when the strategy is asked.
- Skipped, with its cause in `skipped.csv`: `SESSION_WITHOUT_BARS` when one of the
  `history_sessions` sessions before the day has no bar of it (live, the bot refuses a symbol with
  incomplete history), and `REPLAY_REFUSED` with the engine's message when the replay engine refuses
  a bar (e.g. a 0.01 USD print whose synthetic bid is not positive). The run never stops for one bar.
- The strategy sits behind a gate (`backtest/gate.py`): it is asked only from the first completed
  bar at which close >= previous session's last close x (1 + `gainer_change_percent` / 100) and the
  strategy's own `session_liquidity` rules (its `[liquidity]` dollar-volume floor) pass on the
  session's bars so far, as discovery applies them live; then for the rest of the day. Before
  that the decision is IGNORE with one check. An open simulated position is always passed through.
- Fills, slippage, the synthetic quote, the trading windows, last entry and flatten are the replay's
  (`config/replay.toml`, bot.toml `[session]`, calendar).

## Report

- **Every signal**: trades, win rate, mean and median R, profit factor, max drawdown in R, and a
  percentile bootstrap interval of the mean R that resamples whole days, since trades of one day
  are correlated (`bootstrap_samples`, `bootstrap_seed`,
  `confidence_percent`). An interval above 0 is evidence of an edge under these assumptions; an
  interval containing 0 is not. The same is reported for the last `holdout_percent` of sessions
  (hold-out) and for the sessions before it. The split counts every calendar session of the data
  window, with or without candidates, and is fixed before any symbol is chosen, so every setting
  compared on the same data splits on the same date.
- **Bot limits**: trades in entry order, at most bot.toml `max_open_positions` open, each through
  the live money checks: `risk.sizing.check_size` (planned loss and notional caps at the window
  top and the stop) and `risk.daily.check_daily` (net realized loss of the day + planned loss of
  open positions + this trade's planned loss within `max_daily_loss_usd`). Refusals are counted by
  cause. Near the ceiling the quantity is sized down to the room left, as the live strategy does
  with `loss_budget_usd` (approximately: by entry_high - stop, without the strategy's spread and
  slippage reserve). USD = (exit - entry) x quantity, gross (no commissions or fees).
- Breakdowns by month, setup, exit reason, entry hour (New York) and entry price
  (`price_bucket_edges_usd`).

## Known limits

- On a day added by `nightly`, a stock that rose only before or after the regular session is missing
  (`whole_day` is false): the daily bar it is chosen by does not show that rise.
- Gainers only: discovery also reads losers and top actives (relative volume); symbols that were
  candidates only through those lists are not in the day files.
- The rank on the 200-row gainers list is not reconstructed; the change threshold is a proxy.
- The spread floor and quote-dependent strategy checks see the replay's synthetic quote, not real
  quotes; real spreads of fast gainers are often wider, so results are likely optimistic there.
- Survivorship: `nightly` lists the stocks active on its own evening, so one delisted between the
  day and that evening is missing.
- Each symbol is replayed independently; the bot view applies the one-position and daily-loss
  limits afterwards, first come first served.
