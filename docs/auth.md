# tickr-auth: accounts and sign-in behind api.tickr.bot

tickr-auth (`src/tickr/auth`, `python -m tickr.auth`, settings `config/auth.toml`) is the one
place people sign in: the Mac and iPhone apps and, later, the tickr.bot site. It replaces the
site's sign-in for the apps, so a new sign-in no longer needs tickr.bot to be up.

## Shape

- A separate service on the bot host: its own process, OS user, loopback port, data folder
  (`[store] store_dir`, never the bot's `data_dir`) and secret. It never reads the bot's data
  folder, order inbox, broker credentials, env file or `config/bot.toml`.
- Its own environment and image: the WebAuthn verifier (py_webauthn, pinned with hashes in
  `ops/auth/requirements.txt`) needs a cryptography release the Webull SDK refuses, so the bot's
  environment never imports `tickr.auth` and CI tests it in a separate step.
- Hand-off to the bot: after a strong sign-in tickr-auth signs the same 60-second single-use
  RS256 grant the bot's `POST /session` already checks (`tickr.api.signin`: issuer, audience,
  scope, app, owner account, lifetime, jti once). The bot then issues its own device tokens; the
  trading API never sees a password or a factor, and tickr-auth never holds a trading token. An
  outage of tickr-auth leaves trading and signed-in devices running.

## Routes

Behind the HTTPS proxy at `[server] path_prefix` (`/auth/v1`), POST with
`Content-Type: application/json`, Host one of `[server] hosts`. Both are 404 while
`[passkey] enabled` is false.

| Route | Body | Answer |
| --- | --- | --- |
| `/auth/v1/passkey/challenge` | `{}` | `200 {challenge, rp_id, timeout_ms, user_verification}` |
| `/auth/v1/passkey/sign-in` | `{credential, client}` | `200 {grant, expires_in, email}` |

`credential` is the WebAuthn assertion in its JSON form (`id`, `rawId`, `type`, `response` with
`clientDataJSON`, `authenticatorData`, `signature`, `userHandle`, base64url). `client` is one of
`[grant] clients`. The app trades `grant` at the bot's `POST /session` as before.

Refusals are `{"error": code}`: `passkey_refused` (401, every failed check alike), `rate_limited`
(429, Retry-After), `busy` (503: all request slots or challenge places taken), `bad_request`
(400), `too_large` (413), `misdirected` (421), `not_found` (404). The failed check is written to
the journal, never sent.

## Passkey checks

The RP stays `tickr.bot`, so the owner's existing passkeys work in the apps (Associated Domains
`webcredentials:tickr.bot`). A native Apple assertion for that RP signs the origin
`https://tickr.bot`, which is checked exactly (`[passkey] origin`); the API's own name is never
an accepted origin. An assertion signs the owner in only when all of these hold: type
`webauthn.get`; the challenge is one this service issued for this ceremony, unexpired and not
used (it is consumed by the attempt, in the same transaction as the outcome); no `crossOrigin`
or `topOrigin`; rpIdHash of `tickr.bot`; user present and user verified; the credential is
stored, its COSE algorithm is ES256 or RS256, and the signature holds with its public key; the
`userHandle` equals the one stored with that credential; backup state only with backup
eligibility, and eligibility unchanged since registration; the counter: both zero is fine,
otherwise the new value must exceed the stored high-water mark (which only ever rises); the
account is active and an owner or admin.

Limits: failed sign-ins per client address and per account, challenges per address (sliding
windows, `[limits]`), at most `[passkey] max_waiting_challenges` challenges waiting, at most
`[server] max_concurrent_requests` requests at once, a body cap and a socket timeout.

## Store and secrets

SQLite (`[store] database_file`, 0600 in a 0700 folder, WAL): accounts, passkeys (public keys,
user handles, counters), challenge digests and the journal (time, event, account id, cause; no
address, no credential, nothing typed). Journal lines older than `[store] journal_days` are
deleted at start.

The grant signing key is the one secret: base64 PKCS#8 DER in the variable named by
`[grant] key_variable`, read once at start, never logged. `new-grant-key --out <file>` writes a
new one to a 0600 file (never the terminal); `public-key` prints its public half for the bot's
`[api] remote_signin_key_file`.

## Commands

`python -m tickr.auth [--config config/auth.toml] <command>`: `serve`, `add-account --id
--email --role`, `import-passkeys --file` (a JSON list of the site's passwordless login
passkeys; the whole file is checked before anything is written), `list-passkeys --id`,
`remove-passkey --credential`, `new-grant-key --out`, `public-key`.

## Not yet here

Password, emailed code, TOTP and recovery codes; ending the bot's sessions when a passkey is
removed or an account disabled (a loopback revoke route on the bot API); the service's image,
OS user, secret delivery and proxy path (tickr-infra); the apps and the site calling it; the
cutover (bot issuer and key switch to tickr-auth, allauth retired).
