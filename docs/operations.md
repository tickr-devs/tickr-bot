# Operations

Tickr runs on the Linux server (docs/deploy-server.md: the compose services, the systemd units and
timers rendered by `render-systemd`, the deploy, the secrets). This page is the runbook around it:
stopping the bot, exit codes, preflight, alerts, the end of the day and the watchdog. Manual
trades and the Sandbox probe day are in docs/manual-trade.md.

## Jobs

| Job | Unit | When | Relaunch |
|---|---|---|---|
| preflight | `tickr-preflight.timer` | `[runtime] preflight_start_local` on `launch_weekdays` | never |
| bot | `tickr-bot.timer` | `[runtime] bot_start_local` on `launch_weekdays` | never (a crash raises an alert) |
| watchdog | `tickr-watchdog.timer` | `[runtime] watchdog_start_local` on `launch_weekdays`; then runs at every hour, nights and weekends too | |
| nightly-fetch | `tickr-nightly-fetch.timer` | `[runtime] nightly_fetch_start_local` on `launch_weekdays` (half an hour after the extended close, when Massive has opened the day's bars: docs/backtest.md); refuses inside the bot's trading day and stops itself before the next pre-market open | never |
| api | `tickr-api.service` | always on, loopback only; holds no credential | Docker keeps it alive |
| chart-feed | `tickr-chart-feed.service` | always on, listens on no port; reads GET /chart's bars from Massive | Docker keeps it alive |
| backtest-ai | `tickr-backtest-ai.service` | always on, listens on no port; answers questions about the backtest of rules with Claude, never during the bot's trading day | Docker keeps it alive |

The bot job has one starter besides its schedule: near the flatten time the watchdog may start it
once a day (see "Watchdog", `watchdog-restarted-bot`). Times in `[runtime]` are wall-clock times
in the timers' zone (`[session] timezone`, New York). The calendar decides whether there is a
session: on weekends, market closures and half days (unless `half_days_enabled`) preflight reports
"no session today" and the bot job exits without starting the bot. The bot starts at the 04:00
ET pre-market open and runs through the post-market to the 20:00 ET extended close: outside the
regular session it only records the screener lists (see "Screener lists outside the regular
session") and never enters.

The bot job runs `python -m tickr.runtime run-bot`, which runs preflight again, then starts the
bot as a child process. `docker compose stop bot` sends SIGTERM; the supervisor forwards one
SIGTERM to the bot, whose handler only sets the stop-entries flag; the main loop then cancels
working entries, leaves resting stops at the broker and exits. If the bot is still running
`stop_alert_after_seconds` after the SIGTERM, the supervisor alerts `bot-did-not-stop` and keeps
waiting; Docker sends SIGKILL at `bot_exit_timeout_seconds` (`stop_grace_period`).

## Stopping the bot safely

Stop it from the apps (`POST /commands/stop-bot`, below): it is refused unless the bot is flat.
On the server by hand, `docker compose stop bot` (docs/deploy-server.md) sends SIGTERM; wait for
the `"record": "bot-exit"` line in its log (`"clean": true`). A `bot-did-not-stop` alert means
the bot is stuck: check orders and the position in the Webull app before doing anything else. A
resting stop stays at the broker either way; a working entry order may not be cancelled.

`tickr.cli run` (the bot job's command) recovers and reconciles, keeps the positions it owns
protected, acts on API commands (entry-stop on/off, cancel-own-orders, flatten), asks every open
trade to exit at the session's flatten time (at once when there is no session or no calendar;
see `flatten-after-close` for a start after the close),
and writes `data/status.json` on every loop pass. On SIGTERM it cancels working entries, leaves
stops resting and exits 0, or 5 if `shutdown_deadline_seconds` passed with work pending. Once per
completed minute in the regular session it runs the active strategy on the open position's
symbol, the strategy's WATCH symbols and the latest discovery candidates; ENTER decisions go
through the platform risk checks before any order is sent, and every decision is written to
`data/decisions/<environment>/<date>/decisions.jsonl`. Without a trading calendar it never opens
a trade and status shows `entries_not_wired`.

From the apps, `POST /commands/stop-bot` stops the bot the same way and makes the stop stick,
but only when the bot is flat: with a position open, an entry working, or a close in progress,
it is refused and the bot keeps running (send emergency or flatten first, wait for every trade
to close, then stop-bot). With positions open the apps ask "Close and stop / Leave open":
mode `close_and_stop` closes them in the bot and stops once flat (refused, bot running with entries paused, if a
close fails; after the stop, Start alone brings entries back unless you had paused them), mode `leave_open` stops at once and nothing closes them afterwards (docs/api.md,
stop-bot "Modes"). A
SIGTERM does not have this check: it leaves an open position under its DAY stop, and nothing
flattens it while the bot is down. When obeyed, the bot writes `data/<[runtime] stop_marker_file>` and every later start is refused (preflight
cause `stopped-by-operator`; no failure alert, but one `operator-hold` reminder a trading day) until you run `tickr clear-stop`, or press Start in the app (`POST /commands/start-bot`,
which removes the marker and asks the host to start the bot container). See docs/api.md,
"Commands" and "Start-bot".

## Moving between paper and live

Live trading is turned on and off in the apps ([live-control.md](live-control.md)). The bot moves
by itself: it opens nothing new, and once nothing of its own is open it writes or deletes `[live]
environment_file` in the data folder and restarts in the other environment. The watchdog and the
API follow within seconds. A pause of new entries goes along.

- It does not move: something is still open, or a money limit changed and waits for your
  confirmation in the app. Home and the Trading mode card say which.
- Never edit or delete the environment file by hand: the bot's switch, not the file, says whether
  Live is on, and after its next start the bot moves again to where the switch says.

- **It stays on "Turning off"** because the account Live ran on is gone, or its key was removed or
  replaced, so no read can show that nothing is open there:
  1. If its key is still connected, remove it on the site at once. While a key for that account is in
     place, or its state is unknown or changing, the command below refuses.
  2. Look at that account in the broker's app, if it still opens, and close what it holds.
  3. Stop the bot, then `tickr give-up-live <environment>`. It lists the open trades and orders of
     the bot's records and asks for the environment's name. Then it closes those trades and ends
     those orders in the records only: it reads nothing at the broker and sends no order.
     `close-gone` is not needed, and would ask the account of the new key. The trades close as
     `gone-at-broker-closed-by-operator`, with their money unknown.
  4. Start the bot: it goes back to paper.

## Exit codes

`python -m tickr.runtime preflight` and `run-bot`:

| Code | Meaning |
|---|---|
| 0 | ready (preflight) / bot exited cleanly (run-bot) |
| 1 | a check failed (alert sent); for run-bot also "bot killed by a signal" |
| 2 | config invalid (alert sent if `[alerts]` itself is readable) |
| 3 | no session today (not a failure, no alert) |
| other | run-bot: the bot's own non-zero exit code (alert "bot-crashed") |

Every run prints JSON lines (`"record": "preflight" | "alert" | "bot-exit"`) to the job log.

## Preflight checks

1. Config valid: loads, every key commented, active strategy file present, job schedule valid,
   and `[orders] shutdown_deadline_seconds` < `stop_alert_after_seconds` < `bot_exit_timeout_seconds`.
1b. The running code version is known (cause `code-version-unknown`): in a checkout the git commit
   it runs from (`-dirty` when a tracked file under `src/` or `strategies/` differs from it; config edits are tagged by the run's config digest instead), in the Docker image the
   `TICKR_CODE_VERSION` it was built with (`docs/deploy-server.md`). `tickr run`, `trade` and the
   stop-replace probe refuse to start without it too: every run and every trade records it.
   `resume`, `exit-all` and `clear-fence` never refuse for it (closing a position must always
   work): they record the run without a version and print the cause.
2. Data folder exists; free disk on it at least `[runtime] min_free_disk_mb`.
3. Calendar knows today (New York date).
4. Credential variables named in the active `[brokers.webull.<environment>]` table are set. Only the names are
   checked and reported, never the values.
5. The main alert channel, `[alerts] main_channel`, is set up (cause `alert-channel-missing`):
   Telegram, that is `[alerts] bot_token_variable` or `chat_id_variable` is set, or the apps' push.
   The same on every operating system; without it the start is refused, because nobody could be
   told. Presence only, never the value. With the push as the main channel an iPhone or iPad whose
   sign-in holds must be registered for alerts (cause `alert-push-no-device`, or
   `alert-push-unreadable` when a file that says so cannot be read), unless a trade is open, so a
   restart always goes back to guarding a position; whether that phone's
   settings allow notifications cannot be checked from here.
6. When Telegram is set up, both of its variables are set (cause `alert-telegram-missing`).
7. Broker token folder `<data_dir>/<token_dir>` exists (cause `token-dir-missing`) and is closed to
   other accounts on the machine, no group or other permission bits (cause `token-dir-open`;
   `chmod 700` it). The SDK writes its token file there with default permissions. Only POSIX mode
   bits are checked.
7b. No operator stop marker (cause `stopped-by-operator`): a stop-bot command from the apps
   left `<data_dir>/<[runtime] stop_marker_file>`; `tickr clear-stop` removes it.
7c. The database, when it exists, holds runs of this environment only (cause
   `database-other-environment`; `database-unreadable` when it cannot be opened). Each environment
   has its own file (`[environments.<name>] runs_database_file`), so moving between paper and live
   needs nothing moved aside; the apps show the days of the environment the bot runs in.
8. The active strategy builds and `[market_data] history_sessions` covers its history need. A
   failure is reported, but the bot still starts with entries off so it can protect positions.
9. Broker token usable (only when no earlier check blocks the start and today has a session):
   the Webull SDK creates or checks the token. If Webull says it is PENDING, preflight alerts `token-needs-confirmation`
   and waits up to `[brokers.webull.*] token_check_duration_seconds` for you to approve it in the
   Webull app. INVALID, EXPIRED, not approved in time, or any other token error fails the check
   with cause `token-unusable`. Where Webull has token checking off, this is one config read.
   `tickr run` alerts the same way (journaled as an `alert` record) if its token waits.

All checks are reported; the first failure is the recorded cause.

## Database migrations are one way

A release whose code adds a database migration (`MIGRATIONS` in `src/tickr/store.py`) upgrades
the shared database the first time its bot opens it, after a verified backup
`tickr.pre-v<N>.sqlite3` next to it. There is no downgrade:

- **Rollback past a migration is refused.** An older release's preflight refuses a database
  newer than its code (`... has schema 5, this code knows 4: update the code`), so `rollback` and the
  emergency switch-back fail. Going back means restoring the `pre-v<N>` backup by hand, which
  loses everything the newer bot recorded since; ask the owner first.
- **Install it together with the bot restart.** Until the new bot has migrated the database,
  the API of the new release reads the old schema and refuses history (`database schema v4,
  this API reads v5`); an old API on a migrated database refuses the same way. `release`
  restarts bot and API together; a hand restart must do both.
- Migration v5 (2026-11-16) adds `orders.exact_fill_price` (exact fill prices from the
  account's cash activities, read by the realized loss): one way like every migration.
- Migration v6 (2026-11-16) adds `orders.fees_usd` (the broker's fees per finished order, counted
  by the daily loss rule): one way as well.
- Migration v7 (2026-11-16) adds `orders.net_cash_usd` (an order's settled cash amount from the
  account's cash activities): one way as well.
- Migration v8 (2026-11-16) adds `trades.entry_rest_until` (until when a resting limit entry may
  work): one way as well.
- Migration v9 (2026-11-16) adds the trade's scale-out columns (`scale_out_quantity`,
  `reduce_quantity`, `reduce_cause`, `reduce_state`): one way as well.
- Migration v11 (2026-11-25) adds `orders.operator_resolved_at` (an order the operator resolved
  with `tickr resolve-order`): one way as well.


## Device addresses before a rollback

While `[api] device_addresses_enabled` is true the device list (`remote-devices.json`) keeps each
sign-in's address. A release from before those fields refuses that file, and every device then
answers `503`. To go back: set the switch to false on the running release, restart the api, let
one request drop the kept addresses (`docs/api.md`, "Device addresses and places"), and only then
roll back.
## Switching the trained model on

The model is off (`[model] enabled = false`). While it is on it decides in the active strategy's
place, and the observers do not run. Before the switch:

1. The image has the model libraries (the `model` extra). Without them the model's process ends with
   `model_libraries_missing` and the bot makes no entries.
2. Both bundles lie under `<[run] data_dir>/<[model] bundles_dir>/`, named in `[model] bundle` (entry)
   and `exit_bundle`. Each manifest carries its `decision` rules: the levels, the stop, the exits and
   the sessions the version was evaluated in (`tickr.model.rules`). The exit bundle names the entry
   bundle it was evaluated with; another pair refuses (`bundles_not_a_pair`). To change a rule, make
   a new version. Change versions, and switch the model on, while the bot holds nothing: a trade
   that another version or a strategy opened, or a manual one, gets no exit from the model, and
   while it is open the model enters nothing. The owner is told, the apps' status shows
   `model_version_open` (docs/api.md), `model-version-held` in the journal
   names the trades; their stops and the flatten stay. New files under the same names need a restart
   (`bundles_changed`).
3. `[model] live_wait_after_minute_seconds` is set from a measurement on the live stream, and
   `live_marker_quote = true`.
4. For the pre- and post-market the entry bundle names these sessions **and** `model-l1` is in
   `[strategy] extended_hours_strategies`.
5. `[model] enabled = true`, then a restart before 03:30 New York: the process must see the day's bars
   from 04:00. After a later start there is no model that day (`started_after_open`).

`config.load` refuses the switch and names each empty key. A bundle that does not verify, or has no
rules, leaves the bot without entries: `strategy-not-loaded` in the journal has the cause. A failure
during the day is journaled as `model-scores-failed` with its cause, alerted and shown in the apps'
status (`model_no_scores`); open positions stay
under their stops and the flatten. To switch the model off: `enabled = false` and a restart,
while the bot holds nothing: the active strategy decides the exits of what is open.

## Everyday commands

The server's commands (logs, a preflight now, stopping a job) are in docs/deploy-server.md.

To look at the apps with a full made-up day, turn on "Demo day" in their Settings: the apps carry
it with them and need no bot (docs/demo.md). To serve the same day from a
real bot on a simulated exchange (never Webull, its own folder): `tickr demo`, same document.

News delay probe (backlog R34; read only, needs only the Massive key): in a
Terminal, `set -a; . ~/.config/tickr/env; set +a; tickr probe-news-delay`, left running all day
(Ctrl-C stops it). Every `[massive] news_probe_poll_seconds` it lists Massive's general news, Benzinga news and
earnings and appends each new or changed record, with its published / last_updated time and our
receipt time, to `<data_dir>/massive/news-probe/<New York date>.jsonl`. Delay of a `new` record =
`received_utc - published` (at most; it arrived after `previous_poll_sent_utc`). Lines of the
first poll are `baseline` and time nothing.

Revision poller (off): with `[massive] revision_poll_enabled = true`, `tickr
poll-revisions` (same environment as the probe) keeps every version of each Benzinga earnings report
and news article it receives under `<data_dir>/<revision_store_dir>`, with the poll coverage in
`coverage/`. A failed poll or a restart leaves a typed gap there; `revisions.write_l1bz` refuses a
range that touches one.

## Feed-arrival measurement (one trading day)

Read-only: no orders, no model. It records when Massive's minute bars (every symbol, every
correction) reach this machine, plus every stream drop. Start it before 04:00 ET in its own terminal; it
ends by itself at 20:05 ET (`[massive] arrival_tail_seconds` after the close), or on Ctrl-C.
Only one process should hold a Massive stream, so nothing else may stream Massive meanwhile.

```sh
cd ~/Development/Tickr && source .venv/bin/activate && set -a && . ~/.config/tickr/env && set +a && tickr probe-feed-arrival
```

The capture is `data/massive/arrival/<date>/arrival-<HHMMSS>.jsonl.gz` (a restart adds a file;
the report reads them all). The next morning, once Massive has published the day's flat file:

```sh
tickr report-feed-arrival 2026-11-27 > arrival-2026-11-27.txt
```

It prints per session the bar delay after the minute's end, what share of the file's
symbol-minutes had arrived at each `[massive] arrival_report_points_seconds` (present, late,
lost in a gap, never streamed; minutes without a trade are not in the file and are never counted
as missing) and corrections. `--flat-file PATH` uses a file already on disk. The report points
are report columns only; no guard reads them. Keep the machine's clock synchronised (NTP):
delays are measured on its wall clock.

When the run reaches the extended close it also keeps the stream-built day:
`data/massive/stream_days/<date>.csv.gz` (the flat file's bar columns as the model's `DayBars`
holds them at the end, plus each row's first and last receipt and its correction count) and
`<date>.gaps.json` (drops, and the hours the recorder was not running). Once the flat file is
published, compare the two (report only):

```sh
tickr compare-stream-day 2026-11-27 > stream-day-2026-11-27.txt
```

Per session it counts symbol-minutes equal in every column, different (which column, by how
much), only in the stream and only in the file, with the minutes a gap may have touched counted
apart.

The running bot makes the same captures by itself on its own stream connection
(`[massive] arrival_log_enabled`): `arrival-<HHMMSS>-bot.jsonl.gz` in the same folder, one per run
and New York day, bars and drops with the wall-clock receipt. `report-feed-arrival` reads them like the probe's;
only the probe writes the stream-built day `compare-stream-day` needs.
Nothing deletes them; the size is estimated at 50 MB a day and has not been measured on a live
day. A failed write ends the recording for that run and shows as a stream error
`bar-arrivals-error` in the journal; bars, lists and trading go on.

The bot also keeps the day's stock types under `data/massive/security_types/`: what the lists' read
of Massive's ticker table returned that day (type, exchange, company ids). Massive's table only
answers with today's types, so these files are the only record of the types known on a past day.

## Disk upkeep: `tickr maintain`

What grows under `data/`, per environment and New York date: `capture/<env>/<date>/`
(`quotes.jsonl` is by far the largest; then `bars.jsonl`, `screener.jsonl`) and `decisions/<env>/<date>/decisions.jsonl`. The database (`tickr.sqlite3`)
grows slowly and is never pruned: the journal is the audit trail. `history/` is a cache of
prior-session bars, the backup folder keeps one file, `watchdog.jsonl` gets a few lines a day;
the containers' logs are rotated by Docker (compose.yaml `logging`).

On the server it runs every weekday evening by itself: the `tickr-nightly-fetch` unit starts the
compose job `maintain` (`maintain --apply`) after the previous-closes job and before the fetch;
its output is in that unit's journal (`journalctl -u tickr-nightly-fetch`). It runs beside the
bot process: it touches only finished days and caches the bot no longer reads, under its own lock
(`maintain.lock`, so two runs never overlap). While the bot runs, the database checkpoint is
passive (never waits on the bot's writes); when the bot's lock is free, the run holds it too, so a
bot job starting meanwhile is refused until it ends, and the checkpoint truncates the WAL. By
hand:

```sh
.venv/bin/python -m tickr.cli maintain          # dry run: prints what it would archive and why it keeps the rest
.venv/bin/python -m tickr.cli maintain --apply  # does it
```

- Each `*.jsonl` of a finished day folder is gzipped in place to `*.jsonl.gz` (written, read back
  and compared, then renamed; the plain file goes last). Research, the API's `/bars` and `/days`,
  and `export_replay_bars` read both forms; give research tools the plain name or the `.gz` name.
- A day folder is kept (one printed cause) when it is within the last `[run]
  maintain_keep_sessions` sessions before today (today included), on or after the day of a trade
  still open in the database, without its `day-end` journal row, or when a plain file sits beside
  a `.gz` that is unreadable or holds other bytes (look at both, remove the wrong one).
- Chart cache (`chart/<env>/<SYMBOL>/<date>.json`, written by the API): day files older than
  `[chart] cache_max_age_days` are deleted (the dry run counts them); symbol folders stay.
- History cache (`history/<env>/<date>/`, the bot's prior-session bars): day folders older than
  `[market_data] history_cache_max_age_days` are deleted whole; the bot only reads today's
  folder. A folder holding anything but cache files (`<SYMBOL>-<n>.jsonl`, `.partial`), a
  symlink or a subfolder is kept with a printed cause.
- Old archives: only when `[run] maintain_archive_max_age_days` is above 0 (shipped 0: never).
  A capture or decision day folder older than that many days and outside the last
  `maintain_keep_sessions` sessions, whose files are all `*.jsonl.gz`, is deleted, under the same guards as archiving (open trade, missing `day-end`). Captured days
  feed replay and research: deleting them loses that evidence for good.
- Both delete steps are planned before anything is archived, so the dry run lists exactly what
  `--apply` deletes, and today is never touched.
- `--apply` also runs a SQLite WAL checkpoint; it deletes no row and never vacuums.
- Refused (exit 3, nothing touched) while the bot holds its lock, when the calendar cannot count
  the sessions, or when the database is missing or has another schema. Exit 1 means one file
  failed to archive or delete: the run stopped there and what is left stays for the next run.

## Diagnostics bundle: `tickr diagnostics`

Read-only and safe while the bot runs. It writes one zip you can send on without reading it
first:

```sh
tickr diagnostics --out ~/tickr-diagnostics.zip [--days N]     # --out must not exist yet
```

`--days` defaults to `[run] diagnostics_days` (7). The zip holds, from an explicit allow-list
(`src/tickr/diagnostics.py`): `version.txt` (the code version), `config/<name>.toml` (the config in
use and the repo's known config files next to it; no other file of that folder), `logs/*.log` and rotated `*.log.N` files from
`<data_dir>/<[run] diagnostics_logs_dir>` changed in the last N days, `alerts.jsonl` (the feed
lines of the last N days), `database.json` (schema version and the row count of each table, never
a row), `status.txt` (what `tickr status` prints) and `manifest.json` (every file with its size).
It never opens the environment, env files, the secrets file, token folders, authorization files,
APNs keys, the account file, capture or decision files. On the server see docs/deploy-server.md,
"Diagnostics bundle". Preflight is not part of the bundle (it reads the environment); run `tickr status` or
the preflight job as usual.

## Alerts

`python -m tickr.runtime live-activity-test` shows a test Live Activity on every iPhone that
registered for one (an open day with no position), pushes `[live_activity] test_updates`
priority 5 updates (update n shows n cents as the day's result) and ends it, each step
`test_seconds` after the last. It prints one JSON line per step (`sent` and `failures`, devices
by hash only; an update also its number and `sent_at` in unix seconds) and exits 0 when every
step reached a device. The iPhone log (`liveactivitiesd` "Publishing event: timestamp:", the
push's own time, at the moment it arrived) gives each update's delivery delay on a locked phone,
which sizes `keepalive_seconds` and `stale_after_seconds`. It refuses while a real activity is live and
never touches the publisher's state file. On the server, like the test alert:
`$C run --rm preflight python -m tickr.runtime --config /app/config/bot.toml live-activity-test`.

`python -m tickr.runtime live-activity-channel-probe` measures how often APNs takes Live Activity
broadcasts on one channel (Apple publishes no limit). For each APNs environment of the app's
push-to-start tokens, priority 10 and then 5, and each `[live_activity] probe_intervals_seconds`,
it makes a channel that no card listens on, sends `probe_pushes` flat updates that far apart,
deletes the channel and prints one JSON line: `taken`, `throttled` (answered 429),
`first_throttled` (the push number of the first 429) and `other` answers (channel ids by hash
only); a channel is deleted also when the run is stopped midway (Ctrl-C or a stop signal). It
refuses while the state file says a card is live, reads it again before each push and stops
(deleting that step's channel) once a card goes live, so their pushes never share a window; it
never writes that file. On
the server:
`$C run --rm preflight python -m tickr.runtime --config /app/config/bot.toml
live-activity-channel-probe`.

`python -m tickr.runtime alert <kind> <text>` shows one alert. Kinds (spec section 11):
`unprotected-position`, `stop-rejected`, `unknown-order-status`, `foreign-exposure`,
`broker-reads-failing`, `stream-lost-with-position`, `daily-ceiling-reached`, `bot-crashed`,
`bot-did-not-start`, `bot-did-not-stop` (added in review), `preflight-failed`, `token-needs-confirmation`,
`exit-refused`, `observers-stopped`, `strategy-not-loaded` (no entries this run: the active
strategy or its settings version was refused), `not-flat-after-flatten`, `exit-not-filled`,
`flatten-after-close`, `market-feed-down`, from the API `api-credentials-unexpected`, `risk-command-used`, `device-session`,
`account-recovery`, `auth-authority`
and `remote-auth-blocked` (an address used up its failed-authentication budget on the remote port,
docs/api.md); the API holds no Telegram credential (deploy-server.md, "The API holds no Webull
credential"), so it writes them to the feed and the watchdog relays them to Telegram and push, marked
`RELAYED from the API:`, within `[runtime] watchdog_bot_check_seconds`. Each is its own message,
except blocked addresses. Those blocked after failed token checks (internet scanners) wait for one
summary a day, at `[runtime] blocked_addresses_summary_local` (New York time), with the number of
blocks and addresses and the first one; a day without any sends nothing. Those blocked after
failed pairing or sign-in codes come at once, one message per check with the first and a count of the
others. All are in `data/alerts.jsonl` and api.log. "Every new address refused" (a full table) is
always its own message, at once; and from
the watchdog `watchdog-not-flat`, `watchdog-cannot-check`, `bot-down-with-open-trade`,
`watchdog-restarted-bot`, `watchdog-restart-refused`, `watchdog-restart-failed`, `bot-down`,
`disk-low`, `operator-hold`. Every alert goes to
Telegram (`[alerts] bot_token_variable` and `chat_id_variable`, in the server's secrets) and to
the alerts feed below, unless the owner's routing turned its kind off on a channel (PUT
/alerts/routing, file `[alerts] routing_file` under `data_dir`; docs/api.md, "Notification
settings"). Critical kinds cannot be turned off, the feed always gets every alert, and deleting
the routing file turns everything back on.
The Telegram message is sent on a background thread, so the bot's loop never waits for the
network; its result is journaled as its own `alert` record (`"channel": "telegram"`) once known.
An alert counts as shown, for repeat suppression, when either channel delivered it. Every alert
is also journaled (the bot's, the watchdog's or the job log), whatever the channels did.
The same kind and text inside `[alerts] dedupe_window_seconds` is shown once; every occurrence is
still recorded (in the bot's journal, the watchdog's journal, or the job log for these commands).

### The alerts feed: Claude learns of an alert too

Every process that alerts (bot, supervisor, preflight, watchdog, API) also appends one JSON line
per alert, `{"at", "title", "text"}`, to `data/alerts.jsonl` (`[alerts] feed_file` under
`[run] data_dir`; the title holds the kind, as in the Telegram message). A `device-session` line
of a sign-in also has `"device"`, the public family id of that sign-in, which the watchdog's relay
reads to leave that sign-in's own app out of the push. A Claude session
(the live-bot monitor) waits on that file in the background and wakes at the first new line, so
the project chat hears of a crash within seconds, not only the owner's phone:

```sh
f=/srv/tickr/data/alerts.jsonl   # on the server (the data folder)
n=$(wc -l < "$f" 2>/dev/null || echo 0)
until [ "$(wc -l < "$f" 2>/dev/null || echo 0)" -gt "$n" ]; do sleep 5; done
tail -n +"$((n + 1))" "$f"
```

It reads only that file (no credentials, no environment). After each wake it reports the new
lines and starts waiting again. The feed works only while that session runs; Telegram
does not depend on it. A feed line that cannot be written (a full disk) is recorded as
a failed `feed` channel like any other.

### `risk-command-used`

The API raises one of these for every accepted command that raises risk: `entry-stop` with
`off` (entries allowed again), `start-bot`, and a broker key entered, chosen or removed on the
site (also when its answer was lost and it may have been carried out). The alert names the paired
device or browser (the name
`python -m tickr.api devices` lists, or `local` for the local port), the port (local or
remote) and the time; never a token. If you did not do this, the device's token is stolen or
the phone is not yours: revoke that device now (`python -m tickr.api revoke --name <device>`),
then pair again. Refused commands raise nothing. The watchdog relays it to Telegram and push.

### `device-session`

The API raises one of these whenever a device signs in with an account grant (`POST /session`: the
device name, the account and app), signs out (`DELETE /session`), or is signed out by
the bot because a refresh token that was already used came back (from a blocked address too) or its
sign-in expired (docs/api.md, `POST /session/refresh`). It also raises one, at most once in
`[api] bound_session_alert_seconds` per sign-in, when a bound sign-in's refresh token came without
the device's key: a copy of the token exists; it was refused and the device stays signed in. Revoke
the device and sign in again to make the copy worthless for good. Each alert names the device and
the time, never a token or grant.
A sign-in you did not make means someone holds your passkey or tickr-auth's signing key:
revoke the device now (`python -m tickr.api revoke --name <device>`) first, remove that passkey and add a new one in tickr-auth, and set `remote_signin_accounts = []` until it is understood.
Emptying the accounts only refuses new sign-ins: a device already signed in keeps its tokens
until it is revoked, so revoking comes first. A device
signed out for a reused refresh token is either a copy of that token in use, or the app lost the
answer to its own refresh (a dropped connection); sign in again on the device, and if it happens
again without a network fault, treat it as a stolen token. It cannot be switched off and goes to
the alerts feed; the watchdog relays each one to Telegram, marked `RELAYED from the API:` with the
API's time (`runtime/watchdog.py`, `Sentinel.relay`), and pushes it to every app but the sign-in
that just happened (the feed line's `device`, that sign-in's public family id): the push tokens
it registered get no notification of what it did itself, while the owner's other devices,
a later sign-in under the same name, and Telegram still get it. The push sender (bot or watchdog) writes
the same kind of line when a signed-in device stopped refreshing and its push tokens are dropped
("signed out: it stopped refreshing"): that device gets no alerts until it signs in again; it is
expected for a device you no longer use, and needs nothing else.

### `account-recovery`

The API raises one when tickr-auth says that a self-service recovery of an account was started
(`POST /internal/recovery`, or with the fetched revoke events where `[api] revoke_pull_url` is set;
docs/api.md): somebody opened the link sent to the account's mailbox.
It names the account, the browser and system it was started from and when the wait ends. After that
the mailbox gets a link that sets up a new passkey, and every signed-in device is signed out. If
that was not you, cancel it before then: in a signed-in app with Face ID or Touch ID, with the
cancel link in the email, or by signing in with a passkey or the password and code; then change
the mailbox's password, because somebody else can read it. It cannot be switched off and goes to the
alerts feed; the watchdog relays it to Telegram and push like `device-session`. The end of a
recovery raises nothing. When the alert says that the API's file of recoveries is unreadable, no app
can show or cancel one: remove `[api] account_recovery_file` from the data folder. A bot that
fetches gets every open recovery again with its next fetch, and nothing is restarted; on
tickr-auth's own server restart tickr-auth, which then says each of them again.

### `auth-authority`

While `[api] auth_sync_enabled` is true the API raises one each time its standing with
tickr-auth's authority as a whole changes (api/authpoll.py, after each snapshot poll). It names
causes and counts, never an account:
- *no authority checkpoint is set up* (`uninitialized`): every tickr.bot sign-in is refused
  until the first enrollment (docs/auth.md, `auth-sync-enroll`);
- *cannot be read or written* (`checkpoint_unreadable`): check the file and its folder, then
  restart the API;
- *distrusted* (`generation_changed`, `snapshot_conflict`): tickr-auth now speaks for another
  store or contradicts what it said, so every account is refused until an operator recovery;
- *no snapshot applied recently* (`snapshot_stale`): tickr-auth is down, slow or refused; it
  clears by itself once a snapshot applies;
- *accounts blocked*, by cause and count (`account_missing`, `version_lower`): only those
  accounts are refused, until an operator clears them;
- *reconciled again*: the earlier refusal ended.

A bot that fetches its revoke events (`[api] revoke_pull_url`, api/revokepull.py) raises it too:
- *security changes of the account do not reach this bot*, with the cause, and once when they do
  again: check tickr-auth, and after `no token` or `HTTP 401` make a new token
  (`python -m tickr.api events-token`);
- *this bot's user is being removed*: nothing to do. It buys no more, sells by its own rules and
  its broker key is deleted once the account is flat (docs/auth.md, "Invites");
- *this bot's user is being removed, but the removal of its broker key does not start*, with the
  cause, after `[api] revoke_pull_alert_seconds` of trying: the bot may go on buying, so pause it,
  then check that `[api] web_broker_keys_enabled` is on and the credentials worker runs
  (docs/broker-keys.md). Each fetch tries again; the alert above says that it started.

A restart of the API repeats a standing refusal once. It cannot be switched off and goes to the
alerts feed; the watchdog relays it to Telegram and push like `device-session`.

### `broker-reads-failing`

Entries are refused while a positions or open-orders read fails (`broker-read-failed`, or
`broker-read-failed:open-orders`, which only a successful reconciliation clears). The bot
still reads order Detail and keeps the stops; it closes no trade and sends no closing order
until positions can be read again.

### `unknown-order-status` on a closing order or stop

A sell whose send outcome is unknown is not given up on while the account holds fewer shares
than the bot's orders explain: it may have filled. If the alert stays, look in the Webull app.
If the shares were sold there by hand and the bot's order never arrived, the bot keeps waiting
for it and the rest of the position may have no stop: close it in the Webull app.

### `quantity-mismatch`

When the account holds more of the bot's symbol than its orders explain (shares bought by hand),
an exit or the flatten sells only the bot's own shares; the trade then stays `exiting` until the
foreign shares are gone, so entries stay blocked, `stop-bot` is refused and the protection busy
cause says "exit in progress": sell or explain the extra shares in the Webull app.

### An `order-conflict`, `order-missing` or `status-unknown` that never ends

Some broker answers can never be settled by another read: a row that cannot be the bot's order
(`order-conflict:<order>` saying for example "broker shows 20 filled of 2"), an acknowledged
order that Detail says does not exist (`order-missing:<order>`), or a status the bot does not
know (`status-unknown:<order>`). The bot records nothing from such a row, its trade cannot
close, and entries stay blocked across restarts. To end it:

1. Look at the symbol in the Webull app. Close any shares in it and cancel every open order in
   it, so the account is flat in that symbol and the order is gone from the app's open orders.
2. Stop the bot (`docker compose stop bot` on the server).
3. `tickr resolve-order <order>`, with the order id the fence names (without `/listed`).
4. Start the bot again (Start in the apps).

The command does not reconcile or step first, so it sends no order. It reads the broker again
and refuses (exit 1, the cause printed, nothing changed) unless Detail still cannot settle the
order, every other live order of the trade is unsettled the same way or shown ended (recorded as
shown), and the account holds no shares and no open order in the symbol. Then it marks those orders resolved (the evidence is in
the journal as `order-resolved-by-operator`), clears the fences only a read could clear, and
closes the trade as "resolved by the operator". What the trade made or lost is unknown, so the
daily loss rule refuses new entries for the rest of that New York day and, with
`[risk] max_weekly_loss_usd` on, the weekly loss rule for the rest of that New York week; run it
after the day's trading when you can. If the broker later shows the order working again, the bot takes it back
as its own and fences `resurrected`.

### Open trades the broker's account no longer has (a paper account reset)

A reset of the Sandbox account in the Webull app gives it a new id: the bot then trades the new
account (`follow_account_class`), which holds neither the old positions nor their orders or
history. Their trades stay open (`quantity-mismatch:<trade>`, `watch-blind:<trade>`), entries
stay blocked, `sold-by-hand` refuses (it needs the sale in the history), and the server deploy
refuses because the database holds open trades. To end them:

1. Stop the bot (`docker compose stop bot` on the server).
2. `tickr close-gone <trade> [<trade> ...]` with the image the next release runs.
3. Start the bot again (or deploy).

The command does not reconcile or step first, so it sends no order. For each trade it refuses
(exit 1, the cause printed, nothing changed for that trade) unless the traded account holds no
shares and no open order in the symbol and every live order of the trade is one a fresh Detail
read cannot settle (in a reset account: not found). Then it marks those orders resolved (journal
`order-resolved-by-operator`), clears the fences only a read could clear for them and the
trade's own fences a close clears (`quantity-mismatch`, `watch-blind`, `extended-exit-slow`,
...), and closes the trade as `gone-at-broker-closed-by-operator`. A trade that held shares our
records do not show sold has its filled entry marked resolved too: how the shares left is not
known. Every closed trade that held shares therefore makes that New York day's money unknown,
so the daily loss refuses entries for the rest of that day and, with `[risk]
max_weekly_loss_usd` on, the weekly loss for the rest of that week: run it on the day of the
reset, before midnight New York time. Operator fences (`stop-rejected`, `exit-refused`,
`replace-unresolved`, ...) stay until two reads in a row of the running bot show no unknown sell order
in the symbol; `tickr clear-fence` clears one earlier.

### `refused: the database holds runs of environment ...`

One database belongs to one environment (spec section 10): `[environments.<name>]
runs_database_file` names a file that another environment wrote. Give each environment its own
name there; the bot and the manual commands refuse to start on another environment's records.

## Fill to stop

While a trade has an entry working, filled shares not yet covered by a stop that Detail shows
working, or an exit in progress, the bot starts no discovery pass and runs no strategy: each
pass is only the Detail and positions reads and the protection step (a discovery pass already
running on its own thread finishes; it never touches orders). One `evaluation-skipped` row marks
the start of each such stretch. A loop pass whose market upkeep and strategy took longer than
`[runtime] evaluation_budget_seconds` journals `evaluation-slow`; discovery is not part of it.
The row splits the pass into `market_seconds` (upkeep), `evaluation_seconds` (the strategy) and
`observers_seconds` (the hand-over to the observers), with how many symbols it evaluated (`evaluations`).

In the pre-market and the post-market no broker stop acts, so there a position counts as covered
while the bot's own watch of its stop holds, and the bot goes on with discovery, new entries and
the strategy. It still waits: before the first check after a fill; while there is no usable book;
while the bid is at or under the stop, or a print was and no newer print is above it; when the
position's window ended and it was not handed over yet; and for a position handed over to the
regular session until its broker stop is verified.

Discovery runs on its own thread, one pass at a time, so a slow pass never delays Detail
polling, stops or commands. Each `discovery` row has the pass's duration in `seconds`; a pass
that takes longer than a minute skips the next minute's start. The candidates of a minute are
evaluated once its pass is collected (or at once when none started that minute), in slices: a
loop pass starts groups of `[market_data] symbols_per_pass` only for `[runtime]
evaluation_slice_seconds` (a group already started finishes), and the next passes of the same
minute go on from there, so a bot-watched stop is checked between slices. When the minute ends
first, an `evaluation-stopped` row with stage `candidates-late` and the minute's `bar_start`
says its candidates were not evaluated; with `left`, the slices evaluated some and `left` of
them were not reached. On stop, a pass in flight ends before its
next request and is waited for at most `[runtime] discovery_stop_seconds`.

Before the open (from `[market_data] history_preload_minutes_before_open`, 9:00 ET) the bot
loads the prior-session history of the screener recorder's symbols (below), one batch of up to
`[market_data] symbols_per_pass` symbols at a time, on its own thread (the loop never waits on the
history route), and builds each loaded symbol's running-series base there, so the evaluation at
the open neither reads nor folds that history. Each batch that settled symbols writes a `history-preload` row
(`symbols`, `loaded`, `refused`, `requests`, `queued`); a failed history read, or a base that
could not be built after the read answered, writes one with `error` and the preload pauses
`history_preload_retry_seconds`. A symbol whose own read the data provider refused (`BARS_REFUSED`)
stays queued, is counted in `retry`, and pauses the preload the same way. History refusals of the
strategy's symbols are `history-refused` rows, once a symbol a day for a refusal kept all day, and
once a symbol, day and cause for one that is not (`BARS_REFUSED`, `CACHE`).

The evaluation keeps at most `[market_data] history_memory_symbols` prior-session histories in
memory; one pushed out is read again from its cache file. A minute that read any back writes one
`history-reloaded` row (`bar_start`, `reloads`) once the next minute is evaluated. Such rows every
minute mean the limit is below what a minute asks: raise it. A cache file deleted during the day
is fetched again the next time its history is not in memory.

### Screener lists outside the regular session

From the pre-market open to the regular open, and from the regular close to the extended close
(the calendar's hours), the bot reads the gainers, losers and top actives every `[market_data]
screener_record_seconds`, on the first loop pass of a minute, and appends them as they came to
`<capture>/<date>/screener-recorded.jsonl` (discovery's own reads, in every session it runs in, go
to `screener.jsonl`, the file the app's flow splits into passes). The lists are the Massive lists (data/massive_lists.py), ranked as they are for that session,
and each record names the session in `session`. A list not
read, because the read failed, is written to `events.jsonl` in
the same folder as one `screener-skipped` row per list: `kind`, `cause` (the error's type; older
files may say `budget`) and `source` (`recorder` or `discovery`). The same file has a `bot-start` and a `bot-stop`
row for each run (`run_id`, `code_version`, the stop's `cause`), so a gap in the lists can be
told apart from a bot that was not running.

### Instrument profiles of the listed stocks

With each round of lists (a discovery pass, or a recorder round), the bot reads the instrument
profiles of the listed instruments and appends them to `profiles.jsonl` in the same folder:
the row of the day's ticker table as the profile source states it. Each instrument is read once a
day when first listed (the table is one per day, so a later read would return the same row). A
failed read ends its round with a
`profiles-skipped` row in `events.jsonl` (that request's `symbols`, its `cause`, and how many
more were `waiting`). What was not read is asked again in the next round. The reads run on a thread
of their own, after a discovery pass is collected: neither the pass, its candidates nor the loop
waits for them. A capture that cannot be written is a `capture-failed` journal row (`what`:
`screener-recorder` or `profile-recorder`); the bot goes on.

When a decision sends an entry (or asks an exit) in the middle of a minute, the symbols left in
that minute are put aside (`evaluation-stopped`, stage `protect-first`, with `remaining` and
their quotes at that moment). On the first pass the strategy may run again they are evaluated
on that same bar and those quotes, for the record only: their ENTERs are recorded
`not_evaluated` and nothing is sent, in slices like the candidates: what a slice does not
reach is put aside again (`evaluation-stopped`, stage `remainder-sliced`, keyed
`<bar_start>/<count left>`, with `remaining`, the saved quotes and budget) and evaluated on the
next passes. A newly completed minute's positions and WATCH symbols are decided before the
remainder's next slice; that minute's candidates follow once the remainder ends (or are
`candidates-late`). A remainder that a newer put-aside replaces while still in slices is
journaled `remainder-superseded` with the symbols left without a record. An
`evaluation-remainder` row, keyed like the put-aside row it answers, marks that this was done
(once, also across a restart). If their bars or history cannot be read, an
`evaluation-stopped` row with stage `remainder-...` names the symbols left without a record.

Each trade that had a fill gets one `protection-latency` row: `fill_observed_at` (first Detail
showing filled shares), `stop_sent_at`, `stop_verified_at`, `observed_to_sent_seconds` and
`observed_to_verified_seconds`. Webull Detail has no fill time, so fill -> fill observed is not
measured (`fill_to_observed_seconds` is null). Only the first fill of a trade is measured.
`closed_before_verified` is true when the trade closed before any stop was seen working.

## End of the day

`[session] flatten_grace_seconds` after the flatten time (15:45 ET on a normal day), the bot
checks the latest broker reads (positions and open orders read after the flatten time, never
our records alone) and journals one `day-end` row per trading day: `broker_flat`,
`own_positions`, `own_open_orders`, `trades_today`, `trades_closed`, `open_trades`, `agree`
(broker positions in our trades' symbols and our open orders equal what our records expect;
a manual position or order is the owner's and left out) and `day_clean` (none of our
positions or orders left, `agree`, and no trade open; `broker_flat` is a fact only). If the reads failed, `broker_read` is false and `day_clean` is null: the day is
not counted as clean. Preflight refuses a grace not above `[orders] reconcile_interval_seconds`.
The row is in the journal only; `status.json` (status-v1) has no field for it, because v1
refuses unknown keys and adding one would be a version 2.

### `not-flat-after-flatten`

The broker still shows a position of ours, or an order of ours still working, after the flatten
time plus the grace. The usual cause is a closing MARKET order that did not fill (a halt, no
liquidity). The alert repeats every `[alerts] dedupe_window_seconds` while it lasts.

1. Open the Webull app and look at the symbol named in the alert: position, working orders,
   and whether the stock is halted.
2. The protective stop is a DAY order: it expires at the 16:00 ET close. After that the
   position has no broker-side stop. Close it in the Webull app before the close if you can.
3. If it cannot be closed today, it stays overnight without a broker-side stop: decide in the
   Webull app (sell in extended hours, or place your own stop for the next session). The bot
   does not resolve this on its own; review the journal before the next session.

### `market-feed-down`

The bot's Massive stocks stream (`runtime.massive_feed`: the NBBO and trades the bot-watched
stop reads outside 09:30-16:00) is not connected. Entries are blocked at once (fence
`market-feed-down`); the alert follows after `[alerts] fence_alert_after_seconds`. Outside the
regular session a watched position waits `[session] extended_stream_down_blind_seconds` for the
book to return (one reconnect) and is then sold from its last usable bid (`watch-blind`). In the
regular session the broker stop protects. Causes, in order:

1. `MASSIVE_API_KEY` missing or rejected: preflight names a missing variable; a rejected key ends
   the stream for the run (the bot's log line `massive feed ended: <cause>`); fix it and restart.
2. A second Massive stocks connection on the same account (for example a script on the Mac):
   Massive allows one, and the newer one closes the bot's. Stop the other one.
3. A network drop: the stream reconnects by itself and the fence clears.
4. A message the bot cannot read: a frame that is not JSON ends the whole stream for the run,
   and one trade or quote row it cannot read ends that channel's consumer for the run (log line
   `massive feed: a trades/quotes consumer failed: <cause>`). Either way the feed counts as down
   until a restart: entries stay fenced and watched positions go blind in their time rather
   than run on a frozen book or lost prints. Report the cause with the log line.

After a reconnect a watched symbol keeps the one-reconnect limit until its first quote arrives
(Massive sends a quote only when the NBBO changes); a quote from before the drop is never used.

### `exit-not-filled`

A closing order (MARKET SELL) is still not filled `[orders] max_exit_seconds` after it was
sent. The bot sends nothing more: no second close, no cancel. The shares in that order have no
broker stop while it works (the stop was cancelled before the close was sent).

1. Open the Webull app: is the stock halted, is the order still working, how much filled?
2. If the order is still working, let it work or cancel it in the app. If it ends (filled,
   cancelled, expired), the bot sees it: filled closes the trade; otherwise the bot puts a stop
   back on what is still held and sends no other close.
3. If the bot's own order fills late and the broker then holds none of the trade, the trade
   closes and the fence clears itself: entries resume without a command. A sale by hand in the
   app is not the bot's order: the trade stays open with `quantity-mismatch:<trade>` (the broker
   holds fewer shares than the trade), and this fence and the entry block stay. No command
   closes such a trade today (`resolve-order` refuses a trade with no live order), so to get
   entries back do not sell by hand: clear the fence and let the bot send the close.
4. If shares are still held, the fence stays. When you have looked,
   `tickr clear-fence exit-not-filled:<trade>`: the bot then sends one new closing order.

### `flatten-after-close`

A close was due (the session flatten, or any other exit) but it is outside the regular session:
from `[session] close_order_cutoff_seconds` (60 s) before the regular close, 15:59 ET on a
normal day and 12:59 ET on a half day (the calendar's early close), until the next regular
open, or on a day without a session. What Webull does with a MARKET SELL, DAY, session CORE
sent then is unproven (docs/webull-facts.md, F6b): it may reject it, or queue it and sell at
the next open with nobody deciding. So the bot sends no closing order: the trade stays
`exiting`, its broker stop stays resting (never cancelled for this), entries are blocked, and
the operator fence `market-closed:<trade>` carries the one cause. The usual way here is a bot
that started late, after the close (a manual start, or a restart by a supervisor), with a trade
still open. An operator `flatten` or `emergency` in that time is refused the same way when a
regular trade is among those to close (the command record says "no closing order is sent
now"); a pre-market or post-market trade closes by LIMIT in its own window and is refused only
while that window is not open; `tickr exit` and `tickr resume`
stop with exit 4 and print the fence.

1. Open the Webull app: the position and its stop. The stop is a DAY order and expires at the
   close; after that the position has no broker-side stop.
2. Place your own stop for the next session if the position must stay protected overnight. A
   sale by hand in the app (extended hours, or at the next open) does not close the bot's trade:
   it stays open with `quantity-mismatch:<trade>` (the broker holds fewer shares than the
   trade), the fence and the entry block stay, and no command closes such a trade today
   (`resolve-order` refuses a trade with no live order). Sell by hand only if you accept that.
3. While shares are held the fence does not clear itself, so nothing is sold at the next open
   on its own. Once the trade's own broker stop has sold its shares, the trade closes and the
   fence clears itself. To have the bot close the trade and get entries back,
   `tickr clear-fence market-closed:<trade>` during the regular session: the bot then
   sends one closing order. Cleared outside the session, the fence is set again at once with
   the same alert.

## Watchdog

The bot's own day-end check dies with the bot. The protective stop is a DAY order and nothing
relaunches a crashed bot, so after a crash nothing would flatten at 15:45 ET and the
position would go overnight without a broker-side stop. The watchdog job (`python -m tickr.runtime watchdog`)
is a separate process that covers this:

- It runs at every hour: its timer starts it at `[runtime] watchdog_start_local` (at or before
  the bot's start), `tickr-watchdog.service` starts it at boot, and a deploy recreates a running
  one. Docker restarts it when it ends any way but `docker stop` (a crash, an out-of-memory
  kill). It writes a run marker (`[runtime] watchdog_running_file`) when it starts and removes it
  on a stop signal, then waits for the alerts still being sent; a start that finds the marker journals `watchdog-unclean-end` and alerts
  `watchdog-cannot-check` (once a New York day), since nothing checked between the end and the
  restart. Each New York day it takes the day's checks from the calendar; weekends and
  market closures have no broker checks and no alert for that. Half days: it checks (a position
  after the flatten time is wrong on any day).
- At every hour, also nights and weekends, every `watchdog_bot_check_seconds`: `bot-down` and
  `disk-low` (below).
- It never takes the bot's lock, opens the bot's database read-only, and only ever reads
  positions and open orders: it cannot place, cancel or replace an order.
- Its times come from the calendar, not the clock: `watchdog_after_flatten_seconds` after the
  flatten time (15:54 ET on a normal day) and `watchdog_before_close_seconds` before the
  regular close (15:59 ET). Preflight refuses values that do not fall after the bot's own
  day-end check and before the close. Started late (after these times), it checks once at once.
- One restart a day (below): from `[runtime] watchdog_restart_before_flatten_seconds` before
  the flatten time (15:40 ET on a normal day), if the bot is down while its database shows an
  open trade, the watchdog starts the bot job once. It still sends nothing itself.
- Every check and alert is one JSON line in `data/watchdog.jsonl` (`[runtime]
  watchdog_journal_file`) and in its container log.
- It does not exit on its own.
- With no alert channel (the main one not set up) it writes a `watchdog-alert-channel-refused`
  line (`alert-channel-missing`), still runs and journals, and never exits 0, so the scheduler
  shows a failed job.

### `bot-down`

At any hour the bot is not running (no live pid in its lock file, or a status file older than
`[runtime] watchdog_status_stale_seconds`: a hung bot counts) while its last status is not
`stopped`: it crashed, was killed, the server rebooted, or it hangs. A clean stop (a deploy, the
operator's stop, a SIGTERM) writes `stopped` and stays quiet, and so does `stopping` until
`[runtime] bot_exit_timeout_seconds` (the supervisor alerts `bot-did-not-stop` meanwhile). One alert
per crash (per last status); a bot that starts and crashes again alerts again. A finding must be
seen by two checks in a row (one stale read is not a crash), so the
alert comes 1 to 3 minutes after the crash. The supervisor's `bot-crashed` usually comes first;
this one also covers a kill, a reboot and a hang, which leave no supervisor to tell. A crash
before the run's first status write (the status still says `stopped`) is not seen here: only
`bot-crashed` covers it. During the session a down bot with an open trade also gets
`bot-down-with-open-trade`: two alerts of different kinds.

A live bot process (a pid in its lock file) whose status is `starting`, or older than the
process (token wait, startup reconcile), counts as starting for
`[runtime] watchdog_start_grace_seconds` after it took its lock; after that, or with a stale
`running` status, the alert says the bot is hung: stop the job
(`docker compose stop bot` on the server) before starting it again, since a start request
never touches a running container.

What was alerted is kept in `data/watchdog-state.json` (`[runtime] watchdog_state_file`), so a
watchdog started again does not alert the same crash or disk level again; only one stopped between
an alert and its record repeats that alert once (for the API's relayed alerts, those of that one check). With an invalid config
it alerts `watchdog-cannot-check` and then waits instead of ending, repeating the alert every 24
hours from the first one (the hour the config was deployed, never midnight) until the config is
fixed and the job restarted.

What to do: read the bot container's log for the cause, fix it (a full disk: free space),
then start the bot when it is safe: Start in the apps.

### `operator-hold`

A reminder, not a fault: at `[runtime] operator_hold_reminder_local` (New York time) on a day with
a session, the watchdog says that your stop, your pause of new entries, or the bot's own block
after refused stops (fence `stops-refused`) is still in force, and since when. One set later that
day is first reminded of the next day. Nothing clears any of them but you: Start (or
`tickr clear-stop`) ends the stop, resuming entries ends the pause and the block (check the broker
first); new days, restarts, deploys and crashes keep them.

### `disk-low`

Free space on the data disk fell below `[runtime] disk_warn_free_mb` (10 GB), checked at any hour.
It alerts once, and once more below `[runtime] min_free_disk_mb` (2 GB), where preflight refuses
to start the bot; a disk that runs full stops the bot (2026-11-19 it crashed writing its status
file at 0 bytes free). Back above the warning level re-arms it. Below `min_free_disk_mb` the running
bot also sets the `disk-low` fence (checked every loop pass): no new entry, while protection, exits
and the flatten go on; it clears itself at `[runtime] disk_clear_free_mb` (3 GB), above the floor so
it does not flap (an unreadable free space keeps it set). Below the floor while the bot runs you
get two `disk-low` alerts: the watchdog's, and the bot's once the fence has been set for
`fence_alert_after_seconds`. Free space now: research data, model files and caches belong on the
external disk.

### `watchdog-not-flat`

At a watchdog check after the flatten time the broker shows a position or an open order, ours
or not. The text names each one. The alert repeats at the second check (the text names the
time). Most likely the bot crashed or its closing order did not fill.

1. Open the Webull app now. Look at the position and the working orders.
2. Close the position in the Webull app before 16:00 ET if you can. If you cannot, place a
   stop by hand: the bot's stop is DAY and expires at the close, after which the position has
   no broker-side stop.
3. Cancel orders you do not want working. Do not start the bot to fix it; review the journal
   and the bot log before the next session.

### `watchdog-cannot-check`

The watchdog could not read the broker (network, token, Webull error), the bot's database, or
the calendar, so it does not know whether you are flat. Open the Webull app and check positions
and orders yourself, as above. Then look at `watchdog.log` for the cause.

### `bot-down-with-open-trade`

During the regular session the bot does not count as running while its database shows an
open trade. Running means both: its lock file names a live process, and `data/status.json`
(written every loop pass) is at most `[runtime] watchdog_status_stale_seconds` old. The text
says which failed: "no live pid in its lock file" (crashed or stopped), "status file older
than ..." (hung, or the pid now belongs to another process after a crash or reboot), "no status
file" or "status file unreadable". Nothing will flatten that trade at 15:45 ET.
A mid-session restart of the bot can raise this alert once while the new bot starts and
recovers (no live pid, or a status file not yet rewritten); if the next check is quiet and
`data/status.json` is fresh again, the bot is back.

1. Open the Webull app: is the position still there, and is its stop working?
2. Close the position by hand, or keep it with its stop and close it before 16:00 ET yourself.
3. Do not restart the bot over an open position without reading the bot log; startup
   reconciles first, but you decide. If you do nothing, the watchdog starts the bot job once
   at 15:40 ET (below).

### One restart a day: `watchdog-restarted-bot`

From `[runtime] watchdog_restart_before_flatten_seconds` before the flatten time (300 s:
15:40 ET on a normal day, 12:40 ET on a half day) until its last check, a watchdog bot check
that finds the bot down while its database shows an open trade starts the bot job once:
`[runtime] watchdog_restart_command`: the server's restart request (docs/deploy-server.md, "Bot
restart on the server"). That is the same job the
schedule starts: preflight again (a failure alerts `bot-did-not-start`), the supervisor, the
single-instance lock, then the normal startup: recovery, reconciliation, the stop verified.
Config refuses a restart time at or before the last entry time, so the restarted bot can never
open a trade (the earlier restart for a resting entry, below, starts a run fenced by
`watchdog-started` instead); at the flatten time its own `flatten_due` closes the position through the
normal exit path. The watchdog itself never places, cancels or replaces anything.

- Once a day: the New York date is written to `data/watchdog-restart.json` (`[runtime]
  watchdog_restart_file`) before the command runs, so there is never a second attempt that
  day, also if the watchdog job itself is started again. Later bot checks that still find the
  bot down alert `bot-down-with-open-trade` as before (the restarted bot may still be in
  preflight or waiting for the token).
- `watchdog-restart-refused`: it would restart but will not, with the cause in the text: the
  operator's stop marker exists (the watchdog never overrides a stop-bot; a stop with an open
  trade is yours to look at), the restart record is unreadable or cannot be written, or the
  clock's New York date is not the calendar day. Close the position by hand before 16:00 ET.
- `watchdog-restart-failed` (loudest; texts start with URGENT): the command failed or timed
  out (`watchdog_restart_timeout_seconds`), or on the restart day a broker check after the
  flatten time finds a position or open order, or the bot still down with an open trade. It
  replaces `watchdog-not-flat` on that day. Open the Webull app now and close by hand.
- On a quiet day nothing changes: a running bot, or a flat database, never triggers it.
- Earlier, at any bot check in the regular session: a bot that is down while the database shows
  an open trade whose resting entry (`trades.entry_rest_until`) may still work at Webull is
  started at once, once a day, recorded in `data/watchdog-entry-restart.json` (`[runtime]
  watchdog_entry_restart_file`), so the flatten restart stays available. The started bot cancels
  every working entry and protects any fill, but it sets the `watchdog-started` fence: no new
  entry until the broker shows no working entry and every position protected. It is set once per
  record, so a later start the same day is not fenced again.
- To keep the bot down on purpose with a position open (a manual trade), stop its timer, or
  keep a stop marker left from an earlier stop made while flat, or send `stop-bot` with mode
  `leave_open` (without a mode it is refused while any trade is open). See docs/manual-trade.md.

