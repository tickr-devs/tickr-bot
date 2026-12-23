# Live control

`src/tickr/live/` holds the owner's switch for opening risk in an environment that requires
owner authorization, and the admission fence that every broker send of that environment passes.
It is not wired into the API, the engine or the broker adapter yet; until it is, `trading_gate()`
and the owner authorization file stay the only barrier (CLAUDE.md rule 5).

## States

| State | Meaning |
|---|---|
| `off` | Nothing is sent for the environment. |
| `on` | Entries, stops and closes are admitted. The switch records the authority it was armed under: owner, account digest, generation, money limits (their digest), authorization revision and the session's security version. |
| `winding_down` | Opening sends are refused. Only reducing sends on the bot's own holdings are admitted, until every admitted send has a known outcome and the armed account is read flat by a read taken after the last admission and resolution. Then `finish_off` turns the switch `off`. The owner may also confirm again before that, under the same account and key, which turns it back `on`. |

Off is never a blind stop: positions keep their broker stops and are closed by the engine's
normal exit rules, on the account they were opened on.

## Turning Live on

1. `issue` creates an intent for one session: it binds the environment, the authority, the
   switch revision it expects, the owner, the session family and its security version. A newer
   intent voids older open ones. Issuing needs the switch `off`, or
   `winding_down` on the same owner, account and key, no pending authority change, the
   session's account to be the owner, and a security version at or above that account's floor.
2. The client confirms the exact bytes of `Intent.message()` (ASCII lines, prefix
   `tickr-live-on/v2`). A native app signs them with its step-up key (ECDSA P-256 over one
   SHA-256 pass); the site presents a fresh user-verified passkey proof from tickr-auth whose
   binding is `base64url(SHA-256(message))` without padding. A fixed vector in
   `tests/live/test_control.py` pins the bytes.
3. `commit_native` / `commit_web` check the proof, spend it once, and check that nothing changed
   since issue: the switch state and revision, the authority, the session epoch, the security
   version and its floor. Any change voids the intent; it is never re-created. Success turns the
   switch `on` and stores a receipt the owner can read back.

A wrong key or signature leaves the intent open (`proof_mismatch`), so a stray request cannot
cancel the owner's pending confirmation.

## What stops it

| Event | Effect |
|---|---|
| Off from any client | Voids open intents (also while already off, so a confirmation on its way lands on a closed intent, after a restart too). `on` becomes `winding_down`. |
| Logout or session change | Voids that session's intents. An active switch stays as it is. |
| Raised security floor | Voids intents below it; a switch armed below it goes `winding_down`. Older or repeated floor notices change nothing. |
| Staged or changed authority | Blocks issuing and committing; a switch armed under another authority or other money limits (`settings_schema` `money_limit`) goes `winding_down` at the next admission, committed even when that send is refused. Restoring identical content does not turn Live back on. |

## The admission fence

Each place, amend or cancel is one operation with a stable id and an operation version per client
order id. `dispatch.admit` records it in the same transaction that reads the switch, before the
transport is called; Off takes the same lock, so each send is wholly before Off or after it. A
redelivered operation raises `AlreadyAdmitted`: its outcome is read from the broker, never sent
again (CLAUDE.md rule 3).

Every start of a sender takes a new sender epoch; an older epoch admits nothing more. A send's
outcome is settled with `resolve` by its own sender, or by any sender once its epoch is fenced.

In `winding_down`:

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

`tickr.live.control.Cause`: `live_not_off`, `authority_pending`, `not_the_owner`,
`session_revoked`, `intent_unknown`, `intent_closed`, `intent_expired`, `intent_stale`,
`proof_used`, `proof_mismatch`, `live_not_winding_down`, `not_flat`, `admissions_unresolved`.

`tickr.live.dispatch.Refusal`: `live_off`, `entries_stopped`, `authority_changed`, `old_sender`,
`exposure_unknown`, `over_reconciled_quantity`, `not_a_staged_step`, `not_a_bot_order`.

They join `docs/reference.md` when the fence is wired and they can reach an operator.

## Storage

One SQLite file, created owner-only (0600) before SQLite opens it; rollback journal, `synchronous
= FULL`, `BEGIN IMMEDIATE` for every write. Unknown layouts are refused, never migrated silently.

## Not yet done

Wiring into the broker adapter and the engine, importing session floors from tickr-auth, config keys
for intent lifetime and proof retention, and the API routes. The owner authorization is written by
`tickr authorize-environment` (`src/tickr/live/authorize.py`, `docs/deploy-server.md`); its
`revision` field, which only rises, is the authorization revision of the authority.

The wiring must settle, with tests:

- **Sends in flight from a fenced sender.** An epoch fences admission, not transport. A new
  sender starts only after the old process is known dead, or an absent outcome of a fenced epoch
  is settled only after the transport's longest send time has passed.
- **Protection while off.** `off` refuses every send, protective ones too. If a bot position can
  exist while off (a late fill, or the first day the fence is wired), the behaviour is decided
  and tested, for example reducing sends on reconciled bot holdings admitted in every state with
  an alert.
- **Store errors.** An exception from `admit` (a locked store, a naive time) means not sent; one
  from `resolve` or `off` is retried and reported, and Off is never lost to a busy store.
- **A stuck wind-down.** If the armed account is gone, no flat read is possible; the owner sees
  it and has a path to act.
- **Long only.** The fence treats stops and closes as sells; the mapping of orders to roles says
  so where it is written.
- **Housekeeping.** Pruning of intents, receipts and admissions, and refusing a store file with
  wider permissions than 0600.
