# Tickr spec, first release (v1)

Status: accepted 2026-11-14. Everything not described here is out of scope for v1; the versions after it (v2 to v6), each with its goal, items and exit, are in `docs/backlog.md`.
Broker facts: `docs/webull-facts.md`. Decisions: `docs/decisions.md`.

## 1. Goal

Prove in the Webull Sandbox that the bot can trade safely and record everything needed to judge the strategy.

v1 is done when the bot, started by its scheduler on a trading day, finds setups with the active strategy, enters long positions in the regular session, protects each one with a broker-side stop, exits, ends every day flat, and does this for 5 trading days in a row with broker records and our records agreeing.

"Sandbox shows the strategy is profitable" and "Production may be enabled" are separate later decisions of the owner. Sandbox fills prove nothing about real fill quality.

## 2. Scope

In v1:
- One Webull account, Sandbox environment. Production code path exists but is closed by the gate (section 8).
- US common stocks only, regular session (09:30-16:00 ET) only, long only, at most `[risk] max_open_positions` open trades (1 in the shipped config; several positions, backlog X1, are built but off until the owner enables them).
- One active strategy (`price-action-v3` since 2026-11-16: `price-action-v1` plus a spike setup on fast movers), loaded as a swappable module.
- Broker-side STOP_LOSS protection; exit by the resting stop, by strategy EXIT, or by session flatten.
- Recording of every decision and all market inputs for later analysis.
- A small local API with state and operator commands, and a minimal status screen on top of it.

Not in v1 (see backlog): trailing stop and stop tightening, extended hours, shorts, several positions enabled, observers running live, replay of other strategy versions, reports, AI advisor, the macOS/iOS app, Production enablement.

## 3. Architecture

One Mac. One bot process (single writer), one SQLite database, one folder of daily market-data files.

```
Massive (REST + WebSocket market data)     Webull OpenAPI (HTTPS trading)
        |                                           |
  data/, runtime/massive_*              broker/webull/  <- only package importing the SDK
        |                                           |
  marketdata -> strategy (module) -> safety -> orders/protection/reconcile
        |                                           |
  data/capture/<day>/*.jsonl              store (SQLite, journal)
                                                    |
                                         api (127.0.0.1, read + commands)
                                                    |
                                         status screen (minimal)
```

Rules:
- Decisions run on one sequential loop: read event (quote, bar, broker observation, timer) -> decide -> write journal -> perform the side effect. Commit before effect.
- Plain SQLite: WAL, `synchronous=FULL`, `fullfsync=ON` on macOS. No custom storage engine, no native code.
- Bulk market data never enters the trading database.
- One OS file lock guarantees a single bot instance.

Modules (`src/tickr/`): `config`, `store`, `broker/` (interface, `fake.py`, `webull/`), `marketdata`, `strategy/` (interface + strategies), `safety`, `orders`, `runtime`, `api`, `cli`.

## 4. Configuration

- `config/bot.toml`: platform, risk, session and per-environment settings. `strategies/<name>/strategy.toml`: strategy values.
- Every key has a comment (what, unit, who reads it). Unknown or missing key = refuse to start. Values are frozen per run and written to the run record.
- Both environments define the same keys (tested). Nothing in Production inherits a Sandbox value.
- Credentials are environment variables named in config; only presence is checked.

## 5. Strategy platform

- The platform owns data, risk, orders, protection, timers and recording. A strategy owns only its analysis: it receives completed M1 bars and L1 quotes for a symbol and returns a decision: `IGNORE`, `WATCH(trigger, invalidation)`, `ENTER(price window, stop)`, `HOLD`, `EXIT`, each with the list of checks (rule, measured value, threshold, pass/fail).
- The strategy computes the stop and the quantity from configured risk; the platform only checks limits and refuses on breach. A strategy can only be stricter than the platform.
- The strategy owns every liquidity threshold (spread, session dollar volume, any later one) in its own `[liquidity]` section; the platform has none. Besides `evaluate`, a strategy exposes its liquidity rules as `quote_liquidity(quote)` and `session_liquidity(session bars)`, each returning checks; discovery applies the active strategy's rules to candidates, and `evaluate` applies them again, so an observer, a replay or a backtest keeps its own.
- Strategy identity = name + `version` from its file; recorded with every decision and trade.
- The interface must allow several strategy instances on the same data, each decision tagged with role `active` or `observer`. Only `active` reaches the safety layer. v1 runs only the active one.
- `price-action-v1` values: see `strategies/price-action-v1/strategy.toml` (breakout and impulse-continuation setups on M1 bars, VWAP/EMA9/EMA20 filters, ATR 14, relative volume at least 2.0, price window up to 1.0 ATR above trigger, cost rule, minimum stop distance).
- No look-ahead: a decision at time t must not change when bars after t are altered (tested).

## 6. Market data

- Discovery once per configured interval in every session the active strategy decides in (the regular one, and an enabled pre-market or post-market window it is listed for in `[strategy] extended_hours_strategies`, ranking and reading bars of that session): gainers, losers, top actives (`[massive] lists_size` each, built from Massive's whole-market minute bars of the stream by the model's list rules and its previous closes, `data.massive_lists`; a day without its previous-closes file has no lists); merge by `instrument_id`; platform checks of universe (exchange, currency, security type), quote validity (present, fresh, not from the future, 0 < bid <= ask) and bar availability, then the active strategy's liquidity rules (refusal cause = the strategy's failed check); M1 bars for candidates; L1 subscription for WATCH symbols and the open position.
- Broker work stays inside the per-route request budget (Sandbox: 30 per 60 s per route). Market data comes from Massive and carries no request budget, chunk size or slot cap; a read that fails stops the pass visibly (journaled with the error), never a silent cut.
- Each completed minute the positions' and WATCH symbols are evaluated first, with their own bars and history reads; only then, unless that left an order needing the loop, does discovery start (in the first loop pass of a minute, at least `discovery_interval_seconds` after the previous start) and are the candidates evaluated (review). Discovery runs on its own thread, one pass at a time, so the loop's broker work (Detail polling, stops, protection, commands) never waits for its reads: that thread only reads market data, appends capture records and keeps its bars reads; the loop collects a finished pass on a later pass, journals it (`discovery` with the pass's `seconds`, or `discovery-failed`) and writes its discovery.jsonl record. The candidates of a minute are evaluated on the first loop pass of that minute with no pass in flight, from the latest collected list; a minute that ends first gets none (`evaluation-stopped`, stage `candidates-late`), never a late evaluation of an old bar. A pass still in flight at a minute's first pass skips that minute; at the end of a run a pass in flight stops before its next request and is waited for at most `[runtime] discovery_stop_seconds`. One bars read serves discovery and the strategy: every bars read is kept with the time it was sent (local clock, before the request), and a candidate's kept bars are used when that read was sent after the minute was over; only the symbols missing are read. Like a direct read, this trusts the local clock: a bar the provider publishes late is absent, and the strategy decides on the previous bar. A discovery pass stopped early (delayed data) keeps the earlier candidates it did not reach. Discovery reads its quotes and its bars in one call each; the evaluation takes `[market_data] symbols_per_pass` symbols per step (positions first), each step one prior-session history call for its new symbols (Massive REST, one request per symbol), so a position never waits for the whole minute's reads. From `[market_data] history_preload_minutes_before_open` before the open (9:00 ET) the bot loads the history of the screeners' symbols (universe-filtered) in bounded batches on its own thread, building their running-series bases there (`history-preload` journal rows); nothing before the open decides or orders.
- Quotes keep provider time and receipt time. Decisions use bid/ask only, never mid or last, and only quotes not older than `max_quote_age_seconds` end to end. Delayed data means no entries. The bot-watched stop is the exception: its book is the live Massive subscription's latest NBBO on an up, caught-up stream, current whatever its age, because Massive sends a quote only when the NBBO changes.
- Stream health per symbol: fresh / quiet (transport up, no quotes) / lost (transport down). Quiet is not loss. Transport loss with a position open never closes it: the broker stop protects it in the regular session, entries are fenced (`market-feed-down`) and the owner is alerted.
- Recording from day one: every screener row, every M1 bar used, every L1 quote of subscribed symbols, with provider and receipt time, into `data/capture/<env>/<NY-date>/*.jsonl`. This is the input for later replay.

## 7. Risk and the safety layer

Numbers in `config/bot.toml` `[risk]`: planned loss 50 USD per trade; notional cap 1,000 USD per position; daily loss ceiling 5,000 USD on the net realized result of the New York day (winning trades offset losing ones; 1,000 / 5,000 since 2026-11-17); one position slot (`max_open_positions`; with several, every open trade's planned loss is reserved against the one daily ceiling, so the worst case of all stops filling stays inside it); quote age 5 s; 30 min per-symbol pause after a loss; no limit on the number of entries per day or per symbol.

Admission (all must hold; the first failure is the single recorded cause):
1. Trading gate open for the active environment.
2. Startup reconciliation done; latest broker read fresh; no unresolved exposure; no foreign exposure in the entry's symbol (or of unknown symbol); entry-stop flag clear.
3. Regular session, calendar known for today, not a half day, before last-entry time.
4. No own trade (position or working order) in the decision's symbol, so at most one trade per symbol; own open trades (each a working entry, a position or an exit in progress) below `max_open_positions`; no trade in the symbol closed at a loss today (New York date, as for the daily rule) within the last `symbol_cooldown_minutes_after_loss` (`SYMBOL_COOLDOWN`; an entry exactly at the end is allowed; a closed trade whose fill prices are unknown counts as a loss; turned off by `symbol_cooldown_after_loss_enabled = false`). Then the stop-out streak lock (backlog T11): once `stop_out_streak_limit` trades in a row closed today by their stop at a loss, no new entry for the rest of the day (`STOP_OUT_STREAK`; a winning or flat exit resets the streak, a losing exit that was not a stop fill leaves it; 0 = off, as shipped).
5. Executable quote fresh; setup still valid; price inside the window; price collar (backlog T10): the final limit no further than `[risk] entry_collar_bar_ratio` from the last completed bar's close and `entry_collar_quote_ratio` from the previous stream quote's ask, that quote no older than the window's quote age limit (`PRICE_COLLAR_BREACH`, recording both distances; a missing or unusable reference while either side is on: `PRICE_COLLAR_UNKNOWN`). Each side is off at 0, as shipped until the owner picks numbers from `tickr.research collar`. Entries only: exits and stops never pass admission.
6. Quantity at least 1; notional within cap; planned loss within limit; daily rule passes (today's net realized loss + open reservations + new planned loss <= ceiling); the weekly rule passes (this New York week's net realized loss after fees, Monday to today + open reservations + new planned loss <= `max_weekly_loss_usd`, `WEEKLY_CEILING`; 0 = off, as shipped; backlog T11); the entry's value (quantity x limit) fits the broker's day buying power, read at most `[risk] buying_power_max_age_seconds` ago, less the entry value of every open trade of ours (`BUYING_POWER_SHORT`; no read, a failed or old one: `BUYING_POWER_UNKNOWN`). Optional percent-of-equity limits (`[risk] planned_loss_percent`, `position_notional_cap_percent`, `max_daily_loss_percent`, 0 = off, shipped off) replace a USD limit by the smaller of it and the percent of the broker's net liquidation, so they only tighten; with one on, an equity read that is missing, older than `buying_power_max_age_seconds` or not positive refuses with `EQUITY_UNKNOWN` (never a fallback to USD; backlog X2). This part runs after check 7, so the balance is read only for an entry every other check admits, and at most one read is tried per `buying_power_max_age_seconds` whatever its outcome (a failing read is never retried per decision on the loop thread).
7. Request budget available for the entry AND the stops: the place budget must hold, after the entry's own request, the stops every working entry of ours and this one may need if they all fill in the same poll (`STOP_PLACES_PER_FILL`, 3 each: the entry's stop, a split at the scale-out boundary, and a cheap stock's piece told apart by quantity), so fills arriving together never wait on our own budget for their stops (Sandbox: 30 places per 60 s, so at most 7 entries working at once). Not reserved: a later fill of an entry already observed (up to 3 more places), closes, stop retries and forced exits; they share the rest of the window, and the place limit is per App Key, so a probe sending orders during trading takes from it too.

Tradability (backlog T8, `[risk] tradability_check_enabled`, off until `tickr probe-tradability` has answered): after check 7 and before the buying power part of check 6, the bot reads the symbol's instrument profile and trade instrument and refuses the entry when check 7's request budget cannot also hold those two reads (`TRADABILITY_BUDGET_UNAVAILABLE`, checked before anything is read), when Webull says HALTED (`INSTRUMENT_HALTED`), CLOSE_ONLY (`INSTRUMENT_CLOSE_ONLY`) or DENIED (`INSTRUMENT_DENIED`), when the profile status is one the Webull adapter lists as not tradable (`INSTRUMENT_NOT_TRADABLE`; the adapter turns Webull's words into a broker-neutral state), and when any answer is missing, unknown or unread (`TRADABILITY_UNKNOWN`). Exits never go through admission, so they are never blocked.

Operator controls (local API + CLI): `entry-stop set|clear` (blocks entries only, survives restart), `cancel-own-orders` (own entry orders only, never stops), `flatten` (closes own position through the normal exit path; from the API optionally one symbol), and from the API `stop-bot` (graceful stop that sticks until `tickr clear-stop`; with positions open, mode `close_and_stop` or `leave_open`) and `emergency` (entry-stop on, cancel own orders, flatten all); see docs/api.md.

## 8. Environments and the trading gate

`trading_gate(config)` is the single function deciding whether this process may send trading requests. It requires the active environment's `trading_enabled = true` and, where `requires_owner_authorization = true`, a valid owner authorization file. In v1 Production has `trading_enabled = false`. The only Production call allowed is the read-only trading calendar.

## 9. Orders, protection, exits

Order sequence:
1. Write the intent (symbol, side, type, quantity, prices, TIF, session, `client_order_id`, reservation).
2. Take request budget for the route.
3. Write the attempt.
4. Send exactly once (SDK retries off for trading calls).
5. Write the outcome: acknowledged / typed refusal / unknown.
6. Poll Detail until the order is seen; only Detail establishes state.

- `client_order_id` at most 32 characters, deterministic from (run, setup, leg, sequence), with a prefix separating bot and probe orders.
- Unknown outcome: keep the reservation, block entries, resolve by Detail + open orders + positions; never resend.
- Status map: SUBMITTED/PENDING -> accepted; PARTIAL_FILLED -> partial; FILLED -> filled; CANCELLED -> cancelled (fill may be > 0); FAILED -> rejected; EXPIRED -> like cancelled; anything else -> UNKNOWN: refuse, keep polling, block entries.
- Entry: LIMIT BUY, DAY, session CORE, at the top of the price window. Cancelled when the quote leaves the window or goes stale; never re-priced. The quote is the Massive stream's NBBO alone (the consolidated book, not one venue's), with no REST snapshot behind it. Any partial fill becomes a protected position.
- Resting entry (`Decision.rest_bars`): the same LIMIT BUY, allowed below the ask (a pullback buy). It works for at most `rest_bars` bars after the decision bar (`[risk] max_entry_rest_bars` caps it) and is cancelled then, at the last entry time, on a stale or missing quote, or once the ask falls below the window bottom; never re-priced.
- Scale-out: an ENTER may name `scale_out` shares; stops are then placed so that some of them cover exactly that part. A later EXIT with `quantity` (once per trade, entry no longer working) releases stops for exactly those shares, waits until Detail shows them ended and positions agree, then sends one MARKET SELL for them, never resent; the rest keeps its stop all along. A reduce is taken only when it is the planned `scale_out` and live stops cover exactly those shares (else refused, cause journaled as `reduce-refused`); if the stops no longer match exactly when the release is due, nothing is released and the reduce ends unsent. If a kept stop fills while the sale's stops are being released, the released shares are not stopped again at a price the market traded through: the fact is journaled and they are closed at market (exit cause `stop-filled-during-scale-out`). An exit during it hands over to the normal teardown; a refused sale ends it with the exit-refused fence.
- Protection: if Webull accepts an attached entry+stop order (OTO; to be proven by probe), use it. Otherwise after each fill observation place one SELL STOP_LOSS, DAY, for exactly the broker-confirmed filled quantity (Detail fills minus Detail sells; a positions read alone never sizes a stop or a sell). An entry fill may also be taken from the order history while several orders wait for Detail (`[orders] history_fill_poll_seconds`), but only when the same step's positions read holds at least the quantity the trade would then be expected to hold, so neither read alone sizes a stop; Detail still reads the order and stays the truth (a later Detail read showing less moves the fill back and the extra stop is trimmed). Protection counts only when the broker shows the stop working: its Detail, or the open-orders list showing it working as sent (one list read verifies every new stop; absence from the list proves nothing). Measure separately: fill -> fill observed, and fill observed -> stop verified. A rejected stop: retry per config, then exit and block entries, alert. A new stop identical to a live one of ours (same quantity and stop price), which Webull refuses as a duplicate, goes one tick higher; where a tick is at least `[orders] stop_split_tick_share` of the stop distance (cheap stocks), it is placed instead as quantity − 1 and 1 at the planned price, when both parts are new and the trade's stops stay within `max_stops_per_trade` (keeping room for one more observation while the entry works).
- Exit teardown: cancel stop -> confirm CANCELLED -> re-read held quantity -> send the closing order for exactly that quantity. Unknown cancel outcome: keep the stop, send nothing, alert. Stop filled during cancel: position closed, send nothing.
- Session flatten: working entries cancelled at last-entry time; position closed by the flatten time (market in regular session). One stop at a time is cancelled, across every trade: the next cancel goes out only once Detail confirmed the previous one, and the shares of a confirmed cancel are closed at once, never after another close's fill (working closes count as selling; the positions read may be below Detail by at most what they still sell). Shares a working close of the trade still sells are not owed a stop: no `unprotected` fence or `unprotected-position` alert for them, but the `closing:<trade>` fence (no alert) blocks new entries while that close works; a close not filled in `[orders] max_exit_seconds` alerts `exit-not-filled`, and once it ends its unsold shares are owed a stop again. Each stop's shares are without a stop or a sell for one poll, or, when working entries fill in the same poll, for at most `[risk] max_working_entries` + 1 polls, since their reads go first (Detail queue below; 21 s at 6 entries and 3 s, inside `max_unprotected_seconds`; the same holds for an exit; a stop whose cancel cannot be confirmed holds the others back only until the detail-unreadable fence). A trade holds at most `[orders] max_stops_per_trade` stops (each fill observation adds up to two, its own and a split at the scale-out boundary; with several slots, an entry still working when its trade holds that many minus two is cancelled; with one slot the entry fills to its size), so `max_open_positions x max_stops_per_trade x 2 x detail_poll_seconds` must fit between the flatten and the close-order cutoff (this counts no entry reads: entries are cancelled at the last-entry time, before the flatten), and with one reconcile pass inside `[session] flatten_grace_seconds` (start-time checks). At most `[risk] max_working_entries` entries work at once (a further entry is refused, `WORKING_ENTRY_LIMIT_REACHED`), and every one of them may fill in the same poll; their fills are read one per poll (an order-history read every `[orders] history_fill_poll_seconds` may show them all sooner; the check does not count on it until the history's page size is recorded, H2) and each fill's stops go out at once, and the next open-orders read verifies every new stop, so `(min(max_working_entries, max_open_positions) + 1 + [brokers.*] stop_listing_polls) x detail_poll_seconds` must not exceed `max_unprotected_seconds` less one poll (start-time check; `stop_listing_polls` is how many list reads a new stop may be missing from, 2 since probe T measured 3.1-3.8 s: 6 working entries at 3 s and 30 s; a stop missing longer, or while the list cannot be read, is read by Detail).
- Detail queue: one read per step serves every order, so no delay that matters may grow with the slot count. First, once per change, a live entry in a symbol whose positions read holds more than Detail explains (a fill that needs its stops), and once per cancel an entry whose cancel waits for Detail: at most `[risk] max_working_entries` reads, so entries filling together are never delayed by cancels or stop-outs; then, once per cancel, a stop whose cancel waits for Detail, and, once, a sent closing order whose trade holds more than its live closes sell (with split stops the next close waits for its fill); then, once per change, the other live orders of a symbol whose positions read disagrees with Detail (a stop-out Detail has not shown yet); then the common queue, oldest read first. A cancel, an exit or a flatten step therefore waits at most `max_working_entries` reads behind fills (test: `test_an_exit_during_working_entry_fills_waits_at_most_those_reads`). No closing MARKET order is sent outside the regular session (from `[session] close_order_cutoff_seconds` before the calendar's close, early close on a half day, until the next open): a bot started after the close keeps the broker stop, sets the operator fence `market-closed:<trade>` and alerts `flatten-after-close`; the operator flatten and emergency are refused then too.
- A trade is closed only when the broker is flat, the stop is CANCELLED or FILLED, and no own open order remains.

Reconciliation: positions and open orders every `reconcile_interval_seconds`; startup always reconciles first. Foreign exposure (manual trades) is never touched and alerts; it blocks only entries in its own symbol, or every entry while a foreign order's symbol is unknown, and does not count toward the position limit. Quantity mismatch: broker wins, entries blocked until explained (fence and alert); stops stay sized on the Detail quantity. When the broker holds more than Detail explains (foreign shares, e.g. bought by hand), an exit or the session flatten sells exactly the bot's own Detail quantity and never the extra shares, and not while an entry in that symbol is still working; when it holds fewer, nothing is sold and the Detail quantity stays protected.

## 10. Persistence

- One database per environment. Table `journal` (append-only: seq, time, run, kind, key, body JSON) plus state tables updated in the same transaction (runs, orders, attempts, positions, protection, reservations, risk_day, fences, decisions).
- Startup: lock -> load config -> open DB (migrate after backup) -> gate -> calendar -> broker account read -> full reconciliation -> resume a protected position if any -> start data.
- Migrations: numbered, forward only, tested. Before the first real order the DB may simply be recreated; after it, data is never discarded.
- One verified backup per trading day (`VACUUM INTO` + `integrity_check`), keep the latest.

## 11. Runtime and alerts

- Scheduled jobs (systemd timers on the server): `preflight` (calendar known, credentials and Telegram alert variables present, token usable, disk, config valid) before the session; `bot` started before 09:30 ET, no automatic relaunch after a crash, with one exception: from `watchdog_restart_before_flatten_seconds` before the flatten time (after the last entry time) the watchdog starts the bot job once a day when the bot is down while its database shows an open trade, so the bot's own flatten closes it (never while the operator's stop marker exists; the attempt is recorded before it is made); `watchdog` a separate read-only job (never the bot's lock, never a trading request, its own journal file), running at every hour (restarted by Docker after a crash, and that restart alerts), that checks the broker is flat after the flatten time, that the bot runs while a trade is open, and at any hour that the bot has not stopped without a clean stop and that the data disk has room; `api` always on, loopback only.
- SIGTERM: stop entries, cancel working entries, leave stops resting, close cleanly. Restart over an open position is refused unless the resting stop is verified first.
- Alerts (a Telegram message to the owner, and a line in the alerts feed file a Claude session waits on; every alert on both; app push comes later; the bot runs on a Linux server, so no alert channel depends on macOS; a failing channel is recorded and never stops the others): position without verified protection, stop rejected, closing order refused, unknown order status, foreign exposure, broker reads failing, daily ceiling reached, bot crashed or did not start, preflight failed, token needs confirmation in the Webull app, observers switched off, not flat after the flatten time (broker reads after flatten plus a grace still show an own position or order), closing order not filled within `max_exit_seconds` (nothing is resent), a close due outside the regular session (`flatten-after-close`, nothing sent, stop kept); the Massive market stream (book and trades of the bot-watched stop) not connected for `[alerts] fence_alert_after_seconds` (`market-feed-down`, entries fenced from the first check); from the API at its start: it holds a credential variable its container must not get (`api-credentials-unexpected`, feed only); from the API on its remote port: a client address used up its failed-authentication budget, or the address table is full (`remote-auth-blocked`, feed only); from the API, for each accepted entry-stop `off` or start-bot, the device by name, the port and the time (`risk-command-used`, feed only); from the watchdog: not flat after the flatten time (any position or open order), watchdog cannot check, bot down with an open trade, watchdog restarted the bot, watchdog restart refused, watchdog restart failed (the command failed, or after the restart a later check finds the bot still down or the broker not flat), bot down at any hour without a clean stop (`bot-down`), data disk below `disk_warn_free_mb` and again below `min_free_disk_mb` (`disk-low`; below `min_free_disk_mb` the bot also sets the `disk-low` entry fence, which clears itself at `disk_clear_free_mb`).

## 12. Local API and status screen

`127.0.0.1` only, Host/Origin allowlist. Read endpoints: `/status` (bot state, environment, strategy version, fences and the single entry-blocking reason, position with stop state, today's trades and result gross, data freshness). Command endpoints: entry-stop, cancel-own-orders, flatten; each recorded in the journal. The API contract is versioned and tested so the macOS app can be built against it later. The v1 status screen is one simple page over `/status`.

## 13. Testing

1. Recorded-shape tests: every reader is tested against real Webull responses in `tests/fixtures/webull/` (anonymised).
2. Fake broker at the adapter boundary scripted with: acknowledgements, timeouts with and without order creation, partial fills, cancel-vs-fill races, rejected stops, 429s, unknown statuses, foreign positions, stream loss. Crash-and-restart at every step between "intent written" and "terminal observed".
3. Pure-function tests for indicators, setups, sizing, daily risk, tick rounding, status map, session clock (DST, half days), no-look-ahead.
4. Invariant tests: no request to a host outside the allowlist; no secret value in logs or DB (planted canary); gate closed without authorization; no code path sends an entry without proven protection.
5. Sandbox probes with the owner present (stage 0 and stage 3).

## 14. Stages

Each stage is one or more PRs; the next starts after the previous merges.

| # | Stage | Done when |
|---|---|---|
| 0 | Probe broker facts (owner present, market hours) | Answered: are Sandbox quotes real time; does a 1-share LIMIT BUY fill; is OTO entry+stop accepted; is STOP_LOSS accepted and visible; cancel stop + MARKET close; non-empty positions/open-orders shapes. Done 2026-11-14: instrument profile security type (M1) and M1 bar format (M2). Responses saved as fixtures. |
| 1 | Skeleton | config loader + comment rule, SQLite journal, single-instance lock, fake broker, CLI `status`, CI. |
| 2 | Webull adapter | read account/positions/orders/Detail, place/cancel, host allowlist, request budget; recorded-shape tests green. |
| 3 | Protected trade on command | `enter 1 SYMBOL` does intent -> order -> fill -> stop -> exit -> reconcile in Sandbox; kill -9 mid-trade and restart resumes correctly. |
| 4 | Risk and session | admission checklist, daily risk, entry-stop, cancel-own-orders, flatten, 15:35/15:45 timers. |
| 5 | Data and strategy | discovery, bars, quote stream (Massive), capture files, strategy interface + price-action-v1, decision recording; historical M1 replay of the strategy as an evaluation tool. |
| 6 | Automatic trading | strategy ENTER wired to orders, scheduled jobs, alerts, local API + status screen; 5 clean trading days. |
| 7 | Later | Versions v1.1 to v6 in `docs/backlog.md`. Development does not wait for the 5 clean days: v1 is released and keeps collecting them while the next version is built. |
