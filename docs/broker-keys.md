# Broker keys entered on the site

How a broker key typed on tickr.bot reaches the bot without any process the internet can reach
ever holding it. The paper environment (`sandbox`) takes its key this way; the real-money one
(`production`) has an empty `credential_state_file` and no key from the site.

## Who holds what

| Process | Reachable from the internet | Holds |
|---|---|---|
| The page in the owner's browser | – | The key while it is typed; the worker's public key, pinned in the site's release |
| API | yes | The sealed envelope while it relays it; what `GET /broker` shows |
| tickr-auth | yes | The key that signs broker grants |
| Credentials worker | no | Its private key; the candidate in memory; write access to the broker keys' store |
| Bot, start checks | no | The active key |

## One change, step by step

1. The page seals the key pair to the worker's public key (`broker/keyentry.py`). The public key
   is pinned in the site's release and never read from the API: an API that could name the key
   could name its own and read what is sealed to it.
2. The owner confirms with a fresh passkey. tickr-auth signs a broker grant for one action,
   environment and key generation; for a new key it also names the envelope's digest.
   With it comes a grant that only reads, for as long as a change may take.
3. The API relays envelope and grant to the worker (`api/keyrelay.py`, `POST /broker/key` on the
   page's live socket). It decides nothing about them.
4. The worker checks the grant itself (`api/brokergrant.py`), spends it, opens the envelope and
   starts an attempt (`broker/enrollment.py`): read-only broker calls, no orders
   (`broker/webull/keycheck.py`). The broker's silence is no verdict: it is asked again until the
   attempt's time is up. The token the owner approves meanwhile stays in memory
   until step 6 and is stored with the key, so the bot starts with it and the owner approves once.
5. The owner picks the account by a one-use handle, with a grant for that.
6. The worker writes the change as pending, which closes entries, stores the key under a new
   generation and names it in the key state (`broker/keyworker.py`). The old key stays in the
   store. The change ends once a restarted bot reads the chosen account with the new key; every
   other stored key is deleted just before that.

The API reaches the worker only through a Unix socket (`broker/keysocket.py`) that answers no
other account: one request, one answer. A refusal carries the worker's own words and nothing of
the request. A lost answer is not asked for again, since the grant is spent. A read tells what
came of it: a new key by its attempt, an account choice or a removal by the committed generation
and the pending change, which it carries too.

Removing the key takes a grant of its own, for one of two ways. Both close entries at once.
`remove_now` takes the key out of the key state in the same step: a position that is still open
keeps only the stops already at the broker. `remove_when_flat` waits until the broker shows no
position, no working order and no order with an unknown outcome, and can be turned into
`remove_now` while it waits. Either ends once the bot runs without a key and the stored keys are
deleted. While another change is under way a removal is refused; the owner can always revoke the
key at the broker.

A bot on another server than tickr-auth also gets `remove_when_flat` grants without a page, while
its user is being removed (docs/auth.md, "Invites"): they come with the answer to its fetch of
revoke events, and the API relays them as it relays a page's (`api/revokepull.py`). The worker
checks them the same way. The fetch names each key's generation and pending change, never more.

## What each part stops

| If | Then |
|---|---|
| The API is taken over | It sees sealed text only. It can drop a request, not read a key, put another in its place (the grant names the digest) or repeat one (a grant is spent once). The worker forgets spent grants when it restarts; inside a grant's lifetime a repeated new-key request then checks the same key again, a repeated account choice finds no attempt, and a repeated removal is refused before it touches anything, because the change is pending or the key it names is no longer the active one. A read can be repeated and has no effect: the worker asks the broker at its own pace. |
| The API is taken over while an account is picked | It names the accounts to the page, so it can have another account of the same key picked than the one shown. Production still needs the owner authorization, whose command on the server shows the account it is for. |
| A program in the bot's containers looks for more rights | The services, their units and the deploy start them without capabilities and with `no-new-privileges`, so it cannot become root, the one account there that reaches the server role and with it the worker's private key. |
| Someone seals their own key to the public key | No grant names it, so it is never opened. |
| An envelope is sent for another owner, environment or generation | It does not open: they are its OAEP label. |
| The grant key is stolen | The thief can make the worker check a key of theirs. They can also remove the active key: entries close, and an open position keeps only the stops already at the broker. Production still needs the owner authorization file, which names the account. |
| The site's release is changed | The page can read what is typed. Nothing on the server can prevent this; the release is deployed from the owner's machine only. |

## The envelope

- Plain text: JSON with exactly `app_key` and `app_secret`.
- RSA-OAEP, SHA-256 for both hash and MGF1, a key of 3072 bits or more.
- Label (UTF-8 lines, no trailing newline): `tickr-broker-key/v1`, the owner's account id, the
  environment, the active generation the page showed (`none` for the first key).
- The page takes the account id from `GET /broker` (`owner`) and the generation from the
  `generation` of `active` there, `none` when `active` is null. An API that names either wrongly gets
  an envelope that does not open: the grant tickr-auth signs names the real ones.
- Sent as standard base64. The grant's `envelope` is base64url SHA-256 of that text, unpadded.

## The stored keys

`broker/keystore.py` keeps one file per generation in a folder on the server's disk that only the
worker's account can enter. A file holds the key pair,
its account id and the approved access token (null where the broker checks none). Each file is
sealed with AES-256-GCM for its environment and
generation, so a file moved to another name does not open. The data key comes from the server's
secret store into memory and is never on that disk, so a disk or a snapshot of it alone gives no
key. A file is written once. Older files are deleted only after the key to keep has
been opened; a removal deletes them all.

## The worker process

`python -m tickr.broker.keyprocess serve` (`broker/keyprocess.py`, `[broker_keys]`) serves every
environment whose `credential_state_file` is named, each with its own socket, store folder and
state. `new-keys` makes its three secrets, `public-key` prints the key the site pins, `set-up`
makes an environment's first state once, `move-in` takes over the key of the env file once
("Moving a key out of the env file").

Beside answering requests it works in rounds: it asks Webull about a key being checked, takes a
key out once its removal is due, keeps the handover file equal to the committed key and ends a
change. It believes only the running bot's own report (`broker/keyreport.py`,
`runtime/key_change.py`), written to a folder the API does not mount: which generation the bot
runs, whether it read the account, and whether the account is flat by a broker read made after
that very change closed entries. A missing or old report leaves a new key pending. For a removal
it means that nothing runs the key any more.

## What the bot does on a change

`runtime/key_change.py` looks at the key state on every loop pass. While the committed key
is not the one it runs, the bot asks for its own restart as soon as the handover file holds that
key and it has no open trade and no live order; until then it keeps the key it was started with,
because the other key may be for another account. That also covers a key committed while the bot
was starting, and a start that got a key the worker then never committed. It asks once for each
pair of the two keys, across restarts (journal `key-restart-requested`): a start that still did
not load the key is journaled as `key-change-failed` and entries stay closed. A bot that is not
running picks the key up at its next start. A key that was taken out ends the bot. An
account chosen in the app (`choose-account`) counts only for the key it was chosen under, so a
new key trades the account picked with it.

The watchdog holds the key too, for its read-only checks. It follows the bot: once another key is
handed over and the bot's database shows no open trade and no live order, it ends and Docker starts
it again with that key. When the key was taken out it ends at once. It ends once for a key; a start
that still did not load it alerts `watchdog-cannot-check` and goes on with every check that needs
no broker. An account that looks flat counts only when the bot's last report names the watchdog's
own key; otherwise the watchdog reports that it cannot check. Without a key it reports that only
while the bot's database still shows an open trade or a live order.

## From the store to the bot

The worker writes the committed key to `<environment>.env` in a folder in the server's memory
(`broker/keyhandover.py`): the variables the env file would hold, the access token and the
generation. The worker owns the folder and the bot's group may read it. The container entrypoint
loads the file after the env file when `TICKR_KEY_FILES` names it, and drops what the env file
says about the variables in `TICKR_KEY_NAMES`: with no file the job starts without any key. The API runs under the bot's
account too, so its container does not get the folder.

Without the file no generation is set and the trading gate stays closed. The adapter puts the
token where the SDK looks for one, once per generation (`broker/webull/keytoken.py`), so a token
Webull renewed later is kept and a token of an older key is not.

## The key state

`credential_state_file` says which key is active; `config.credential_state` reads it before every
entry and `broker/keystate.py` is what writes it. Of the key and the account it holds only what
may be shown.

| Field | Meaning |
|---|---|
| `generation` | The active key's number; 0 when none is connected. The bot trades only if it was started with the same number. |
| `issued` | The highest number ever given out. Every change takes a new one when it starts, so the number of a removed key or of a failed change is never used again. |
| `owner`, `account_digest` | Who entered the key and which account it is for; null without a key. |
| `key_last4`, `account_label` | What `GET /broker` shows of the key: its last characters and the masked account; null without a key. |
| `pending` | The change under way. While it is set, no entry is sent. |
| `changing_since` | When that change began; null without one. |

While entries are closed, sells, stop moves and cancels still pass on the key the bot was started
with (`trading_gate(protective=True)`), so an open position keeps its stop and its exit. That ends
when the owner takes the key out: at `remove_now` at once, at `remove_when_flat` once the account
is flat. A state file that is lost or damaged closes entries only. In an environment that needs
the owner authorization file, that file must name the generation the bot runs.

A worker that stops halfway leaves `pending` set, so entries stay closed until the change is
settled.

## On the server

`ops/keys/compose.yaml` runs the worker from the bot's release image as a compose project of its
own (`tickr-keys`), under the account `tickr-keys`, with a read-only root and no capabilities.
Stopped, it leaves the bot trading on its key; only a change waits. `ops/keys/smoke.sh` starts it
that way in CI. The folders have the same path on the host and in every container:

| Folder | Owner, group, mode | Seen by |
|---|---|---|
| `/srv/tickr-keys/store` | `tickr-keys`, 0700 | the worker |
| `/srv/tickr-keys/state` | `tickr-keys`, 0755 | the worker writes; API, bot, watchdog, start checks read |
| `/run/tickr-keys/socket` | `tickr-keys`, the bot's group, 2750 | the worker writes; API reads |
| `/run/tickr-keys/handover` | `tickr-keys`, the bot's group, 2750 | the worker writes; bot, watchdog, start checks read |
| `/run/tickr-keys/report` | the bot's account, 0755 | the bot writes; the worker and the watchdog read |

The API runs under the bot's account, so what it may not see is what its container does not mount.
The account, the folders, the secret and the refusal of instance metadata are tickr-infra's.
`render-systemd` writes the folders into `limits.env`. While no environment names a
`credential_state_file`, a missing folder stops nothing: Docker makes it, owned by root. So
tickr-infra's `tickr-keys-setup` sets the owner and mode of folders that are already there too.
Once an environment names one, a container refuses to start without them and `deploy-server.sh`
refuses folders that differ from this table (`keys-folder-unsafe`).

## Moving a key out of the env file

There is to be one way to keep a broker key on every server: entered on the site, in the sealed
store. A server that ran on a key of its env file (`tickr-bot/env`) moves it once per environment,
without anybody typing or seeing it:

```sh
docker compose ... run --rm -T keys python -m tickr.broker.keyprocess --config /app/config/bot.toml \
  move-in sandbox --account-ending <last 4 of the account number the app shows> < /run/tickr/env
```

- `move-in` reads the App Key and Secret from its input and checks them as a key from the site:
  a token, which the owner may have to approve in the Webull app, then the account list.
- The account is the one whose number ends as said, not the env file's account variable: an
  account chosen in the app counts only for the key it was chosen under, so the moved key must
  name it itself. An ending that fits no account, or two, moves nothing.
- The bot is stopped and its account proven flat at the broker (`require-flat` with the image and
  `bot.toml` it ran with) before the move, and the bot starts again only with the moved key. The
  check makes a new token for the App Key the bot ran on, and whether that disturbs the token in use
  is not proven (docs/webull-facts.md, "Two processes, one token"): a running bot could lose the
  means to move a stop or to exit. The watchdog may report `watchdog-cannot-check` until then.
- It runs while the worker is stopped and only in an environment with no key connected, so it never
  replaces one. The change is pending until a bot started with the key has read the account.
- The env file and its secret are not changed. Until the secret is rewritten, the way back is the
  earlier release with its `bot.toml`: it names no `credential_state_file` and starts with the env
  file's key. It may then ask for a token to be approved in the Webull app once more.

Once both environments of a server run on moved keys, `tickr-bot/env` is written again without the
`WEBULL_*` names.

## Switching on a server

Each step on a running server needs the owner's yes. One environment at a time, paper first.

1. tickr-infra is applied and its `tickr-keys-setup` has run ("Broker keys worker" there).
2. `tickr-keys/env` is filled with the three secrets of `new-keys`; `systemctl restart
   tickr-keys-secrets`.
3. The release is built whose `bot.toml` names the environment's `credential_state_file` (in
   `state_dir`), `grant_key_file` and `web_broker_keys_enabled = true`. It is pulled, and its
   `bot.toml` and `ops/keys/compose.yaml` are on the server for the worker, beside the files the
   bot still runs with.
4. Where the env file holds a key, the bot is stopped first, and `require-flat` must pass with the
   image and the `bot.toml` the bot ran with: they read the broker with the env file's key. The new
   release finds no connected key here and asks the database alone, so a line with `broker_read:
   false` does not count (an older release without that field always reads the broker). The bot
   stays stopped until step 5 is done. Then, with the worker's image and files: `set-up
   <environment>`, `move-in` where the env file holds a key, and the worker is started. `public-key`
   prints what the site pins for this server.
5. The bot is deployed. `deploy-server.sh` proves it flat with the key handed over. On a server with
   no key yet it asks the database alone (`require-flat`), because the API that takes the first key
   comes with this deploy; the bot itself starts once a key is connected.
6. The change has ended (`GET /broker` shows the key and no pending change), entries are open and
   the account is the same as before.
7. tickr-auth's `[broker] enabled` and the site's release with the pinned key open the form.

### A further user's server

The three settings are the release's, so they are the same on every server (`tickr.serverconfig`
lets none differ). The steps above move a server that already trades with an env file key; a further
user's server never gets one. Nothing is moved there and `move-in` is not run: its `tickr-bot/env`
holds no `WEBULL_*` value, and its user enters the key on the site. In this order:

1. Steps 1 and 2, before its first deploy. Without them `deploy-server.sh` refuses with
   `keys-folder-unsafe`.
2. Its user's account is in `config/servers/<name>.toml` (`remote_signin_accounts`) and
   `web_session_enabled` is true there, in the release it runs. Until then no grant is accepted and
   the site's socket is closed, so no key can be entered: the server stays without a key and its bot
   opens nothing.
3. `set-up <environment>`, the worker is started, and the bot is deployed. It has no key yet.
4. Step 7 with this server's own `public-key`; its user enters the key, and step 6 is read.

## Not yet done

Before keys are entered on the site: the probe of what Webull answers to a wrong key
(docs/webull-facts.md), and a security read of the site's key form.
