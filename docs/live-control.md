# Live control

`src/tickr/live/` holds the owner's switch for opening risk in an environment that requires
owner authorization, and the admission fence that every broker send of that environment passes.
The Webull adapter passes every trading request of such an environment through it
(`live/fence.py`), after `trading_gate()`, which stays the first barrier (CLAUDE.md rule 5).
The apps turn it on and off through the API (`api/livetrading.py`).

## States

| State | Meaning |
|---|---|
| `off` | No opening send. Before Live was ever on, nothing at all. Afterwards a fill that arrived late still gets its stop and its close: reducing sends are admitted as in `winding_down`. |
| `on` | Entries, stops and closes are admitted. The switch records the authority it was armed under: owner, account digest, generation, money limits (their digest, and the next day's when it was confirmed ahead), authorization revision and the session's security version. |
| `winding_down` | Opening sends are refused. Only reducing sends on the bot's own holdings are admitted, until every admitted send has a known outcome and the armed account is read flat by a read taken after the last admission and resolution. Then `finish_off` turns the switch `off`. The owner may also confirm again before that, under the same account and key, which turns it back `on`. |

Off is never a blind stop: positions keep their broker stops and are closed by the engine's
normal exit rules, on the account they were opened on.

## Turning Live on

1. `issue` creates an intent for one session: it binds the environment, the authority, the
   switch revision it expects, the owner, the session family and its security version. A newer
   intent voids older open ones. Issuing needs the switch `off`,
   `winding_down` on the same owner, account and key, or `on` with changed limits to confirm; it
   also needs no pending authority change, the session's account to be the owner, and a security version at or above that account's floor.
2. The client confirms the exact bytes of `Intent.message()` (ASCII lines, prefix
   `tickr-live-on/v2`). A native app signs them with its step-up key (ECDSA P-256 over one
   SHA-256 pass); the site presents a fresh user-verified passkey proof from tickr-auth whose
   binding is `base64url(SHA-256(message))` without padding. A fixed vector in
   `tests/live/test_control.py` pins the bytes.
3. `commit_native` / `commit_web` check the proof, spend it once, and check that nothing changed
   since issue: the switch state and revision, the authority, the sign-in, the security
   version and its floor. Any change voids the intent; it is never re-created. Success turns the
   switch `on` and stores a receipt the owner can read back.

A wrong key or signature leaves the intent open (`proof_mismatch`), so a stray request cannot
cancel the owner's pending confirmation.

## What stops it

| Event | Effect |
|---|---|
| Off from any client | Voids open intents (also while already off, so a confirmation on its way lands on a closed intent, after a restart too). `on` becomes `winding_down`. |
| Logout or a new sign-in | Its intents can no longer be confirmed: a confirmation counts only from the sign-in that asked. An active switch stays as it is. |
| Raised security floor | Voids intents below it; a switch armed below it goes `winding_down`. Older or repeated floor notices change nothing. |
| Staged or changed authority | Blocks issuing and committing; a switch armed under another authority or other money limits (`settings_schema` `money_limit`) goes `winding_down` within one loop pass of the bot, or at the next admission, committed even when that send is refused. Restoring identical content does not turn Live back on. |

## The admission fence

Each place, amend or cancel is one operation with a stable id and an operation version per client
order id. `dispatch.admit` records it in the same transaction that reads the switch, before the
transport is called; Off takes the same lock, so each send is wholly before Off or after it. A
redelivered operation raises `AlreadyAdmitted`: its outcome is read from the broker, never sent
again (CLAUDE.md rule 3).

Every start of a sender takes a new sender epoch; an older epoch admits nothing more. A send's
outcome is settled with `resolve` by its own sender, or by any sender once its epoch is fenced.

In `winding_down`, and in `off` once Live has been on:

- a cancel of an entry is admitted only for an order the holding lists among the bot's working
  entries and never among its stops or closes, so a stop cannot be cancelled under another role;
- a stop or close is cancelled only as the engine's staged exit step (stop before a close, or a
  close being repriced);
- an amend targets a working bot order;
- sell quantities are reserved together against the freshly reconciled bot-owned quantity,
  per order at the largest quantity it may hold: its listed quantity, or that of an admitted
  place or amend of it whose outcome is not known yet (in this environment and armed account).
  So a same-quantity reprice of a full stop passes; a second sell over the held quantity, or one
  beside an unresolved amend that would take the total over, does not;
- without a holding for the symbol, or with one read before the last resolved sell of that
  symbol on the armed account, no reducing send is admitted (`exposure_unknown`).

If the armed account, generation or owner is gone, nothing is sent at all; broker stops stay as
they are and the exposure is reported, never managed from another account.

## Refusal codes

`tickr.live.control.Cause`: `live_not_off`, `live_still_ending`, `authority_pending`, `not_the_owner`,
`session_revoked`, `intent_unknown`, `intent_closed`, `intent_expired`, `intent_stale`,
`proof_used`, `proof_mismatch`, `live_not_winding_down`, `not_flat`, `account_still_read`,
`admissions_unresolved`.

`tickr.live.dispatch.Refusal`: `live_off`, `entries_stopped`, `authority_changed`,
`authority_unknown`, `old_sender`, `exposure_unknown`, `over_reconciled_quantity`,
`not_a_staged_step`, `not_a_bot_order`: what each means to an operator is in `docs/reference.md`.

## Changing the environment

`runtime/live_switch.py`, one step per loop pass of the bot. The environment in use is `[run]
environment` unless `[live] environment_file` in the data folder names another one that requires
owner authorization; `config.load` reads it in every process, so the file is the single answer.
Only the bot writes it, and only with no open trade and no live order:

- Live on for an environment other than the one that runs: entries stop (`live_starting`), open
  paper trades end by the normal rules, then the bot names the environment and asks for its own
  restart;
- the switch is off in its environment: the bot deletes the file and restarts home the same way.

The watchdog and the API see that the file no longer names their environment, end, and are started
again by Docker. Each environment has its own database (`runs_database_file`), so paper and real
trades never mix. The operator's pause of new entries goes along: the first run in another
environment takes it from the one before, on or off (`keep_pause` in `runtime/live_switch.py`).

Why it winds down is recorded. A changed money limit (`limits`) waits for the owner: nothing new is
bought, and with nothing open the bot stays where it is until the owner confirms the limits or
turns Live off. Every other cause (`off`, `authority`, `security`) ends in `off` once a broker
read begun after the last send shows nothing of the bot's open. Entries see all of this as a closed
trading gate with its own code; the fence decides about each order by itself.

If the armed account is read by no key any more, no such read can come and Live stays winding down.
Nothing opens, and the operator ends it with `tickr give-up-live` ([operations.md](operations.md)):
in one step it ends that account's trades and orders in the bot's records and turns Live off. It
refuses while the key in place reads that account, or which account it reads is unknown.

## Storage

One SQLite file, created owner-only (0600) before SQLite opens it; rollback journal, `synchronous
= FULL`, `BEGIN IMMEDIATE` for every write. A store of another layout is refused, never
migrated, and so is a file other accounts can open. In the environment Live trades in, a store that
cannot be opened refuses the bot's start with that cause; a paper bot runs on without it, journals
`environment-move-failed` and opens it at a later pass. Settled records older than `[live] record_keep_days` are dropped.

How the adapter uses it (`live/fence.py`):

- the role comes from the order: the bot is long only, so a buy opens, a sell with a stop type
  protects and any other sell closes; an amend or a cancel takes the role of the order it names;
- the broker key is the one the process runs. While a key change is under way that key still
  protects the positions it opened, and nothing opens. A bot restarted during the change knows
  its key's generation only; when the switch was turned on for that generation, the switch names
  the owner and account, otherwise nothing is sent (`authority_unknown`);
- the holding is read from the broker (positions and open orders) only when the switch is not
  `on`, and again when the last read is older than `[live] holding_max_age_seconds` or cannot size
  the send. Orders under both `[orders]` client order id prefixes are the bot's. The held quantity
  is the account's; the engine's own records bound a sell further to the bot's shares;
- a store or a holding read that does not answer means not sent, tried again at the next step. An
  answer the store does not take is kept and settled before the next send;
- a lost answer is settled by a Detail read: a place by its order, a change by the finished order.
  Absence, and a change not seen, count only in a read begun `[live] absent_after_request_times`
  times the request's longest time after it, because the request could still have been on its way;
- one process sends. The bot takes the sender epoch at its start, before its first broker read,
  a command at its first send, both under the bot's lock, so the older sender is gone. A process that only reads never takes it;
- a combo is refused.

The owner authorization is written by `tickr authorize-environment` (`src/tickr/live/authorize.py`,
`docs/deploy-server.md`); its `revision` field, which only rises, is the authorization revision of
the authority.

## Not yet done

- The apps send Apple's proof of their step-up key, but no real iPhone, iPad or Mac has been signed
  in with it against the server yet (`docs/backlog.md` O8).
