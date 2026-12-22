# Roadmap and backlog

Nothing here is built unless a task names its id. v1 is `docs/spec-v1.md`; this file says what comes
after it, in which version, and when a version is done. Old-tracker answers quoted here are not owner
decisions until recorded in `docs/decisions.md`. The full original product spec lives in the old
`Trading` project at `.scratch/claude-review/product-spec/PRODUCT-SPEC.md` (read-only reference).

## Rules for this file

- Every item has a stable id (`R3`, `T7`, ...). Ids are never reused or renumbered; a moved item keeps
  its id. Prefixes: `R` strategy research, `T` trading and safety, `S` settings, `M` real money,
  `P` standalone product, `F` legal and business, `X` later trading features, `Q` open owner question,
  `V` v1 work, `A` apps, `O` owner's own setup tasks, `W` ticker.bot (site and cloud). Each item added from 2026-11-18 on carries a
  status: decided, proposed (owner has not confirmed), in progress, in review (PR), waiting on the
  owner (for what), done, frozen (kept for the record, no work planned), dropped (with the reason).
- Versions are built in order, and development never waits for data (2026-11-16). A version
  is done when its items are merged, reviewed and released; the released version keeps running and
  collecting data while the next one is built, and several versions may run side by side. Only
  broker and SDK probes are waited for: probe, record the fact, move on. Results gathered by a
  running version feed later decisions (R1, the enabling day of v4); they never block a merge.
- This file is the one backlog of the whole project: bot, apps, site, servers,
  model and the owner's own tasks. Other documents, mockup pages and threads link an item by its id
  instead of keeping their own list; detail may live there (the model plan, the mockup), the item and
  its status live here. Dropped items stay, with the reason, under "Dropped".
- Every setting has exactly one source of truth. No item may add a value that
  already lives somewhere else.
- The product (v5) comes before anything legal or commercial (v6), and v6 happens only if
  the owner still wants it after v5.
- ticker.bot comes only after the main bot and app work (v1 to v4), in order.
  Until then every item respects the design rules W9-W14, so the bot
  and the apps fit ticker.bot later without being redone.
- Done items move to v1 (the current version) with the pull request that did them.
- Re-scope (2026-11-25): the bot trades the trained model (layer 1 plus layer 2), not hand-written
  strategies and observers. Items about strategies and observers are dropped or reworked; R28 removes
  the old strategies. The first model run is ACTIVE in the Webull Sandbox, with no shadow run, no
  comparison with the old strategy and no profit threshold before the Sandbox start. The apps follow mockup v126 (R14).

## Overview

Re-versioned 2026-11-28: v1 now holds everything that is built, and every open item sits in a
later version by priority.

| Version | Goal | Done when (built, not waited for) |
|---|---|---|
| **v1** (current, running) | The bot trades safely in the Sandbox on the AWS server and records everything; the apps sign in to it; the tickr.bot site is live | done |
| **v2** (next) | The model trades the Sandbox alone, in every session | R24, R33 (R34, R37), R26, R28, X4, R27, T13, T20, T21, T22, A7 and A8 merged and released; T8, T10 and X3 turned on |
| **v3** | The owner sets the bot up from the apps | S2, S4, S6 merged in both apps; R30 turned on if R29 passes; X5 only if its condition holds |
| **v4** | Real money at small size | R23 passed, M2-M7 done, T11 and X2 turned on; enabling Production stays an owner decision |
| **v5** | The product: one cloud bot per user, accounts on tickr.bot | W1 agreed with the owner, W3-W7, W15-W17 and the kept P items built |
| **v6** | Selling it: legal and business | only if the owner still wants it after v5; O3 (Webull's answer) gates it |

The model research track (R1, R15-R22, R32) runs beside every version and gates none of them,
except R23 before real money (v4). Its plan owner is the model thread.

---

## v1 (current): built and running

Goal, scope and stages: `docs/spec-v1.md`. Everything below is merged.

The bot, its safety and its server:
- **V1** Monday 2026-11-16 Sandbox probes (`docs/monday-sandbox.md`), including F5 "replace a working
  stop", which T1 needs. Status: done; F5 replace probed 2026-11-27 (replace edits a working stop in
  place, `docs/webull-facts.md`, tickr-bot#9).
- **V2** Release v1 and keep it running on Sandbox days. Status: done: released; runs on the AWS server
  since 2026-11-27, first trading day by timer Mon 2026-11-30. The 5 clean days of spec section 1 are
  collected while later versions are built; they block nothing.
- **V4** Safety controls redesign (decided 2026-11-18, own thread): a Close button per position;
  "Close all" in the positions header (pauses entries, cancels working entries, closes every
  position); the "Cancel orders" and "Emergency stop" buttons are removed; the Safety card keeps
  "Pause entries" and "Stop bot"; stopping asks "Close and stop / Leave open / Cancel"; while the
  bot is stopped with positions open, a warning "bot stopped, N positions open" stays on screen.
  Both apps and the API. Status: done: Close per position, "Close all" (`POST /commands/emergency`), stop-bot modes `close_and_stop` and `leave_open`.
- **V5** (W9) iOS API address per build destination and the Simulator's own token (`pair-simulator`).
  Status: merged (old repo #673, #674); app sign-in (tickr-bot#3, #18) replaces pairing for real devices.
- **A1** Chart: a click (Mac) or a lifted finger (iOS) holds the crosshair on its candle; pinch to
  zoom on iOS. Status: done (old repo #663, #664, #667).
- **A3** Operator commands are idempotent end to end: one key per
  command until its outcome is known, settled by `GET /commands/receipt`, kept no longer than
  `[api] command_max_age_seconds` (#748).
- **A4** A command is sent only on a fresh, same-server status read; late answers from a former
  server are dropped (#748).
- **A5** Phone pairing stores its token with one confirmed Keychain update (#744); a refused write
  keeps the earlier pairing (#756).
- **A6** VoiceOver "no data" before statistics arrive; unknown stop codes in local language (#746).
- **A9** Apps after the repo split (2026-11-27/28, tickr-ios): paid Apple signing under one bundle
  id prefix `bot.tickr.*` (old repo #827), the push registration and the Live Activity widget on the
  lock screen and Dynamic Island (#4), native sign-in with the address built
  in (tickr-ios#3, tickr-bot#18), APNs registration (#4), Telegram and push notification screens
  (#5), push settings (#16), the tickr.bot wordmark and Mac header (#17), day sessions and
  `operator_stopped` models (#20, #24), bot-off-by-schedule banner (#21), day swipe that moves only
  the content (#25), Home without an idle frame loop (#26), the "Can't reach the bot" card with its
  follow-ups (#29, #30), the iOS app on iPhone and iPad only (#31). Status: done.
- **A10** Design-skills audit, 26 items: apps A1-A12 of the audit
  (tickr-ios#13) and site W1-W14 of the audit (tickr-web#13-#15); detail in the audit doc
  https://claude.ai/artifact/DqTGrYUoHZcTGKgkVbD5of. Status: done; left: the owner's live look on the
  Mac (audit A4, A10) and on the iPhone after a reinstall.
- **T2** Planned loss per trade lives only in `config/bot.toml [risk]` (#766).
- **T3** Position notional cap lives only in `config/bot.toml [risk]` (#766).
- **T6** Smaller repeats: `output_decimal_places` in `config/research.toml` and `config/replay.toml`.
  Status: merged (#802); `atr_period` dropped (2026-11-25, model re-scope): only the strategy-decision research tool
  reads it.
- **T7** `tests/test_config.py` refuses a key that means the same thing at two levels. The Sandbox and
  Production tables repeat equal values on purpose (spec section 4); that stays.
  Status: merged (#802).
- **T9** Money in the account as an admission check (done earlier, #641).
- **T12** Shared admission rules from one code path (shared admission core only; the model exam calls
  it later) (#767).
- **T14** (W11) Notification settings in the apps (`docs/api-planned.md` section 4). Status: done: routing merged (old repo #768), screens tickr-ios#5.
- **T15** (W9-W13) The owner's bot runs on one AWS server (Sandbox only) instead of the Mac; the apps
  reach it over HTTPS with a per-device token, no Tailscale. Parts, each its own small PR: a Telegram
  alert channel that works off the Mac (unblocks `alert-channel-missing`; app push through APNs
  comes later as a second channel), several device tokens in the API,
  the Mac app paired by address and token like the iPhone, `render-systemd` and a server deploy that
  refuses unless flat, an off-server heartbeat alarm, and the infrastructure as code. Cut over on a
  weekend while flat, not before V2; the Mac stays the fallback for two weeks, then Tailscale goes.
  Trading-critical and auth parts: independent review. Status: done 2026-11-27: the bot runs on the AWS
  server (api.tickr.bot); device tokens (old repo #794), systemd and flat-only deploy (#803), Telegram
  (#809) and the iMessage removal (#823) merged; APNs push tickr-bot#7 and Live Activity tickr-bot#8
  merged, Live Activity shipped off. Follow-ups: T20, T21, T22; the Mac fallback
  and Tailscale removal are owner tasks O6 and O7.
- **T16** Discovery stamps candle completeness per request; no symbol starved (#750).
- **T17** Reads scale with today's work, not with history (#749).
- **T18** Daily backup retried the same day after a failure (#745).
  Retries every `[run] backup_retry_seconds` with no cap per day; the cap is an owner number.
- **T19** Operator path for a hard `order-conflict`, `tickr resolve-order` (#751).
- **X1** Several simultaneous positions, top-up. The cheapest of the three limits; needs the owner's
  risk-sharing design first, and a risk budget per strategy (share of the daily ceiling, position
  limit) before two strategies are active at once. Status: done: 20 positions at once
  (tickr-bot#9, 2026-11-27); the per-strategy budget is obsolete (the bot trades one model). Top-up is
  not built.
- **S1** Settings schema (#763).
- **S3** The settings version is a fingerprint of the platform settings plus the model version (the
  bundle manifest hash), computed by the bot; the owner only names it. Every decision and trade
  references the settings version. Status: merged (old repo #769).
- **S5** Apply rules: tightening protection applies at once; model settings (threshold, size, sessions) and
  the active model version apply when flat, by a safe restart through normal startup and reconciliation;
  loosening protection applies from the next session and only after Face ID;
  a setting that requires retraining applies only with a newly trained model; an open trade finishes under
  the version it was opened with. No generic hot reload.
  Status: done: live tightening merged (old repo #815); the rest of the apply rules come with S4.
- **M1** Production readiness view: authorization record form, readiness checklist
  (`docs/api-planned.md` section 3), enabling day. Status: merged (old repo #776).

The model path so far:
- **R5** Slippage measured from the bot's own records; replay uses the measured value (#762).
- **R29** Calibration check "70 means 70": for every probability the first and
  second layers output, a reliability table by tenths on months the model never saw (the layer-1
  training report already prints it as its CAL line). Rerun after every retraining. A hard
  precondition for R30. Status: report merged (old repo #817); the owner picks the pass rule.
- **R31** Benzinga News and Earnings add-ons on Massive, bought 2026-11-20.
- **R35** Backtest calendar correctness (#761).
- **R36** Training stack safety on AWS: conditional lock delete, fetch failures count toward the restart
  limit, pinned installers (#760). Follow-up: claim race in tickrun fixed (#822).
- **R42** A training machine's boot wrapper stops its job and the group only after
  `job_max_unreadable_checks` deadline checks in a row cannot read `jobs/<job>/until` (one
  unreadable read used to end a paid run), and writes why it stopped a machine's job to
  `jobs/<job>/stop-<instance id>.txt` before the job's SIGTERM. Status: merged; takes effect after
  the next owner apply of `ops/aws/training`.

The site:
- **W2** Public "coming soon" landing page on ticker.bot: clear product description, iOS / macOS /
  Android "coming soon", made to look good, with an email field for the waitlist (covers F3).
  Status: done: the tickr.bot landing page with the waitlist is live (tickr-web), invite-only, no open sign-up.
- **W18** Site mail and brand (tickr-web#16, #18, #19): the tickr.bot name on the site and in mail.
  Status: done.
- **W8** Deployment: server, domain, TLS, how the owner (with Claude) deploys and updates it.
  Status: done: the site runs on its own AWS server (Caddy, TLS, HSTS), Terraform in tickr-infra, deploys by `web/deploy/ship.sh`, releases by tag.

Items from earlier versions of this file that are built:

- Native macOS app and iOS app over the local API (stage 7).
- "What if we had entered" report: `tickr.research whatif` and `outcomes` (`docs/research.md`).
- "What if another strategy" replay: `tickr.replay`, `tickr.research decide` + `diff`
  (`docs/replay.md`), and the historical backtest (`docs/backtest.md`).
- Live observers (`docs/observers.md`).
- AI advisor that proposes a strategy version, never applies it (`docs/advisor.md`).
- `explain SYMBOL` command and API read (`explain-v1`).
- App screens from the old dashboard design: watching closely, size with its binding constraint,
  risk room left today, performance in R, signals not taken.
- Liquidity thresholds only in each strategy's `[liquidity]` (#403); R11 is the leftover.
- Trigger confirmation and no-progress exit built in candidate `price-action-v2`, not active (R8
  judges them).
- Screener rank and source, acceleration check: studied on history 2026-11-15 (R7 rechecks live).

## Owner's own tasks (open, outside the repository, any time)

- **O1** Merge-queue timeout 30 to 60 minutes in the GitHub repository settings (decided
  2026-11-18). Status: owner to change.
- **O2** Ask Massive (Polygon) in writing: is training models on their data allowed (personal plan
  now, business plan later), may we keep derived per-minute numbers after the subscription ends,
  and what Benzinga news allows (R31). Needed before R19 and before the closed beta. Status: email
  drafted; the owner sends it.
- **O3** Ask Webull now (F2, moved from v6 because the answer decides v5): may a product for other
  people use the Trading API, or only the Connect API (OAuth, by application); plus three key-security
  questions for W7: can a key be limited to trading without withdrawals, can it be bound to a
  server address, and how is a key revoked at once. Status: decided; the owner asks.
- **O5** Free disk space on the Mac: the old "Valentyn" account holds about 102 GB. Status: the owner
  cleans up.
- **O6** Mac data copy after the server move: the Mac's launchd jobs, their plists and the pinned Mac
  releases are removed and the repository no longer has a Mac mode (there is no Mac rollback); the
  6.9 GB data copy stays until about 2026-12-11, deleted only with the owner's yes. Status: waiting
  on the owner (date).
- **O7** Remove Tailscale serve and port 8767 on the Mac once both apps sign in to api.tickr.bot (the
  iPhone after its reinstall). Status: waiting on the owner.
- **O9** First TestFlight upload in Xcode on the Mac (Archive, Distribute, internal testing); the
  repository side is ready. Status: waiting on the owner.
- **O8** Live checks on the owner's devices: the Mac app's chart pinch zoom and first-open build-up
  (A10), the iPhone after the reinstall, and an Instruments trace of the iPhone day-swipe hitch (A8).
  Status: waiting on the owner.

## v2 (next): the model trades the Sandbox alone

Goal: the trained model decides the entries in the Sandbox, in the regular session first and then
in the pre- and post-market, and the bot runs those days unattended. Trading-critical items need an
independent review.

Model live in the Sandbox (the model thread owns R24 to R37):
- **R24** Live data for the model's features. Status: in progress; the model bundle loader and the
  Massive inputs are merged (#747, #752), the wiring PR is next.
- **R33** Live feature parity, a hard condition before the model is switched on live (before the R23
  gate): every first-layer input is fed live from the same source as training (Massive) and computed
  by the shared feature code. Covers: top-500 lists built from the live Massive full-market stream
  (not Webull screener lists); SPY and QQQ; 20-day history loaded before the open from Massive
  grouped daily bars (today the bot keeps only `[market_data] history_sessions` = 5 for its own
  candidates); live trades and quotes for the 59 tick numbers; Benzinga news and
  earnings if those groups stay; SEC shares and float. Webull stays for orders and positions only.
  Ongoing cost: Massive Advanced 199 USD a month, plus 99 USD a month per Benzinga add-on kept; a
  paid group stays in the final model only if its measured gain clearly exceeds its monthly price.
  Status: decided.
- **R34** (part of R33) News feed lag monitor: when the bot reads the Benzinga
  news feed from Massive (REST polling), it records for every article the first-seen time minus the
  published time. The System card (A2) shows the recent median and worst lag; an alert goes to
  `alerts.jsonl` when the lag exceeds the news lag assumed in training. That lag is one config key
  with a comment, read by both the feature code and the monitor (one source of truth); training uses
  a conservative value until the monitor has measured the real one. The same first-seen log for the
  earnings calendar builds a point-in-time history for later top-ups. Status: in progress: the Benzinga revision store and its poller are merged (old repo #833, #835); the monitor branch `claude/project-thread-5ndclq-r34` waits for the poller in tickr-bot.
- **R37** (part of R33) Live tick snapshot cost: every live close takes the tick store's snapshot
  and reads it with a Python pass over every version of the day (`TickStore.snapshot`,
  `LiveFeatures._read_snapshot`); measured 1.1 s of a 4.6 s close at 09:35 (`tests/model/time_live.py`,
  181 cohort symbols) and growing through the day. Measure a full day's close times on the first
  captured day, then make the snapshot incremental if a close does not finish inside its minute.
  Status: proposed (Reviewer, 2026-11-27).
- **R26** Sandbox, regular session. Status: decided, after R24 (no shadow run first).
- **R28** Cleanup of the old hand-written strategies, right after R26 once the models trade the
  regular session; it does not wait for R27. It also removes the dropped T1's
  unused stop-tightening rule (`src/tickr/risk/trailing.py`, `[trailing_stop]`). Status: decided, after R26.
- **R14** The apps follow mockup v126 (https://claude.ai/artifact/FzDPRpGgQPmKWi3AJyzztN): "model
  version" everywhere, confidence against the threshold with the top reasons, "Closest to entry", the
  Model lab, candidate versions and the "New model version" flow. Training runs as a job (W13).
  The mockup's backlog boards MacAdvisor and IOSAdvisor (what changed, the exam on held-out days,
  Accept or Reject) are this item. Status: decided (boards approved), waits for the model decision
  API from R24 to R26.

All sessions (the thread "Enable premarket and after-hours trading" owns X4):
- **X4** Extended hours and half days (own thread "Enable premarket and
  after-hours trading"). No overnight holding: every position is flat before the
  extended session ends. Needs the PRE/POST stop probe and the owner's decision on protection
  outside the regular session. Old-tracker answer, reconfirm: limit orders only in PRE/POST, smaller
  size, no entries on stream or broker loss (old Q118, #020-12). The extended-hours rules are in
  `docs/decisions.md`. Status: in progress in its own thread. Done: entries from 04:00 ET and
  positions carried across sessions (tickr-bot#10), the bot-watched extended stop, merged inert
  (tickr-bot#12). Not started: (2b) LIMIT exits priced from the market and re-priced until flat
  (owner decision A), a restart exit, a monotonic watch clock; (2c) live quotes to the watch with
  per-symbol liveness and the watch-blind fence, its alert and app words; (3) the hand-over of
  protection at 09:30 (broker stop confirmed, else close) and at 16:00, session ALL or CORE per
  order; (4) the watchdog for an extended position, the app "watched by the bot" badge (mockup
  first) and lifting the load refusal. Waiting on the owner: probe Q1 in a pre-market (one command
  any morning 04:00-09:30 ET); decision C (decisions.md 2026-12-02, which
  also settled normal size, 2 % spread, 2 confirm checks and a trailing watched stop; still open: exit
  offset steps, watch gap and blind counts measured first); a Sandbox probe of
  a DAY order with session ALL in each session and across 09:30 and 16:00.
- **R27** Pre- and post-market. Status: decided, after R26 and X4.
- **T13** Profit target and time exit become the exit rules stored per model version (in its
  manifest), unless an exit model replaces them (R17/R18 layer 2). Not covered by the research heads,
  which model fixed-time exits only as targets. Status: decided, not started.

Built and switched off, turned on in v2 once the owner gives the probe or the numbers:
- **T8** Tradability and halts: instrument profile `status` and trade-instrument
  `trade_policy`/`forbid_reason` (CLOSE_ONLY, DENIED, HALTED) refuse entries with a typed cause and
  never block exits; probe first how a halt and the LULD band show in snapshot, profile and stream
  (old #158). A halt with a position open follows Q2. Status: merged off (old repo #800); the owner runs the probe, then the check is turned on. Before Production it also gates price-action-v3's spike setup, which
  enters right after a sharp move, where LULD pauses are most likely (review of #476).
  Moved from v1 (built, switched off) on 2026-11-28.
- **X3** Limit-exit chase before a market exit. Old-tracker answer, reconfirm when it starts: SELL
  LIMIT one tick through the bid, re-price every 10 s at most 6 times, never worse than 0.5 ATR from
  the first reference, then MARKET in the regular session (old Q22, Q110). Needed by X4: outside the regular session
  only limit orders work, so the exit has to chase; X4 step 2b builds its extended LIMIT exit on X3's
  cancel-then-place re-pricing. Using the chase in the regular session instead of a MARKET close is
  optional and not needed for X4. Status: merged off (old repo #813); the owner
  reconfirms the 4 numbers.
  Moved from v1 (built, switched off) on 2026-11-28.
- **T10** Price collar: refuse an entry whose price is implausibly far from the last completed bar
  and the previous quote. Status: merged off (old repo #807); the owner picks the width.
  Moved from v1 (built, switched off) on 2026-11-28.

Unattended days:
- **T20** Server-move follow-ups (review of old repo #863): (1) the server restart
  (`docker compose up --force-recreate`) also stops a bot that is alive but judged down, unlike the
  Mac's `launchctl kickstart`; say so where `[runtime] watchdog_restart_command` is set, in the
  watchdog docstring and in `docs/decisions.md`; (2) `tickr-bot-restart.service` refuses a request
  whose `requested_at` is not from the current New York day, so a request left over after a failed
  path unit never restarts a healthy bot the next day; (3) deploy-server.sh refuses when the service
  user's uid:gid is not the image's. Trading-adjacent: independent review. Status: in progress.
- **A7** Live Activity before it is switched on (`[live_activity] enabled`, review of
  tickr-bot#8): (1) the owner tests push-to-start on a real iPhone (the start payload has no `alert`
  object; Apple forum threads 741939 and 761534 suggest such a start is ignored); (2) an alarm state
  when the bot goes silent while the activity is live: the watchdog pushes it on a stale status, and
  a stale-date shows it when the server itself is silent (a new reason code and app text, so a
  mockup proposal is approved); (3) the owner is
  told that the activity's content (positions, P&L) goes to Apple. Done: no start without a start
  token, one lock on the watchdog journal (tickr-bot#14); a device that stopped refreshing is told
  once (tickr-bot#15). The bot side of (2): after `[runtime] watchdog_status_stale_seconds` without a
  fresh status the watchdog pushes the alarm `bot_silent`, then `bot_answering` (contract
  `live_activity_reasons`, tickr-bot#36); the app's look and words (tickr-ios#43); a silent alarm
  with no device to push to is tried again at the next look (like a start), and a state file
  without `status_at` counts the silence from `sent_at` (tickr-bot#48). The server silent: every
  start and update carries `aps.stale-date`, and a priority 5 keep-alive moves it on while the day
  is calm (`[live_activity] keepalive_seconds`, `stale_after_seconds`; in review), with the app
  showing the silent look on a stale activity next; the interval is checked against the delivery
  delay measured in the owner's phone test. In review: the APNs key as one base64 line in the server secret and the
  `live-activity-test` command (tickr-bot#29, in review); then the owner adds the key and ids to
  the server secret and runs the test push and test Live Activity on the iPhone (one Mac command).
  Status: in progress.
- **A13** The Live Activity alert title in EN and ES through the app's strings (today the product
  name, which needs no translation). Status: proposed.
- **A14** iOS `Local.xcconfig` repeats `DEVELOPMENT_TEAM`, which `Team.xcconfig` holds; drop it.
  Status: proposed.
- **T21** The per-address token limit of the sign-in API (old repo #874) can lock the owner's phone
  out behind a carrier NAT, where many phones share one address (review of old repo #874). Status: proposed.
- **T22** The API's own alerts (old repo #874, #875) reach only the server's feed file; send them to
  Telegram like every other alert. Status: proposed.
- **T23** A deploy leaves a running watchdog container on the previous release's image and
  environment until its next timer run (seen on the server after a weekend deploy); the deploy
  recreates a running watchdog under the compose lock. Startup and recovery: independent review.
  Status: done (`deploy-server.sh` step 5d).
- **T24** A watchdog that ended (crash, out-of-memory kill) stayed down until its next weekday timer,
  with no alert. #129: Docker restarts it (`restart: unless-stopped`), `tickr-watchdog.service`
  starts it at boot, and a run marker turns an unclean end into `watchdog-cannot-check` once a New
  York day. Open: after the next server reboot, check that the watchdog container is up and that
  the clean reboot left no `watchdog-unclean-end` line (Docker may try to start it before
  `/run/tickr/env` exists; the unit then starts it). Smaller windows left: a second stop signal
  inside the stop block ends with a traceback (marker already removed); a stop between
  `alert_once` recording the day and sending leaves that day's unclean end in the journal only.
  Status: done (#129), reboot check waiting on the next reboot.
- **T25** A refused Massive stream never retries: `model/stream.py` `_status` raises
  `ModelRefused("stream_refused")` on `auth_failed`, `max_connections` or `error`, and
  `MassiveFeed._run` ends its thread, so the `market-feed-down` fence stays until a restart. Fix:
  retry with a growing pause from config, log the provider's status message text, and send one
  operator alert per episode. Status: proposed.
- **T26** The API `DecisionCache` keeps every decision record of the day in memory (200k to 230k a
  day), so API memory grows all day. Fix: keep only the fields the active routes read, plus
  per-symbol file offsets for `/decisions?symbol`; `/observers` lists every observer decision and
  needs a design choice first. Status: proposed.
- **A8** App follow-ups to the bot's sessions and schedule (tickr-ios, the app sign-in thread):
  `schedule.run_started_at` into the run view and `operator_stopped` as "stopped, press Start";
  the trading-days list filtered by session; the "Next session" card with the last trading day shown
  as history (mockup p-off, approved); Retry-After capped in sign-in renewal like in the connection
  card (review of tickr-ios#30). Status: proposed (next app PRs).
- **A11** Home on weekends (mockup p-weekend): no last-session ticker, no "Entries blocked", and
  "updated 2 d ago" with a grey dot while the bot is off by schedule. Branch
  `claude/ios-refresh-jank` in tickr-ios. Status: decided, in progress.
- **A12** iPhone pull-to-refresh (mockup p-refresh): the hidden system navigation bar breaks it (no
  spinner, jumps of about 35 pt in the Simulator); A = the header moves into the system bar, B = no
  pull. Status: in progress: A with our spinner, tickr-ios#32.
- **A2** (W9, W11) "System" card in both apps: watchdog, supervisor restarts, Webull link freshness, the 03:30
  preflight result, caffeinate, model training progress. Status: proposed, owner not confirmed.

Exit: the items above merged and released, and the model trading Sandbox days unattended.

## v3: Settings from the apps

Goal: the owner configures and runs the bot from the Mac and iPhone apps like a user; no owner
setting needs a config file. Until the screens (S6) ship, settings change only in `config/bot.toml` by pull request,
whose history is the change history. Order: design first, then macOS, then iOS.

- **S2** Three classes: owner settings (about 20 platform keys plus model settings) in the
  apps; engineering settings (about 210 keys) file only; closed settings (environment, Production
  authorization, secrets) never changeable from an app.
- **S4** (W9, W10) Settings API: schema, current values, validate a draft, apply, history, rollback; every
  change journaled with time and device. Status: read, validate, apply, history and rollback are in the
  API (`docs/api.md`, "Owner settings"); a platform change is kept in the owner's settings file in the data
  folder, over `config/bot.toml`, so it works on the server and survives a deploy. A strategy setting is still
  written to `strategies/<folder>/strategy.toml`, which the server's image does not keep: not offered in the apps.
- **S6** App screens: Protection, Model (mockup v126), Rules in force (every limit with its level and value),
  Change history; a "platform rule" label and value on every refusal; a count of entries the platform
  stopped, by cause.
- **R30** Size by model confidence: a bot setting "size by confidence: off / on,
  from X to Y USD" that scales a position's size with the model's probability. Needs no retraining.
  Both bounds sit inside the platform's position cap (one source of truth for the cap); the setting
  never loosens platform risk, and loosening it needs Face ID like any protection setting (S5).
  Before it can be switched on: R29 passes, and a backtest on stored model answers shows earned,
  lost and net with and without it, on both money lines. Earlier evidence: the legs model
  (2026-11-17) did better sized by filter rank than flat in all three periods; liquidity of larger
  bets in thin stocks was not checked. A config setting now, in the settings schema (S1) later.
  Status: merged off (old repo #821); before it is switched on: R29 passes and the backtest on stored model answers; the owner picks min and max.
  Moved from v1 (built, switched off) on 2026-11-28.
- **X5** Short selling, only if the short-side research finds an edge; until then the ban on short
  selling stays. A large project; needs borrow and SSR facts. Old-tracker idea: Webull is the
  authority (no own SSR rule); record `shortable` as read and map short-sell rejections to typed
  causes (old Q107, #158).

Exit: S2, S4 and S6 merged and shown in both apps; nothing the owner sets needs an edit of a file.

## v4: Real money at small size

Goal: the bot is ready to trade the real Webull account at small size. Enabling Production stays an
owner decision plus the authorization file (rule 5), never a code change. M1 (the readiness view)
is built in v1.

- **R23** Step 0 gate (needs R33 first), applied before real money (v4), not before the Sandbox start:
  plus after costs on the sealed period, plus in 2 of 3 months, plus without the best 1% of trades,
  every feature available live, stop and decision frequency chosen. The Sandbox starts with a trained
  layer 2 and no threshold. Status: decided, not passed.
- **M2** Account page completeness: done 2026-11-16 (balances, account kind, per-position P&L,
  today's fills with fees); left: fee evidence on real fills against the backtest assumptions (report merged, old repo #808; waits for real fills).
- **M3** gRPC trade events (faster fill and order updates than polling), if the probe shows they are
  reliable. Status: probe merged (old repo #811); the owner runs it.
- **M4** Slippage and fill quality on real fills against the Sandbox and backtest assumptions (R5
  applied to Production). Status: report merged (old repo #808); waits for real fills.
- **M5** Webull support questions: is there a documented Sandbox calendar endpoint; which real-time
  entitlement applies to Sandbox L1 (old #080). Status: questions doc merged (#814); the owner sends them.
- **T11** Loss locks: weekly loss ceiling and a stop-out streak lock, beyond v1's per-symbol pause.
  Status: merged off (old repo #812); the owner picks the values.
  Moved from v1 (built, switched off) on 2026-11-28.
- **X2** Risk as percent of equity. Status: merged off (old repo #819); the owner picks the percents.
  Moved from v1 (built, switched off) on 2026-11-28.
- **M7** Live trading gate in the apps (mockup backlog boards MacGateAlerts and IOSGateAlerts):
  Settings > Environment, Paper to Live with the readiness checks and the authorization of M1. The
  notification half of these boards shipped (tickr-ios#4, #5). Status: decided (boards approved),
  not built.
- **M8** App Attest for the live step-up key: at sign-in the app attests with `DCAppAttestService`,
  with `clientDataHash` = SHA-256(step-up key || server nonce); the server verifies Apple's
  certificate chain, the app id and the counter, and stores the attested key id. iOS and iPadOS
  first, then Macs where `isSupported` is true; elsewhere the documented trust stays. Until then the
  bot trusts the signed-in app's claim that the key lives in the Secure Enclave, and the owner
  authorization file stays the independent control. Raised in the review of tickr-bot#41.
  Status: proposed.
- **M6** Before Production: site alerts (about 1.20 USD a month), CloudTrail
  (cents) and GuardDuty (about 3 USD a month) are switched on, each with the owner's yes on its sum;
  probe H2d (one open-orders page holds 4N + 6 orders) is repeated on Production. Status: decided.
Exit: R23 passed, M2-M7 done, and T11 and X2 turned on with the owner's numbers. Which model version goes live, and when, is the owner's decision
on the enabling day (R1's rungs inform it).

## Model research track (beside every version)

Goal: a model version with a positive net result after costs, on data it was not fitted on. Offline
research only; models never send orders (rule 8); research runs never gate a merge. Training stages
approved 2026-11-19 (training spec https://claude.ai/artifact/RLasCBhBcU9JiwF6QZ8BkR). Acceptance for
every stage: income goes up AND losses go down, on both validation periods.

- **R1** Promotion ladder of MODEL versions with written criteria: exam on sealed data (R20), then the
  Sandbox, then the real account at small size, then full size. The model plan adds binding
  promotion criteria for the exam, written before any exam result is read (proposed). Answers Q3 ("what counts as Sandbox
  proved the model version"). Written in `docs/promotion.md` (rungs, evidence, who decides, report
  format); numbers the owner has not set are listed there. Status: criteria written.
- **R15** Stage 0: baseline, and a journal of every variant tried (includes R2's use counter).
  Status: decided.
- **R16** Stage 1: day-level comparison with its spread, walk-forward and the sensitivity check of R2
  and R3. Status: decided; the replay of entries and exits in the report (a secondary check, never
  called tradable) is done in code, not yet checked against m11 on real October data.
- **R17** Stage 2: the second (entry) layer trained on money, not on hit rate, then an exit model
  only if it beats the exit rule in dollars. Status: waits for the first layer (R19).
- **R18** Stage 3: market context as input to the second layer. Status: decided.
- **R19** Stage 4: ONE final first-layer training. The plan lives only in the first section of the
  training spec, the final first-layer plan of 2026-11-20 (link above); this line only points
  at it. In short: the whole history 2021-11-16 to 2026-11-19 (all rows, top-500 lists), trade and
  quote features inside the same models, 22 targets (barrier targets as probabilities, max rise,
  market-relative), settings searched on three early folds then frozen, uniqueness weights, a
  monthly walk-forward step. Before it: a full minute-data server run as rehearsal and as the
  "without ticks" control. Runs on a rented server. Status: in progress (model plan, 2026-11-28):
  (a) raw against spread-removed targets on fold dev-early (March 2023), heads h30e and t10e, 4 fits
  in one paid start of at most 6 hours, about 6 USD: set 16 is being built after review, then
  reviewed, then the owner's yes on the sum; (b) the same on fold dev-mid (September 2024), only if (a)
  asks, own card; (c) the settings search, the rate pilot (set 13b, on hold after review) and other
  heads, held until (a) is read; (d) day-horizon labels (buy any time from the pre-market to the
  after-hours, hold across sessions, flat 19:55 ET), fixture v9 reviewed, waits for the
  2026-11-17 tick and quote marks from the Mac; (e) converter v12 and a one-pass rebuild of ticks,
  features (with the prior day's after-hours group) and day labels, waiting on the owner's yes (it
  changes the frozen converter) and on a cost card.
- **R20** Stage 5: rebuild the second layer, then ONE exam on the sealed data (2026-07-01 to
  2026-08-14 and every day from 2026-11-20), then a production refit on the whole span as the
  average of 3-5 seeds. The first layer is judged by measures that need no trading settings;
  dollars only for the whole chain, under several setting sets, corrected for the number of trials.
  Status: decided; the sealed-window guard for research is merged (tickr-bot#4).
- **R21** Stage 6: tick data. The 5-year tick download on Massive Advanced is running (59 numbers per
  stock-minute; ticks of sealed days go to a closed prefix) and feeds R19. Massive's terms: raw
  files are deleted 30 days after the subscription ends. Status: in progress.
- **R22** Stage 7: neural networks, only if ticks pay off in R19 against its "without ticks"
  control, and only after everything else. Status: decided, waits.
- **R32** Free float history from SEC filings as a feature. Status: in progress.
- **R38** Incident record of training starts 2 and 3 (the whole package was staged and Nov 2025
  predictions were computed; no targets were read), with a date-guard test. Status: in progress
  (model plan thread).
- **R39** Bars-only top-gainer detector: corrected figures and a parity fixture
  against a reference gainer list. Status: proposed, low priority.
- **R40** Sealed-window guard, next touch: check the Eastern trading date on every
  contributing record, including range queries and cached summaries; the operations path reads only
  the bot's own execution records; research and replay refuse to ingest its outputs; an
  unclassified command or output is refused on sealed days. Before R20's exam. The first guard is
  merged (tickr-bot#4). Status: proposed.

## Design rules for ticker.bot (apply from now on)

ticker.bot is built after v4, but the bot and the apps are built now. These rules keep that work
from being redone later. Each lists the items it applies to; a PR on those items says how it meets
the rule.

- **W9** Apps talk only to the API, over a server address plus a bearer token, never to bot files
  and never assuming Tailscale or a LAN (Tailscale is only today's transport). The token check sits
  in one place, so an account token can replace pairing tokens later. Applies to: V5, A1, A2, V4,
  S4, S6, every app screen.
- **W10** One bot instance = one config folder + one data folder. Nothing global outside them, so
  a second instance with another config runs on the same machine. Owner settings change only through
  the settings schema and API, never a hand edit. Applies to: S1-S5, T2-T7, R14.
- **W11** The trading core stays headless and portable. Mac-only services (launchd, iMessage through
  Messages.app, caffeinate, the watchdog) sit behind small interfaces outside the core, and alerts go
  through a channel interface, so a server can run the same bot with other services. Applies to:
  A2, T14, P1, the alert code.
- **W12** Broker credentials are read through one provider (environment variable names today),
  never assumed to sit on the machine that runs the apps. A Keychain or a server secret store then
  replaces that provider in one place. Hard rule 4 holds everywhere. Applies to: P2, W7, M1.
- **W13** Model training is a job: settings and data in, a versioned model out, progress readable
  through the API. The same job can then run on a server for each user's settings. Applies to:
  R13, R14, W5.
- **W14** Every API change stays versioned and tested (`docs/api.md`), with the account or bot
  identity as a later field and no hidden single-user assumption in the wire format. Applies to:
  every API PR.

## v5: The product (tickr.bot)

Goal: the product people use: the tickr.bot site and accounts, one bot per user in the cloud, and
the macOS and iOS apps signed in to it. Still for the owner's own use; no legal or business step.
The cloud bot (W6) replaces the standalone Mac product (2026-11-19). Rough notes and open questions:
`docs/ticker-bot-draft.md`. The landing page (W2) and the deployment (W8) are built in v1.

- **W1** Spec for ticker.bot, written with the owner from the draft. Includes pricing and credits
  (F6, moved here 2026-11-19) and the final scope of P2-P6. Status: not started.
- **W3** Hidden full flow that only the owner can use on the public site: sign up, log in (email;
  maybe Google, Apple), what a user sees after sign-up, free tier or trial, paid subscription.
  Status: decided, details in W1.
- **W4** One account for the site, the Mac app, the iOS app and the user's bot. Status: in progress: the apps sign in with the tickr.bot account (tickr-bot#3, #5, #6, #18; tickr-ios#3); sign-in is on for the owner's account only.
- **W19** Mail path of the emailed sign-in code. The SES sender and the mail worker are merged in
  tickr-auth (#144) and switched off: `[email] enabled` is refused at load. Left: (1) egress from
  tickr-auth's uid to SES: an interface VPC endpoint for the SES API in the server's zone (about
  7.30 USD a month, not approved), or the public endpoint with a host job that refreshes its
  addresses and the firewall rules; (2) an IAM principal limited to FromAddress signin@tickr.bot,
  with owner-run steps to create and rotate its key; (3) the activation pull request, with an
  independent review. Status: deferred to the move to Production. The sign-in cutover goes
  ahead without it: passkey and password only, `[email] enabled` stays false; nothing else in
  tickr-auth sends mail (password and recovery-code requests use the address only as the
  account's name and budget key). Before Production: pick (1), then (2) and (3).
- **W20** One product name for people: every text a person sees says "Tickr.bot" (the app name), not "Tickr";
  internal names stay (repositories, code, bundle ids, service names, the `Tickr-App` header). The
  apps are renamed first (display name, in-app texts, the `tickrbot://` scheme, tickr-ios#155).
  Left: (1) bot alert titles shown in push and Telegram: `ALERT_TITLE` (api/__main__.py), `TITLE`
  (runtime/__main__.py), `ENDED_TITLE` (runtime/alerts.py) and the CLI alerter's "Tickr {env}"
  (cli.py), one source for all of them, with the tests that match on the old title; (2) the site's
  texts (tickr-web), checked against W18; (3) e-mails, among them the sign-in code mail (W19).
  Status: decided, apps in progress, (1) in review (the alert titles, the Live Activity start title and
  the server-silent push and Telegram texts), (2) and (3) proposed.
- **W5** Site features: settings, model training, maybe statistics; the dashboard stays in the apps.
  Status: decided, scope in W1.
- **W6** One bot per user in the cloud on a rented server (AWS or similar), with a limited set of
  settings and a model trained on them; no Tailscale, the apps connect to the server. Status:
  decided, design in W1. The owner's own Sandbox bot moved there earlier (T15, done in v1).
- **W7** Broker token security for live accounts, designed before any server work: who holds the
  credentials, how they are stored, used and revoked, what happens on a leak. Status: decided as a
  must, design in W1.
- **W15** Business market-data licence before the closed beta (Massive Business, about 2,499 USD a
  month, startup discount through sales). Status: decided (2026-11-19), before the beta.
- **W16** An early, simple build submitted to Apple to test App Store rule 3.2.1(viii) before the
  apps are finished; with it the App Store listing (privacy policy, screenshots, an App Store Connect
  record) and its review. Status: decided (2026-11-19).
- **W17** A clear cancel and refund flow (the top complaint about competitors). Status: decided
  (2026-11-19), details in W1.
- **P2** (W12) First-run setup after sign-up: "Connect Webull" (W7 decides how the credentials are
  held, never a file or a log), account check, alert channel (app push with the Apple Developer
  Program and APNs, Q6), preflight as a checklist.
- **P3** Running the user's cloud bot from the apps: start, stop, status and the reason the bot is
  not trading; settings only through v3 screens and the site.
- **P4** Updates and data: a bot update never runs with a position open, database migration with
  backup, export of logs and a diagnostics bundle without secrets.
- **P6** User documentation in the apps and on the site (English and Spanish): setup, every setting, every refusal
  cause, what to do on each alert.

Exit: W1 agreed, W3-W7, W15-W17 and the kept P items built; a new user signs up, connects Webull and
runs a full Sandbox day on the cloud bot.

## v6: Selling it (only if the owner still wants to after v5)

- **F1** Check the "Tickr" trademark, buy the domain, add a license file (the repository is public
  without one).
- **F4** Company, securities lawyer (tool, not advice), direct sale of the notarized Mac app by
  subscription (App Store rule 3.2.1(viii) blocks trading apps from individuals), closed beta.

## Owner questions

Open: none.

Answered (recorded in `docs/decisions.md`):
- **Q1** Manual trades in the bot's account are ignored: still fenced and alerted, never touched;
  they block entries only in their own symbol (or every symbol while a foreign order's symbol is
  unknown) and do not count toward the position limit (2026-11-16, with 2026-11-15).
- **Q2** A halt, or a position that cannot close: keep the resting stop, alert, send no order into the
  halted book, close at the first chance once trading resumes, the next morning if forced
  (2026-11-16).
- **Q3** What counts as "Sandbox proved the strategy": R1's promotion ladder, written in
  `docs/promotion.md`.
- **Q4** Captured quotes, bars and decisions are kept forever (archived as gzip, never deleted);
  low disk is caught by preflight's `[runtime] min_free_disk_mb` check (2026-11-16).
- **Q5** A new listing without relative-volume history is refused with a typed cause (2026-11-16).
- **Q6** iMessage is enough before unattended days; app push waits for v5. Status: superseded (2026-11-25): the Apple Developer Program is bought, and app push is being built (#828).
- **Q7** The pattern day trader rule does not apply to the owner's Webull margin account; the bot
  adds no day-trade limit of its own (2026-11-27).

## Dropped, merged into other items or moved

Kept for the record; ids are never reused.

- **R2** Walk-forward run as the standard evaluation, with a counter of how often each data set and
  hold-out was used. Status: merged into R15 and R16 (2026-11-19).
- **R3** Parameter sweep and sensitivity report: result against each parameter moved by one step; a
  strategy must sit on a plateau, not a peak. Status: merged into R15 and R16 (2026-11-19).
- **R41** Tuning of the hand-written strategy. Status: dropped (2026-11-27): the model
  replaces the strategies; no more tuning.
- **R4** Fewer parameters for new strategies. Status: dropped (2026-11-25, model re-scope); hand-written
  strategies are not extended.
- **R6** Pre-registered R21 test (screener rank 21 and lower, `tickr/b4b5/preregistered.txt` in
  project files) on the May-Aug data. Status: dropped (2026-11-25, model re-scope); it was frozen (2026-11-19).
- **R7** Recheck on recorded live days: screener rank and source vs outcome (old Q46), acceleration check
  (old #153-33). Both studied on history 2026-11-15 (`docs/strategy-ledger.md`): rank fades, source predicts
  nothing, acceleration does not help. Status: dropped (2026-11-25, model re-scope); it was frozen
  (2026-11-19).
- **R8** Candidate `price-action-v2` (no-progress exit, old Q43; trigger confirmation, old #153)
  judged by replay and observers. Status: dropped (2026-11-25, model re-scope); it was frozen (2026-11-19).
- **R9** Per-variant evidence and missed-moves "trade of the day". Status: dropped (2026-11-25, model
  re-scope) (PR #772 closed).
- **R10** Spike-entry setup block, built as the spike setup of `price-action-v3`. Status: dropped
  (2026-11-25, model re-scope); it was frozen (2026-11-19).
- **R11** Observers see what they would trade (discovery applies the union of liquidity rules; left
  over from #403). Status: dropped (2026-11-25, model re-scope) (PR #764 closed).
- **R12** Intra-minute breakout entry on the L1 stream, a strategy variant.
  Status: dropped (2026-11-25, model re-scope); it was frozen (2026-11-19); tick data returns in R21.
- **R13** Model research order (decided 2026-11-18): the remaining 6 questions of the wide model, then
  the entry model, then the exit model. Status: superseded by R19 and R20.
- **R25** Shadow: the model decides live without orders. Status: dropped (2026-11-25, model re-scope)
  (no shadow run); the first model run is ACTIVE in the Sandbox.
- **T4** History sessions declared by the strategy. Status: dropped (2026-11-25, model re-scope) (PR #774
  closed); the model loads 20 days of history from Massive by its manifest.
- **T5** A variant stores only its differences from its strategy. Status: dropped (2026-11-25, model
  re-scope) (PR #765 closed).
- **S7** Try before apply on strategy parameters. Status: dropped (2026-11-25, model re-scope); replaced by
  the Model lab what-if on stored model answers (R30).
- **P1** One installable Mac app with the bot, local API and scheduled jobs. Status: dropped
  (2026-11-19), the cloud bot replaces it.
- **P5** Strategies without code for the user (templates and the advisor). Status: dropped (2026-11-25,
  model re-scope); replaced by the "New model version" flow of mockup v126.
- **P7** Clean-machine test of the installable Mac app. Status: dropped (2026-11-19) with P1.
- **T1** Trailing stop / stop tightening by replace (best price since entry minus 1.5 ATR, at
  least the fill after +1.0 R), with the mockup boards MacTrailing and IOSTrailing. Status: dropped
  (2026-11-28): it belonged to the hand-written strategy, and the model manages its own exits
  (R17, T13). The pure rule `src/tickr/risk/trailing.py` and `[trailing_stop]` (off, never in the
  loop) go with R28's cleanup; the replace facts (V1, F5) stay in `docs/webull-facts.md`.
- **V3** GTC protective stop at entry (decided 2026-11-18): the broker-side stop placed GTC instead
  of DAY. Status: dropped (2026-11-28): outside the regular session Webull refuses every DAY and
  every session-ALL stop and accepts a GTC CORE stop, which could act only in the regular session (unproven)
  (`docs/webull-facts.md` F7), so a GTC stop protects nothing pre- or post-market; nothing is held
  overnight, and X4's hand-over gives each regular session its DAY stop.
- **O4** Turn off "Use Tailscale DNS" on the Mac: after a Wi-Fi drop the bot is blind for about a
  minute while names do not resolve. Status: obsolete (2026-11-28): the bot runs on the AWS server.
- **F2** Written answer from Webull on third-party use. Status: moved to O3 (2026-11-19), asked
  now because it decides v5; nothing else here starts before the answer.
- **F3** Landing page and waitlist; continue only with real demand (about 200 emails in 2 to 3
  months; under 50 means stop). Status: covered by W2 and its email field (2026-11-19).
- **F5** Strategy marketplace. Status: dropped (2026-11-25, model re-scope); it was postponed earlier.
- **F6** Selling access through ticker.bot (an idea to discuss later): software, not
  advice; the user sets the main settings. Subscription covers Sandbox only (N hours of bot runtime,
  N model trainings); Production and extra Sandbox time paid by credits, charged for time, never a
  share of profit; backtests on the user's own settings sold too. Credits running out stops new
  entries early with warnings and keeps a reserve to finish open trades, never leaving a position
  without a broker stop. Status: moved into W1 (2026-11-19); O3 still gates selling it.
