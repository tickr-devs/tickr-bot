# tickr-auth: accounts and sign-in behind api.tickr.bot

tickr-auth (`src/tickr/auth`, `python -m tickr.auth`, settings `config/auth.toml`) is the one
place people sign in: the tickr.bot site and the Mac and iPhone apps (passkey). It replaces
the site's own sign-in, so a new sign-in no longer needs tickr.bot to be up.

## Shape

- A separate service on the bot host: its own process, OS user, loopback port, data folder
  (`[store] store_dir`, never the bot's `data_dir`) and secret. It never reads the bot's data
  folder, order inbox, broker credentials, env file or `config/bot.toml`.
- Its own environment and image: only its own libraries, pinned with hashes in
  `ops/auth/requirements.txt` (py_webauthn verifies the passkeys), and no broker SDK. The bot's
  environment never imports `tickr.auth` and CI tests it in a separate step.
- Hand-off to the bot: after a strong sign-in tickr-auth signs the same 60-second single-use
  RS256 grant the bot's `POST /session` already checks (`tickr.api.signin`: issuer, audience,
  scope, app, owner account, lifetime, jti once). The bot then issues its own device tokens; the
  trading API never sees a password or a factor, and tickr-auth never holds a trading token. An
  outage of tickr-auth leaves trading and signed-in devices running.

## Routes

Behind the HTTPS proxy at `[server] path_prefix` (`/auth/v1`), POST with
`Content-Type: application/json`, Host one of `[server] hosts`. The four passkey routes
(challenge, sign-in, register/start, register/finish) are 404 while `[passkey] enabled` is
false. With it on, `serve` needs the data key variable (`[secrets] data_key_variable`) even when
password and TOTP are off.

| Route | Body | Answer |
| --- | --- | --- |
| `/auth/v1/passkey/challenge` | `{client}` (sign-in) or `{purpose}` (a proof for one change) | `200 {challenge, rp_id, timeout_ms, user_verification}` |
| `/auth/v1/passkey/sign-in` | `{credential}` | `200 {grant, expires_in, email, bot}`, plus `site_grant, site_expires_in, account_read, account_read_expires_in` for a site client while `[site] enabled`; for a site client of an account in setup or without a password or TOTP, while `[invite]` or `[self_recovery]` is enabled, `200 {setup, missing, email, expires_in}` |
| `/auth/v1/password/sign-in` | `{email, password, client}` | `200 {pending, second_step: "totp", expires_in}` |
| `/auth/v1/totp/sign-in` | `{pending, code}` | `200 {grant, expires_in, email, bot}`, plus `site_grant, site_expires_in, account_read, account_read_expires_in` for a site client while `[site] enabled` |
| `/auth/v1/password/set` | `{proof, password}` | `200 {status: "ok"}`, plus `account_read, account_read_expires_in` for the site |
| `/auth/v1/totp/enroll` | `{proof}` | `200 {enrollment, secret, uri, expires_in}` |
| `/auth/v1/totp/enroll/confirm` | `{enrollment, code}` | as `password/set`; only `{status: "ok"}` when it finishes a setup |
| `/auth/v1/passkey/register/start` | `{proof}` | `200 {registration, options}` (WebAuthn creation options) |
| `/auth/v1/passkey/register/finish` | `{registration, credential}` | `200 {status: "ok"}` |
| `/auth/v1/passkey/remove` | `{proof, id}` (purpose `passkey-remove`) | as `password/set`; 404 `no_passkey`, 409 `last_passkey` |
| `/auth/v1/account/factors` | `{read}` (the `account_read`) | `200 {passkeys: [{id, system, created_at, last_used_at}], password, totp}` (`[site] enabled`); 401 `read_refused` |
| `/auth/v1/live/proof` | `{credential}` | `200 {proof, expires_in}` (site only, `[live] enabled`) |
| `/auth/v1/places/proof` | `{credential}` | `200 {proof, expires_in}` (site only, `[places] enabled`) |
| `/auth/v1/broker/grant` | `{credential}` | `200 {grant, expires_in, read_grant, read_expires_in}` (site only, `[broker] enabled`; a `read` gets the last two) |
| `/auth/v1/bot/events` | `{delivered, newest}`, optional `keys`, bearer token of one bot | `200 {events, recoveries, removals}` (a bot on another server, below) |
| `/auth/v1/recovery/register/start` | `{secret}` | `200 {registration, options}` (`[recovery] enabled`) |
| `/auth/v1/recovery/register/finish` | `{registration, credential}` | `200 {status: "ok"}` |
| `/auth/v1/recovery/codes` | `{proof}` (purpose `recovery-codes`) | `200 {codes}` (shown once) |
| `/auth/v1/recovery/request` | `{email, password, code}` | `200 {status: "received"}` (no grant) |
| `/auth/v1/invite/create` | `{proof, email}` (purpose `member-invite`, the owner) | `200 {account, email, invite, expires_in, receipt}` (`[invite] enabled`; the token is shown once) |
| `/auth/v1/invite/register/start` | `{invite}` | `200 {registration, email, options}` |
| `/auth/v1/invite/register/finish` | `{registration, credential}` | `200 {setup, missing, email, expires_in}` |
| `/auth/v1/setup/password` | `{setup, password}` | `200 {missing}` (`[invite]` or `[self_recovery] enabled`) |
| `/auth/v1/setup/totp/enroll` | `{setup}` | `200 {enrollment, secret, uri, expires_in}`, confirmed at `totp/enroll/confirm` |
| `/auth/v1/invite/again` | `{proof, email}` (purpose `member-invite-again`, the owner) | as `invite/create` |
| `/auth/v1/member/remove` | `{proof, email}` (purpose `member-remove`, the owner) | `200 {status: "ok", receipt}`, or `200 {status: "closing", state, buys_stopped_at, watch}` while the member's bot is emptied first |
| `/auth/v1/member/removal` | `{watch}` | `200 {status: "closing", state, buys_stopped_at}`, at the end `200 {status: "ok", receipt}` |
| `/auth/v1/password/reset/request` | `{email, client, language}` (`en` or `es`) | `200 {status: "received", expires_in}` (every address alike, site only, `[reset] enabled`) |
| `/auth/v1/password/reset/code` | `{reset, code}` (the link's token) | `200 {reset, email, expires_in}` (the token of the next step) |
| `/auth/v1/password/reset/finish` | `{reset, password}` | `200 {sign_in, expires_in}` |
| `/auth/v1/password/reset/sign-in` | `{sign_in}` | as `totp/sign-in`; 503 `revocation_pending`: ask again with the same token |
| `/auth/v1/recovery/link` | `{email, client, language}` | as `password/reset/request` (`[self_recovery] enabled`) |
| `/auth/v1/recovery/start` | `{recovery}` (the start link's token) | `200 {state, email, opens_at, seconds_left}`; `state` is `waiting` or `ready` |
| `/auth/v1/recovery/status` | `{recovery}` | the same |
| `/auth/v1/recovery/cancel` | `{cancel}` (a cancel token, or the start link's) | `200 {status: "cancelled"}` |
| `/auth/v1/recovery/setup/start` | `{setup}` (the setup link's token) | `200 {registration, email, options}` |
| `/auth/v1/recovery/setup/finish` | `{registration, credential}` | as `invite/register/finish` |
| `/auth/v1/methods` | `{}` | `200 {methods}` (always on) |

`methods` lists, by name, the sign-in methods served now: `passkey` and `password` (with
the authenticator code as its second step), each only while its routes answer, and
`password_reset` and `account_recovery` while a forgotten password can be replaced, and a lost
account recovered, from the site. An
app shows a method missing from the list as not available, never as an error. A method this
service does not have yet (a passkey or recovery code as the second step) is
never listed; it joins the list, under its own name, in the release that adds its routes.

`credential` is the WebAuthn assertion in its JSON form (`id`, `rawId`, `type`, `response` with
`clientDataJSON`, `authenticatorData`, `signature`, `userHandle`, base64url). `client` is named
once, where the sign-in starts (the sign-in challenge, or the password step), and is kept with
the challenge or the pending sign-in; the finishing request cannot change it. It is one of
`[grant] clients` (the apps) or, while `[grant] web_enabled`, `[grant] web_clients` (the site).
An app's grant has `aud` `[grant] audience` and is traded at the bot's `POST /session` as before;
the site's has `[grant] web_audience`, which only the bot's web session route accepts. The client is
declared by the caller and proves nothing about which program asked: the apps and the site share
one WebAuthn origin, so a page on it can name an app client. The audience split limits what a
grant opens; nothing downstream may treat `client_id` as proof of the app.

Browsers: the apps send no `Origin`. A request carrying one is refused (403 `forbidden_origin`)
unless `[grant] web_enabled` is on and it equals `[server] site_origin`; then it may start only a
sign-in for a `[grant] web_clients` client (a request without an Origin only for an app client),
and its answers carry `Access-Control-Allow-Origin` with that origin. An OPTIONS preflight from
that origin answers 204 (POST, `Content-Type`, `[server] cors_max_age_seconds`); no credentials
are allowed, since the ceremonies use no cookie (the page calls with `credentials: "omit"`).
The site is default deny: a request with its Origin, preflight included, may call only the routes
in `[server] site_routes` and ask only for the challenge purposes in `[server] site_purposes`;
anything else answers 403 `forbidden_origin` (404 to a preflight). These lists do not limit a
request without an Origin, and an absent Origin proves nothing about who asked: every route still
needs its own credential.

`proof` is a passkey assertion over a challenge asked for with the purpose of the one change it
authorizes: `password-set` for `/password/set`, `totp-enroll` for `/totp/enroll`,
`passkey-register` for `/passkey/register/start`, `passkey-remove` for `/passkey/remove`. Each route consumes only its own purpose, so a
proof made for one change cannot authorize another; a proof never signs in, and a sign-in
challenge never proves.

Live proof (off while `[live] enabled` is false; both parts then answer 404): the site asks the
bot for a Live-on intent, then for a challenge here with `{"purpose": "live-on", "client",
"binding"}`, where `binding` is the bot's (base64url of 32 bytes) and is kept with the challenge.
Only a request with the site's Origin and a site client may ask. `/live/proof` takes the
assertion (user verification required, a PIN is enough) and, only for the owner of a
bot (`[bots.<name>] owner`, never an admin), at its current security version and with no revoke waiting, returns
a proof: an RS256 token signed with the grant key but of its own type (header `typ`
`tickr-live-proof+jwt`, `token_use` `live-proof`, `purpose` `live-on`, no `scope`), with
`aud` `[live] proof_audience`, `sub`, `client_id`, `sv`, `binding`, `jti` and a lifetime of
`[live] proof_lifetime_seconds`. The bot's `signin.check` refuses it as a grant and
`signin.check_live_proof` refuses every grant. A proof turns nothing on: the bot compares its
binding with the intent it issued, spends that intent once and decides at its own commit point.

Places proof (off while `[places] enabled` is false; both parts then answer 404): the same
ceremony for one showing of the device list's addresses. The site asks the bot for a binding
(`POST /devices/places/challenge` on its live socket), then for a challenge here with
`{"purpose": "device-places", "client", "binding"}`, and `/places/proof` returns, for the bot's
owner only and under the same checks, a token of its own type (`typ` `tickr-places-proof+jwt`,
`token_use` `places-proof`, `purpose` `device-places`, `aud` `[places] proof_audience`, lifetime
`[places] proof_lifetime_seconds`). The bot's `signin.check_places_proof` accepts only it; the
grant and Live checks refuse it.

Which bot: each user's bot has a server and an address of its own, and `config/auth.toml` `[bots]`
names every bot's origin and its accounts. A sign-in answers the account's bot as `bot` (its origin),
and everything signed for a bot (the grants, the Live and places proofs, the broker grants) carries an
audience that begins with that origin, so no other user's bot accepts it, even one that lists the same
account. An account in no table has no bot: while `[site] enabled`, the site gets `bot: null` and only the
site grant. An app, and the site while `[site]` is off, get `403 {error: "no_bot"}`, as do the Live, places
and broker routes; it counts against no failure budget.

Site grant (off while `[site] enabled` is false; the answer then carries only the web grant):
every sign-in that ends in a grant for a `[grant] web_clients` client (passkey, or password and
TOTP) also carries `site_grant`, so one sign-in opens both the bot's web session and the tickr.bot
web app's own session. It is a token of its own type (`typ` `tickr-site-grant+jwt`, `token_use`
`site-session`, no `scope`) with `aud` `[site] grant_audience`, `sub`, the account's `email`,
`bot` (its bot's origin, null without one: where the web app's pages may connect), `client_id`, `sv`, its own `jti` and a lifetime of `[site] grant_lifetime_seconds`, answered as
`site_expires_in`. The web app
checks it with the pinned grant key and opens its session for the account with that email; the
bot accepts it at no route (`signin.check`, the Live and places checks and the credentials worker's
broker-grant check `tickr.api.brokergrant` refuse it), so the web
app never holds anything that opens the bot.

Account read (with the site grant, off while `[site] enabled` is false): every site sign-in also
answers `account_read`, which the site's Security page sends to `/account/factors` to list what
the account signs in with: its passkeys (`id`; `system`, what each was made on, such as `macOS` or
`iOS` (an iPad may say `macOS`), null when the browser did not say or it was made before schema 17; `created_at`;
`last_used_at`, null until used) and whether it has a password and an authenticator. It is a token
of its own type (`typ` `tickr-account-read+jwt`, `token_use` `account-read`) for this service only
(`aud` is its own issuer), lives `[site] account_read_seconds`, opens and changes nothing else, and
ends with any change that raises the account's security version. Setting a password, confirming an
authenticator and removing a passkey therefore answer the site a new one. `401 read_refused`
means the page asks for a sign-in; it counts against no failure budget.

`/passkey/remove` takes one passkey of the proving account by `id`. It raises the security version,
so every sign-in of the account ends, as a new password or authenticator does; adding a passkey
ends none. The proof may come from the passkey it removes. The last passkey always stays.

Broker grant (off while `[broker] enabled` is false; both parts then answer 404): the site asks for
a challenge with `{"purpose": "broker-key", "client", "request"}`. `request` is one of
`{action: "read", environment}`, `{action: "create", environment, generation, envelope}`,
`{action: "select", environment, generation, attempt}` and `{action: "remove", environment,
generation, mode}` (docs/broker-keys.md). It is validated and kept with the challenge, and
`/broker/grant` signs it from there, so the passkey check covers exactly what the grant says. The
rules on who may ask are those of the Live proof. A change comes with a second grant that only
reads and lives `[broker] read_lifetime_seconds`, so the page can follow the change without
another passkey check. The credentials worker checks each grant (`tickr.api.brokergrant`); the
bot's sign-in and Live checks refuse it.

The password routes answer only with both `[password] enabled` and `[totp] enabled`; the
enrolment routes with their own switch.

## Password and TOTP

A password alone never yields a grant. `password/sign-in` checks the address and password (one
Argon2id verification also for an unknown address, so neither the answer nor its time shows
whether the address has an account) and opens a pending sign-in bound to the account for
`[pending] seconds`. `totp/sign-in` finishes it with a code: codes of the steps within
`[totp] skew_steps` of now, only for a step later than the last accepted one, so a code never
works twice; `[pending] max_attempts` wrong codes void the pending sign-in.

Adding a passkey, setting a password and enrolling TOTP each need a fresh passkey proof in the same
request. The exceptions are a forgotten password ("Forgotten password"), which needs the emailed link
and an authenticator code, and a self-service recovery, which needs the emailed link and a wait
during which any old factor stops it. An emailed link, a recovery code or a password alone never
authorises a factor change. A new password
must be `[password] min_length` to `max_length` characters and not in the breach corpus (Have I
Been Pwned range API, only the first five hex of its SHA-1 are sent; if the service does not
answer, the password is accepted and the failure journaled; redirects are refused and the
answer is read up to `[password] breach_max_bytes`). Argon2id hashes are computed at most
`[password] max_concurrent_hashes` at a time. TOTP secrets are sealed with AES-256-GCM under the
data key (`[secrets] data_key_variable`), with the account id as associated data.

A new passkey is created for the account's existing user handle, with its passkeys excluded,
as a discoverable credential with user verification, ES256 or RS256, attestation "none". The
registration response must carry the exact origin, the RP id hash, user verification, no
crossOrigin or topOrigin, and a credential id not stored yet; each registration allows one
attempt. The registration remembers the passkey that proved it: if that passkey is removed
before the finish, or the account is disabled or loses its signing role, the finish is refused,
so removing a stolen passkey also ends any registration its holder opened. The registration
challenge is kept in clear with the pending entry (single use, `[pending] seconds`), unlike
tokens, which are stored only as digests.

Registrations share `[pending] max_per_account` with pending password sign-ins and TOTP
enrolments. Whoever knows the password can hold that count and so delay a registration; a
passkey sign-in still works, and the hold ends with `[pending] seconds`.

Budgets for passwords: the typed address (case and outer spaces ignored, the same for an address
with or without an account) is checked against the per-account failure budget before any hashing;
an account holds at most `[pending] max_per_account` pending sign-ins or enrolments.

These budgets are separate on purpose; do not merge them. Whoever knows the owner's address can
keep the password path refused (`[limits] failures_per_account` wrong passwords per window), and
whoever knows the password can hold all of the account's pending sign-ins; in both cases the
owner's passkey still signs in, because its budget is its own. The limiter tracks at most
`[limits] max_tracked` keys and refuses a new key while its table is full of keys that failed
inside the window (fail closed). For the password budget a key is any typed address, so filling
the table closes the password path for one window; each client address may fail only
`[limits] failures_per_address` times, so that needs about `max_tracked / failures_per_address`
client addresses (over 800 with the shipped numbers), and passkeys are not affected.

A stored or enrolling TOTP secret that does not open under the listed data keys (its key was
dropped) is a refusal: `code_refused` for a sign-in or an enrolment (the enrolment ends), and
`reseal` stops naming the account and writes nothing.

Refusals are `{"error": code}`: `passkey_refused`, `password_refused`, `code_refused` (401,
every failed check of that kind alike), `password_length`, `password_invalid`,
`password_breached` (400, when setting one), `rate_limited`
(429, Retry-After), `busy` (503: all request slots or challenge places taken),
`revocation_pending` (503: a security change has not reached the trading API yet),
`setup_required` (403: a right sign-in of an account still in setup), `bad_request`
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
account is active and an owner, admin or member.

Limits: failed sign-ins per client address and per account, challenges per address (sliding
windows, `[limits]`), at most `[passkey] max_waiting_per_address` challenges waiting per address
and `max_waiting_challenges` in all, at most `[server] max_concurrent_requests` requests being
worked at once (the body is read first, so a stalled sender holds no slot), a body cap and a
socket timeout. Each factor (passkey, password, TOTP) has its own per-account failure budget,
so wrong passwords sent with the owner's address never block the owner's passkey. A refusal is
charged to the account only once the credential's userHandle
matched, so a credential id alone cannot spend the owner's budget. Any unexpected error (a store
locked past its timeout) answers 503 `busy`; only its type name reaches stderr.

## Members and setup

An account has a role. `owner` and `admin` are accounts of the trading API on this server; a
`member` is an invited person who signs in here and to the site and has no access to that trading
API: the snapshot says `eligible: false`. An invite puts nobody in `[bots]`, so a member has no bot
and gets no grant for one until the config names the account; from then on it gets the grants and
the revoke events of its own bot like any other account. Only the account `[bots.<name>] owner`
names confirms Live, a broker key or a places showing, for that bot and whatever its role, except
an admin. Only the role `owner` invites and removes people. A member's email is the invited one;
the store refuses to change it.

An account can be held in setup (`accounts.setup_required`): until it has a passkey, a password and
TOTP nothing is signed for it (no grant for an app or the site, no Live or places proof, no broker
grant). A right sign-in answers 403 `setup_required`. While `[invite]` or
`[self_recovery]` is enabled, a right passkey sign-in from the site answers a setup token and what
is missing instead (`password`, `totp`, in the order to ask), so a person who stopped half way goes on.
An account that is not held but lacks a password or TOTP gets the same answer there; nothing else
changes for it: its sessions, apps and proofs go on. The write that adds the last of
the three ends the setup in its own transaction. The mark is written when the account is made,
never derived from the factors: an
account made by `add-account`, or before schema 13, is not held although it may lack a password
or TOTP. `add-account` makes owners and admins only.

The setup token (`src/tickr/auth/accountsetup.py`; its routes answer while `[invite]`
or `[self_recovery]` is enabled)
stands for a fresh passkey proof for the two factors that are still missing, for
`[pending] setup_seconds` and only while the account is in setup or lacks the factor to add. An account has one: a newer one
ends it, and so does a security change or the end of the setup. `setup/password` has the same
length and breach rules as `password/set`; `setup/totp/enroll` opens an enrolment that is
confirmed like any other. Neither raises the security version: an account in setup has no session to
end, and any other only gets a factor it lacked, never another in place of one it has. An unknown, ended or expired token answers 401 `setup_refused`: sign in with the passkey
again. After the last factor the person signs in with the passkey and gets the grants.

## Invites

Off while `[invite] enabled` is false: the routes and the challenge purpose answer 404. A new
person signs up only by the owner's invite (`src/tickr/auth/invite.py`). `invite/create` needs a
passkey proof of the owner made for inviting (an admin is refused). It makes a member account for
that email, held in setup, and answers a one-use token once; the site mails it as a link. The
store keeps the token's digest for `[invite] invite_seconds`. An address that already has an
account, in any case of its letters, answers 409 `account_exists`; one that is not a plain
address 400 `email_invalid`.

`invite/register/start` takes the token in the body and spends nothing: it answers creation options
with the account's user handle, a fresh challenge and user verification required, and the
account's email, which the person sees and cannot change. `invite/register/finish` verifies the
creation and, in the same transaction, stores the account's first passkey, ends the invite and opens the
setup token ("Members and setup").
A failed registration is one attempt; the invite stays usable for another. An unknown, used,
ended or expired invite answers 401 `invite_refused`, which counts against the address's failure
budget. An invite works only for an account in setup that has no passkey, and any security
change of the account ends it. Nothing here signs a grant.

`invite/again` starts a member over, for someone whose link ran out or who lost their factors: in
one transaction it retires the passkeys, password, TOTP and recovery codes, puts the account back
in setup, raises the security version and answers a new token, which replaces any older one. The
account keeps its id, email and user handle. It also brings a removed member back.
`member/remove` disables the account and raises its version: no sign-in, setup or invite of it
works from then on. An address that is no member's, the owner's included, answers 404
`no_such_member` and changes nothing. Neither ends a session the site already opened: the web
app ends it when it makes the call.

A member who owns a bot (`[bots.<name>] owner`) is removed last, after the bot is emptied, so that
no positions and no broker key are left with nobody able to sign in to them
(`src/tickr/auth/removal.py`). `member/remove` then answers `closing` with a `watch` token, and:

1. The account is marked as closing. The member still signs in, to see and to sell what is held,
   but confirms nothing more: a Live proof, a places proof and a broker grant answer 409
   `removal_under_way`, and so does `invite/again`.
2. The bot reports its broker keys with every fetch of its events (below) and gets for each a
   broker grant `remove` / `when_flat` for the generation it reported: buys stop, the positions
   end by the bot's own rules, then the key is deleted (docs/broker-keys.md).
3. The report that names an environment, no key and no change under way disables the account, as
   above; the event of that goes out in the same answer.

`member/removal` reads how far it is: `state` is `waiting` (the bot has not taken the removal),
`closing_positions` or `deleting_key`, and `buys_stopped_at` when the bot first reported the removal
(null before); at the end it answers the receipt. An unknown `watch` token
answers 401 `removal_refused`. Calling `member/remove` again goes on with the same removal and
replaces the token. The mark stays after the end, so a key connected by a grant signed just before
it is removed too; `invite/again` ends the mark.

The member is refused with 409 `has_bot` where the bot cannot be told: the bot on this server, or
`[broker] enabled = false`. Turned off during a removal, no more grants are signed and the removal
waits. A bot that is gone for good never reports; taking it out of `[bots]`
and calling `member/remove` again closes the account at once.

The three answers carry a `receipt` for the web app, which does its own part of the change (its
account, the mail) only with one, never on its own session alone. It is signed with the grant key
and is a type of its own (`typ` `tickr-member-receipt+jwt`, `token_use` `member-change`), with the
`aud` and the lifetime of a site grant: `sub` and `email` of the person, `by` the owner's email,
`change` (`invite`, `invite-again` or `remove`), on an invite `invite_sha256` (hex, of the token
as answered) and a `jti` the web app spends once. A lost answer is made up for by the same call
again (`invite/again` after an invite). Neither the bot nor a site sign-in accepts it.

An invite does not take one of the `[pending]` places: it waits for a day, and only the owner can
make one.

## Security version and revoke

Each account has a security version. Setting a password, confirming a TOTP enrolment, removing a
passkey, `invite/again`, `member/remove`, `sign-out-everywhere` and `disable-account` raise it by
one and, in the same transaction, end the account's open ceremonies (pending sign-ins, enrolments, registrations) and
queue one outbox event (event id, account, version, cause). A ceremony records the version it
started at and is refused if the version moved before it finishes; a passkey proof is checked
again against the version when its change is written, so a proof never carries past another
change. `setup/password`, a TOTP enrolment opened with a setup token and, while an account is in setup, any
other leave the version as it is ("Members and setup"); `password/set` and the rest raise it, which
ends a setup token too. The end of the setup ends the account's open ceremonies without a new
version. Every grant carries the version in claim `sv`, and the bot refuses a session below the
account's floor (docs/api.md, "Revocation floors"). The event of an account with no bot
is marked delivered unsent and holds back nothing.

The sender (`[revoke]`, `src/tickr/auth/revoker.py`) posts each undelivered event to the trading
API's loopback `POST /internal/revoke` with the bearer token in `[revoke] token_variable`, and
marks it delivered only on 204. Each event carries the store's `generation` and the store
revision of its change (`outbox.revision`, set in the change's transaction and never changed
after; events queued before schema 11 got one step past the store's revision at that migration,
so at or past their change). A failure is retried with the same event id, version and revision, the
wait doubling from `retry_seconds` up to `max_retry_seconds`; the bot applies an event
idempotently. While an account has an undelivered event, no grant is signed for it: sign-in
answers 503 `revocation_pending`. At start the sender posts each account's newest event again
until each is acknowledged, so a trading API restored from an older backup gets its floor back.
The sender fails closed: a redirect is refused (the token goes to the configured url only), any
answer but 204 keeps the event, and an answer that cannot succeed until an operator fixes the
cause (a wrong token, an account the trading API does not list, a refused body) keeps the
account without grants. stderr says so once per event and outcome, and again when the event is
finally delivered; no error ends the sender's thread. The service needs SQLite 3.35 or later. Passkey or password sign-in
cannot be on without `[revoke] enabled`, and the url must be http to a loopback address.

Only the bot on this server is posted to. A bot on another server (`[bots.<name>]
events_token_sha256` not "none") fetches its own events (`src/tickr/api/revokepull.py`): every `[api]
revoke_pull_seconds` its API posts to `/auth/v1/bot/events` with its bearer token,
`{"delivered": [<event ids it applied>], "newest": <true until its first good round>, "keys":
{<environment>: {generation, pending}}}` (`keys` left out when it cannot read them), and gets
`{"events": [<bodies as posted>], "recoveries": [{account, recovery}], "removals": [{environment,
grant}]}` (`removals` only while its owner is being removed, "Invites"): the waiting events of its own accounts, at most `[revoke]
events_per_answer`, and with `newest` also each account's newest one. An event counts as delivered
once its id comes back, so the account gets no grant before that, as with a posted one. Neither
server opens a port for this, and tickr-auth still connects nowhere but the loopback route. A token
opens only that route and only its bot's accounts. It is made on the bot's server by `python -m
tickr.api events-token`, which prints the digest for this config and never the token; a new one
replaces the old at once. Without a good round for `[api] revoke_pull_alert_seconds` the bot alerts
once, and once when events arrive again. A bot with no sign-in
account fetches nothing. An event of an account in no `[bots]` table is marked
delivered unsent: there is no sign-in to end.

## Store and secrets

SQLite (`[store] database_file`, 0600 in a 0700 folder, WAL): accounts, passkeys (public keys,
user handles, counters), challenge digests and the journal (time, event, account id, cause; no
address, no credential, nothing typed). Journal lines older than `[store] journal_days` are
deleted at start and once a day while serving.

The store has an identity and an authority revision (schema 9, the `authority` table): a random
`generation` written once, and a `revision` that SQLite triggers raise by one in the same
transaction as every write changing who may sign in or with what (an account's role, activity,
security version or user handle; a passkey, password or TOTP added, changed or removed; a
recovery code or approval issued or spent; a revoke event queued). Each account records the
revision of its own last such change; since schema 10 an email change and a passkey row changed
in place count too, and since schema 13 the setup mark. A sign count, last-used time or TOTP
step does not move it, and neither do queued mails or recovery requests
(they change nothing). A data-key rotation re-seals TOTP secrets and so moves the revision
without changing authority: a higher revision means "read again", not "access changed". A
release older than the store's schema refuses to open it (a rollback needs the matching store
backup).
`tickr.auth.sync.snapshot` reads every account's version, eligibility (active, set up, and
`owner` or `admin`), Live role, last change and oldest unacknowledged revoke event in one
transaction, for the trading API's reconciliation. `tickr.auth.syncsocket` serves it while `[sync] enabled` (off):
a Unix socket in `[sync] socket_dir`, mode 0660, in a host folder owned by tickr-auth's account
with the API's group and the setgid bit (2750), so the socket gets the API's group (`[sync]
reader_gid`, checked after the bind; connecting needs write permission on the socket); the
folder is mounted read-only into the API's container only. Stopping closes the listener and
removes the socket. A connection is
answered only when the kernel's `SO_PEERCRED` uid is `[sync] reader_uid` (the API's account);
any other peer is closed without a byte and logged with its uid. Nothing is read from a
connection: the peer gets one compact JSON snapshot and the connection ends, one at a time,
each within `[sync] answer_timeout_seconds`. The API's side (`tickr.api.authsocket`) checks
that the socket's owner is `[api] auth_sync_uid` before reading, and refuses an answer over
`[api] auth_sync_max_snapshot_bytes` or slower than `auth_sync_timeout_seconds` unparsed.
Both containers mount the host folder (`/srv/tickr/auth/sync`, tickr-infra's): tickr-auth
read-write at `[sync] socket_dir`, the API read-only at the folder of `[api] auth_sync_socket`;
neither mount creates a missing folder. While `[api] auth_sync_enabled` is true, the API
fetches one snapshot every `[api] auth_sync_poll_seconds` (`tickr.api.authpoll`) and applies it
to its checkpoint (`tickr.api.authsync`); only an applied snapshot renews freshness, and stderr
gets one line per change of outcome (applied, or one cause). Each revoke event is applied to the
checkpoint after the floor, and holds its account until a snapshot at or past its revision; a
checkpoint that cannot be written answers `503` so tickr-auth sends the event again.

The gate (`_authority_refused` in `tickr.api.server`), also only while the switch is on: a
sign-in (before its grant is spent), a refresh (before the refresh token is retired) and every
request of a signed-in app or browser on the remote port ask the checkpoint first
(`Reconciler.refused`, with the session's or grant's security version). An account tickr-auth
does not let sign in (`not_eligible`, `unknown_account`), a sign-in or grant below the highest
version the checkpoint learned for the account, from a snapshot or an event
(`version_behind`: a late or lost revoke event cannot keep it alive), or a sign-in made before
sessions were bound to an account (`unbound_session`), gets `401` (with a Bearer challenge on
bearer routes only). Every other cause (`snapshot_stale`, `pending_snapshot`,
`uninitialized`, `checkpoint_unreadable`, a block, a distrusted store) gets `503`: the app keeps
its tokens and tries again, and nothing was spent. Giving access up is never gated: a signed-in
device may always sign out (`DELETE /session`, `POST /web/session/end`) and drop its push token.
Live confirmation never rests on a cached answer: `Reconciler.live_refused(account, version,
fetch)` fetches one snapshot at confirm time (the socket round trip with its own deadline,
outside the checkpoint lock), applies it, and then asks with `live` and the session's version.
A failed pull (`snapshot_fetch_failed`), a body out of shape (`snapshot_malformed`) or a
snapshot that is not applied keeps Live off, and so does a lost owner role or a version behind
the account's, with no event needed. The Live-on route calls it once it exists.
A paired device (no tickr.bot sign-in) and the local port are not gated.

The first checkpoint is never made because the file is missing: until it exists every account
is refused (`uninitialized`). `tickr.api.authprovision.install` installs it from one complete
snapshot, validated before any lock; under the pairing locks it checks again that nothing is at
the path, refuses a snapshot listing an account below this API's revocation floor
(`floor_ahead`), and publishes the file with `authsync.create`, which links a fully written,
synced 0600 file into place and never replaces anything, so of two runs exactly one wins and an
existing or corrupt file survives. A running API reads the path again on each use while it has
no checkpoint, so it picks a provisioned file up without a restart, and stays `snapshot_stale`
until it applies a complete snapshot itself. That first snapshot comes from tickr-auth's
explicit enrollment operation (`tickr.auth.sync.enroll`), never from a snapshot read: it is
asked for on its own socket, `[sync] enroll_socket_file` beside the snapshot socket (made and
peer-checked the same way, only while `[sync] enrollment_enabled`). The API's account sends one
request, `{"format": "tickr-auth-enroll-request-v1", "deployment", "recipient"}`, naming this
deployment (`[sync] deployment`, 32 hex digits; `"none"` refuses every request) and the logical
recipient (`[sync] recipient`, `api`: Paper and Live share it). One write transaction refuses a
recipient that already has a claim (`already_enrolled`), renders the snapshot and records the
claim (table `enrollments`, never changed or removed), and commits before the answer
`{"format": "tickr-auth-enrollment-v1", "deployment", "recipient", "claim", "snapshot"}` is
sent; a lost answer leaves the claim, so no second first-use authorization is ever issued.
On the API's side, `python -m tickr.api auth-sync-enroll` (`authprovision.enroll`) sends that
request once over `[api] auth_sync_enroll_socket` (the same folder, peer uid and deadline as
`auth_sync_socket`; `auth_sync_deployment` and `auth_sync_recipient` equal tickr-auth's). It
asks nothing while sync is off, no deployment id is installed (`no_deployment`) or a file is at
the checkpoint's path (`checkpoint_exists`), so a claim is never spent for nothing. The answer
must carry this deployment, recipient and a 32-hex claim, or it is `enrollment_malformed`; a
refusal of tickr-auth comes back as `issuer_<cause>`; no answer is `enrollment_unanswered`. Its
snapshot then goes through `install`. Each refusal says what it did to the claim: nothing when
the socket failed before the request left (`enrollment_not_sent`), a local file was unusable
before asking (`local_io_failed`) or tickr-auth refused before claiming (`bad_request`,
`no_deployment`, `wrong_deployment`, `wrong_recipient`), and the command may run again once the
cause is fixed. Otherwise the claim may be (or, naming it, is) spent, `already_enrolled` meaning
an earlier request holds it: the command is never run again then, the claim is resolved through
recovery. `checkpoint_not_durable` installed the checkpoint: check the file and sync its folder. `enrollment_enabled = true` needs a deployment id. It is on only for the
deploy that binds the API (both containers on the one server, over the local socket) and off
again in the next one.

After a restore of either data disk from a snapshot, the operator ends every sign-in
(`sign-out-everywhere` for each account) and the owner signs in again with his passkey, then
checks the lists of passkeys and devices: a passkey or device removed after the snapshot is
back until it is removed again. While `[api] auth_sync_enabled` is false nothing more is needed.
With it on, the API's checkpoint and tickr-auth may then disagree; which disk went back decides
the case:

- tickr-auth's disk: the generation is the same and its revision is below the checkpoint's, so
  each snapshot is `snapshot_older` and every account stays `snapshot_stale` (503). That holds
  only until tickr-auth's revision reaches the checkpoint's: every authority write raises it,
  the `sign-out-everywhere` step above too. At an equal revision with other content the
  checkpoint is distrusted and every account is refused with `snapshot_conflict`; at a higher
  one the snapshot applies again, and an account whose restored version is below the
  checkpoint's is refused with `version_lower` while one whose version caught up is served.
  Whichever of these shows, including snapshots applying again, bind again.
- the API's disk, to a point after enrollment: its older checkpoint has the same generation and a
  lower revision, so the next snapshot applies. Nothing to do.
- the API's disk, to a point before enrollment: there is no checkpoint (`uninitialized`) while
  tickr-auth still holds the claim (`already_enrolled`). Bind again.

Binding again uses a new recipient name, because a claim is never reused: in one deploy, set the
same new name in `[sync] recipient` and `[api] auth_sync_recipient` (lowercase letters, 1 to 32),
turn `enrollment_enabled` on and remove the API's old checkpoint file (otherwise
`auth-sync-enroll` refuses with `checkpoint_exists`). Before enrolling, compare each account's
revocation floor on the API (`remote_revocation_file`) with its version in tickr-auth, and run
`sign-out-everywhere` for an account until its version reaches the floor: tickr-auth commits the
claim before it answers, so a `floor_ahead` refusal (an account's floor above the snapshot's
version) comes after the claim is spent. Only then run `auth-sync-enroll`. If it still refuses
with `floor_ahead`, or with any refusal that spends the claim, the next attempt needs another new
recipient name in both configs. Turn enrollment off in the next deploy.

There are two secrets. The data keys: `<version>:<base64 of 32 bytes>` entries, comma-separated
and newest last, in `[secrets] data_key_variable`; `new-data-key --version <n> --out <file>`
writes one like the grant key. New values are sealed with the newest; to rotate, append a
version, run `reseal`, then drop the old entry once the mail queued before it is gone and
every recovery opened before it is over and told (`reseal` leaves the `mails` and `notices` tables as
they are). The grant signing key: base64 PKCS#8 DER in the variable named by
`[grant] key_variable`, read once at start, never logged. `new-grant-key --out <file>` writes a
new one to a 0600 file (never the terminal); `public-key` prints its public half for the bot's
`[api] web_signin_key_file` (the site's grants) and `remote_signin_key_file` (the apps').

## Commands

`python -m tickr.auth [--config config/auth.toml] <command>`: `serve`, `add-account --id
--email --role`, `import-passkeys --file` (a JSON list of the site's passwordless login
passkeys; the whole file is checked before anything is written), `list-passkeys --id`,
`remove-passkey --credential`, `sign-out-everywhere --id`, `disable-account --id`,
`new-grant-key --out`, `new-data-key --version --out`, `reseal`,
`public-key`.

## Image and server

`ops/auth/Dockerfile` builds the service's own image: the hashed pins of
`ops/auth/requirements.txt`, `src/tickr/auth`, `tickr.api.authlimit`, `tickr.localsocket` and `config/auth.toml`,
nothing else of the bot (its allowlist is `ops/auth/Dockerfile.dockerignore`). It runs as its own
user (`tickr-auth`, uid 1501 on the server, never the bot's 1500), with a read-only root, no
capabilities, and one writable folder for the store. `server-image.yml` pushes it from main as
`tickr-bot:auth-<commit>` after `ops/auth/smoke.sh` has started it and checked that it serves;
CI's docker-image job does the same for every pull request.

`ops/auth/compose.yaml` is its own compose project (`tickr-auth`): the trading stack never
depends on it, so with it stopped or failing the bot, its API and position protection keep
running and only new sign-ins fail. Its memory, CPU and process limits are measured and
commented there. The host's side (the account, its env file, its store folder, the snapshot
socket folder, the firewall rules for its uid and the `/auth/v1` route) is tickr-infra's.

## Mail

Every mail this service sends goes through one durable outbox (`src/tickr/auth/mail.py`), queued in
the transaction of the change it belongs to, so a link and its mail exist together or not at all.
A mail (recipient, language, the values of its text, a link token among them) is sealed with
AES-256-GCM under the data key, a fresh nonce each time, the row and the kind as associated data,
and erased once sent, dropped or expired. How long its link works is written from the mail's own
expiry, and a mail whose text cannot be written is not queued: the change it belongs to is undone. A
link mail is tied to the account's security version and dropped when that changes; a notice of a
change that already happened is still sent. The texts are in `src/tickr/auth/mailtext.py`, English
and US Spanish, plain text and the site's mail design; images come from the site's un-hashed
`/static/web/mail/`.

A request that asks for a mail is counted when it is made, in a durable log, and refused before
the address is looked up, so a known and an unknown address are refused alike: per client address
and per typed address and kind (429 with `Retry-After`), at least `[email] resend_seconds` apart
for one address and kind (429 with `Retry-After`), in total (503 with `Retry-After`) and while
`[email] max_queued_mail` due mails wait (503 without one: nobody knows when the sender catches up).
Past an account's own budget nothing is mailed and the answer is unchanged.

The worker claims one mail for `[email] claim_seconds`, checks in the same transaction that it is
unexpired and the account at its version, and sends outside it. An unanswered send is retried with
the same mail after the claim lapses, at most `[email] max_sends` times; a refusal from the
provider drops it. When no mail can be sent at all (account paused, credentials or sender refused)
the attempt is given back, the mail stays queued and the worker waits
`[email] broken_wait_seconds`.

The sender is `src/tickr/auth/sesmail.py`: Amazon SES API v2 through the pinned botocore, with
the credentials from `[email] ses_key_id_variable` / `ses_secret_variable` only, the bundled trust
store, no ambient proxy, endpoint or config file, one attempt per claim and timeouts inside
`[email] claim_seconds`. The two SES variables are read only while `[email] enabled` is true; the
service then does not start without them.

On the server this uid reaches no resolver and no other machine. `ops/auth/compose.yaml` maps the
SES endpoint's name to the host's mail relay on 127.0.0.2 (tickr-infra, `tickr-auth-mail.socket`),
which passes the bytes on; TLS still ends at SES. Before the relay is installed nothing listens
there, so it comes before tickr-auth starts with mail on. The breached-password service has no such
relay: on the server that check is always unavailable, and a new password is accepted without it.

## Forgotten password

For a person who still has the authenticator app (`src/tickr/auth/reset.py`). Only the site asks.
`password/reset/request` answers every address the same way and mails a link, usable for
`[reset] link_seconds`, only to an account that may sign in and has a password and TOTP. Asking
again leaves an earlier link usable, so a stranger who asks cannot end the owner's, and links
take no place among the account's pending sign-ins.

`password/reset/code` spends the link for a right, unused authenticator code. A wrong one is 401
`code_refused` and counts against the account's TOTP budget too; the last of
`[reset] max_wrong_codes`, like an unknown, used, ended or expired token at any step, is 401
`reset_refused`: ask for a new link. The link alone changes nothing.

`password/reset/finish` checks the new password like any other, sets it, raises the security
version (every sign-in and every other link of the account ends; passkeys and TOTP stay), queues
the notice that the password changed and answers a one-use sign-in token. The grant can only be
signed once the trading API has taken the revoke, so `password/reset/sign-in` may answer 503
`revocation_pending` first; that leaves the token, and the site asks again.

## Self-service recovery

For the loss of the passkey and the authenticator (`src/tickr/auth/selfrecovery.py`), for every
account alike, the owner's too. `recovery/link` answers every address the same way and mails a
start link (`[self_recovery] start_link_seconds`) to an account that may sign in, has a factor and no
recovery open. `recovery/start` opens the recovery, one at a time per account: a mail with a
cancel link goes out at once, and the mail with the setup link is queued for the end of
`[self_recovery] wait_seconds`. The start link then shows the state and cancels.

Until the setup the account is unchanged: its sign-ins and factors work. The recovery ends, its
unsent mail with it, when somebody cancels it (either link; no sign-in is asked for, since
stopping is always safe), at any accepted passkey or authenticator code of the account, at
any security change, and at the end of a setup it was started during. An unknown, used, ended or expired token is 401 `recovery_refused`, and so
is the setup link before the wait is over.

`recovery/setup/start` and `finish` create the new passkey under the account's own user handle.
The transaction that stores it first retires every old factor and recovery code, raises the
security version (every sign-in ends) and puts the account back in setup; the password and TOTP
follow with the setup token, as after an invite, and no grant is signed before both are set. A
setup link not used within `[self_recovery] setup_link_seconds` ends the recovery and changes nothing.

The trading API of the account's own bot is told of its recovery (`src/tickr/auth/notices.py`). A bot
on another server reads it in `recoveries` of every `/auth/v1/bot/events` answer: each of its
accounts with its open recovery or null, as a notice says it, so there is nothing to acknowledge.
The bot on this server is posted it:
`[self_recovery] notice_url` gets when it opens, the browser and system it was started from and a
cancel token of its own, then null once it is over, whatever ended it. It raises the owner's alert
(Telegram and push) and hands the token to a signed-in app after Face ID or Touch ID
(docs/api.md, "/signin/recovery"). A failed notice is retried with the `[revoke]` waits, apart from the
revoke outbox, so it holds back no grant. The token is kept sealed with the data key
until the end is told (so an old data key is dropped only after that); a restart says an open recovery again. The mail
of the start names the signed-in apps only to an account with a bot. A notice left of an account
whose bot is gone is dropped unsent.

Somebody who reads the mailbox can therefore take the account only if, for the whole wait, nobody
opens the mail that says so, or the notice where there is one, and nobody signs in.

## Recovery

For the loss of every passkey (`src/tickr/auth/recovery.py`). Opening a request changes nothing;
the operator approves only after verifying the owner through the independent channel, then
runs `python -m tickr.auth recover --id <account> --out <file>` (refused, changing nothing,
while `[recovery] enabled` is false). In one transaction it retires
every factor of the account (passkeys, password, TOTP), voids open ceremonies, unsent link mail and
older approvals, raises the security version (the revoke outbox then ends every session and
device of the account on the trading API, and no grant is signed until that is acknowledged)
and binds one approval to the new version for `[recovery] approval_seconds`. The secret is
written to a new 0600 file, never to the terminal; the store keeps its digest; the journal keeps
the approval and the account.

`recovery/register/start` takes the secret in the body (never a URL) and spends nothing: it
returns creation options with the account's own user handle and a fresh challenge, user
verification required. `recovery/register/finish` verifies the creation and, in the same
transaction, stores the passkey and spends the approval, so of two concurrent completions one
succeeds. A newer approval, expiry or any security change ends an older one. Nothing here signs
a grant: the owner then signs in with the new passkey like any sign-in, and can then enroll
TOTP and a password again behind it.

Each account has one stable user handle (schema 7): filled from its passkeys where they agree;
an account whose passkeys disagree keeps none, and both recovery and adding a passkey refuse
until that is resolved. An account without passkeys gets a random handle of
`[recovery] handle_bytes` at approval.

A store restored from a backup could hold an approval that was spent after the backup was
taken; before serving a restored store, run `sign-out-everywhere` for every account, which ends
every older approval with the version.

`[recovery] enabled` is refused at load until the secret's handoff is built: who receives the
file, the private channel (and its fallback) that carries it to the verified owner without
passing through terminal or session transcripts or service logs, and how the approval is
audited. The total-loss path is rehearsed with a test owner before the current sign-in is
retired.

## Recovery codes

`recovery/codes` makes a new set behind a fresh passkey proof made for that change (purpose
`recovery-codes`): `[recovery] codes_count` codes of `code_bytes` random bytes, base32, shown
once (`src/tickr/auth/recoverycodes.py`). The store keeps an HMAC-SHA-256 verifier of each,
under `[recovery] codes_key_variable` (versioned like the data key, used for nothing else),
bound to the account. The same transaction voids the previous set and raises the security
version, which signs out every device of the account, the asking one included (sign in again
after saving the codes); a recovery approval voids the set too.

`recovery/request` checks the address and the password as a password sign-in does, then exactly
one code (spaces and dashes ignored, case ignored), and in one transaction spends it and records
a request. Every failure is the same `password_refused` and counts against the same budgets. A
request gives no grant, no session and changes no factor: `python -m tickr.auth
recovery-requests` lists them, and the operator still verifies the owner independently before
running `recover`.

## Not yet here

The recovery handoff (codes and approvals stay off with it); the service's image,
OS user, secret delivery and proxy path (tickr-infra); and allauth retired. The site's and the apps' sign-in are on.
