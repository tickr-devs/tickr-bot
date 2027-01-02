# Backtest over past gainers (simulated)

The backtest runs in two ways: a strategy of the bot over past gainers (this page), or a set of rules
chosen in the apps (`docs/backtest-rules.md`).

`tickr.backtest` answers "does the strategy have an edge?" before the first trade: it rebuilds
which symbols were gainers on each past session, replays the strategy on them minute by minute
with the replay engine (`docs/replay.md`), and reports the result twice: every signal on its
own, and what the bot could have taken under its risk limits. Everything is `simulated`; it is
an evaluation tool, never an acceptance gate (decisions.md, 2026-11-14). The bot never imports it.

## Steps

```
# Where the Massive API key is set ([massive] api_key_variable; read-only market data):
python -m tickr.backtest fetch-all --out data/backtest --first 2026-08-24 --last 2026-11-13
# Anywhere (offline):
python -m tickr.backtest run --out data/backtest --results out/backtest \
  --strategy tickr.strategy.price_action_v1 --values strategies/price-action-v1/strategy.toml
```

`fetch-all` = `fetch-universe`, `fetch-daily`, `select`, `fetch-minutes` (each also runs alone).
Every fetch step is resumable: finished files are skipped, so rerun the same command after an
interruption. All reads go to Massive REST (`backtest/massive.py`), never to the broker. A read
that gets no answer or a 5xx is sent again after `read_failure_wait_seconds`, one refused with
HTTP 429 after a minute ("Request limit" under Nightly, the same for every fetch step), up to
`read_failures_in_a_row` failures of the same read (reads only); then the step refuses and
a rerun resumes. The first response of each kind and every failed one are kept in `<out>/raw/`.

1. **Universe** (`universe.jsonl`): Massive's active tickers (`/v3/reference/tickers`, paged by
   cursor) of the model's types (bot.toml `[massive] stock_types`), filtered by the primary
   exchanges of `[backtest] exchanges` and bot.toml `allowed_currencies`. No symbol lists
   (`universe_refused.jsonl` has every refused row and its cause).
2. **Daily bars** (`daily/*.jsonl`): the window's sessions plus the one before, from one
   whole-market grouped read per session (`/v2/aggs/grouped/...`, split-adjusted as
   of the read), written in chunks of `symbols_per_read`. Daily files written on different days carry
   the adjustment of their own read: after a split, older files are on another scale than newer
   ones (`run.py` compares each pool day with its own previous session, and
   `split_tolerance_percent` skips a day whose scales disagree). A bar label whose New York date is not
   a session of the window stops the step.
3. **Pool** (`pool.csv`): per session, symbols whose daily high reached `gainer_change_percent`
   above the previous close and whose whole day passes the active strategy's session liquidity
   rules (its `[liquidity]` `min_dollar_volume_usd` on the day's typical price x volume; the
   floor lives only in the strategy's file); at most `max_pool_per_day`, best first. This is a superset of
   the minute-level rule below and uses no minute data. Ranking by the day's high is look-ahead,
   so the cap is set not to bind; `pool_cap.csv` records each session's candidates and drops,
   and the report states on how many sessions it bound.
   A symbol with any non-positive daily price in the window (forward adjustment can push old
   bars below zero) is left out of selection; `pool_refused.csv` lists it with the bar.
   `select --rule liquid` builds a pool without look-ahead instead, for research beyond
   gainers: per session the `liquid_top_count` symbols with the highest previous-session dollar
   volume whose previous close is at least `liquid_min_price_usd`. Only the previous session
   decides; a chosen symbol with no bar on the day is left out and counted as dropped in
   `pool_cap.csv`. `--daily <dir>` reads daily bars already fetched elsewhere, so the liquid pool
   gets its own data folder:
   `select --rule liquid --out data/liquid --daily data/backtest --first ... --last ...`, then
   `fetch-minutes --out data/liquid`. The `run` step's gainer gate still applies to such a pool.
   `select --rule all` keeps every symbol with a bar on the day whose previous close is at least
   `all_min_price_usd`: the whole universe, so stocks that jumped and faded are in it too (the
   gainer pool only holds symbols whose day ended up as a gainer). Symbols delisted since are
   still missing: the universe is Massive's current list of active tickers.
4. **Minute bars** (`minutes/<SYMBOL>.jsonl`, replay bar format; `minutes_status.jsonl`): each
   pool day plus `[market_data] history_sessions` (bot.toml) sessions before it, merged into contiguous runs
   paged back by end time over Massive's unadjusted minute aggregates
   (`/v2/aggs/ticker/<symbol>/range/1/minute/...`, one read per symbol, newest first; only bars
   inside a regular session of the bot's calendar are kept).
   A run that cannot be completed (no older bars, page limit, conflict) is recorded with its cause.
5. **Run** (`trades.csv`, `signals.csv`, `summary.json`, `skipped.csv`, `report.json`,
   `report.md`): see below. `--last-sessions N` replays only the pool days of the latest N
   calendar sessions, ending at the pool's last day (the Lab's "replay the last days");
   `--end-day D` ends the window at pool day D instead (`--last-sessions 1 --end-day D` is the
   Lab's "replay one day"). The
   report then has `last_sessions`: the count asked for, the first and last day of the window,
   and how many of its sessions had no replayed day (no gainer, or incomplete data). With few
   sessions, the interval and the hold-out are wide by construction, and report.md says so.

## Sealed exam window

`run` and `select` refuse the whole step when a day they read is sealed
(`docs/research.md`, "Sealed exam window"): `run` checks its window, the pool and every bar of the
minute files it reads, so a folder holding sealed days (the nightly one) cannot be used, whatever
`--end-day` says. The history sessions of each pool day count too, so after a sealed range the first
day `run` can use is `[market_data] history_sessions` sessions later (2026-08-24, with 5). `lab` takes the same arguments as `run` and is what the API starts for the app's
Lab: it replays any fetched day. The fetch steps, `fetch-all` included, store any day.

## Nightly

`python -m tickr.backtest nightly --out data/nightly --seed data/backtest` keeps a rolling folder
of the last `[backtest] nightly_window_sessions` sessions for the Lab's replay
(`[api] lab_replay_data_dir` is its `current/`). Its timer runs it half an hour after the
extended close (`tickr-nightly-fetch.timer`, `[runtime] nightly_fetch_*`, docs/operations.md): the bot's trading day is
over, and Massive has opened the day's bars, by its own word at 20:15 ET for a key without a paid stocks plan (HTTP 403
before; [Massive knowledge base](https://massive.com/knowledge-base/article/on-the-free-basic-plan-when-can-i-pull-the-previous-trading-days-data)).
A night started earlier ends with that 403 and keeps what it read. A night
adds the sessions the folder is missing, oldest first, in steps of at most
`nightly_max_new_sessions`; each finished step is swapped in, so an interrupted night or a long
gap is caught up without a hand-run fetch. A step adds only what its sessions bring:

1. Daily bars of every universe symbol for the new sessions (and the one before, for its close),
   as their own `daily/n<last day>-<chunk>.jsonl` files. The universe is the folder's own.
2. The new sessions' pool days (same gainer rule as `select`), appended to `pool.csv` and
   `pool_cap.csv` (one row per session, also without candidates). The last completed session
   is kept in `last_session.txt`, apart from the last pool day, so a session without
   candidates is fetched once.
3. Minute bars only for the sessions the new pool days need (each day and `history_sessions`
   before it) that the symbol's minute file holds no bar for, merged into that file.
4. Pool days older than the window are dropped, with the minute bars no pool day needs any more.

What a step reads goes to `step/` first. A night that ends early (the vendor's request limit, no
answer, its time) leaves it there with `step.json`, which names the step's sessions, and the next
night goes on with that step and reads only the rest. It is removed when the disk is short or the
data itself was refused.

A step is then built in `staging/` (minute and daily files hard-linked from `current/`, every
file it changes written under a new name, so `current/` is never modified), then swapped in.
`raw/` stays outside. Without `current/` it starts from `--seed` (a `fetch-all` folder) or,
without that folder, by itself: today's universe and the newest `nightly_start_sessions`
sessions, added in the same steps. The folder then grows to the window night by night.
A folder further behind than the window skips the sessions the window would drop again.

One night at a time: the job holds `nightly.lock` for its whole run. A second start (the unit started
again while its first container went on, e.g. when an update restarts containerd) is refused
before it reads or writes anything, and `nightly.json` stays the first run's.

Refused, with the cause in `nightly.json`: during the bot's trading day (pre-market open to
extended close), and when `nightly_start_sessions` or `nightly_min_free_disk_mb` does not fit
`[api] lab_replay_sessions` or `[runtime] min_free_disk_mb` of `bot.toml`. Checked before every read: the free disk (`nightly_min_free_disk_mb`; the
unfinished step's space is given back, its reads included) and the time (the next session's pre-market open minus
`nightly_stop_minutes_before_open`, so the job never shares the CPU with the trading day). A
night that runs out of time after a finished step is no failure: `nightly.json` then says the
day its data ends. GET /jobs shows the last outcome. The universe is the one the folder started
with: a new listing enters the pool only after `current/` is removed or replaced by a new
`fetch-all`.

Request limit: Massive answers HTTP 429 when a key without a paid stocks plan sends more than 5
requests a minute (paid plans have no limit). Every fetch step then waits a minute, sends the
refused read again and, for the rest of the run, waits after each read as long as its requests take
at `limited_reads_per_minute`; without a 429 it never pauses. A read of more requests than the limit
(the daily bars of many sessions) runs into it, waits the minute out and goes on: a repeat that got
further than its first request starts the count of failures over. Minute bars are read one symbol per read, so a repeat costs one request. At 5 a
minute a step of about 1,000 symbols takes over three hours, so the first nights of a new folder
may add one step each.

## How a pool day is replayed

- Skipped (with cause) when the symbol lacks bars on the day or on any of the `history_sessions`
  sessions before it, or a fetch run holding the day or one of those sessions is incomplete
  (`FETCH_INCOMPLETE` names each such session and its cause, e.g. PAGE_LIMIT): live, the bot refuses a symbol with incomplete
  history. Also skipped when the daily (forward-adjusted) to M1 (unadjusted) price scale differs
  between the previous session and the day by more than `split_tolerance_percent`: a split
  between them would make the gate's change meaningless. When the replay engine refuses a
  symbol (a bad bar, e.g. a 0.01 USD print whose synthetic bid is not positive), the symbol is
  replayed again one pool day at a time on that day's bars only, and the days still refused are
  skipped as `REPLAY_REFUSED` with the engine's message; the run never stops for one bar.
- The strategy sits behind a gate (`backtest/gate.py`): it is asked only from the first completed
  bar at which close >= previous session's last close x (1 + `gainer_change_percent` / 100) and the
  strategy's own `session_liquidity` rules (its `[liquidity]` dollar-volume floor) pass on the
  session's bars so far, as discovery applies them live; then for the rest of the day. Before
  that, and on every non-pool session, the decision is IGNORE with one check. An open simulated
  position is always passed through.
- Fills, slippage, the synthetic quote, last entry and flatten are the replay's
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

- Gainers only: discovery also reads losers and top actives (relative volume); symbols that were
  candidates only through those lists are not in the pool.
- The rank on the 200-row gainers list is not reconstructed; the change threshold is a proxy.
- The spread floor and quote-dependent strategy checks see the replay's synthetic quote, not real
  quotes; real spreads of fast gainers are often wider, so results are likely optimistic there.
- Survivorship: the instrument list is today's, so symbols delisted since the window are missing
  (this applies to the gainer pool and to the liquid pool alike).
- Each symbol is replayed independently; the bot view applies the one-position and daily-loss
  limits afterwards, first come first served.
