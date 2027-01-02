# Local API, version 1

The bot is a headless service. Clients (the status page now, the macOS app later) talk only to this
local API. The API process is separate from the bot and never talks to the broker's trading or
account routes: it serves the status and account files the bot writes and drops operator commands
into an inbox the bot reads. Its one market-data read, `GET /chart`, is off by default (below).

Planned additions for the backlog screens (advisor, trailing stop, Production gate, notifications)
are in `docs/api-planned.md`.

Run it: `python -m tickr.api --config config/bot.toml`. Settings are in `config/bot.toml` `[api]`.

## Transport and safety

- HTTP on a loopback address only (`[api] host`; a non-loopback address refuses to start).
- Every request must carry `Host: <name>:<port>` with `<name>` in `[api] allowed_hosts`, and if it
  sends `Origin`, it must be `http://<name>:<port>`. Otherwise `403`. No CORS headers are ever sent.
- Commands require `Content-Type: application/json` and a `Content-Length` within
  `[api] max_request_body_bytes`.
- Both ports close a connection that sends nothing for `[api] request_timeout_seconds` (request
  line, headers or body), so an idle or slow client cannot hold a server thread.

## Remote access

The API still binds loopback only. The apps and the site reach it over HTTPS through a proxy on the
same machine: Caddy on the bot server (tickr-infra `ops/aws/bot/files/Caddyfile`), which holds the
certificate of `api.tickr.bot`. The proxy points at a second loopback port, `[api] remote_port`,
opened only when `[api] remote_hosts_file` names a host. Every request on that port must carry a
paired device's token, whatever its `Host` header says, except `POST /pair`, which redeems a
one-time pairing code for a token; the local port never accepts the remote name. Whether a token is
needed is decided by the port a request arrives on, never by a header the caller chooses.

1. Point the proxy at `http://127.0.0.1:8767` (the `[api] remote_port`, never the `[api] port`). It
   must set `X-Forwarded-For` to the client's address (see "Failed authentication limit" below).
2. Write the proxy's host name, one per line, into the machine's `[api] remote_hosts_file` under
   `data_dir` and restart the API. The name belongs to that machine, so it lives with its data,
   never in the shared `config/bot.toml`.
3. `python -m tickr.api --config config/bot.toml pair --name iPhone` leaves a pairing link with a
   one-time code for the device `iPhone` in a file readable by you only (`[api] remote_pairing_file`
   under `data_dir`); nothing secret is printed. With the API running, AirDrop that file to the
   iPhone and open it, or paste the link in Settings › Pair with Mac, within
   `[api] remote_pairing_code_ttl_seconds`. The phone redeems the code once at `POST /pair` for its
   token; the API then deletes the link file. A copy of the link left anywhere (Files, iCloud
   Drive, a clipboard) is worthless after that or after expiry. The API's machine keeps only SHA-256
   digests: of the waiting code (`[api] remote_pairing_code_file`, with its expiry and the device
   name) and of each device's token (`[api] remote_devices_file`).

### Paired devices

Several devices can be paired, each with its own token. The device list
(`[api] remote_devices_file`, 0600) holds each device's name, its token's SHA-256, when it was
paired and when it last made an authenticated request (to the minute, so a busy phone does not
rewrite the file on every request); never a token.

- `pair --name <device>` adds a device once its code is redeemed; the devices already paired keep
  working. Pairing a name again replaces that device's token when the new code is redeemed (the
  old one works until then) and drops the push tokens stored under the name (the app registers
  again). A name is letters, digits, space, dot, dash and underscore, starting and ending with a
  letter or digit; the bot's own names `local` and `simulator` are refused (`api/devices.py`
  `RESERVED`, the same set a sign-in refuses). A new `pair` replaces a code still waiting.
- `devices` lists the paired devices: name, paired time, last-used time.
- `revoke --name <device>` revokes one device: its next request gets `401`; the others keep working.

A token is checked against every paired device's digest with a constant-time compare and no early
exit, so the time to refuse does not depend on the token. The phone paired before several devices
existed keeps working: its single hash file (`[api] remote_token_hash_file`) is moved once into the
device list as the device `default` (paired at the file's time) and deleted, by the API on the
next request or by `devices`. If both files exist with different tokens, the API refuses (`503`)
until one is deleted by hand. The iOS Simulator's token (below) is separate and not a device.

**Rolling back to a build without devices.** The migration leaves `remote_devices_file` holding the
old token's digest as device `default` and **deletes** `remote_token_hash_file`; a `.tmp` sibling
may remain only after a crash mid-write. An older build reads only `remote_token_hash_file`, so
after a downgrade every phone gets `401 nothing is paired here` until one of these is done:

- Recreate the old file from one device's digest, so that device keeps working (only one can:
  the old build knows a single token). Without printing anything, with the API stopped, from the
  repository folder (`data` is `[run] data_dir`; pick the device by name):
  `python3 -c 'import json,os;d=json.load(open("data/remote-devices.json"))["devices"];h=[x["sha256"] for x in d if x["name"]=="iPhone"][0];f=os.open("data/remote-token.sha256",os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600);os.write(f,(h+"\n").encode());os.close(f)'`
  Leave `remote-devices.json` in place: upgrading again finds the same digest in the list and
  only deletes the old file.
- Or re-pair the phone with the old build's `pair` (it writes a new `remote_token_hash_file`).
  Before upgrading again, delete `remote-devices.json`, so the new token migrates as `default`;
  with both files holding different tokens the new build answers `503` until one is deleted.

Rules on the remote port: `Host` must be one of the names in `remote_hosts_file` (no port when 443, else
`name:port`), else `403 forbidden_host`; `Authorization: Bearer <token>` is required, else
`401 unauthorized` with `WWW-Authenticate: Bearer`; an `Origin`, if sent, must be `https://<host>`.
An unreadable device list (or old token hash file) answers `503 unavailable`. The local port (the Mac app, the status
page) needs no token, as before: any process on this Mac can use it.

`POST /pair` (remote port only; the local port answers `404`): the same `Host` and `Origin` rules,
no token, body exactly `{"code": "<code from the link>"}`. `200` with `paired-v1`
(`{"token": "...", "api_version": 1}`) once: the code is burnt, the new token's SHA-256 is stored
for the device named at `pair` (added, or replacing that device's earlier token), the push tokens
stored under that name are dropped, and the link file is deleted. `401 unauthorized` when no
pairing is waiting, the code is wrong (nothing changes) or it has expired (the code and the link
file are deleted); `400` for any other body, or for a waiting code whose name is reserved (written
before `pair` refused one: the code and the link file are deleted); `503` when the code file is unreadable. Neither the code nor the token appears in
an error or the log. A missing or empty `remote_hosts_file` (the default) turns remote access off; an unreadable
one, or a name in it that is not a lowercase DNS name, stops the API at start.

`POST /session` (remote port only): signing a device in with the owner's account instead of a
pairing link. The app signs in at tickr-auth (`docs/auth.md`) on its own screens with the methods
the server offers (a passkey today) and gets a grant: a 60-second RS256 token for
`https://api.tickr.bot`, client `tickr-ios` or `tickr-mac`, carrying the account's security
version (`sv`). Body
exactly `{"grant": "<grant>", "name": "<device name>"}`, no bearer token.
The bot checks the grant itself (`api/signin.py`) against tickr-auth's key pinned in
`[api] remote_signin_key_file` and never calls the issuer. It checks the signature, `iss`, `aud`,
`token_use` "access", the `scope`, the lifetime, `iat` and `exp` (out of range is a refusal),
`client_id` among `remote_signin_clients` and `sub` among `remote_signin_accounts`. Each grant is
redeemed once: its `jti` digest is kept in `remote_signin_used_file` until it expires. `200` with
`session-v1` for the named device (added, or replacing its earlier tokens), and a
`device-session` alert (docs/operations.md). The name is the device's own: the iPhone
and iPad send their model and the start of the app's vendor id ("iPhone 3F2A1B7C"), the Mac its
computer name with only the characters a device name may hold. Signing in under a name that is
already listed replaces that device's tokens on purpose (signing the same device in again), so two
Macs with the same computer name share one entry and the later sign-in wins; rename one of them.
The push tokens stored under the name are dropped before the alert is recorded (the app registers
again once signed in), so a name that changes hands never keeps the earlier holder's tokens.
The bot's own names `local` and `simulator` are refused (`400`). `iat` may be at most
`remote_signin_clock_skew_seconds` ahead of the bot's clock. `401 unauthorized` with the one failed
check as the cause, or when sign-in is off (`remote_signin_accounts` empty, the default), counted
against the pair budget. `400` for any other body.

`session-v1` is `{access_token, access_expires_in, refresh_token, refresh_expires_in}` (seconds
from the answer). The access token is the device's bearer token on every route until it expires
(`[api] remote_access_token_seconds`); then any route answers `401` with the cause "the access
token has expired; renew it at POST /session/refresh". The refresh token lives
`remote_refresh_token_seconds`, and no token outlives the sign-in itself,
`remote_session_max_seconds` after `POST /session`: after that the device signs in again. Only
SHA-256 digests of both tokens are kept in the device list; neither is logged or echoed.

While `[api] auth_sync_enabled` is true, `POST /session` (before the grant is spent),
`POST /session/refresh` (before the refresh token is retired) and every bearer or browser request
on the remote port of a tickr.bot sign-in first ask tickr-auth's authority checkpoint
(docs/auth.md, the gate): `401 unauthorized` when the account may not sign in
(`not_eligible`, `unknown_account`), the sign-in or grant is below the account's known security
version (`version_behind`) or the sign-in is not bound to an account (`unbound_session`),
`503 unavailable` for every other cause (stale, pending, uninitialized, unreadable, blocked,
distrusted). The cause is named in `cause`; nothing is spent on a refusal. `DELETE /session`,
`DELETE /push-token` and `POST /web/session/end` are never gated.

`POST /session/refresh` (remote port only, no bearer token): body exactly
`{"refresh_token": "<token>"}`. `200` with a new `session-v1`: both tokens are new, and the
presented refresh token is retired in the same atomic write of the device list, made before the
answer is sent, so a device never has two live refresh tokens. A retired refresh token presented
again means a copy of it exists: the device is signed out (removed from the list) and a
`device-session` alert is raised. So is a refresh after the refresh token or the sign-in expired.
A refresh token that belongs to no signed-in device (malformed, or of a sign-in already ended)
is refused without an alert: it signs nothing out. Every `401` here counts against the pair
budget. An address over that budget gets `429` for such a token, and the answers above for one that
names a signed-in device, the sign-out of a used token included (for a bound sign-in, below, only its
current token gets an answer there, any other the `429`); `400` for any other body. If the
app sends a refresh and never sees the answer (a dropped connection), its refresh token may already be retired:
the app does not resend it, and asks the owner to sign in again (no grace period for a lost answer,
so a stolen token gets no second use either). A sign-in bound to its device (next) has no such case.

Bound sign-ins (`api/dpop.py`, on while `[api] bound_sessions_enabled` is true). A public client's
refresh token must be rotated or bound to the client (RFC 9700, 4.14.2); a sign-in made with a key is
bound. The app makes a P-256 key in the Secure Enclave for this sign-in and sends a DPoP proof
(RFC 9449) with `POST /session`; `session-v1` then says `refresh_bound: true`. The refresh token stays
the same for the whole sign-in, and every `POST /session/refresh` needs a new proof by that key: it
gives a new access token and moves the refresh token's end as a rotation would. The access token stays
a bearer token. No token is retired, so an app that never saw the answer asks again with a new proof.
- The proof is one JWT in the `DPoP` header: `typ` `dpop+jwt`, `alg` `ES256`, `jwk` the public key;
  claims `htm` `POST`, `htu` `[api] bound_session_origin` plus the route, `iat`, `jti` (base64url, 16 to
  128 characters, new each time) and `nonce`. `iat` is required and not used: the nonce tells the time.
- Without a current nonce the answer is `400 use_dpop_nonce` with one in `DPoP-Nonce`, current for
  `bound_session_nonce_seconds` and until the API restarts; the app signs it and sends the same body
  again. Any other fault of the proof is `400 invalid_dpop_proof`, a proof seen before included. Both
  come before the grant is spent, sign nothing out and count against no budget.
- The right refresh token without a proof, or with another key's, means a copy exists. It buys nothing,
  so it is refused `400 invalid_dpop_proof` and the device stays signed in: a copy alone never signs the
  owner out. A `device-session` alert says so, at most one per sign-in in `bound_session_alert_seconds`;
  revoking the device ends the sign-in. A token never issued is only `401`.
- The stored key decides, never the request: a bound sign-in cannot go back to rotation, also once the
  switch is off, and a proof at a refresh never binds a sign-in made without one. An app that sends no
  proof, or a device without a Secure Enclave, keeps rotation.
- A bot version without `bound_sessions_enabled` cannot read a device list with a bound sign-in: do not
  roll back to one after the switch was on.

`DELETE /session` with a device's access token revokes that device's access and refresh tokens
together, `204`, and raises `device-session`; the device signs in again to come back. The owner's
kill switch for a lost phone is `python -m tickr.api revoke --name <device>` on the bot's server
(see the device commands above): it ends the sign-in at once.

Revocation floors (`api/revocation.py`, `api/revoke.py`). A sign-in is bound to the grant's
account (`sub`), app (`client_id`) and the account's security version (claim `sv`, 0 when the
grant has none; a grant without it is refused while `[api] remote_signin_require_version` is true,
as shipped, and a malformed one always). `[api] remote_revocation_file` keeps each account's floor, the lowest
version a signed-in device may hold; it is written before the device that relies on it, and only
ever rises. A sign-in below its floor gets `401` on every route and on refresh at once, before
any cleanup, and a grant below the floor is refused at `POST /session`. A bound sign-in whose
account has no floor recorded is refused, and an unreadable floor file answers `503` to every
signed-in device and sign-in (fail closed). Sign-ins made before devices were bound have no
account; they keep working until the first revoke that reaches the apps' floor (see below),
which ends all of them. A paired device
(`pair`, the Simulator) is never ended by a floor. The site's browser sessions keep their own floor
per account (key `web-<account>`): while they sign in through another issuer than the apps
(`web_signin_issuer` against `remote_signin_issuer`), the two version counts are not comparable,
so a revoke or a site sign-in at a higher version ends only the site's sessions and never refuses
an app's grant that carries no version, nor winds down the Live trading an app turned on. While
both sign in through one issuer, as shipped (both tickr-auth), the versions are one count: every sign-in checks and
raises both floors, and a revoke raises both, ends the unbound sign-ins and winds down Live
turned on by an older sign-in. While web sessions are off, a revoke is the apps' (their floor,
the unbound sign-ins, Live) and also raises a site floor already recorded, so a browser session
left on the list never comes back with the switch; an app's sign-in then raises only the apps'
floor. No `remote_signin_accounts` id may begin with `web-`.

`POST /internal/revoke` on the third loopback port `[api] revoke_port` (0 keeps it closed; shipped
8771, tickr-auth's `[revoke] url`; never behind a proxy) is tickr-auth's only route here. Bearer: the token whose SHA-256 is
in `[api] revoke_token_hash_file` (missing = every revoke refused). That file holds only the hex
digest. It is written on the server by root from tickr-auth's own env file (the token is read
from that file inside one pipeline, never passed as an argument, typed, printed or logged), then
handed to the bot's account with mode 0600; the bot never holds the token and tickr-auth never
reads the file. A new token means a new secret value, the file written again, and both services
restarted. Body exactly
`{"event_id": "<letters, digits, dash, up to 64>", "account": "<one of remote_signin_accounts>",
"security_version": <integer >= 1>, "cause": "<lowercase and underscore, up to 32>",
"generation": "<32 lowercase hex>", "revision": <integer >= 1>}`: the last two are tickr-auth's
store identity and the store revision of the change. While `[api] auth_sync_enabled` is false a
body without those two is also read (a tickr-auth older than this format); once it is true it is
a `400`, and after the floor the event is applied to the authority checkpoint (docs/auth.md),
`503 unavailable` when that file cannot be written. Deploy the bot before tickr-auth: an
older bot refuses the new body, and tickr-auth keeps the account without grants until it is
accepted. Under the
pairing locks the account's floors that hold tickr-auth's versions rise to the version (written
first; `revoked_keys`): the site's floor while web sessions are on or one is recorded, and the
apps' floor only while the apps sign in through the same issuer or web sessions are off. Every
sign-in below a raised floor is removed from the device list in one write (while the apps
follow, every unbound sign-in too, and Live turned on by an older sign-in winds down); their
open challenges are voided,
their push tokens dropped and push tokens of any device no longer listed, or bound to an earlier
holder of a reused name, are swept; then `204` and a `device-session` alert naming the ended
devices. The floor file and its directory entry are synced to disk before any answer. When the
push store cannot be cleaned the answer is `503 cleanup_pending`: the floor and device list are
already in force, and tickr-auth's retry of the same event repeats the sweep until it answers
`204`. A sign-in at `POST /session` or `POST
/web/session` that sweeps sign-ins a raised floor ended (cleanup a crash left undone) names them
in its own `device-session` alert. A repeated or older event leaves the floor
as it is and only finishes cleanup a crash left undone, so retries are safe and never end a later
sign-in. `401` (token), `403` (not loopback, or a Host other than this listener's), `400` (body),
`409 unknown_account`, `411` (no Content-Length), `413`, `415`, `503 unavailable` (a file it needs is
unreadable), `503 cleanup_pending` (above), `404` for any other
route or method.

`POST /internal/recovery {"account", "recovery"}` on the same port, with the same token and
refusals, tells whether a self-service recovery of the account is open at tickr-auth
(`api/accountrecovery.py`): `recovery` is null or exactly `{"opens_at", "browser", "system",
"cancel"}`, when its wait ends, the browser and system it was started from (null when not known) and
the token that cancels it there. The state is kept in `[api] account_recovery_file`, `204`; a
repeat changes nothing, and a new recovery raises the `account-recovery` alert, whose text never
holds the token. The state decides no access. With `[api] revoke_pull_url` set the same notices come with
the fetched revoke events instead.

`GET /signin/recovery` (on the live socket, as every read) answers `signin-recovery-v1` for the caller's own
account: `pending`, and while it is true `opens_at` and `started_from` `{browser, system}`. A
signed-in app cancels the recovery in three steps: `POST /signin/recovery/challenge {}` answers
`command-challenge-v1` (one open per sign-in, `[api] step_up_challenge_seconds`); `POST
/signin/recovery/cancel {"challenge", "signature"}`, signed with the sign-in's step-up key over
`tickr-recovery-cancel\n<challenge>`, answers `signin-recovery-cancel-v1` `{cancel}`; and the app
posts that token to tickr-auth's `recovery/cancel` itself, since this API never calls tickr-auth.
`pending` turns false once tickr-auth's next notice arrives. Both posts are plain HTTP with
the bearer token on the remote port, never on the live socket. `409 conflict` when no recovery is open
(asked before the challenge, so no Face ID is asked in vain) or for a caller that is not a bound
sign-in, `409 step_up_expired` / `step_up_invalid` and `403 biometric_required` as for `POST
/devices/places`, `503` for an unreadable file. The listener refuses a notice with `503` too while the file is
unreadable (a notice names one account, the file holds every account's), but still alerts a new
recovery, once. To repair it, remove the file; a bot that fetches
hears every open recovery again at its next fetch, otherwise restart tickr-auth, which says each again.

The device list (`api/devicelist.py`, off while `[api] devices_enabled` is false, then `404`).
Every sign-in records what the device says about itself, display only: at `POST /session` and
`POST /session/refresh` the app's `Tickr-Device-Model` (`^[A-Za-z]+[0-9]+,[0-9]+$`),
`Tickr-Device-OS` (`^(iOS|iPadOS|macOS) [0-9]+(\.[0-9]+){0,2}$`) and `Tickr-App`, each at most 32
characters; at `POST /web/session` the browser and system named by its User-Agent, without
versions. A value out of shape is dropped, never refused; a refresh replaces only values it sends in
shape. `GET /devices` (on the live socket, a browser page's too when the site lists it as a read route)
answers `devices-v1`: the sign-ins of the caller's own account, the caller first, then the most
recently active, each with an opaque `id` stable over refreshes; no device name, token digest,
address or place. `DELETE /devices?id=<id>` signs that device out, `DELETE /devices?others=1` every
one but the caller, each exactly as `DELETE /session` would (sockets closed, push tokens dropped,
`device-session` alert), in one registry write, `204`. `404` for an id the account does not have,
`409` for the caller's own row (use `DELETE /session`) or a caller that is not a bound sign-in,
`400` for any other query, `429 sign_out_rate_limited` with `Retry-After` once the calling sign-in made
`[api] device_sign_out_limit` such calls (whatever their answers) within
`device_sign_out_window_seconds`; each sign-in has its own budget, so the account's other devices
can always sign a busy one out. The apps send it as plain HTTP with the bearer token, like `DELETE
/session`; the site's page sends it on its live socket while `/devices` is in `[api]
web_read_routes`, never over HTTP. The sign-in authority gate applies.

Device addresses and places (`api/places.py`, off while `[api] device_addresses_enabled` or
`devices_enabled` is false, then `404`). While on, a sign-in keeps the client address it came from
(`signed_in_from`) and the one its token was last used from (`last_from`, moved only with the
last-used time, so at most once a minute): the last `X-Forwarded-For` entry from the trusted
proxy, whole (an IPv6 address is not cut to its prefix, a zone is dropped), kept in the device
registry with the sign-in and nowhere else. They go when the sign-in ends: with its row at a
sign-out, or, for a sign-in whose refresh token ran out (a browser's past its idle or absolute
end), at the next request of any device. Turned off, every kept address goes at the next
request of any device. A bot from before these fields cannot read a device list that holds an address (every
device answers `503`), so the way back is: set the switch to false on the same release, restart
the api, let one request drop the kept addresses, and only then deploy an older release. No address is logged and `GET /devices` never carries one. An app shows them once
after a fresh step-up: `POST /devices/places/challenge {}` answers `command-challenge-v1` (one
open per sign-in, `[api] step_up_challenge_seconds`, replacing the earlier one), and `POST
/devices/places {"challenge", "signature"}`, the challenge signed with the sign-in's step-up key
over `tickr-device-places\n<challenge>` (ECDSA P-256 SHA-256, DER, base64; Face ID or Touch ID),
answers `devices-places-v1`: each of the account's sign-ins by its devices-v1 `id`, with each
address and the city, region and country the local IP-to-city file (`[api] device_places_file`,
DB-IP IP to City Lite) names for it now, and the `attribution` to show beside them (null without
a file). Both are plain HTTP with the bearer token on the remote port, never on the live socket.
A try spends the challenge whatever its outcome; `409 step_up_expired` for a challenge that is
unknown, used, expired or another sign-in's, `409 step_up_invalid` for a signature that does
not verify (a live-on signature never does: its text starts with another purpose), `403
biometric_required` for a sign-in without a usable step-up key (a browser's has none), `409` for a
caller that is not a bound sign-in.

The site's page asks on its live socket instead, never over HTTP, and only while `/devices` is in
`[api] web_read_routes` and `web_places_proof_audience` is set: `POST /devices/places/challenge {}`
answers `command-challenge-v1` whose `challenge` is a binding (base64url of 32 bytes, no padding).
The page has the owner confirm it at tickr-auth with a fresh user-verified passkey (challenge
purpose `device-places`, then `POST /auth/v1/places/proof`), which signs a places proof (`typ
tickr-places-proof+jwt`, `token_use places-proof`, `purpose device-places`, its own audience, at
most `web_places_proof_max_seconds`), and sends `POST /devices/places {"proof"}`. The bot checks it
against the site's issuer and pinned key, the session's account and client and its security version,
then spends the binding: `200 devices-places-v1` once, `409` for any proof that does not hold and for
a binding unknown, used, expired or another session's. No grant or Live check accepts a places
proof, and a places check accepts neither.

The account's onboarding marks (`api/onboarding.py`): `GET /account/onboarding` answers
`onboarding-v1` `{"tour_seen_at": time or null}`, when the caller's tickr.bot account finished or
skipped the first-run tour; `POST /account/onboarding/tour-seen` with body `{}` sets it to now
once (a repeat keeps the first time) and answers the same document. One mark per account, shared
by its apps and its browser sessions; display state only, kept in the API's `[api]
onboarding_file`, never in the sign-in store. `409` for a caller that is not a bound sign-in,
`503` for an unreadable mark file. Both go on the live socket; the site's page may read the mark
and set it there while `/account/onboarding` is in `[api] web_read_routes`. On a server whose main
alert channel is the push (a further user's), the answer also carries `setup` until the bot has
started once: `{"alert_phone": true|false|null}`, whether a signed-in iPhone or iPad is registered
for alerts (null: the registrations cannot be read). Everywhere else `setup` is null.

Browser sessions of the tickr.bot site (`api/websession.py`, off while `[api]
web_session_enabled` is false). The site signs in at tickr-auth with a web client and redeems the
grant, whose audience is `[api] web_signin_audience` (POST /session refuses it, and this route
refuses an app's), at `POST /web/session {"grant"}`. The grant is checked against the site's own
issuer and pinned key (`web_signin_issuer`, `web_signin_key_file`, set apart from the apps'
`remote_signin_*` though shipped with the same values, the two kept apart by audience), and its security version is required when `web_signin_require_version` is
true; the API refuses to start with an empty issuer or an unusable key file while web sessions are
on. The broker key process checks the site's broker grants against the same issuer. The grant
is spent once and floors first like POST /session; the route adds a device `web-<8 hex>` bound to the account, client and security version, and
answers `200 {"device", "idle_seconds", "expires_in"}` with a `__Host-` cookie (Secure, HttpOnly,
SameSite=Strict, Path=/) holding the session secret; the device list keeps only its SHA-256. The
value is never rotated within a session and the session ends `web_absolute_seconds` after sign-in
or `web_idle_seconds` after the owner's last action (moved at most once per
`web_activity_write_seconds`). The page reads over the live socket (see "Live socket", "The
site's page"). Over HTTP every request with `Origin: [api] web_origin` must carry `X-Tickr-Web: 1`
and no Authorization header, and may reach only POST /web/session and POST /web/session/end (204,
cookie cleared, its sockets closed); anything else is `403 forbidden_origin`. Answers carry `Access-Control-Allow-Origin` (that origin only) and
`Access-Control-Allow-Credentials: true`; an OPTIONS preflight to an open route answers 204 without
reading a credential. A web session's secret is refused as a bearer token, an app may not take a
`web-` name, and revocation ends a browser session like an app's. A request with no cookie is refused
without spending the address's failure budget (only a cookie that matches nothing counts), and a
browser session past its idle or absolute end is removed at the next sign-in.

Which tokens expire: only those of a device signed in with an account grant. A device paired with `pair`
and the Simulator's token (`pair-simulator`) do not expire; they stay until revoked.

Turning sign-in on: the apps' grant key is tickr-auth's, the same file as the site's
(`remote_signin_key_file` = `config/signin/tickr-auth.pem`, see below). tickr.bot's old provider
key (`config/signin/tickr-bot-provider.pem`, checked by `tests/api/test_signin.py`) stays in the
checkout for a way back only: pointing `remote_signin_*` at it again does not bring back app
sign-ins through tickr.bot once the shared floors have risen above 0, because those grants carry no
version. Make sure the watchdog runs:
it relays every alert the API raises from the alerts feed to Telegram (the API holds no credential
variable, so it cannot send one itself). Then set `remote_signin_accounts` to the owner's account id (`sub`). With accounts listed and no usable key file the API refuses to start. The key
is read from the checkout the running code is loaded from (`tickr.version.CODE_ROOT`, `/app` in the
release image, which carries `config/`), never from the data root, so it ships with the code of
the same release. tickr-auth runs on the bot's server and reads
the same clock, so `remote_signin_clock_skew_seconds` covers that clock's own steps only.

The site's sign-in key: `web_signin_key_file` (`config/signin/tickr-auth.pem`) is the public half
of tickr-auth's grant key, printed on the server by `python -m tickr.auth public-key` (not a
secret); `tests/api/test_signin.py` pins its size and RFC 7638 thumbprint (the `kid` of
tickr-auth's grants). A new grant key in tickr-auth means a new file here, its thumbprint in that
test, and a release of both together.

### Failed authentication limit

The remote port counts failed checks per client address (`api/authlimit.py`): a `401` on any
route (wrong, missing or unpaired token) counts against the token budget, `[api]
remote_auth_failures` per `remote_auth_window_seconds`; a `401` at `POST /pair` (no pairing
waiting, expired or wrong code), `POST /session` (a refused grant) or `POST /session/refresh` (a
refused refresh token) against the stricter pair budget, `remote_pair_failures` per
`remote_pair_window_seconds` (at least the code's lifetime). A `400` (malformed body) tests no
credential and counts nothing. An address over a budget gets `429 auth_rate_limited` with
`Retry-After` (seconds until its oldest counted failure leaves the window). A pairing code or grant
is not looked at then, so neither the answer nor its timing says anything about it. A device's own
token still is: a request with a paired device's bearer token, a live site cookie or a refresh token
that names a signed-in device is answered from a blocked address as from any other (a used refresh
token signs the device out; a bound sign-in's only when it is the current one), because a mobile carrier puts many phones behind one address and a
stranger's failures must not lock the owner's device out. These are
random secrets (`remote_token_bytes`) that no number of guesses finds; a wrong one gets the `429`.
A success resets no count, so an attacker behind the owner's address gains nothing from the
owner's successes.
Checks are taken one at a time, so parallel connections get no more guesses than sequential ones.

The client address is the TCP peer, except when the peer is `[api] remote_auth_trusted_proxy`
(127.0.0.1: Caddy on the bot server) and `X-Forwarded-For` is
present: then it is the header's **last** entry, the one the proxy added (Caddy replaces what the
caller sent; Go's proxy appends to it). A last entry that is not an IP address is `400
bad_request` and counts as a failure of the peer. `X-Forwarded-For` from any other peer is
ignored. An IPv6 address counts as its `remote_auth_ipv6_prefix_length` network.

Memory is bounded: each budget tracks at most `remote_auth_max_addresses` addresses, dropping the
one whose last failure is oldest once it no longer counts. When every tracked address still
counts, a new address is refused `429` the same way (fail closed). The start of each block is one line in
api.log (the address and the budget, never a token or code) and the `remote-auth-blocked` alert;
a full table is one line and one alert per spell. The local port has no such limit (no token).

The phone keeps the token in its Keychain (this device only) together with the address it was
paired with, and sends it only over HTTPS to exactly that address; changing the address by hand
drops the token.

### The iOS Simulator's own token

The Simulator on this Mac reads the remote port too, so it goes through the same server path as
the iPhone, with a token of its own: pairing one never revokes the other.

- `python -m tickr.api --config config/bot.toml pair-simulator` makes the Simulator's token. The
  Mac keeps its SHA-256 (`[api] remote_simulator_token_hash_file`) and leaves the token with the
  address it opens, `http://<[api] host>:<[api] remote_port>`, in a 0600 JSON file
  (`[api] remote_simulator_token_file`); nothing secret is printed. A Simulator build reads that
  file at launch (its path in `TICKR_SIMULATOR_TOKEN_FILE`, apps/ios/Config/Local.xcconfig), so
  a new Simulator needs no pairing by hand. Running it again revokes the previous Simulator token.
- `python -m tickr.api --config config/bot.toml unpair-simulator` revokes it: both files go, and
  the loopback `Host` below is refused again.

Each token opens its own `Host` only. A device's token works on the `remote_hosts_file` names; the
Simulator's on the remote port's loopback address (`127.0.0.1:<remote_port>`) only. The remote port
answers that address only while a Simulator token is paired and only for a request no proxy
forwarded. A request that came through a proxy, whose caller chose its `Host`, gets `403
forbidden_host`. It is known by `Forwarded`, `X-Forwarded-*` (Caddy adds these) or `X-Real-IP`, or by
Tailscale's identity headers, which are still checked so that a different proxy in front of the port
opens nothing either. So a copy of the Simulator's file opens nothing from the internet.

## Live socket

The apps hold one WebSocket to the remote port while they are in the foreground: `GET /live`
with `Upgrade: websocket` (api/live.py); the tickr.bot site's Bot page holds one the same way. It carries the API's own routes: no document is defined
for the socket alone.

**Opening.** Only on the remote port (the local port answers 404), never with an `Origin` header
(403: an app sends none, a browser always does) but the site's own, and only with what any request there needs:
the device's bearer token and the `Tickr-App` header, checked by the same code and counted by the
same failed-token limit. A refusal is the usual JSON error before any upgrade (401, 403, 409,
429 with `Retry-After`, 503). A plain `GET /live` without the upgrade is 400. Over
`[api] live_max_sockets` open sockets the upgrade is 503; a device's upgrade over
`live_max_sockets_per_device` closes that device's oldest socket (4409).

**Frames.** Text frames, one JSON object each, schemas `live-*-v1`. When the app offers
permessage-deflate (RFC 7692), as Apple's URLSession does, the socket agrees it and every frame is
deflated: a day's `/symbols` or `/flow` is a few MB of JSON that deflates about tenfold.

| Frame | Direction | What it is |
|---|---|---|
| `hello` | bot -> app | first frame: protocol, epoch (a new one per API process: every `rev` restarts), server clock, when the socket's access token expires, beat and silence limits |
| `request` | app -> bot | one route: `method` (GET, POST, PUT, DELETE; the apps send DELETE over HTTP, those of `/simulation` excepted), `path` with its query, `key` (the route's `Idempotency-Key`, or null), `body` (a command's JSON body, or null) |
| `reply` | bot -> app | the route's answer to a `request` (or to a `watch`): `status`, `retry_after_seconds`, `body` |
| `watch` | app -> bot | the whole set of GET routes to push, each under the app's name, with an optional `have` (`epoch`, `sha256`) for a document the app already holds |
| `doc` | bot -> app | a watched route's answer when it changed: `rev` (+1 per doc of the watch), `sha256`, `built_at`, `status`, `body` |
| `patch` | bot -> app | in place of a `doc`, to an app that asked for patches: the same keys, with `base` (the sha256 of the document it changes) and `change` instead of `body` |
| `beat` | bot -> app | every `live_beat_seconds`: server clock and each watch's last build time, plus a WebSocket ping |

Reads served: every GET route but `/` and `/app-support`. Writes served: every command route,
`/commands/start-bot`, `/commands/challenge`, `/lab/replay`, `/simulation/run` and
`/simulation/sets` (POST, DELETE), `/advisor/decision`,
`/settings/validate`, `/settings/apply`, `/settings/rollback` (POST) and `/alerts/routing` (PUT).
Sign-in, refresh, sign-out, pairing and push tokens stay HTTP, and so does `GET /live-activity`
(the iPhone reads it while it leaves the front). On the remote port a served read or write sent
as plain HTTP is a 404 `not_found` once its token passed: the apps read and command only here.
The local port and the Simulator's loopback keep every route on HTTP. Another route is a 404 reply; a
frame with an unknown `type` or out-of-shape fields is a 400 reply; a frame without an `id` or
not a JSON object closes the socket (1008), as does a binary frame (1003) and more than
`live_frames_per_minute` frames (4429).

A request runs through the same handler code as over HTTP, with the socket's device: same
validation, same documents, same Idempotency-Key memory (a repeated key on an inbox command gets
the first answer; the other writes have no remembered answer and are never re-sent on their own).
Reads run on `live_read_workers` threads of the socket, so a command never waits behind a read;
a step of a broker key change, which waits for another process, runs on a thread of its own;
the watches of `live_fast_watch_paths` build on `live_fast_read_workers` threads of their own, so a
slow read (a past day built for the first time) never holds back the status and the quotes.

**Watches.** Each watched route is built again every `live_fast_watch_seconds` (the routes of
`live_fast_watch_paths`) or `live_watch_seconds`, whatever its files say, so an answer that depends
on the clock (a stale status) changes on time. Only a changed answer (status and body) is sent; a
failed build is sent with its error status. A `beat` names every watch's last build, so an app
can tell a route that is no longer built from one that did not change.

**Patches.** A day's `/symbols` is a few MB and a minute changes a few prices in it, so an app may
ask for changes only: `"patches": true` in its `watch` frame, sent only when the `hello` said
`"patches": true` (an older bot refuses the key; without it every change is a whole `doc`). A
watch's first answer on a socket is always a `doc`; a later one is a `patch` unless its status
changed or the change is no shorter than the answer. The app applies `change` to the document it
holds only when that document's sha256 is `base`, and then holds the result under the patch's
`sha256`; otherwise it drops the watch and sets it again without `have`, and gets a `doc`.
A change (api/livepatch.py) is one of:

| Change | Meaning |
|---|---|
| `{"set": value}` | the value is replaced |
| `{"keys": {key: change}, "gone": [key]}` | an object: each key that is new or changed, and the keys it lost (`gone` only when there are any) |
| `{"items": [part]}` | an array written anew from its parts in order: `[from, count]` takes `count` items of the old array from index `from`, `[from, change]` takes the old item at `from` with that change, `{"add": [value]}` puts new items |

**The site's page.** While `[api] web_session_enabled` is true, a page of exactly `[api] web_origin`
opens the socket with its session cookie, which the browser sends by itself; no `Tickr-App`, no
bearer token. It may read and watch only `[api] web_read_routes`, and its writes are `POST
/web/session/active` (204), sent when the owner opens the page, comes back to it or signs in,
never on its own: it moves the session's idle end; and, while `/devices` is among its reads,
`DELETE /devices` (signing the account's other devices out only gives access up); and, while
`/account/onboarding` is among its reads, `POST /account/onboarding/tour-seen` (a display mark,
no access); and, while `[api] web_broker_keys_enabled`, `POST /broker/key` (see "Broker keys and
live trading"). Every other request is a 404 reply. A browser
does not tell its page why an upgrade was refused, so a refused session, an unavailable check and
a spent failure budget accept the upgrade and close it at once: 4401 (sign in), 4503 and 4429 (try
later). The page's sockets count against the same caps as the apps', but never keep an app out: with
all `live_max_sockets` taken, an app's upgrade closes the oldest page's socket (4409). The windows of
one browser share a session and so are one device: only a shown window holds a socket, and one more
than `live_max_sockets_per_device` closes the oldest (4409). A page takes 4409 as any lost socket: it
opens a new one, at once after a socket that worked for over a minute, else a minute later. The
session is checked again like a device below: past its idle or absolute end it closes
with 4401, signed out or revoked with 4403.

**Closing.** The device is checked again (same device entry and sign-in, revocation floor,
access expiry, sign-in authority, app floor) before every write and every
`live_auth_recheck_seconds`; these checks present no new credential and count nothing against the
failed-token limit. Close codes: 4401 the access token expired or was renewed (`POST
/session/refresh` closes the device's sockets at once; the app opens a new one with the new
token), 4403 signed out or revoked (`DELETE /session` closes them at once), 4426 the app is below
the floor, 4503 the device could not be checked now, 4408 nothing heard for `live_silent_seconds`,
4409 replaced by a newer socket of the device or, a page's, by an app's, 4429 too many frames. A restart of the API drops
the connection without a close frame; the app reconnects and every `rev` restarts with the new epoch.

## Wire rules

- Money, prices and quantities are decimal strings (`"12.34"`), never JSON numbers.
- Times are UTC with milliseconds: `"2026-11-14T18:44:39.123Z"`. Dates are New York trading dates:
  `"2026-11-14"`.
- Every object has exactly the documented keys. Nullable keys are present with `null`.
- Every response carries `api_version`; documents written to disk carry `schema_version`.
- Version 1 never removes or renames a key or changes a type. Such a change is version 2 and
  gets new paths and schema files; version 1 keeps working until clients move.

JSON Schemas (draft 2020-12) are committed in `src/tickr/api/schema/` and served at
`GET /schema`. They are generated from the dataclasses in `src/tickr/api/contract.py`
(`python -m tickr.api.contract`); a test fails if code and committed schemas differ.
Example documents for every schema are in `tests/api/fixtures/` (generated by
`tests/api/test_fixtures.py`). The shared Swift package of the apps (`apps/shared/`) decodes and re-encodes each of them
in its Swift tests, so a contract change it does not model fails its CI job.

## Endpoints

| Method | Path | Answer |
|---|---|---|
| GET | `/` | The status page (one HTML file, read-only, refreshes every `poll_seconds`). |
| GET | `/status` | `200` `status-response-v1`, always this shape. |
| GET | `/commands/pending` | `200` `pending-commands-v1`: commands written but not yet consumed. |
| GET | `/commands/receipt` | Header `Idempotency-Key`. `200` `command-receipt-v1`: what the `POST /commands/*` with that key was answered (`queued` true, `accepted` its `command-accepted-v1`), or `queued` false when no command was queued with it within its lifetime; writes nothing (see Idempotency-Key below). `400` without a well-formed key. |
| GET | `/schema` | `200` all schemas by name. |
| GET | `/app-support` | `200` `app-support-v1`: the oldest app build per platform this bot serves (see App builds below). On the remote port it needs no token. |
| GET | `/live-activity` | `200` `live-activity-v1`: the Live Activity the watchdog last pushed (`active`, and while live its `content`, the content-state the app decodes), so the iPhone app can show the same card at once when it has none; `503` `unavailable` when the state file is invalid (see Live Activity below). |
| GET | `/days` | `200` `days-v1`: every New York date with records (closed trades, a bot run, captured data), newest first, each with its clean-day verdict (`clean`). |
| GET | `/days/<YYYY-MM-DD>` | `200` `day-v1`: trades closed that New York date (with prices after the exit and overshoot) and the symbols with captured M1 bars that start on that date. A date without records answers with empty lists. |
| GET | `/bars?symbol=<ticker>&date=<YYYY-MM-DD>` | `200` `bars-v1`: captured M1 bars of one symbol that start on that New York date, oldest first. A day's capture file also holds bars of the sessions before it (the session's first reads reach back `[market_data] bars_per_symbol` minutes); those are left out here (the simulations still read them as history). |
| GET | `/chart?symbol=<ticker>&interval=<1m\|5m\|30m\|1h\|1d\|1w\|1mo\|3mo>&range=<1d\|5d\|1m\|3m\|1y\|5y>[&before=<YYYY-MM-DD>]` | `200` `chart-v1`: candles of any US stock from market data, the page before `before` when given; `400`, `503` `unavailable`. |
| GET | `/chart/live?symbol=<ticker>` | `200` `chart-live-response-v1`: the symbol's newest minutes from the bot's stream (see "GET /chart/live" below); `400`; `503` `unavailable` while the bot has not written them, they are older than `[chart] live_stale_seconds`, or `live_max_symbols` other symbols are charted. |
| GET | `/performance?from=<YYYY-MM-DD>&to=<YYYY-MM-DD>` | `200` `performance-v1`: gross results in R and USD of the trades closed from `from` to `to` (New York dates, both included): counts, win rate, expectancy, averages, profit factor, max drawdown, a per-day series. |
| GET | `/account` | `200` `account-response-v1`: positions and open orders from the bot's latest successful broker read, whether they matched its records, and the latest balances. `503 unavailable` when the file is missing, invalid or dated in the future. |
| GET | `/broker` | `200` `broker-v1`: the broker keys per environment as clients may see them (see "Broker keys and live trading"); `503 unavailable` when the file or a key state is invalid, or the file is missing and no environment has keys from the site. |
| GET | `/broker-accounts` | `200` `broker-accounts-v1`: the broker key's accounts and whether one may be chosen now (see "Broker account"); `503 unavailable` when the file is missing or invalid. |
| GET | `/quotes` | `200` `quotes-response-v1`: the newest valid quote of every symbol on the bot's quote stream (Massive) (`quotes-v1`, see "GET /quotes" below); `503` `unavailable` while the bot has written no quotes file or it is invalid. |
| GET | `/settings` | `200` `settings-v1`: risk limits, session times, active strategy and observers from `config/bot.toml`, as the API process loaded them at its start (read-only; change the file and restart). `broker_read_max_age_seconds` is the age of `status.freshness.last_broker_read_at` past which entries are blocked; `broker_read_warn_seconds` (always below it) is where clients start showing a warning. `live_quote_max_age_seconds` is how long after the stream's last delivery (`/quotes` `stream_received_at`) clients still show its quotes as live prices, and `quotes_poll_seconds` how often they read `/quotes`; both `null` from an older API, and then nothing is live. `command_max_age_seconds` is the age past which the bot refuses a command as expired (`entry-stop` on and `stop-bot` never expire, see Commands): the apps keep a lost send's `Idempotency-Key` at most this long, for those two as well, because a second copy only asks for the same hold again (`null` from an older API, and then they keep none). `risk.max_weekly_loss_usd` and `risk.stop_out_streak_limit` are the loss locks (0 = off; `null` from an older API). `decider` / `decider_cause`: see Decider below. |
| GET | `/config` | `200` `config-v1`: the configuration file the API was started with, as it is on disk now, read-only. Every `[section]` in file order, each key with its value as written (TOML text) and the comment above it. `valid`/`error`: whether the file loads now, as the next start would. `changed_since_start`: the file differs from the one this API loaded (running processes keep the old values until restarted). The file holds credential variable names only, never values. `503 unavailable` when the API was started without a file path (the demo) or the file is unreadable. |
| GET | `/settings/schema` | `200` `settings-schema-v1`: every owner setting of the settings schema with its kind, unit, bounds, step, group, words in English and Spanish, when a change applies, the direction that needs Face ID and whether it needs retraining, plus the rules across settings (read-only; see Owner settings below). `503 unavailable` when `[api] settings_schema_file` cannot be read. |
| GET | `/settings/values` | `200` `settings-values-v1`: each schema setting's value in its owner's file as it is on disk now (TOML text), with each file's SHA-256. `503 unavailable` without a config file path (the demo) or when a file cannot be read. |
| POST | `/settings/validate` | Body `{"changes": [{"owner", "key", "value"}, ...]}`. `200` `settings-draft-v1`: typed refusals and, per key, when the change would apply and whether it needs Face ID. Writes and applies nothing. `400` for any other body, `503` as GET /settings/values. |
| POST | `/settings/apply` | Body `{"changes": [...], "base": [{"owner", "digest"}, ...], "biometric_confirmed": true\|false}`. Applies a draft under the apply rules (see Owner settings: apply, history, rollback): `200` `settings-applied-v1` with the journaled version; `400` for a bad body or a refused draft; `403 biometric_required` for a loosening without `biometric_confirmed`; `409 conflict` for a file changed since `base`, another write in progress, nothing to change, a when-flat setting while the bot is not shown flat, or a setting that needs retraining; `503` as GET /settings/values. Nothing changes on any refusal. |
| POST | `/settings/rollback` | Body `{"version": <n>, "base": [...], "biometric_confirmed": true\|false}`. Sets every key changed after version `n` (0: before the first) back to its value at `n`, through the same rules and answers as apply; `404` without version `n`. |
| GET | `/settings/history` | `200` `settings-history-v1`: every journaled settings version, oldest first; `503` when the history file is unreadable. |
| GET | `/jobs` | `200` `jobs-v1`: the bot's scheduled work for the Settings jobs strip (read-only; see GET /jobs below). |
| GET | `/system` | `200` `system-v1`: the apps' System card: the broker and stream links, the latest preflight (the 03:30 morning check), model training progress and the trained model's switch and state (`model`), read-only (see GET /system below). |
| GET | `/readiness` | `200` `readiness-v1`: the Production readiness view: `trading_gate()` of every configured environment without switching to it, the owner authorization record field by field, and the readiness checklist (read-only, informs only; see GET /readiness below). `503 unavailable` when the settings schema cannot be read, so no configuration fingerprint can be given. |
| GET | `/alerts` | `200` `alerts-v1`: the notification settings: each owner-facing channel and whether the latest preflight proved it works, and every alert kind with its group, whether it is locked on, and the channels it goes to (see Notification settings below). |
| PUT | `/alerts/routing` | Body `{"kind": "<alert kind>", "channel": "telegram"\|"push", "on": true\|false}`, or a non-empty array of such objects. Changes those cells of the owner's alert routing, all or nothing (every change is checked first, then one write): `200` `alerts-v1`; `400 bad_request` for an unknown kind or channel, the same cell twice in one array (cause `repeated-cell: ...`) or another body; `409 conflict` for a locked kind turned off (cause `locked-kind: ...`) or a routing file that cannot be used. Changes are checked in order and the first bad one is refused (a change out of shape in an array: cause `bad-change: ...`); a refusal writes nothing, and in an array its cause names that change's position (`change <n>:`, from 0; not for an empty array or an unusable file). Not a bot command. |
| POST | `/push-token` | Body `{"token": "<hex>", "environment": "development"\|"production", "bundle_id": "<id>", "platform": "ios"\|"macos"}` and optionally `"kind": "alert"\|"activity_start"\|"activity_update"` (default `alert`). Stores this device's APNs token of that kind, replacing only that kind's earlier one: `200` `push-token-v1` (see Push tokens below); `400 bad_request` for a token that is not hex, another environment, a bundle id not in `[alerts] apns_topics`, an unknown kind or another body; `503` when the token file is unreadable. |
| DELETE | `/push-token?kind=<kind>` | Removes this device's APNs token of that kind (`kind` optional, default `alert`; none stored is fine): `200` `push-token-v1` with `registered` false; `400` for an unknown kind; `503` as POST. |
| GET | `/journal` | `200` `journal-v1`: the latest `[api] journal_rows` rows of the bot's journal with their numbers (read-only; see GET /journal below). |
| GET | `/advisor` | `200` `advisor-runs-v1`: the AI advisor's newest `[api] advisor_runs` runs with their proposals, ideas, hold-out verdicts and the owner's decision (read-only; see GET /advisor below). |
| POST | `/advisor/decision` | Body `{"run": "<run id>", "verdict": "accepted"\|"rejected"}`. Records the owner's review of a proposal or idea (a note, nothing is deployed): `200` `advisor-runs-v1`; `404 not_found` without that run; `409 conflict` for a refused, no-change or unreadable run. Not a bot command. |
| GET | `/lab/replay` | `200` `lab-replay-v1`: the Lab's latest SIMULATED replay of a strategy version (and the one compared with it) over the last sessions of fetched data or one day, plus the versions and days a run may ask for (see Lab replay below). |
| POST | `/lab/replay` | Body `{}` or `{"version", "compare", "day"}` (any of them). Starts that replay: `202` `lab-replay-v1` (state `running`), or `409 conflict` with the cause it cannot start now. Not a bot command: nothing goes to the inbox. |
| GET | `/simulation`, `/simulation/run`, `/simulation/trades`, `/simulation/day`, `/simulation/stock` | `200`: the history simulation, SIMULATED (see History simulation below). |
| POST, DELETE | `/simulation/run`, `/simulation/sets` | Starts or cancels a calculation; saves, replaces or deletes a set of rules. Not a bot command: nothing goes to the inbox. |
| GET | `/trades/whatif?date=<YYYY-MM-DD>&symbol=<ticker>&version=<folder>` | `200` `trade-whatif-v1`: what strategy folder `version` would have done on that symbol and day, SIMULATED from the captured bars (see Another version on one trade below). `409 conflict` during the bot's trading day (pre-market open to extended close). |
| GET | `/explain?symbol=<ticker>` | `200` `explain-v1`: the latest decision of the active strategy recorded today for one symbol, with every check. `404 not_found` when none is recorded today. |
| GET | `/observers?date=<YYYY-MM-DD>` | `200` `observers-v1`: every configured observer with its recorded decisions of that date (default today), oldest first, its simulated day result and simulated trades. |
| GET | `/decisions?symbol=<ticker>&date=<YYYY-MM-DD>` | `200` `decisions-v1`: every decision recorded for one symbol on one date (active strategy and observers, marked), oldest first, with checks. |
| GET | `/skipped?date=<YYYY-MM-DD>` | `200` `skipped-v1`: every ENTER of the active strategy that date (default today) that did not become a position (admission `refused` or `not_evaluated`), oldest first, with checks, prices after the signal and the simulated what-if. |
| GET | `/flow?date=<YYYY-MM-DD>` | `200` `flow-v1`: the Overview's live flow that date (default today): screener chips and the pipeline stages from screeners to verified broker stops, with reconciliation. |
| GET | `/watching?date=<YYYY-MM-DD>` | `200` `watching-v1`: every symbol the active strategy is watching on that date (default today), closest to entering first. |
| GET | `/symbols?date=<YYYY-MM-DD>` | `200` `symbols-v1`: every symbol the bot looked at that date (default today), with the furthest pipeline stage it reached and where and why it stands now (see GET /symbols below). |
| GET | `/movers?date=<YYYY-MM-DD>` | `200` `movers-v1`: the fast movers of that date (default today), newest bar first, with the active strategy's thresholds (see GET /movers below). |
| POST | `/commands/entry-stop` | Body `{"state": "on"}` or `{"state": "off"}`. `202` `command-accepted-v1`. |
| POST | `/commands/cancel-own-orders` | Body `{}` (every working entry) or `{"symbol": "<TICKER>"}` (only that symbol's, the apps' Cancel entry). `202` `command-accepted-v1`. |
| POST | `/commands/flatten` | Body `{}` (everything) or `{"symbol": "<TICKER>"}` (only that position). `202` `command-accepted-v1`. |
| POST | `/commands/stop-bot` | Body `{}`, `{"mode": "close_and_stop"}` or `{"mode": "leave_open"}` (what to do with open positions, see stop-bot below). Graceful stop that sticks. `202` `command-accepted-v1`. |
| POST | `/commands/emergency` | Body `{}`. Cancel own orders, flatten all; new entries go on as before. The apps' "Close all" button. `202` `command-accepted-v1`. |
| POST | `/commands/sold-by-hand` | Body `{"symbol": "<TICKER>"}` (required). The position was sold by hand in the broker's app: the bot closes its trade from the broker's fills (see sold-by-hand below). `202` `command-accepted-v1`. |
| POST | `/commands/choose-account` | Body `{"account": "<handle>"}` (required, a handle from `GET /broker-accounts`). Trade that broker account from the bot's next start (see "Broker account"). `202` `command-accepted-v1`. |
| POST | `/commands/start-bot` | Body `{}`. Starts the bot job through the start request on the server (not a bot command, see "Start-bot"). `202` `bot-start-v1`; `409 conflict` while a fresh status says the bot is starting, running or stopping, or a live process holds the bot's lock; `503 unavailable` when no start command is configured, the stop marker cannot be removed, or the command fails. |

Errors are `error-v1` `{"error": code, "cause": text, "api_version": 1, "cause_codes": [...]}`
(`cause_codes`, added after version 1 shipped, as under "Reason codes" below):
`forbidden_host` / `forbidden_origin` 403, `not_found` 404, `method_not_allowed` 405,
`unauthorized` 401 (remote request without the paired token),
`biometric_required` 403 (a settings change that loosens protection without `biometric_confirmed`),
`length_required` 411, `payload_too_large` 413, `unsupported_media_type` 415, `bad_request` 400,
`invalid_dpop_proof` 400 and `use_dpop_nonce` 400 with `DPoP-Nonce` (`POST /session` and
`/session/refresh`, see "Bound sign-ins" under "Remote access"), `too_many_pending` 429,
`auth_rate_limited` 429 with `Retry-After` (remote port: too many failed authentications from this address, see
"Failed authentication limit"),
`sign_out_rate_limited` 429 with `Retry-After` (too many `DELETE /devices` calls from this sign-in, see "The device list" under "Remote access"),
`conflict` 409 (an `Idempotency-Key` already used for another command; a Lab replay that cannot
start now; an alert routing write refused),
`app_update_required` 409 (remote port: the app build is older than the oldest this bot serves, see
"App builds"),
`internal` 500, `unavailable` 503 (history cannot be read now: database of another schema
version, unreadable capture file).

### GET /status

`status` is the bot's `status-v1` document, or `null` with `unavailable_cause` when the file is
missing, invalid or dated in the future. `age_seconds` = `served_at - status.written_at`.
`stale` is true when the age exceeds `[api] status_stale_seconds`. `summary` is the one line to
show first, in plain words: the single entry-blocking reason, "Entries allowed.", or why the status
cannot be trusted. Clients should poll every `poll_seconds`. `api_started_at` (added after
version 1 shipped; `null` from an older API) is when the API process started: its `/settings`
are fixed for the process's life, so clients read `/settings` again when it changes.

`schedule` (added after version 1 shipped; `null` from an older API) is when the bot is meant to
run, from its own timer and session calendar (api/schedule.py): `[runtime] bot_start_local` on
`launch_weekdays`, read in `[session] timezone` (`timezone`, for showing the times), on the days
the calendar opens and, on a half day, only with `[session] half_days_enabled`; each run lasts
to that day's extended close. `expected_running` is true inside a run, with `run_started_at` and `run_ends_at` its start
and end (`null` otherwise; `run_started_at` added later, so a client allows the status's stale
age after it before reading a silent bot as down); `next_start_at` and `next_end_at` are the next run after `served_at` (the
04:00 ET pre-market start, not the 09:30 open); `last_trading_day` is the day of the latest run
that has started (today while it runs). Outside a run the apps show "off until
`next_start_at`" instead of an alarm; they never work the schedule out themselves. `schedule` is
`null` with `schedule_cause` (and `schedule_cause_codes`) when the calendar cannot answer a day
it must look at (`calendar_not_covered`, `calendar_invalid`) or no run is within `[api]
next_session_search_days` days either way (`no_bot_run`), or while the operator's stop marker
is set after a stop-bot, which refuses every scheduled start until Start (`operator_stopped`).

`entry_block` is `null` only when admission could take an entry now. Its `cause` is a stable
code and `attention` says how to show it. `attention: true` is a real block (trading gate,
operator pause, a fence: the code is the fence name with `_`, a daily ceiling, strategy not
loaded, `model_no_scores`, `calendar_unknown`). `attention: false` is an ordinary state that passes on its own:
`no_session_today`, `outside_regular_session`, `before_first_entry`, `after_last_entry`,
`strategy_not_extended`, `model_version_open`, `own_trade_open`.
While a trained model decides, of any kind: `model_no_scores` is a model that gives no scores now,
usually for the rest of the day (`text` has the cause; open positions keep their stops and the
flatten), sent only while an entry window is open (the session's own causes come first), and `model_version_open` is an open trade that the running model version did not open
(another version, a strategy, or no version recorded, as for a manual trade): the model opens
nothing until it is closed, by its stop, the flatten or the operator.
`fences[].kind` is the bot's fence name, with its key after a colon when it has one
(`foreign-position:ABCD`, `foreign-order:<client order id>`, `broker-read-failed:open-orders`,
`unprotected:<trade>`): match the part before the colon.
`attention` was added after version 1 shipped: a reader takes a document without it as
`attention: true`; the bot always writes it.

Reason codes, so clients can say these in the reader's language (the English text stays the
fallback). Each `params` is an object of plain-text values: numbers as written, times `HH:MM`
New York, days `YYYY-MM-DD`. Codes are read from the bot's own texts against the exact shapes
it writes (`api/reasons.py`); a text of any other shape is code `unrecognized` with `{}`, and
clients show the text.
- `broker` (in every code whose text sends the operator to the broker, for example
  `detail_unreadable`, `close_not_sent`, `stop_close_failed`): the broker's name as the text
  says it (`[brokers.<name>] display_name`, "Webull"), so a client names the same broker.
- `entry_block.params`: `outside_regular_session` `{open, close}` (the first enabled window's
  open and the last one's close); `before_first_entry` `{time}` (the open window's first entry);
  `after_last_entry` `{time}` (the open window's last entry); `strategy_not_extended` `{window}`
  (`pre-market`, `post-market`: the active strategy is not in `[strategy]
  extended_hours_strategies`); `model_version_open` `{symbols}` (those trades' symbols, joined
  with ", ");
  `daily_ceiling` `{limit_usd, min_room_usd}`; `weekly_ceiling` `{limit_usd}`;
  `stop_out_streak` `{count, limit}`; `no_session_today` `{day}` (`weekend`,
  `holiday`, `half_day`); `calendar_unknown` `{calendar}` (`not_loaded`, or the calendar or
  admission cause in lower case, e.g. `out_of_coverage`); `trading_gate_closed` `{gate, ...}`
  (the gate's `code` and its params); a fence block `{fence, ...}` (the fence's `code` and its
  params). Every other cause: `{}`.
- `trading_gate.code` / `params`: `trading_enabled`, `authorization_valid`, `trading_disabled`
  `{environment}`, `authorization_file_not_set`, `authorization_file_missing` `{file}`,
  `authorization_not_toml`, `authorization_keys_wrong` `{keys}`,
  `authorization_other_environment`, `authorization_no_revision`, `authorization_digest_mismatch`,
  `authorization_not_checked` `{cause}`, `authorization_other_key`; of the broker key entered on the
  site: `credential_state_missing`, `credential_state_unreadable`, `credential_state_malformed`,
  `credential_state_other_environment`, `credentials_changing` `{change}`, `no_broker_key`,
  `generation_variable_missing` `{variable}`, `restart_pending` `{generation}`; of the live trading switch
  (docs/live-control.md): `live_starting`, `live_turning_off`, `live_limits_changed`, `live_off`,
  `live_unreadable`.
- `fences[].code` / `params`, by kind: `startup_reconcile_pending`; `positions_read_failed` /
  `open_orders_read_failed` `{error}` (an exception type name); `detail_budget`;
  `send_outcome_unknown`, `crashed_during_send`; `order_missing`; `status_unmapped` `{status}`;
  `broker_fill_contradicts` `{filled, quantity, sent, symbol}`; `stop_changed_at_broker` /
  `limit_changed_at_broker` `{quantity, price, sent, sent_price}`; `quantity_changed_at_broker`
  `{quantity, sent}`; `order_not_listed`;
  `detail_unreadable` / `stop_cancel_unconfirmed` `{seconds}`;
  `stop_covers_part` `{verified, expected}`; `stops_over_position` `{covered, held}`;
  `unprotected_exiting` / `unprotected_close_by_hand` / `unprotected_stop_unreadable`
  `{seconds}`; `stop_rejected_exiting`;
  `exit_refused_no_stop`, `exit_refused_stop_again`; `cancel_outcome_unknown` `{outcome}`,
  `cancel_crashed`;
  `cancel_failed`; `cancel_not_sent` `{seconds}`; `given_up_order_filled`,
  `working_not_in_records`; `foreign_position`; `foreign_order`; `quantity_mismatch`
  `{held, expected}`; `shutting_down`; `operator_command`, `operator_emergency`,
  `pause_unknown` (the bot changed environments and could not read the pause of the one before);
  `replace_unresolved` `{stop_price}`; `held_after_replace`, `held_untracked_sell`
  `{orders, symbol}`; `exit_not_filled` `{order, quantity, symbol, seconds, filled, state}`;
  `close_not_sent` `{quantity, expected, symbol}` plus why the close was not due: `{session}`
  (no session, the calendar's text), `{open}` (before the open) or `{cutoff, cutoff_seconds,
  close, day}` (at or after the last close time; `cutoff` is `HH:MM:SS`).
- `code` and `params` were added after version 1 shipped: a reader takes a document without
  them as `unrecorded` and `{}`.

The API's own causes carry their codes in a sibling `<field>_codes`: a list of `{code, params}`,
empty when the cause is `null`, one entry for a cause that reads as one, else one per `; `-joined
part (an entry send's missing rows, a clean day's faults). The bot computes it from the cause on
every build, so the two always agree; a reader of a document without it rebuilds it the same
way. Siblings: `entry_cause_codes` (positions, `trades_today`, day-v1 `trades`),
`prices_after_cause_codes`, `overshoot_cause_codes` (day-v1 trades, skipped signals),
`cause_codes` (each `prices_after` point, `what_if`, observer `trades`, `clean`, performance
`exclusions`, error-v1, lab-replay-v1 and its `compare` and `versions`, trade-whatif-v1,
chart-v1, jobs-v1 `backup` and `nightly_fetch`, advisor-runs-v1 and each of its `runs` and
`unreadable`, each status `recent_commands` record), `text_codes` (`clean.causes[]`),
`result_cause_codes` / `trades_cause_codes` (observers), `closeness_cause_codes` /
`quote_age_cause_codes` and `latest_size.binding_cause_codes` (watching),
`rules_cause_codes` (movers), `session_cause_codes` (jobs), `unavailable_cause_codes`
(status-response), `change_cause_codes` / `excluded_cause_codes` (flow `chips`),
`agreement_cause_codes` / `fences_cause_codes` (flow `reconcile`), and one per
performance `<name>_cause`. Codes (params in braces; wire times become `HH:MM` New York):
- entry send: `entry_orders_count` {count}, `no_intent_row`, `never_attempted`, `no_fill_row`,
  `journal_unreadable` {detail}, `not_read`, `not_computed`;
- prices after and overshoot: `session_ended` {time}, `no_bars_for_symbol` {symbol}, `bars_end`
  {time}, `bars_end_before` {time, until}, `no_bar_for_minute` {time}, `no_reference_price`,
  `calendar_refuses` {day, detail}, `no_minute_before_close` {time}, `no_bar_after_exit`
  {until}, `planned_loss_not_positive` {planned_loss};
- simulations: `simulation_refused` {detail}, the replay's own outcomes `replay_before_open`,
  `replay_after_last_entry`, `replay_half_day`, `replay_price_outside`, `replay_no_further_bars`,
  `replay_position_open`, `replay_entry_pending`, else `simulation_outcome` {outcome, detail},
  `skipped_overlap` {symbol}, `skipped_same_signal` {setup, trigger, symbol}, `no_decisions`,
  `no_captured_bars` {day}, `capture_refused` {detail}, `replay_settings_unreadable` {detail},
  `calendar_unreadable` {detail}, `enters_not_simulated` {count}, `trades_without_quantity`
  {count}, `result_in_r_only`;
- clean day: `day_not_over`, `reconcile_not_recorded`, `no_day_end`, `day_end_unknown`,
  `no_calendar`, `calendar_error` {detail}, `reconcile_gap` {since, until, seconds, max_gap},
  `reconcile_mismatch` {detail}, `fence` {fence, fence_code, ...} (a fence's cause, with the
  fence codes above), `fence_still_set` {fence}, `day_end_not_clean` {broker_flat, agree,
  open_trades}, `unprotected_alert` {detail}, `safety_exit` {exit, trade}, `emergency_command`
  {outcome};
- watching: `all_checks_passed`, `quote_age_not_recorded`, `yes_no_check` {rule},
  `needs_positive_threshold` {rule}, `needs_positive_measured` {rule}, `no_direction` {rule,
  operator}, `check_contradicts_record` {rule}, `no_invalidation` {rule},
  `invalidation_wrong_side` {rule}, `past_invalidation` {rule};
- performance: `planned_loss_not_positive_r`, `no_trades`, `no_wins`, `no_losses`;
- the Lab's replay and another version on a trade: `outside_session_only` {until},
  `replay_running`, `api_without_config`, `no_backtest_data`, `not_a_data_day` {day},
  `compare_same_version`, `no_strategy_folder` {folder}, `strategy_unreadable` {folder},
  `strategy_file_unreadable` {folder, detail}, `strategy_without_name` {folder},
  `strategy_without_version` {folder}, `modules_malformed`, `module_entry_malformed` {detail},
  `module_listed_twice` {strategy}, `no_module` {strategy}, `backtest_refused` {detail},
  `run_without_report`, `version_never_started`, `run_file_unreadable` {file, error},
  `calendar_file_unreadable` {detail}, `no_bars_for_symbol_on` {symbol, day},
  `no_cached_history` {symbol, day}, `cached_history_refused` {detail}, `cached_history_empty`
  {symbol}, `cached_history_overlaps`,
  `simulation_failed` {error, detail}, `strategy_without_module` {folder, strategy},
  `module_not_importable` {folder, module, detail}, `module_without_create` {folder, module},
  `values_refused` {folder, module, detail}, `identity_differs` {folder}, `no_history_need`
  {folder}, `history_too_short` {folder, need, bot};
- the Start button and reads the bot has not written: `no_account_file`, `no_start_command`,
  `bot_not_stopped` {state}, `lock_unreadable` {error}, `lock_held` {pid}, `stop_not_cleared`
  {error}, `start_timeout` {seconds}, `start_failed` {error}, `start_exited` {code}, and the
  same three with `_cleared` (the operator stop was cleared, so the next scheduled start runs);
- guard and pairing: `host_not_allowed` {host}, `origin_not_allowed` {origin},
  `no_phone_paired`, `token_required`, `token_not_paired`, `no_pairing_waiting`,
  `pairing_expired`, `pairing_code_wrong`;
- fast movers: `no_fast_mover_rules`, `fast_mover_rules_not_recorded`;
- the session calendar and the day's session: `calendar_weekend` {day}, `calendar_holiday`
  {day}, `calendar_not_covered` {day}, `calendar_invalid` {detail}, `calendar_naive_time`
  {detail}, `calendar_invalid_offset` {detail}, `half_day_off` {day}, `no_next_session`
  {days, day}, `no_bot_run` {days, way (`before` or `after`), day}, `operator_stopped`;
- jobs: `no_database`, `database_unreadable` {error}, `no_backup`, `nightly_never_ran`,
  `nightly_file_unreadable` {error}; the nightly fetch's own refusals `nightly_in_session`,
  `nightly_low_disk` {free_mb, min_mb}, `nightly_settings_unfit` {setting, value, other, limit},
  `nightly_no_pool`, `nightly_pool_empty`,
  `nightly_too_many_missing` {count, day, max}, `nightly_no_session_ahead` {days, day},
  `nightly_stopped_before_open`, and any other as `nightly_refused` {detail} (the whole text);
- the System card: `no_broker_read`, `no_preflight_record`, `preflight_record_unreadable`
  {error}, `no_training_job`, `training_progress_unreadable` {error}, `no_host_services`,
  `watchdog_journal_unreadable` {error} (the readiness check);
- the bot's status and account files: `no_status_file`, `status_file_invalid` {detail},
  `status_from_future`, `account_file_invalid` {detail}, `past_day_reconciliation`,
  `past_day_status`, `broker_read_other_day` {day}, `status_other_day` {day};
- flow chips: `row_without_price`, `row_without_pre_close`, `price_not_number` {value},
  `pre_close_not_number` {value}, `pre_close_not_positive` {value}, and the universe filter's
  `universe_conflicting_rows`, `universe_exchange`, `universe_currency`,
  `universe_type_unknown`, `universe_type` (each {measured});
- latest size: `binding_not_proven`; chart: `no_chart_bars` {interval, source, symbol, range};
- GET /chart's error-v1 `cause`: the source `chart_off` (`[chart] massive_enabled = false`),
  `chart_starting`, `chart_client_failed` {error, and detail for the bot's own refusal};
  a read's `chart_data_delayed` {minutes, symbols, or
  detail}, `chart_symbol_unknown` {detail}, `chart_read_failed` {error, detail}, a calendar's
  `calendar_error` {detail}; the query's `chart_symbol_invalid` {symbol},
  `chart_interval_invalid` {allowed}, `chart_range_invalid` {allowed}, `chart_pair_not_served`
  {interval, range}, `query_malformed` {detail}, `query_unknown_parameter` {name},
  `query_parameter_twice` {name}, `query_parameter_empty` {name}, `query_parameters_missing`
  {names}; the bars' `chart_bar_outside_sessions` {symbol, time, day},
  `chart_bar_session_differs` {symbol, time, provider, calendar}, `chart_bars_out_of_order`
  {symbol}, `chart_too_few_sessions` {count, days, day}, `chart_request_too_short` {count, day},
  `chart_daily_out_of_order` {symbol, day}, `chart_daily_too_many_bars` {years, count}, `chart_before_invalid` {text}, `chart_before_future` {day}, `chart_before_too_old` {day, oldest}, `chart_live_full` {count}, `chart_live_wants_unwritten` {detail}, `chart_live_none`, `chart_live_invalid` {detail}, `chart_live_stale`;
- the AI advisor: `no_advisor_runs`, `proposals_unreadable` {error}, an unreadable run's
  `run_folder_misnamed`, `run_folder_unreadable` {error}, `run_file_missing` {file},
  `run_file_invalid` {file, error}, `run_file_wrong_schema` {file, schema}; a refused answer's
  `answer_not_json` {detail}, `answer_off_schema`, `changes_not_list`, `too_many_changes`
  {count, max}, `change_malformed` {detail}, `change_twice`, `change_fixed_section`,
  `change_unknown_key` (each {section, key}), `change_not_toml`, `change_same_value` (each
  {section, key, value}), `change_other_kind` {section, key, value, kind, current_kind},
  `answer_empty`, `idea_off_schema`, `idea_incomplete` {fields}, `idea_name_wrong` {name},
  `version_not_whole` {file, version}, `no_strategy_named` {strategy, folder}, the strategy
  loader's codes above, and any other as `advisor_refused` {detail} (the whole text; also the
  code of a run that was not refused, whose `cause` repeats the advisor's no-change reason);
- operator commands: `command_after_stop` {command}, `close_in_progress`, `trades_still_open`
  {count}, a stop-bot's mode `stop_already_running` {command}, `trades_left_open` {count},
  `stop_close_refused` {trades}, `stop_close_not_filled` {trades}, `stop_close_not_sent`
  {trades}, `stop_close_failed` {trades, fences}, `stop_close_kept`, `stop_new_trade` {trades},
  `stop_interrupted`, `no_open_position` {symbol}, `close_refused_before` {trades},
  `close_held_outside_session` {trades}, `close_not_sent_now` (with the close refusal's values),
  `close_outside_window` {trades, broker},
  a refused choose-account's `account_authorized_environment`, `account_list_not_read`,
  `bot_stopping`, `account_trades_open` {trades, orders}, `account_not_listed`,
  `account_not_tradable` {label}, `account_choice_not_written` {error},
  `account_restart_not_asked` {cause} (the restart request's refusal: `cause-invalid`,
  `control-folder-missing`, `write-failed`, ...), and after it, when the old choice could not be
  put back, a second reason `account_choice_kept` {error},
  `nothing_open`, `entry_cancels_requested` {count}, `step_done`, `steps_done` {steps},
  `steps_not_run` {steps}, `every_step_ran`, a refused command file's
  `command_file_unreadable` {detail}, `command_file_misnamed`, `command_from_future`
  {seconds}, `command_expired` {seconds, limit}; `command_superseded` (a late `entry-stop` on
  that a late `off` requested after it ended) and `command_withdrawn` (a `stop-bot` taken back by
  Start or `tickr clear-stop` before the bot read it), both without values; an emergency's step is `command_step` {step,
  step_code, and the step code's own values}: the step (a command kind) and what it did;
- any of them: `display_failed` {error, detail} (a display part failed unexpectedly).
`{detail}` is untranslated text (an error message, a calendar's own words). A check's `note` is
the strategy's own fixed text per rule and has no code: translate it by `rule` and the exact
text, or show it as is.

Daily loss money (spec 7, check 6), exactly as the bot's admission computes it; `null` means
unknown (a trade closed today has fills without a known price or without recorded fees), never
zero: `realized_loss_today_usd` is today's net realized loss after the broker's fees (wins offset
losses, never below 0; fees counted since 2026-11-16), `open_reservations_usd`
the planned loss of every open trade, and `daily_room_usd` = `[risk] max_daily_loss_usd` -
realized - reserved (may be negative). Entries are refused while the room is below
`settings.risk.min_daily_room_usd`. `positions` lists every open position the bot tracks;
`position` is its first element or `null`, kept for older clients.

Loss locks (backlog T11; added after version 1 shipped, absent from an older bot), counted from
the bot's stored trades whether or not a lock is on. Only GET /status carries the two counts, from
the run facts file (see "Run facts"); status.json has neither, and they are `null` when that file
is missing, unreadable or of another run: `realized_loss_week_usd` is this New York
week's net realized loss after fees (Monday to today, counted as the daily loss counts a day;
`null` = unknown), `stop_out_streak` the trades in a row closed today by their stop at a loss (a
winning or flat exit resets it; a losing exit that was not a stop fill leaves it as it is). With
`settings.risk.max_weekly_loss_usd` above 0, entries are refused while realized + reserved + the
new trade's planned loss would cross it (`entry_block` `weekly_ceiling` once nothing fits,
`weekly_money_unknown` while the week's money is unknown); with
`settings.risk.stop_out_streak_limit` above 0, entries are refused for the rest of the day once
the streak reaches it (`stop_out_streak`). 0 = off (both ship off). Exits and stops are never
blocked.

`broker_name` (added after version 1 shipped; GET /status only, from the run facts file, `null`
when that file is missing, unreadable or of another run, and from an older bot): the name of the
broker the run trades with (`[brokers.<name>] display_name`), for client texts that name it.

`working_entries` (added after version 1 shipped, 2026-11-26; a reader takes a status without it
as empty) lists every own trade whose entry order is working with nothing filled yet, oldest
first: `symbol`, `quantity` (the shares asked for), `limit_price`, `stop_price` (the stop placed
once it fills), `planned_loss_usd` (1 R if it fills), `entry` and `entry_cause` as on a
position, and `cancel_requested` (the bot asked the broker to cancel it: an operator
cancel-own-orders, or the entry's own rest or the session's end). A fill of any part makes it a
`positions` row instead; a cancel the broker confirms (a broker read shows it cancelled)
removes it. It is the bot's records, as `positions` are.

Fill prices and fees come from the bot's own records: once an order is finished, the loop
records its fees (`fees[].actual_value`) from Detail, else the order history, and, where the
account's cash activity proves the fill, its exact fill price (Webull's order rows round
sub-dollar prices to cents), its settled cash amount (fees included) and the fees that cash
agrees with, which replace different recorded ones (`order-fees-corrected`, alert
`fees-corrected`). A trade's result after fees is the sum of its orders' cash amounts once all
are proven, else gross less recorded fees. Fees still unknown `[orders]
fees_unknown_alert_seconds` after an order finished alert `fees-unknown`.
Each `trades_today` entry has `result_exact_usd`: the trade's result after those fees, as the
daily loss counts it, `null` until every filled order's fees are recorded (the apps show it in
place of `result_gross_usd` once present).

`result_today_gross_usd` sums today's closed trades before fees. `fees_today_usd` is the recorded
fees on the fills of those trades, and `result_today_net_usd` = gross - fees, the figure the
broker's day P&L shows and the negative of the realized loss when it is a loss. Both are `null`
until every filled order of today's closed trades has its fees recorded.
`result_today_broker_usd` is the broker's own realized result for today: its day P&L less the
unrealized part, from the latest balance read, `null` until a balance read made after the last
of today's trades closed; it covers the whole account (manual and probe trades too). The apps show the net as
today's result, else the gross: the net is the sum of the trade rows and what the daily loss rule
reads (each trade's settled cash once proven, exact for sub-dollar fills). Display only.

Each `trades_today` entry also has `planned_loss_usd` (1 R as recorded when the trade was opened)
and `stop_confirmed_after_seconds` (see "Per-trade metrics" below). MAE and MFE are only in
`day-v1`: the bot does not read capture files to write its status.
`strategy` (in `trades_today` and in `day-v1` `trades`) is `{name, version}` of the strategy whose
decision opened the trade, as journaled in its `trade-opened` row; `null` for a manual trade, a
trade opened before the bot journaled it, or a row it cannot read (display only, never guessed).
In status it was added after version 1 shipped: a reader takes an entry without it as `null`.

Settings version (backlog S3). Every `strategy` object (`{name, version, settings_version}`,
here, in `/decisions`, `/skipped`, `/watching`, the latest size and the status's active strategy)
carries `settings_version`: the version of the settings the decision or trade was made under, a
SHA-256 (64 hex characters) the bot computes (`src/tickr/settings_version.py`) over a canonical
text (keys sorted, numbers by exact value: `1.5` = `1.50`, `2` = `2.0`) of two parts:
the resolved values of every platform setting the settings schema lists
(`src/tickr/settings_schema.py`, owner `platform`), and what decides entries: with `[model]
enabled = true` the verified bundle's identity and manifest SHA-256, otherwise the active
strategy's resolved values without its `[strategy] version` name (an observer: its own values).
For a trade it is what the `trade-opened` row journaled (also stored on
`trades.settings_version`); for a decision, what its decision record holds; for the status, the
one the running bot's entry desk records (`null` while entries are off). In GET /status both the
active strategy's and each `trades_today` trade's come from the run facts file (see "Run facts"),
never from status.json, whose `strategy` objects stay `{name, version}`. `null` when not
recorded (a trade or decision from before S3, a manual trade, research or replay records). It
was added after version 1 shipped: a reader takes a `strategy` without it as `null`. The bot
keeps each version's canonical text in table `settings_versions`. A version it cannot compute
(a value with no canonical form, a missing or unverified bundle) or one recorded before with
other contents is refused: for the active strategy no entries this run, journaled as
`strategy-not-loaded` with `settings_version_refused` (the cause word) and alerted
(`strategy-not-loaded`); an observer is left out (`observers-stopped` alert). When a running bot
adopts a tightening of live protection (see POST /settings/apply), it computes the version again
from the config now in force, records it, and from then on new entries and the active strategy's
decisions carry it (the run facts' `settings_version` too); a trade opened before keeps the
version it was opened under. If that version cannot be computed or conflicts with its record, the
tightening is still adopted and never undone, `settings_version` becomes `null` for the rest of
the run (the version from before is never kept), and the refusal word is journaled
(`settings-version-refused` with `settings_version_refused` and `detail`). Observers keep the
version they started with: their values and the platform part they were given at start do not
change.

`code_version` (in `trades_today` and in `day-v1` `trades`) is the bot code version the trade was
opened by: the full git commit SHA of the run that opened it, with `-dirty` when a tracked file
differed from that commit (in the Docker image, the commit it was built from). It is read from
that run's own record (`runs.code_version`, via the trade's `run_id`), never re-derived; `null`
for a trade of a run recorded before the bot recorded its version. The status-v1 top-level
`code_version` is the current run's (next to `run_id`). All three were added after version 1
shipped: a reader takes a document without them as `null`.

Every `positions` element (so also `position`) and every `trades_today` entry has `entry` and
`entry_cause`, the first link of the protection chain (see "Entry send" below).

GET /status also serves `closes` (added after version 1 shipped; GET /status only, read from the
bot's database when the status is served, so status.json keeps the shape an older reader
accepts; empty while no close is under way or stuck, and when the database cannot be read):
`[{symbol, step, sold_quantity, since}]`, one per open position whose close is asked or stuck.
`step` is `cancelling_stop` (a close was asked: an operator close, an emergency, a
close_and_stop or the session's flatten; the broker stop is being cancelled, as the close sends
nothing before that), `selling` (a closing order works), `refused` (the broker refused the
closing order: the stop is placed again and the close waits for the operator, fence
`exit-refused`), `not_filled` (the close did not fill in time, fence `exit-not-filled`; also when
the cancel of an order of the trade other than its stop was never confirmed or its Detail cannot
be read, fences `cancel-unknown`, `cancel-failed`, `cancel-not-sent`, `detail-unreadable`),
`stop_unconfirmed` (one of these four fences on a stop of the trade: the broker has not confirmed
that it is off, so it may still work or be gone, and the shares it covers are not sold;
`sold_quantity` is what was sold before, above 0 when another stop of the trade came off first;
the close never lingers at `cancelling_stop`) or
`held` (asked outside the regular session: no closing order goes and the stop stays, fence
`market-closed`). A stuck step wins over a working order. `sold_quantity` is what the close's
own orders filled so far: a partial sale (scale-out) that ended before the close was asked is
left out, one still working then is taken over by the close and counts. The position's `quantity`
is what is left of it (bought less sold), so the whole close is their sum. `since` is when the
stuck step's fence was set, `null` for
`cancelling_stop` and `selling`. While the close works the position's `stop` may read `missing`:
the close released it on purpose. A close that filled completely removes the position; its trade
is then in `trades_today`.

GET /status also serves `mismatches` (added after version 1 shipped; GET /status only, read from
the bot's database like `closes`; empty while none is, and when the database cannot be read):
`[{symbol, quantity, broker_quantity}]`, one per open position whose trade has a
`quantity-mismatch` fence on: `quantity` is what the bot's records hold (the fence's `expected`),
`broker_quantity` what the broker holds (its `held`). A fence cause in another shape is left out;
the fence itself still shows in `fences`. `broker_quantity` `"0"` means the broker holds none:
the apps ask whether the position was sold by hand and send `sold-by-hand` on a yes.

### GET /quotes

`quotes` is the bot's `quotes-v1` file: `{written_at, quotes: [{symbol, bid, ask, quoted_at,
received_at}]}`, every symbol on its quote stream (open positions, the strategy's WATCH
symbols, candidates and observer symbols; not those it follows for the model alone) whose newest
quote is valid (a bid above zero and not above the ask), by symbol. `quoted_at` is the provider's time, `received_at` the bot's. A thread
of its own looks at the stream every `[api] quotes_write_seconds` and rewrites the file (temp
file + rename, like status) only when a quote changed or another arrived, so the trading loop never
waits for it. `stream_received_at` (added after version 1 shipped; `null` before the first quote)
is the newest receipt of any quote the stream holds: a symbol's newest quote is replaced on every
change and dropped when the symbol is unsubscribed, so while the stream delivers it is the
symbol's market however long it has not changed. `stream_connected_at` (added after version 1
shipped; `null` before the first connect) is when the transport last came up: the inbox keeps its
quotes across a reconnect, so a quote whose `received_at` is before it predates the gap and is not
shown as live, however fresh other symbols keep `stream_received_at`. A failed write keeps
the old file and is journaled once per stretch (`quotes-write-failed`). Display only: no decision
reads it.

The apps read it every `settings.quotes_poll_seconds` and show a symbol's price at its `bid`
(what a long position would sell at) while `stream_received_at` (from a bot without it, the
quote's `quoted_at`) is at most `settings.live_quote_max_age_seconds` old on the bot's clock;
otherwise, or without a quote, nothing is shown as live (an open position then shows its captured one-minute bars, dated). From the stream
to the screen this takes at most about `quotes_write_seconds` + `quotes_poll_seconds` plus the
request.

### Broker account: GET /broker-accounts and choose-account

The broker key may reach several accounts (Webull lists cash, margin, futures, crypto and
event accounts for one key). The bot reads the list with the display reads (every `[orders]
balance_read_seconds`, journal `accounts-read-failed` once per stretch of failures) and writes
`broker-accounts-v1` to `[api] broker_accounts_file` after each read and whenever the answer to
"may the account change now" does (journal `broker-accounts-write-failed` once per stretch).
`GET /broker-accounts` serves it; a missing or invalid file is `503 unavailable`. The document
has no staleness flag: `written_at` moves only when its content changes, so after the bot stops
the file keeps its last `in_use` and `switch_blocked`; a reader checks `/status` to know the bot
is running.

Each account carries a `handle`: a keyed digest of the broker's account id (HMAC-SHA256 under
this bot's own random key, `[environments.<name>] account_handle_key_file`, made once with mode
0600), never the id. The key is not a broker credential, so a handle names the same account
after the broker key is rotated. Only the label, the last four characters of the number and
`tradable` (the kind the bot trades: Webull's `INDIVIDUAL_MARGIN`) are shown with it. `in_use` is
the account the bot's requests name now, `chosen` the one the choice file names.

`switch_blocked` (with `switch_blocked_cause`) says why a choose-account would be refused now:
`authorized_environment` (the environment needs the owner's authorization, which is bound to its
key and account), `stopping` (a stop-bot or close-and-stop, or a choice waiting for its
restart), `list_not_read`, `trades_open` (the bot has an open trade or a live order of its
own). Null: a choice is accepted. Apps show their own words per code, never the cause text.

**choose-account** is refused with that cause, or when the handle is not in the latest list, or
its account is not `tradable`. Otherwise the bot writes the choice file (`[environments.<name>]
account_choice_file`, the handle and, for a key entered on the site, that key's number, mode
0600). When the account is already in use nothing
more happens. Else the bot sets the fence `account-changing` (no new entry on the old account)
and writes its own restart request (`runtime/restartrequest.py`, cause `account-chosen`); the
next start reads the list and names the chosen account in every request, so nothing read or
decided on the old account carries over. A restart request that cannot be written puts the old
choice back and refuses the command. Journal `account-chosen`. Every accepted choose-account
raises a `risk-command-used` alert.

At each start with a choice file the adapter reads the list: the chosen account is traded; a
list that cannot be read refuses the start (the chosen account is not confirmed); a list
without it (a reset paper account gets a new id, or the key no longer reaches it) keeps the
configured account and the fence `broker-account` blocks new entries until another account is
chosen (`chosen_missing` true, alert `broker-reads-failing`). If the bot's records then hold an
open trade or a live order, those are on the chosen account, which no request can name now: the
start is refused, never carried on against the configured account. The operator then puts the
key that reaches that account back, or closes the position in the broker's app and deletes the
choice file. The bot never moves to another account by itself while a choice
exists. Without a choice file, or with one made under another broker key, the account is the one
the connection's `account_variable` names.

The watchdog, `require-flat` and the manual commands resolve the same account as the run. A
chosen account missing from the list, or a list that cannot be read, is a failed read for them
("unknown"), never flat.

### GET /account

`account` is the bot's `account-v1` document, written (temp file + fsync + rename, like status)
after every successful reconciliation: a broker read of open orders and positions, at startup
and every `[orders] reconcile_interval_seconds`. A failed read writes nothing, so the age grows; a failed write
is journaled once (`account-write-failed`) and the bot carries on. `read_at` is the time the file
was written, just after the reads. `age_seconds` = `served_at - account.read_at`; `stale` is true when the age exceeds
`[api] account_stale_seconds`. A missing, invalid or future-dated file is `503 unavailable` with
the cause.

- `positions`: every non-zero position the broker listed (`avg_price` null when the broker row
  does not show it). `last_price`, `market_value_usd`, `unrealized_pl_usd` and `day_pl_usd` are
  the broker's own figures for the position, display only (null when absent or unreadable).
- `limits_in_force`: the dollar limits a new entry meets now, `planned_loss_usd`,
  `position_notional_cap_usd` and `max_daily_loss_usd`: each the USD setting, or the percent of
  the equity (`risk.*_percent`, 0 = off) when that is on and smaller. Null while a percent is on
  and no equity has been read (entries are then refused, `EQUITY_UNKNOWN`), and from an older bot.
- `fills`: today's orders with a fill, oldest first, from the broker's order history
  (`GET /trading/orders/historical-orders/list` with the day's `start_time`/`end_time` window, at most
  `[brokers.webull.*] history_max_pages` pages, kept to the New York date), read on the same
  thread with the balance and under the same rules (`fills_read_at`, `fills-read-failed` journaled once per stretch, never
  blocks anything). Each has the broker's `side` and `type`, the filled `quantity`, the
  average fill `price`, `filled_at`, `fees_usd` (the sum of the broker's actual fees, null when
  one is unreadable) and `ours`. `net_amount_usd` is the fill's exact signed cash amount from the
  account's cash activities (`GET /trading/activities/cash-activities/list`, TRADE rows of the
  day, matched by symbol, side and the fill time; fees included; a buy is negative) and
  `exact_price` the average price it gives; both null until that activity is listed or when it
  does not match exactly one row (the order rows round sub-dollar prices to cents).
- `orders`: every open order the broker listed. `side`, `type` and `status` are the bot's names
  (`BUY`/`SELL`; `MARKET`/`LIMIT`/`STOP_LOSS`; `ACCEPTED`, `PARTIALLY_FILLED`, ...). `ours` is
  true when the client order id is one of the bot's own. `limit_price` is the broker's, read on
  LIMIT rows only (null on every other type).
- `matches_records` is true only when the broker's positions in the symbols of the bot's open
  trades equal what those trades expect and its open orders that are the bot's are exactly the
  bot's live orders (the same test as the day-end record; a manual position or order is the
  owner's and left out, docs/decisions.md), AND no fence says otherwise: quantity mismatch,
  resurrected, unknown send outcome, order missing, unknown order status, over-protected.
  `mismatch` lists those fences' causes (`name: cause; ...`), or one plain sentence when only
  the comparison fails. `resurrected` stays until two reconciles after its trade closed, so
  `mismatch` may describe something the broker has already resolved.
- Balances come from the latest successful balance read (`GET /trading/assets/balances/get`,
  docs/webull-facts.md), made on the bot's own display-read thread every
  `[orders] balance_read_seconds` (the trading loop never waits on it and only takes the
  latest result when it writes this file); `balance_read_at` is when it succeeded. All are
  null until one succeeds. A failed read keeps the previous values (with their
  `balance_read_at`), is journaled once per stretch (`balance-read-failed`; an unexpected error
  in the thread: `account-reads-failed`) and never blocks anything: balances are display only,
  and no limit or decision reads them (limits live in the platform settings).
  - `equity_usd`: net liquidation value (cash plus positions at market).
  - `buying_power_usd`: day (intraday) buying power; `overnight_buying_power_usd`: overnight.
  - `cash_usd`, `positions_value_usd` (positions at market), `unrealized_pl_usd`, `day_pl_usd`
    (the broker's day profit or loss), `maintenance_margin_usd`.
  - `margin_calls`: how many open margin calls the broker lists.
  - `day_trades_left`: day trades the broker still allows; null with a balance read means no
    limit (`UNLIMITED`).
  - `account_label`: the broker's name for the account kind ("Individual Margin"), read once
    from the accounts list; null until read. Never the account id or number.
- No account id or broker order id is ever in the document.

### History (read-only)

`/days`, `/days/<date>` and `/bars` serve what the bot already recorded, for clients that show past
days and charts. Trades come from the bot database, opened read-only (WAL: the reader never blocks
the bot), limited to runs of the configured environment; a trade belongs to the New York date it
closed. A trade is listed once it is closed and had fills: quantity is what was sold, prices are
fill-weighted averages, `stop_price` is the first protective stop sent (null if none was), and
1 R = `planned_loss_usd`. Each trade, each `/days` entry and `/days/<date>` carry `result_net_usd`, the
result after the broker's fees exactly as status counts it (see `trades_today` above); null for a
trade whose fees are not recorded (every trade before 2026-11-16) and for a day with such a trade.
Apps show the net result where present, else the gross. Bars come from the capture files of the
whole trading day: `<capture_dir>/<environment>/<date>/bars.jsonl` (the regular session) and
`bars-extended.jsonl` beside it (the pre-market's and post-market's, each record naming its
`session`); a start in both keeps the regular file's bar, and `has_bars` is true with either
file. One bar per start time, the last version received when the provider revised one. On
today's files a last line still being written is not read yet. Only M1 is served; clients aggregate M5/M15 and compute indicators themselves.
Query strings take exactly the documented parameters, each once; anything else is `bad_request`.

Each `days-v1` entry has `parts`: what the bot has of that date, by the files and rows that exist.
An app shows a part of a day only when the day lists it, so an older day with fewer records has
fewer parts on screen and nothing in an app depends on the date. An empty list of a part that is
there still means "none that day" (no trade, no signal); trades are always known and have no part.
`/days/<date>` has `max_daily_loss_usd`, the daily loss limit of the settings version its latest closed
trade that names one was opened under (a manual trade names none): never today's. It is null when no
closed trade names a version, that version was not recorded, or it also set `max_daily_loss_percent`:
the limit in force was then the smaller of the two, and the day's equity is not recorded.

| Part | Present when | Answers it is for |
|---|---|---|
| `live` | the date is today | open positions, bot state and commands, room left, quotes: never recorded |
| `events` | the journal has rows of that date | `/events` |
| `bars` | `bars.jsonl` or `bars-extended.jsonl` exists | `/bars`, the day's chart |
| `screeners` | `screener.jsonl` exists | the first stages and chips of `/flow` |
| `symbols` | `discovery.jsonl` exists | `/symbols`, `/movers` |
| `decisions` | the decision file exists | `/watching`, `/skipped`, `/decisions`, `/observers` |

An archived `.gz` counts as its plain file. `null` comes only from an older API. A value a reader
does not know is nothing to show.

#### Clean day

Every `days-v1` entry has `clean`: did the broker and the bot's records agree all that New York
date? Built only from the bot's journal (`src/tickr/api/cleanday.py`), rows of runs of the
configured environment, bucketed by the New York date of their journal time. Display only.

```json
"clean": {
  "verdict": "not_clean",
  "cause": null,
  "causes": [{"kind": "safety_exit", "text": "exit stream-lost for trade t7", "journal_seqs": [8502], "count": 1,
              "symbols": ["KLMN"], "first_at": "2026-11-12T15:42:10.000Z", "last_at": "2026-11-12T15:42:10.000Z",
              "impact_seconds": null,
              "occurrences": [{"at": "2026-11-12T15:42:10.000Z", "ended_at": null, "symbol": "KLMN",
                               "text": "exit stream-lost for trade t7"}]}],
  "reconcile_rows": 82,
  "first_reconcile_at": "2026-11-12T14:20:01.000Z",
  "last_reconcile_at": "2026-11-12T21:05:00.000Z",
  "day_end_seq": 8890,
  "own_symbols": ["UK"]
}
```

- The record: after every successful reconciliation (positions and open orders read) the bot
  journals `reconcile-checked` `{matches_records, mismatch}` (the same test and text as
  account-v1) when the answer differs from the last such row, and otherwise at most once per
  `[orders] reconcile_proof_seconds` (300). A failed read writes none. Dates before this row
  existed have none. A disagreement is recorded only once confirmed: a mismatch fence is set,
  or the records disagree on two successful reconciliations in a row (a failed read in between
  starts the count again). One pass alone can disagree for a moment: reconcile reads open
  orders, then its step places the stop for a fill it just saw, so the stop is live in the
  records but not in that read; such a pass writes no row.
- `not_clean` when any of these rows exists; `causes` has one entry per kind, `journal_seqs`
  the rows (`journal.seq`) that prove it:
  - `reconcile_mismatch`: a `reconcile-checked` row with `matches_records` false that date (a
    reconciliation that saw an unknown order outcome counts too: account-v1 calls that a
    mismatch), or a `fence-set` row that date of `quantity-mismatch`, `resurrected`,
    `order-missing` or `over-protected`. A position or open order the bot did not open
    (`foreign-position`, `foreign-order`) is a manual trade, the owner's (docs/decisions.md),
    and never a cause: reconcile-checked rows written before account-v1 left those fences out
    of `mismatch` read as matching when every part of their `mismatch` names one;
  - `unknown_order_outcome`: an `unknown-order`, `status-unknown`, `cancel-unknown`,
    `replace-unresolved`, `detail-unreadable` or `order-conflict` fence set before the end of
    the date and not cleared by then (also
    when it was set on an earlier date); its `fence-set` row;
  - `unprotected_position`: a `fence-set` row of `unprotected-timeout` or `stop-rejected`, or an
    `unprotected-position` alert, that date (the short `unprotected` fence while a fresh fill's
    stop is being verified is not a fault);
  - `safety_exit`: an `exit-requested` row that date with cause `stop-rejected`,
    `unprotected-too-long` or `stream-lost`, or an `emergency` command row (any outcome). A
    session flatten or an operator flatten is not a fault;
  - `day_end_not_clean`: the date's `day-end` row has `day_clean` false (the bot's own
    positions or orders left, records not agreeing, or a trade still open; a manual trade left
    open does not count since that row's `day_clean` leaves it out).
- `count` (added after version 1 shipped) says how many of what the kind is about: for
  `unknown_order_outcome` the orders still unresolved at the date's end, for
  `day_end_not_clean` the trades the day-end row reports open (`null` when that row does not
  give a whole number), for every other kind its occurrences.
- `occurrences` (added after version 1 shipped), oldest first: each time the cause happened,
  `{at, ended_at, symbol, text}`. The rows of one fence's stretch (its `fence-set` row, the
  reconcile rows that name it, the `unprotected-position` alerts about it, one per channel, also
  one journaled after the clear) are one occurrence from the fence's set (which may be an
  earlier date) to its clear; an `unprotected_position` occurrence ends at its trade's close
  when that comes first (an operator fence such as `stop-rejected` stays until two reconciles
  after the close); a run of reconcile rows that disagree with
  no fence named is one, from its first row to the next row that does not; every other fault
  row is one. `ended_at` is null when the end is not in the journal (still set, or the kind has
  none). `symbol` is the trade's or order's the occurrence is about, null when the journal
  names neither. `text` is the bot's own words, for reference; the apps describe a cause from
  its kind and these facts.
- `symbols` (sorted, once each), `first_at` and `last_at` sum the occurrences up.
  `impact_seconds`: for `reconcile_mismatch` the seconds of that date the records differed
  (new entries were held), for `unprotected_position` the seconds a position had no verified
  stop, overlaps counted once and only that date's part; null for other kinds and when an
  occurrence has no `ended_at`.
- `own_symbols` (added after version 1 shipped): the symbols of positions the bot did not open
  held that date (a `foreign-position` fence set at any time that date, whenever it was set,
  and those named by older reconcile rows), sorted; shown as a plain line, never a cause.
- Otherwise `unknown` with one `cause`, checked in this order: the date is today or later
  (`the day is not over`, even with faults already recorded), no `reconcile-checked` row that
  date (`not recorded: ...`), no `day-end` row (the bot was not running after the flatten
  time), the day-end row has `day_clean` null (no broker reads), the session calendar cannot be
  read or has no session that date (`calendar: ...`), or a gap in the regular session longer
  than `[orders] reconcile_max_gap_seconds` (900; the bot down, or hours of failed reads):
  `no reconcile-checked row from <time> to <time> (...)`. The gaps measured are between the last
  row at or before the regular open (else the open itself), every row inside the session, and
  the first row at or after the regular close (else the close; the early close on a half day).
  A journal row of these kinds that cannot be read makes every date `unknown` with `journal
  unreadable: ...`.
- Otherwise `clean`. `reconcile_rows`, `first_reconcile_at`, `last_reconcile_at` and
  `day_end_seq` are the evidence, shown for every verdict.

#### Per-trade metrics

Computed by the reader from what the bot already records; `null` means unknown, never zero.

- `planned_loss_usd` (status `Trade` and `day-v1`): 1 R, the planned loss recorded when the
  trade was opened (`trades.planned_loss_usd`). R multiples are left to the client
  (`result_gross_usd / planned_loss_usd`, `mae_usd / planned_loss_usd`, ...).
- `stop_confirmed_after_seconds` (status `Trade` and `day-v1`): seconds, millisecond precision,
  from the first entry fill to the broker confirming the protective stop. Both ends are journal
  times (`journal.at_utc`) of `order-observed` rows (one per Detail read that changed an
  order): the start is the first read of the entry showing filled quantity > 0 (Webull Detail
  has no fill time, so this is when the fill was seen, not when it happened); the end is the
  first later read of one of the trade's stop orders showing it working at the broker (state
  `ACCEPTED` or `PARTIALLY_FILLED`; the engine's "verified" stop). The same two rows are
  `fill_observed_at` and `stop_verified_at` of the trade's `protection-latency` journal row.
  `null` when the stop was never confirmed (rejected, or filled or gone before a read showed it
  working) or no fill read is journaled.
- `mae_usd` / `mfe_usd` (`day-v1` only): maximum adverse and favourable excursion while shares
  were held, as a **lower bound** (never overstated): `(lowest price - entry_price) x held` and
  `(highest price - entry_price) x held`. Journal times lag the events they record
  (`order-observed` is written only when a read shows a change), so only what the journal
  proves counts:
  - Window start: the minute of the first entry read showing a fill. Its bar is left out (it
    may hold prices from before the fill).
  - Window end ("held until"): for each stop or exit order that sold shares, the latest moment
    the journal proves it had not sold yet. For a close (MARKET exit) that is its send intent
    (`order-intent` row, written before the send); for a stop, its last read still showing
    nothing filled: an `order-observed` row (in practice its working read) or an `order-held`
    row. The bot writes `order-held` from the Detail reads it already makes (no extra broker
    request): when a read shows the stop working (`ACCEPTED` or `PARTIALLY_FILLED`) with
    filled quantity 0 and no change, and the order's last `order-observed` or `order-held` row
    is at least `[orders] stop_held_proof_seconds` (60) old, it journals
    `{state, raw_status, filled_quantity}` keyed by the client order id, at the read's
    journal time like `order-observed`. A held row with filled quantity above 0, or after a
    read of the order that showed a fill, proves nothing. The earliest of these over all
    orders that sold is the end. Its minute's bar is left out too.
  - Prices: the entry fill price (fill-weighted average), the fill price of each order that
    sold shares, and the low and high of the captured M1 bars that start after the start
    minute and before the end minute. If an order that sold has no proving row, no bar
    counts, only the fill prices.
  - `held`: the filled quantity the first entry fill read showed (later fills are not
    counted), never more than the quantity sold. Nothing is sold inside the window, so that
    many shares were held throughout.
  - Capture: the bars of the first entry fill read's minute and of the last read showing
    shares sold must be in the capture file, as proof it covered the trade; their prices are
    not used.

  So a stop-out at -1 R shows about -1 R (its fill), never the fall after it. A stop-out's
  window ends at most about `stop_held_proof_seconds` (plus a Detail poll) before the read of
  its fill, so up to two minutes before the stop-out are not counted; a stop-out within
  that time of the entry shows its fill prices alone. A restart between the last proving read and the read
  of the fill changes nothing (the proven window is used). As the entry price is always
  included, MAE is at most 0 and MFE at least 0; no value is defaulted. `null` when either
  edge minute's bar is not captured, no entry fill read or no read of the sale is journaled.
- A journal row these metrics cannot read gives `null` for the trade's stop timing and
  excursions, never an error. In the bot it is journaled once per trade
  (`stop-timing-failed`) and the step goes on. The daily-loss check never reads them: the
  bot computes them only for the status file.

#### Prices after, overshoot and what if

Display only (`day-v1` trades and `skipped-v1` rows): computed by the API from the captured M1
bars of the whole trading day (`bars.jsonl` and `bars-extended.jsonl`, or their `.gz`; the
what-if replays `bars.jsonl` only, the regular session the replay engine runs) and the session
calendar; never read by the bot, the risk
checks or the daily-loss path (`closed_trades` fills them with `prices_after: []` and the
cause `not read on this path`). `null` means unknown, never zero; every `null` has a cause.
Code: `src/tickr/api/after.py`.

- `prices_after` (trades and skipped rows): one `{minutes, at, price, change_usd, cause}` per
  `[api] price_after_minutes` (1, 5, 15, 60). `at` = anchor + `minutes`; `price` is the
  **close of the captured M1 bar covering `at`** (the bar whose start is `at` floored to the
  minute), `change_usd` is `price` minus the reference, per share. Anchor and reference: for a
  trade, `closed_at` (the journal time the bot recorded the close, at or after the exit fill)
  and `exit_price`; for a skipped signal, its decision bar start `at` and that bar's close, so
  a point is the bar ending `minutes` after the decision bar ends (the price research
  `outcomes` measures), read from the whole trading day's captured bars (pre-market, regular
  session and post-market). The day ends at the extended close when the symbol has a bar at or
  after the regular close that day, else at the regular close (a symbol not read in the
  post-market keeps its points up to 16:00). A point is `null` with `cause`: `the session ended
  at <close>` (`at` at or after that end), `no bar recorded for
  <symbol> that day`, `the bars end at <last bar start>` (also today, until the bars arrive),
  `no bar recorded for the minute <minute>` (a minute without a bar is never filled from
  another minute), `session calendar unreadable: ...`, `calendar refuses <date>: ...`. A
  skipped signal whose decision bar was not captured keeps `price` with `change_usd` `null`
  and that cause. `prices_after` is `[]` with `prices_after_cause` when no point could be
  computed (`no captured bars for <date>`, `capture file refused: ...`); otherwise
  `prices_after_cause` is `null`.
- `overshoot_usd` / `overshoot_r` / `overshoot_cause` (trades): how far the price went beyond
  the exit in the trade's favour (long only): the highest high of the captured bars that start
  after the minute of `closed_at` (that minute's bar is left out: it may hold prices from before
  the exit) up to the bar covering `closed_at` + the longest `price_after_minutes`, or the last
  bar before that end if that is sooner, minus `exit_price`, in USD per share. Signed:
  below 0 the price never came back to the exit. `overshoot_r` = `overshoot_usd x quantity /
  planned_loss_usd`, rounded half-even to `[api] after_r_decimal_places`. `null` with the
  cause when the symbol has no bar that day, the bars end before the window does, no bar was
  recorded inside it, the exit was in the session's last minute, or the calendar is unreadable
  (`overshoot_r` alone is `null` when `planned_loss_usd` is not positive).
- `what_if` (skipped rows): `{result_gross_usd, result_r, exit_reason, cause}`, SIMULATED: the
  signal entered alone with the research what-if simulator (`research.whatif.simulate_one`,
  the replay's conservative fill model, `[api] replay_settings_file`, the session clock as
  live), for the recorded quantity, gross (slippage in, commissions out), rounded to the
  replay settings' `output_decimal_places` like `/observers`. `result_r` is per share against
  the simulated entry and stop; `exit_reason` is `stop`, `strategy_exit`, `flatten` or
  `end_of_data` (today: a simulated trade still open ends at the last captured bar's close,
  so the result is provisional). Unlike `/observers`, an earlier simulated trade of the same
  symbol does not skip a row: each row answers "what if this one had been entered". All three
  `null` with `cause`: `missed: ...` (price never traded inside the window in time),
  `rejected: ...` (live admission would refuse it on time alone), `not_simulated: ...` (no
  whole quantity, decision bar not captured), `simulation refused: ...`, or an unreadable
  input as above (`replay settings unreadable: ...`).
- Any unexpected error in these values shows `null` with `<Error>: <detail>` as the cause,
  never an error answer for the whole document.

The `/skipped` answer is kept in memory with the same key as `/observers` (date, whether it is
today, size and modification time of the decision, capture, replay settings and calendar
files), so polling re-simulates only after a new bar or record; an answer an unreadable
calendar or an OSError decided is not kept. `day-v1` points are a few dictionary lookups per
trade on the bars the history reader already caches.

#### Entry send

The protection chain per position is: entry sent once -> filled -> broker stop verified
(`stop`). Outside the regular session Webull takes no stop that acts, so there the last link
is the stop the bot watches itself: `stop.state` `watched` (with the watched stop's `price`,
no `client_order_id`) for a trade of the pre-market or post-market, and for one handed to the
regular session until its broker stop is verified. Added after version 1 shipped. `entry` (status `Position` and `Trade`, `day-v1` trades) is its first link, read from
the journal rows the engine writes for the trade's entry order (`journal.key` = its client
order id; the engine records every send durably before the HTTP call, sends it once and never
retries it):

```json
"entry": {
  "client_order_id": "ap-1a2b3c4d-t1-e1",
  "intent_at": "2026-11-16T15:00:00.123Z",
  "sent_at": "2026-11-16T15:00:00.125Z",
  "send_outcome": "unknown",
  "latest_outcome": "acknowledged",
  "sends": 1,
  "filled_at": "2026-11-16T15:00:01.625Z"
},
"entry_cause": null
```

- `client_order_id`: the bot's own id for the entry order (`[orders] client_order_id_prefix`,
  the first 8 hex characters of the random run id, trade id, leg and number). No account or
  broker id.
- `intent_at`: the `order-intent` row, written before the send.
- `sent_at`: the first `order-attempted` row, written just before the HTTP call (see `sends`).
- `send_outcome`: the engine's send state (`SendState`) that the send itself recorded:
  `acknowledged`, `refused` (no order exists) or `unknown` (may exist; never resent, resolved
  by broker reads), the row after the attempt. It is not changed by a later resolution: an
  `unknown` send that a read then found at the broker stays `unknown`, with `filled_at` once
  filled. With no attempt row it is the row after the intent (`absent`: never attempted, as
  recovery found it), and while nothing follows it is the last state (`intent` or
  `attempted`).
- `latest_outcome`: the latest send state of the entry order (same values; its last
  `order-<state>` row). With `send_outcome` it says, for example, "unknown at send, confirmed
  by a broker read" (`unknown` then `acknowledged`, as in the example above), or `absent`
  when reads found no such order. Usually the same as `send_outcome`.
- `sends`: the number of send attempts of the entry order (its `order-attempted` rows): 1.
  Shown as counted, never clamped; anything else than 1 is something to look at. An attempt
  is journaled before the request goes out, so an attempt that our own request budget refused
  (`send_outcome` `refused`) counts as one although no HTTP call was made.
- `filled_at`: the first `order-observed` row of the entry showing filled quantity > 0 (when
  the fill was seen, as in "Per-trade metrics").
- `entry_cause`: `null` when every field is known; otherwise why each null one is, joined by
  `; ` (for example `never attempted: no order-attempted row`, `no order-observed row shows
  the entry filled`, or `trade t3 has 2 entry orders, expected 1`, which leaves every field
  null). No field is ever defaulted.

Display only, like the stop timing: the trading loop and the daily-loss check never read it.
A journal row it cannot read makes every field `null` with `entry_cause` = `journal
unreadable: <error>`; in the bot it is journaled once per trade (`entry-send-failed`) and the
step goes on. The bot reads it again on every status write while the trade is open, and keeps
it once the trade is closed (or a row is unreadable). `/days/<date>` computes it the same way.

### Owner settings: schema, values, validate (read-only, nothing applied)

The first slice of backlog S4: what the apps' settings forms read and how a draft is checked.
Code: `src/tickr/api/settingsview.py` on top of `src/tickr/settings_schema.py` (the records:
kinds, units, words, apply timing, rules) and `[api] settings_schema_file` (each setting's step
and any maximum), read on every request, so a bad edit of it answers `503` with its cause.
These routes pass the same guard as every other route: on the remote port they need the paired
bearer token (`401` without it), on the local port the `Host` rule. Nothing here writes a file,
a journal row or a database row; applying a draft, its history and rollback are below.

- An owner is `platform` (the config file this API was started with) or a strategy folder
  under `strategies/`; a `key` is the dotted `table.key` inside that owner's file.
- Values travel as TOML text, as GET /config shows them: `"5"` (int), `"0.25"` (decimal, never
  an exponent), `"true"`/`"false"` (bool).
- `settings-schema-v1`: `settings[]` with `owner`, `key`, `kind` (`int`, `decimal`, `bool`),
  `unit`, `group`, `description_en`, `description_es`, `applies` (when a change that does not
  loosen protection takes effect: `at_once`, `when_flat` by a safe restart, `next_session`),
  `loosens` (the direction that loosens protection: `raise`, `lower`, `never`), `needs_face_id`
  (some change of it loosens protection), `requires_retraining`, `minimum` with
  `minimum_inclusive`, `maximum` and `step` (decimal strings in the setting's unit, `null` when
  it has none); `rules[]` with `owner`, `name`, `left`, `compare` (`<`, `<=`), `right` and the
  rule's words. A rule's `right` key may be a key of the file outside the schema.
- `settings-values-v1`: `files[]` (`owner`, `file` relative to the bot's folder, `digest`
  SHA-256 of the file now, so a later apply can refuse a draft made against an older file) and
  `values[]` (`owner`, `key`, `value`; `null` when the file has no such key), and
  `next_day_opens_at`: when the bot's next trading day after today's New York date opens, which is
  when a `next_session` change made now starts to work. It is worked out under the `[session]`
  values of that day: the files with every pending change over them (`null` when the calendar
  or the config does not say, the settings history is unreadable, or its last version is still
  `writing`). The files are read as they are on disk now: the running bot may still use older
  values until it restarts.
- POST /settings/validate: each change is `{"owner", "key", "value"}`, all strings, at least
  one, no owner and key twice; anything else is `400`. `settings-draft-v1` answers `valid`
  (no refusal), `refusals[]` (`owner`, `key`, `cause`, `detail`) and `changes[]`. Causes:
  `UNKNOWN_KEY` (not a schema setting, or no such owner), `WRONG_TYPE` (the text is not of the
  setting's kind), `BELOW_MINIMUM`, `ABOVE_MAXIMUM`, `OFF_STEP`, `RULE_BROKEN` (the draft over
  the file breaks a rule; named on the rule's left key), `ENGINEERING_KEY` (the key is in the file but is file-only), `CLOSED_KEY` (the key is, or lies at
  any depth under, a closed table or key in any spelling of its path, in the file or not:
  environment, Production authorization, secrets; refused whatever its value, even when a schema
  record names it, backlog S2),
  `VALUE_MISSING` (the file has no present
  value to compare with, or a rule needs a key the file lacks). `changes[]` holds every draft key
  of the right kind with a present value: `current` and `draft` (TOML text), `changed` (false
  when the draft repeats the present value), `applies`, `needs_face_id` and
  `requires_retraining`. A change that loosens protection applies at `next_session` and needs
  Face ID; any other change follows the setting's `applies` without Face ID (backlog S5), which
  for the `[session]` windows is `next_session` as well.

### Owner settings: apply, history, rollback

The rest of backlog S4 with the apply rules of S5. Code: `src/tickr/api/settingsapply.py`. The
owner files (the config file this API was started with, `strategies/<folder>/strategy.toml`)
stay the single source of truth, with one layer over the config file: platform changes are kept
in `<data_dir>/<[api] settings_overrides_file>` (`src/tickr/overrides.py`) and never written to
`config/bot.toml`, which a deploy replaces and the server mounts read-only. Every load of the
config file (bot, API, watchdog, preflight) lays these values over it and validates the result as
one file, and every digest here is of the two together. The loader itself refuses the whole
configuration when that file holds anything but platform owner settings of the schema with a
value of their kind within the bounds and on the step of `[api] settings_schema_file`, whoever
wrote it; a setting the bot no longer has (`settings_schema.RETIRED`) is left out instead, there and
in a rollback or a pending change of the history. The journal is `<data_dir>/<[api] settings_history_file>`,
a `settings-history-v1` document.

- POST /settings/apply takes the validate body plus `base` (each owner file's `digest` from GET
  /settings/values: every owner the draft changes must be listed) and `biometric_confirmed`.
  The draft is checked as POST /settings/validate checks it (`400` with the refusals); then, per
  changed key:
  - a change that tightens protection (`applies` `at_once`) is written to its file now; a
    running bot adopts it for new entries at its next loop pass (below, "Protection tightened
    while running");
  - a change that loosens protection (`next_session`) needs `biometric_confirmed: true`
    (else `403 biometric_required`) and is journaled `pending` with `effective_after` (today's
    New York date): the bot writes it at its first start on a later date, before it loads its
    config, so a restart on the same day never takes it;
  - a setting whose own `applies` is `next_session` (`session.premarket_enabled`,
    `session.postmarket_enabled`) waits the same way in both directions: turning a window off is
    journaled `pending` too, but needs no Face ID. So a pending change does not by itself mean
    Face ID: `needs_face_id` of the draft says it;
  - a model or strategy setting (`when_flat`) is written only while the bot is shown flat:
    its status lists no position and no open reservation (a working entry reserves its planned
    loss), and it is fresh, or the bot is stopped with no process holding its lock. Otherwise
    `409 conflict` with the cause. It reaches the bot through a safe restart (stop-bot, then
    start-bot: normal startup and reconciliation); nothing is reloaded in a running bot. So a
    `when_flat` strategy setting is written while the bot is flat, but a bot that keeps running
    trades with its old values until it restarts;
  - a setting that needs retraining is refused (`409`): it applies only with a newly trained
    model.
  A change of a key that has a pending change replaces it (the old one becomes `superseded`),
  also when the new value is the file's present value.
- `biometric_confirmed` is the app's word that the owner passed Face ID (Touch ID on the Mac)
  for this change; the server cannot check it. The protection is the paired device token on
  the remote port plus this flag; the local port has no token, as for every other route.
  The loopback port is therefore trusted for loosening: there, `biometric_confirmed` is whatever
  the caller says.
- Writes are atomic and journaled first: under an exclusive lock (`<history file>.lock`; held by
  another writer: `409 conflict`, nothing changed) every listed owner file must still have its
  `base` digest (else `409`: read GET /settings/values again); each candidate file must load
  with the bot's own loaders (`config.loads` on the config's new text; a strategy file
  through its strategy's `create` and history check from a temp folder beside its folder),
  else `400` `<file> would not load: <the loader's cause>` with nothing written or journaled
  (also for the bot's start writing pending changes, which then stay pending); the version is
  recorded `writing`, each file is replaced in one rename (a strategy file with only the value of its
  key's line changed; an edit that would change anything else is refused),
  then the version is `done`. A writer that stopped in between is settled by the next one from
  the file digests: `done`, `not_written` (pending changes it settled become pending again) or
  `unknown` (a file holds neither digest).
- `settings-applied-v1`: `version` (as below) and `restart_needed`: a change other than a
  tightening of protection was written to a file while the bot may be running (its last status
  is not `stopped`, or a process holds its lock). The bot reads those settings at its start.
- Protection tightened while running (`src/tickr/runtime/liveprotection.py`): once per loop
  pass, before any strategy work, the bot reads its config with the owner's settings over it and compares its SHA-256 with
  the last one it examined. A new version is validated exactly as at startup, from the same
  bytes it digested (a file caught half-written is invalid, never a torn mix). It is adopted
  only when it differs from the last valid version it examined (at first: the config it started
  with) in live protection settings alone
  (the platform settings whose `applies` is `at_once` and that have a loosening direction) and
  every one of them that moved is stricter than the value in force; then all of them take
  effect together for new entries (journal `protection-adopted` with each key's `before` and
  `after`). Anything else (a looser value, an invalid or unreadable file, a change of any other
  key) is ignored for the rest of the run: journal `protection-change-ignored` with its `cause`
  (`loosens`, `invalid`, `unreadable`, `other_keys`) and alert `protection-change-ignored`;
  nothing of it is applied. A change of another key is reported once and keeps its started value
  until the next start (`restart_needed`); a later version that differs from it in live
  protection alone (the next tightening) is adopted. A tightening never touches what is
  already placed: an open trade keeps its broker stop and a working entry its order. GET /status
  `status.protection_in_force` lists every live protection setting with the value new entries are
  admitted under now and `adopted_at` (null: the value the bot started with). It comes from the
  run facts file, not status.json (see "Run facts").
- POST /settings/rollback `{"version": n, "base", "biometric_confirmed"}`: every key changed by
  a version after `n` is set back to its value at `n` (the last change at or before `n`, else the
  value before the first later change; `0` = before version 1), as a draft through the same
  rules, so a rollback that loosens needs Face ID and waits for the next session. `404` without
  version `n`, `409` for the latest version or one that never applied.
- `settings-history-v1`: `versions[]`, oldest first, each with `version` (1, 2, ...), `kind`
  (`apply`, `rollback`, `promote`: the bot's start wrote pending changes), `at`, `device`
  (`local`, `phone`, `simulator`, `bot`: decided by the listener and the paired token's Host,
  never by the request), `device_name` (the signed-in device's own name, for `phone`; null
  otherwise and for versions journaled before the field), `biometric_confirmed`, `rollback_to`,
  `state`, `files[]` (`owner`,
  `file`, `digest_before`, `digest_after`) and `changes[]` (`owner`, `key`, `before`, `after`,
  `applies`, `state`: `written`, `pending`, `promoted`, `superseded`; `effective_after`;
  `settled_by`: the version that promoted or superseded a pending change).
- The bot (`tickr.runtime run-bot`) writes due pending changes after taking its lock and
  loads its config again; on any refusal (another writer, a draft the schema now refuses, an
  unreadable file) it starts with the files as they are and logs why. Every change of a running
  bot's values, including a tightening, reaches it at its next start.

### GET /jobs (read-only)

When the bot's scheduled work last ran and runs next. Code: `src/tickr/api/jobs.py`. Sources,
none written by this request: the status file, the database opened read-only, `[runtime]`,
`[orders] reconcile_interval_seconds`, and the session calendar with `[session]` cutoffs. The bot
reads and writes nothing for it.

- `bot_state` and `status_stale`: as in GET /status (`bot_state` null without a valid status file).
  `bot_started_at`: when the status's run started (database `runs`), or null.
- `reconcile`: `interval_seconds`, `last_at` (the status's `freshness.last_broker_read_at`), and
  `next_at` = `last_at + interval_seconds` only while the bot runs (state `running`, status not
  stale); otherwise null.
- `backup`: the verified daily database backup, which the bot makes on its first loop pass of each
  New York date. `last_at` is the newest `backup` journal row. `last_failed_at` and
  `last_failed_error` (the error's type name, never its text) are set only when a `backup-failed`
  row is newer than that. `cause` says why `last_at` is null (no database yet, no backup yet).
- `launchd`: the preflight, bot and watchdog jobs as configured: `local_time` "HH:MM" in the Mac's
  own time zone and launchd `weekdays` (1 = Monday ... 5 = Friday). No next time is computed: the
  API does not guess the Mac's time zone rules, and the session calendar still decides each day.
- `session`: today's New York date with `regular_open`, `last_entry_at`, `flatten_at` (those of
  the day's last enabled trading window: the post-market's when it is on) and `regular_close`,
  the calendar's extended hours `premarket_open` and `extended_close`, and `first_entry_at` (the
  first entry of the day's first enabled window), or null with `session_cause` (a weekend, a
  closure, a half day with `half_days_enabled = false`, a calendar that does not cover today).
  The pre-market is traded when `first_entry_at` is before `regular_open`, the post-market when
  `flatten_at` is after `regular_close`. `premarket_open` and
  `extended_close` were added after version 1 shipped: a reader takes a session without them as
  having unknown extended hours; the bot always writes them. `first_entry_at` came later still: a
  session without it does not say whether the pre-market is traded.
- `next_session`: the next regular session that opens after `served_at`, from the same session
  calendar: `{day, regular_open, regular_close, kind}`, `kind` `regular` or `half_day` (the
  calendar's early close; listed whatever `half_days_enabled` says, since it is shown, not
  traded). Display only, for the apps' "Opens in" overnight and over weekends and holidays. Null
  with `next_session_cause` (and `next_session_cause_codes`) when the calendar cannot answer: a
  day not covered by any calendar file, an invalid file, or no session within `[api]
  next_session_search_days` days (`no_next_session`). Added after version 1 shipped (with its
  cause fields): a reader takes a document without it as null.
- `day_boundary`: the next edge of the bot's trading day after `served_at`, `{kind, at}`:
  `closes` with the end of the day `served_at` is in, else `opens` with the start of the next
  day the bot trades (a half day only with `half_days_enabled`). The day is the enabled windows
  of `[session]`: the pre-market open to the extended close with both extended sessions on, the
  regular session alone with both off. Display only, for the apps' headline countdown: the apps
  count to `at` and show `kind`, deciding nothing by the clock. Null with `day_boundary_cause`
  (and `day_boundary_cause_codes`) when the calendar cannot answer, as for `next_session`.
  Added after version 1 shipped (with its cause fields): a reader takes a document without it
  as null.
- `nightly_fetch`: the nightly backtest-data refresh's last outcome, from its `nightly.json`
  (docs/backtest.md, "Nightly"): `finished_at`, `last_day` (where the Lab's data now ends),
  `new_sessions` added (0 = already up to date) and `cause` when it was refused or stopped.
  A cause can come with finished steps, which are kept: `last_day` and `new_sessions` then say how
  far the data got, and are null and 0 when the data stays as it was. All null with `cause` when
  it never ran or the file is unreadable.
  `launchd` lists it as `nightly-fetch`.

### GET /system (read-only)

The apps' System card. Code: `src/tickr/api/system.py`. Nothing is written for it and the bot
reads nothing for it.

- `bot_state`, `status_stale`: as in GET /jobs.
- `broker_link`: the bot's last successful broker read (`status.freshness.last_broker_read_at`)
  and the quote stream's health (`stream`). `state` compares the read's age at `served_at` with
  `warn_seconds` ([api] broker_read_warn_seconds) and `max_age_seconds` ([orders]
  broker_read_max_age_seconds, past which the bot blocks new entries): `fresh`, `aging`,
  `stale`; `unknown` with `cause` when there is no status file or no read in it. While the bot
  is not running an old read is expected: clients judge `state` together with `bot_state`.
- `morning_check`: the latest preflight from its record file (`[runtime]
  preflight_result_file` under `data_dir`), written by both launchd jobs that run one: `job`
  `preflight` (the morning job, `[runtime] preflight_start_local`) or `bot-start` (the bot job's
  own, just before it starts the bot). `day` is the New York date it ran on, so a client tells
  today's result from an older one. `outcome` `ready`, `failed`, `config-invalid` or
  `no-session` (not a failure); `blocks_start`: the bot does not start on it (a refused
  strategy alone does not block); `cause` the first failed check's cause code
  (`runtime/preflight.py` PreflightCause, e.g. `token-unusable`). `checks[].name` is a check
  code: `config`, `code-version`, `disk`, `calendar`, `credentials`, `alert-channel`,
  `alert-telegram`, `token-dir`, `stop-marker`, `database`, `strategy`, `token`; `cause` is a
  failed check's cause code, null when it passed (the checks' own words stay in the job's log:
  they hold paths and the config digest). Null with
  `morning_check_cause` when no record exists yet or it cannot be read. A preflight whose config
  does not load, or whose data folder is missing, writes no record (it does not know where, and
  never creates the data folder): the previous record stays, with its older `day`.
- `training`: the model training job's progress file (`[api] training_progress_file`, under
  `data_dir` or an absolute or `~/` path outside the release), `training-progress-v1`, which the job writes atomically whenever it moves on:
  `{"schema_version": 1, "job": "<its own name>", "state": "running" | "done" | "failed",
  "done": <steps done>, "total": <steps>, "started_at": <ISO time with offset>, "updated_at":
  <ISO time with offset>, "cause": <text when failed, else null>}`, `done` at most `total`.
  `job` is shown as written. Null with `training_cause` when no job writes it, or it is out of
  shape (refused, never guessed).
- `host`: always null, with `host_cause` `no_host_services`: the keys stay because apps of this
  version require them.
- `model` (added after version 1 shipped; null from an older API): the trained model.
  `enabled` is `[model] enabled` and `bundle` `[model] bundle` (null when none is chosen), as
  the API loaded them. `state`: `off` while `enabled` is false (nothing is loaded, the strategy
  decides). `not_loaded` (enabled, no bundle loaded yet) and `refused` (the load was refused,
  `cause` the loader's ModelRefused code, e.g. `bundle_file_sha256`) are reserved for when the
  bot records its loads; until then an enabled model is `state` null with `cause`
  `model_load_not_recorded`, because the API process never loads a bundle itself. Config load
  refuses `enabled = true` while a bundle or the measured wait is empty or `live_marker_quote` is false. The model's live data feed is not
  part of this block: a feed that is down is the fence `market_feed_down`, a model
  without scores is `entry_block.cause` `model_no_scores` in the status.

No part of this document is per user: a later bot or account identity is one more key.

### GET /readiness (read-only)

The readiness view of Settings › Environment (Mac) and Settings › Safety (iOS). Code:
`src/tickr/api/readiness.py`. It only informs: the single barrier stays `trading_gate()` in
`src/tickr/config.py` (rule 5), which this view calls and never changes. The API never writes
the config or the authorization file, and has no route that enables an environment: the owner
edits `[environments.<name>] trading_enabled` and writes the authorization file on the server with
`tickr authorize-environment` (`docs/deploy-server.md`).
Which environments the checklist is about comes from the config alone (those with
`requires_owner_authorization`); the code never names an environment. (The plan in
`docs/api-planned.md` called it `GET /production`; no source file may contain an environment's
name, `tests/test_config.py`.)

- `environment`: the environment the API process loaded; `config_digest`: the value
  an authorization record's `config_digest` must equal: a hash of every value of the loaded config
  that no app can change (`config.config_digests`), not a secret. A setting changed from an app
  leaves the record valid; a release that changes another value voids it. A config edited after the API started shows in GET
  /config `changed_since_start`; restart the API to see its digest here.
- `gate`: `trading_gate()` of the loaded environment for a bot started now (the committed broker key
  stands for the one it would run; GET /broker says what the running bot uses),
  `{open, cause, code, params}` as `status.trading_gate` (codes under "Reason codes").
- `environments[]`, in config order: `name`, `loaded`, `trading_enabled`,
  `requires_owner_authorization`; `keys_present`: the app key, app secret and account
  variables are all set. The API process holds none of them, so it is what today's preflight
  (New York date; it runs with the credentials) wrote in its record: true all, false not all,
  null when none has recorded it today. An API process that does hold some answers for itself. Names only:
  values are never read, recorded or served (rule 4). `gate`: `trading_gate()` itself run on a copy of
  the loaded config whose `[run] environment` names this section, so it says exactly what the
  gate would say if this environment were loaded. `authorization`: null when the section
  requires none; otherwise `file` (relative to the repo root, `""` when none is set),
  `present`, and what the file says: `environment`, `approved_on` (as written),
  `digest_matches` (its `config_digest` equals `config_digest`), each null when absent or the
  file cannot be read. `valid`, `cause`, `code`, `params` are the gate's own authorization
  check (the `authorization_*` gate codes), also while trading is disabled. Its `statement` is
  never served.
- `checklist[]`: `{code, environment, state, value, cause}` in this order; `state` `pass`,
  `fail` or `unknown` (not proven either way, `cause` says why); `value` what was measured,
  as text, or null; `cause` English detail, null on `pass` (clients translate by `code` and
  `state`). First the evidence of the loaded environment, where the bot runs now:
  - `clean_days`: clean days (GET /days verdict `clean`) against `[api] readiness_clean_days`,
    `value` "N / M"; `unknown` when history cannot be read.
  - `preflight`: the latest preflight record (as GET /system `morning_check`): `pass` when it
    ran today (New York) and was `ready`, `fail` when it ran today and failed, `unknown` when
    it ran on another day (`value` its date), had no session, or none is recorded.
  - `unattended_safeguard`: the watchdog's latest session-day start by its journal, on every
    host: `pass` when it started today and its run marker (`[runtime] watchdog_running_file`) is
    there, `fail` when it never started or was stopped today, `unknown` when the latest start is
    of an earlier day (`value` its date).
  Then, for each environment that requires owner authorization:
  - `keys`: `keys_present` (`fail` when false; `unknown` when null, `value` the date of an
    earlier day's record).
  - `trading_enabled`: its `[environments.<name>] trading_enabled`.
  - `authorization`: its `authorization.valid`, with the gate's cause.

No part of this document is per user: a later bot or account identity is one more key.

### Notification settings: GET /alerts and PUT /alerts/routing

Which alert kinds go to which channel (backlog T14). Code: `src/tickr/api/alerts.py` and
`src/tickr/runtime/alert_routing.py`. Alerts go through the channel interface of
`runtime/alerts.py` (`Channels`); the routing only tells it which channels to skip for a kind.

- `channels`: `telegram`, `push` (the apps' APNs push). `configured` comes from the latest
  preflight record's checks (`alert-channel` and `alert-telegram` for `telegram`; `alert-push`
  for `push`); `cause` `no-preflight`, `preflight-unreadable` or `check-failed` when false,
  `not-configured` for `telegram` and `push` while their variables are not set (their check is
  then absent). `not-built` is no longer sent. The `mac` and `imessage` channels were removed.
  The alerts feed file (`[alerts] feed_file`) is not a routable channel: it gets every alert.
- `kinds`: every `AlertKind` value in code order, each with `group` (`critical`, `trading`,
  `day`, `lab`), `locked` and `channels` `{telegram, push}` (true: it goes there).
  `locked` kinds need the owner now and are on everywhere whatever the file says: every kind an
  alert-at-once fence raises (`runtime/watch.py` `ALERT_AT_ONCE`, which includes the operator
  fences), plus unprotected position, unknown order status and order conflicts, foreign
  exposure, failing broker reads, a lost stream with a position, not flat after the flatten,
  every bot-down, crash, start and stop failure, preflight failed, the token waiting for
  confirmation, every `watchdog-*` kind, `api-credentials-unexpected`,
  `remote-auth-blocked`, `risk-command-used`, `protection-change-ignored` and
  `strategy-not-loaded`.
- `routing_cause`: null, or why the routing file cannot be used (then every kind goes to every
  channel and writes are refused until the owner deletes the file).

The routing file is `<data_dir>/<[alerts] routing_file>`, an owner preference about where to be
told, never a trading setting: `{"schema_version": 1, "off": {"<kind>": ["<channel>", ...]}}`,
holding only the cells turned off, written atomically by PUT /alerts/routing (the API is its
only writer). Every process that alerts (bot, watchdog, the supervisor's alerts) reads it on
each alert, so a change applies at the next alert. A missing file means every kind on every
channel; a file out of shape (an unknown or locked kind, an unknown channel, another
`schema_version`) is not used at all, never partly. An alert skipped on a channel is journaled
with `routed_off` naming the channels skipped; when every channel this process has is skipped,
its `delivery` is `routed-off` (not shown, so not a repeat either). On the remote port PUT
needs the paired token like every other request.

### Push tokens: POST and DELETE /push-token

Each app registers its APNs device token so the bot can push alerts to it. Code:
`src/tickr/runtime/push_tokens.py` (the store) and `runtime/alerts.py` `ApnsNotifier` (the
sender).

- Which device: on the remote port, the name of the paired or signed-in device the bearer
  token belongs to (the name in the device registry, or `simulator`); on the local port, the
  Mac's own app (`local`). The name stays while a signed-in device's tokens rotate at
  `POST /session/refresh`, so a registration survives a refresh and DELETE still finds it. One
  token per device and `kind`; registering again replaces only that kind's token, and the same
  token of that kind stored under another device (the app signed in under a new name) is
  dropped.
- Signing a device out drops all its push tokens: `DELETE /session`, a refresh refused for a
  reused refresh token or an expired sign-in, `python -m tickr.api revoke --name <device>` and
  `unpair-simulator`. So does a new sign-in or pairing under the name. If the store cannot be
  read then, the device is signed out (or signed in) all the same and the `device-session` alert
  (or the command) says the tokens were kept.
- A signed-in device's registration carries `expires_at`: when the device is signed out unless
  it refreshes, its live refresh token's end (`POST /session/refresh` refuses from then on; it
  never passes the sign-in's own end). Each successful refresh moves it to the new refresh
  token's end; if the store cannot be read then, the refresh still succeeds and the token merely
  expires early (the app registers again). A paired device's, the Simulator's and the Mac app's
  registrations carry none. From that time on no sender (alerts or Live Activity, both through
  `ApnsClient.devices`) pushes to it, and it is dropped, so a device that stopped refreshing
  stops receiving pushes without calling the API. The sender that drops a device's tokens writes
  one `device-session` line for it to the alerts feed ("device '<name>' signed out: it stopped
  refreshing…"), which the watchdog relays to Telegram.
- `kind` (Apple's token types): `alert`, the device token alerts are pushed to (the default);
  `activity_start`, a Live Activity push-to-start token; `activity_update`, one Live Activity's
  update token. The activity kinds are pushed to by the Live Activity publisher (below).
- Body of POST, exactly: `token` (the device token in hex), `environment` (the build's
  `aps-environment`: `development` for Xcode and debug builds, `production` for TestFlight and
  the App Store; the keys of `[alerts] apns_hosts`), `bundle_id` (one of `[alerts] apns_topics`:
  any other is refused, the sender never signs for it either), `platform` (`ios`, `macos`).
- `push-token-v1`: `{registered, kind, environment, bundle_id, platform, registered_at}`;
  after DELETE `registered` is false and all but `kind` null. The device token is never echoed or logged;
  the bot's journal names a device by the first 8 hex digits of the token's SHA-256.
- The store is `<data_dir>/<[alerts] push_tokens_file>`, mode 0600, written atomically (file
  and directory entry synced), `schema_version` 4 (keyed by device name, each token with its
  `expires_at` or null and its `family`: the sign-in that registered it, null for a paired
  device). A schema-3 file (no `family`) is read with every family null and written back as 4.
  Cleanup after a revoke keeps a token only while its name is held by the same sign-in (an
  unbound token only while a device without a sign-in holds the name), so a name a new sign-in
  reuses never keeps pushing to the earlier holder; an app whose token was dropped registers
  again at its next launch. The sender reads the device list (`[api] remote_devices_file`) at
  every push, with the revocation floors (`[api] remote_revocation_file`: a sign-in they end is
  no holder even before the list drops it), and leaves out any token whose name is not held by
  the sign-in that registered it,
  so a sign-in whose cleanup is still pending is never pushed to; each token left out is named
  by its short hash on stderr. At start the API binds every token stored before tokens carried
  their sign-in to the sign-in holding its name then, so no signed-in recipient is lost. Registration and removal run
  under the pairing locks and answer `401` when the caller no longer holds its name (the list
  has another token under it, or the floors end its sign-in);
  a refresh extends only its own sign-in's tokens. A release older than schema 4 refuses this file (`503`, no pushes):
  after such a rollback delete it and the apps register again. A
  schema-1 file (keyed by bearer-token digest, which changes at every refresh) or schema-2 file
  (no sign-in end) is refused with `503`, never completed by guessing: delete it and each app
  registers again at its next launch.
- Sending: once `[alerts] apns_*_variable` are set (preflight `alert-push`), every alert routed
  to `push` goes once to each device's `alert` token, never retried, to the host of its environment,
  with `aps.alert {title, body}`, sound `default`, `thread-id` and a top-level `kind` set to the
  alert kind, and `interruption-level` `time-sensitive` for locked kinds. A `410` or
  `BadDeviceToken` answer removes that device's token; the journal says so.

### App builds: GET /app-support and the Tickr-App header

Every request of the apps carries `Tickr-App: <platform> <marketing version> (<build>)`, for
example `ios 1.2 (45)`; the platform is `ios` (iPhone and iPad) or `macos`, the build is the
app's `CFBundleVersion`. `[api] app_min_build_ios` and `app_min_build_macos` name the oldest
build each platform may use; `0` is no minimum.

- `GET /app-support` answers `app-support-v1` `{"min_build_ios", "min_build_macos",
  "api_version"}` on both ports, on the remote port without a token (Host and Origin are still
  checked). It writes nothing. The app compares its own build with its platform's minimum: before
  sign-in, at launch and for "Check again". A failed request decides nothing.
- On the remote port, after authentication (paired, signed-in and Simulator tokens alike) and
  before anything is read or recorded, a request is refused `409 app_update_required` when its
  build is below its platform's minimum, or when it has no `Tickr-App` header while any minimum is
  above 0. A malformed header or an unknown platform is `400 bad_request`. A refused command is
  never queued.
- A too-old build may still `GET /app-support`, `DELETE /session` (sign out) and `POST` or
  `DELETE /push-token`, so it keeps its push alerts and can sign out.
- `POST /pair`, `POST /session` and `POST /session/refresh` carry their credential in the body
  and answer before the build check, so a too-old build can still sign in and renew its tokens
  (and the bot records that device). Every other request it then makes is refused, so this grants
  nothing.
- The local port (the bot's own host: the status page, the demo recorder, a development app on
  `127.0.0.1`) is not checked.
- The header is self-reported: it never grants access, it only stops an outdated app.
- Raise a minimum only after the build that meets it can be installed (TestFlight or the App
  Store), and only after every client of the remote port sends the header: the released apps,
  Simulator and UI-test runs, and any other remote reader. Without it they get `409` too. To undo a mistake, lower it
  and restart the API.

### Live Activity (pushed, and its last content served)

The iPhone Live Activity of a trading day. Code: `src/tickr/runtime/live_activity.py`. Its
content-state types are `LiveActivityContentV1` in the contract. `GET /live-activity` serves what
the watchdog last pushed (`live-activity-v1`, read from `[live_activity] state_file`): the app
starts the same card at once when it opens with none on the phone, and the watchdog's pushes then
update it through the new activity's token, or through `channels` (added after version 1
shipped): the broadcast channel the live card listens on, by APNs environment, which a card the
app starts itself listens on too; empty when none is live or the card listens on none. While `enabled` is off it serves none, without
reading the file, since no publisher runs to update or end it. On
(`[live_activity] enabled = true`); config load refuses `enabled = true` while the
`[alerts] apns_*_variable` name no variable or `app_bundle_id` is not one of `apns_topics`.

- Where it runs: a daemon thread of the watchdog process, which already runs all day apart
  from the bot, already holds the APNs variables, and already reads the status file. Every
  `[api] poll_seconds` it reads `status-v1`, the quotes file (each position's live bid) and
  `account-v1` (the broker's last price and unrealized P&L, for a position with no live bid),
  and compares them with what it last pushed. The bot's process never loads it.
- Topic `<app_bundle_id>.push-type.liveactivity` (`bot.tickr.ios`), header
  `apns-push-type: liveactivity`, priority `10` for the start, a change of state (open, paused, alarm), an alarm and the end, `5` for the rest (prices, rows, stop confirmations, the keep-alive). Start
  goes to the `activity_start` tokens, update and end to the `activity_update` tokens, of that
  bundle id only. One attempt per device, never retried; `410` or `BadDeviceToken` drops the
  token, and every `end` (flat outside the bot's day, a clean stop, a renewal) drops the `activity_update` tokens it was sent to, whether or not APNs accepted it, so no later update reaches the ended card; updates and keep-alives then wait until the new activity's token is registered. An update no device took (no `activity_update` token yet, as right after an end or a push-to-start before the app registers the new activity's token, or each token answered `410` or `BadDeviceToken` and was dropped) is not marked sent: the next look sends the change once a token is registered. Any other failure (an outage, `429`, a bad key) keeps it marked sent, never pushed again. Each push is one `live-activity` line in the watchdog journal.
- Broadcast channel (`[live_activity] channels`, iOS 18 and later; the app's bundle id needs the
  Broadcast capability): at each new card's start the watchdog makes one channel per APNs
  environment of the start tokens (`POST /1/apps/<bundle>/channels` on `[alerts]
  apns_channel_hosts`, storage policy 0) and the start names it (`aps.input-push-channel`).
  Every later push of that card (update, keep-alive, silent alarm, end) goes once to each channel
  (`POST /4/broadcasts/apps/<bundle>` on `apns_hosts`, headers `apns-channel-id` and
  `apns-expiration: 0`), as well as to any `activity_update` token, so a card started by push
  needs no update token from the app. A start again of the live card keeps its channel; an
  ended card's channel is deleted (`DELETE`, 404 counts as gone) at the first start
  `channel_delete_after_seconds` after its end. A channel APNs does not make leaves that start
  on the update-token way, its cause on the start's journal line; a channel is named in the
  journal by `short_hash` only.
- Payload: `aps {timestamp, event, content-state}`; on `start` also `attributes-type`
  (`[live_activity] attributes_type`), `attributes` `{}` and `alert`
  `{"title": {"loc-key": start_alert_title}, "body": {"loc-key": start_alert_body}}` (iOS starts an
  activity by push only with an alert that has both; the keys are the English texts, which the
  apps' String Catalogs translate, and hold no `%`); on `start`
  and `update` also `stale-date` = now + `stale_after_seconds` while `keepalive_seconds` is above
  0 (iOS marks the activity stale at that time unless another push came; the app then shows the
  last content in grey, "No update since", since Apple delays and coalesces priority `5` pushes
  of a healthy bot too; a server that is down gets the red silent alarm from the off-server
  alarm, docs/deploy-server.md); on `end` also `dismissal-date` =
  now + `end_linger_seconds` (0: the card leaves at once).
- Keep-alive: with `keepalive_seconds` above 0, an activity with no push for that long gets the
  last pushed content again as an `update` at priority `5`: nothing on screen changes, only the
  stale date moves on. A keep-alive is journaled only when its outcome changes. Its pushes, one
  per channel and one per update token, are counted per UTC hour by APNs's answer (taken, `429`,
  any other answer or none), channels and tokens apart, as one `live-activity-keepalives` line:
  `hour`, `channel_taken`, `channel_throttled`, `channel_other`, `device_taken`,
  `device_throttled`, `device_other`. A failure before any push (no token, an unreadable token
  store) is not counted. The line is written by the first keep-alive of a later hour or by an
  end; an hour in which only price refreshes or events went out has no line, and a stop or
  restart of the watchdog (a deploy too) loses the hour being counted.
- Events: `start` when no activity is live and a position is open, or, with `all_day` on, the
  bot runs within its day (from the session calendar's pre-market open to its extended close on
  a trading day; a half day only with `[session] half_days_enabled`; never a day the calendar
  cannot name), flat too; `update` when
  the state, the day's result, the positions, a stop price or a stop's confirmation changes,
  and, with `pnl_refresh_seconds` above 0, at most that often for prices alone; `end` when flat
  outside the bot's day (with `all_day` off: when flat), and when a flat bot stopped cleanly
  (its last status `stopped`: a stop-bot or a deploy, never the silent alarm). iOS ends an activity 8 hours after its
  start, so with `renew_after_seconds` above 0 an activity that has stood that long gets an
  `end` (when no other push is due and the bot is not answering again), and the next look
  starts a fresh one. A start with no `activity_start`
  token of the app is not sent: the activity stays not live, the journal names the cause once
  (again only when it changes, or after a start was sent), and the next look tries again. While an activity is live, a push-to-start token known to it, registered again after its
  start and after every `activity_update` token (the app sends it again at a launch with no
  activity showing: it was swiped away), gets one `start` at priority `10` once it has stood
  `[live_activity] restart_after_seconds`, again after each such registration; only that token
  is sent to. Known are the tokens its starts went to and every push-to-start token seen
  registered after a start, each by the registration it is known by; only a later registration
  of it counts. The first registration seen of a token not known yet (the new one iOS gives
  after a start, which a card on a broadcast channel cannot follow with an `activity_update`
  token) starts nothing, whatever follows it, and makes it known. The state file keeps the known
  tokens as `short_hash` -> unix seconds of that registration (`start_tokens`), so a restarted
  watchdog starts nothing on a registration already known; a state file without the key knows
  none. It waits while an end or update is due (also the one that clears `bot_answering`), and
  while the tokens or the device list cannot be read; it goes out once they can. A missing or stale status file pushes
  nothing, until the bot is silent: no fresh status for more than `[runtime]
  watchdog_status_stale_seconds` (the watchdog's own measure of a bot that is down) while an
  activity is live. Then one `update` at priority `10` sets `state` `alarm`, `reason_code`
  `bot_silent` and `alarm_symbol` null, and keeps the positions and the day as last pushed (they
  stay under broker stops); it is sent once per silence and never ends the activity, and the
  same alarm again at priority `10` after each regular open or close (the session calendar) while
  the silence lasts, since the silent card's footnote depends on the time and iOS draws a Live
  Activity again only when a push arrives. With no
  `activity_update` token at that moment nothing is marked and the next look tries again. A
  state file without `status_at` (and no status read since the watchdog started) counts the
  silence from the last push; the alarm then has `status_at` null. The first
  fresh status after it is one `update` at priority `10`: with the bot calm, `state` `open` and
  `reason_code` `bot_answering`; an alarm or a pause of the bot's own, or flat (an `end`), wins.
  The normal content follows at the next change, or once the bot has answered for
  `watchdog_status_stale_seconds` again. The last push is kept in `[live_activity] state_file`,
  written before the push.
- content-state (agreed with the app, mockup v138; `contract.LiveActivityContentV1` is the one place it lives):
  `state` (`open`, `paused` = an entry block with `attention`, `alarm` = a position's stop not
  verified while the bot alerts `unprotected-position`, `flat`); `day_pnl_cents` (the day's
  result as the apps show it: today's closed trades, `result_today_net_usd` or gross while
  fees are unknown, plus every open position's `unrealized_cents`; the closed trades alone
  while an open position has none; a closed trade is an event, the open share moves with the
  price refresh only);
  `positions` `[{symbol, last, stop, target, unrealized_cents, stop_verified, stop_watched}]` with prices as decimal
  strings, `stop_verified` true only while the broker shows that stop working, `stop_watched`
  true while the bot itself watches that stop (status stop state `watched`; added after
  version 1 shipped, false in an older state file), `last` the live bid and `unrealized_cents` (bid - entry) x quantity as the apps
  value a position (a bid the apps would show as live: `[api] live_quote_max_age_seconds`),
  else both from the broker's account read (null while it lacks them or is stale), `stop` null without a stop, `target` always null until the bot has a
  profit target (backlog T13); `stops_confirmed_at` (unix seconds of the last broker read with
  every stop verified; null before the first); `reason_code` (paused: `entry_block.cause`;
  alarm: the unprotected fence's reason code, or `bot_silent`; open: `bot_answering` on the first
  update after a silence; `contract/codes.json` `live_activity_reasons` lists the activity's own
  codes); `alarm_symbol` (alarm: the first position whose stop is not verified); `status_at`
  (unix seconds the bot wrote the last status read fresh: "Bot silent since", "Last update");
  `silent_stops` (the `bot_silent` alarm only, else null): `broker` when every position's stop
  is verified at the broker, none is watched by the bot, and the regular session is open (a
  broker stop acts only then), else `none`; decided by the watchdog when it pushes the alarm,
  and again when the regular session opens or closes, so the app shows it as sent. Added after
  version 1 shipped. An app older than `status_at` ignores the key; one that does not know `bot_silent` shows the
  alarm with "Other reason".
  `pushed_at` (unix seconds this content was pushed: a start, an update or a keep-alive) and
  `refresh_at` (when the next push is due at the latest: `pushed_at` plus `[live_activity]
  keepalive_seconds`; the keep-alive is sent up to one `[api] poll_seconds` before it, never
  after, delivery time aside), so the card counts "Refresh m:ss" down to the next push and starts over
  on each one; `refresh_at` is null when no push is due (keep-alives off, the silent alarm, the
  end), both are null in the off-server alarm and in a state file written before them. Routine
  pushes (a price refresh, at least `pnl_refresh_seconds` after the last push, and the
  keep-alive) go at `[live_activity] routine_priority`. Added after version 1 shipped.

### GET /journal (read-only)

The Overview's journal card and its "line #N". Code: `src/tickr/api/journal.py`. Reads the
database opened read-only; the bot reads and writes nothing for it. `rows`: the latest
`[api] journal_rows` journal rows, oldest first, each with `seq` (the journal's own row number,
one more per row, never reused), `at`, `kind` (the bot's event name, such as `order-intent`,
`trade-opened`, `stop-from-fill`, `reconcile-checked`: clients map kinds to their own tags and
words) and `symbol` (when the row's body names one). The body itself is not served.
`last_seq` is the newest row's number; it and the rows are empty with `cause` when there is no
database yet, it cannot be read, or the journal has no rows yet.

### GET /events?date= (read-only)

The apps' journal: what the bot did on one New York date (`date`, YYYY-MM-DD; today without
it), oldest first, as events a person reads. Code: `src/tickr/api/journal.py` (`day_events`).
Reads the database opened read-only and takes each order's symbol and leg from its `orders` and
`trades` rows. Each event has `seq` (its journal row), `at`, `kind` (`DayEventKind`: bot
started or stopped, entry sent, filled, order refused, stop placed or moved, exit requested,
trade closed, fence set or cleared, command done or refused) and the fields that kind fills
(`symbol`, `leg`, `quantity`, `price`, `stop_price`, `subject`, `cause`; the rest null). A
fill is listed once, when the order filled in full. A stop moved is a confirmed replace of the
broker's stop, or a raise of the stop the bot watches itself outside the regular session: of
those, one per trade and minute, the minute's last. The `unprotected` fence every entry fill
sets until its stop is verified is not listed (the stop placed is). `events` is empty with
`cause` when there is no database yet or it cannot be read.

### GET /advisor (read-only, nothing applied)

The Lab's advisor card and the Overview tag. Code: `src/tickr/api/advisor.py`; the files it
reads are defined in `src/tickr/advisor_files.py` (see `docs/advisor.md`). One entry per run
folder under `[advisor] proposals_dir`, newest first, the newest `[api] advisor_runs` of them:
`status` (`proposed`, `idea`, `no_change`, `refused`), `mode` (`live` or `backtest`), `base` and
`proposed` versions, the advisor's own texts (`summary`, `changes` with `now` and `proposed`
values as text, `expected_effect`, `risks`, `no_change_reason`, `cause`, `idea`), the hold-out
rule (`tuned_on`, `judge_on`), every `judges` result of `python -m tickr.advisor.judge`
(`verdict` and `base_verdict`: `edge`, `negative_edge`, `no_evidence`, `too_few`; `holdout`,
`base_holdout` and `fitting` SIMULATED numbers, where only the hold-out rows are evidence) and
the owner's `decision` (null = awaiting review). `awaiting_review` counts every run (not only the
listed ones) with status `proposed` or `idea` and no decision. A folder that cannot be read
exactly (no `run.json`: a run from before this file, or a malformed file) is listed under
`unreadable` with its cause (one malformed judge or decision file refuses its whole run).
`cause` is set when the folder does not exist yet or cannot be listed. POST /advisor/decision
writes the owner's verdict into the run folder as `decision.json`; a later verdict replaces it.
A decision is a note only: nothing copies, loads or deploys a strategy from it.
### History simulation: /simulation (simulated, never the bot)

What a set of rules would have bought and sold on past days of the whole market
(`docs/simulation.md`). Code: `src/tickr/api/simulation.py`. Nothing here changes the bot's settings.

| Method | Route | Answer |
|---|---|---|
| GET | `/simulation` | `simulation-v1`: the days there are, every rule with its limits, the built-in and saved sets, `available_at` |
| POST | `/simulation/run` | Body `{"rules": [{"group", "rule", "value"}, ...], "from", "to"}`. `202` `simulation-run-v1`; its `key` names these rules in the other routes |
| GET | `/simulation/run?key=&from=&to=` | `simulation-run-v1`: totals, days, exits and the curve of the days calculated so far |
| DELETE | `/simulation/run?key=&from=&to=` | Ends that calculation; its finished days stay |
| GET | `/simulation/trades?key=&from=&to=[&order=time\|best\|worst][&limit=]` | `simulation-trades-v1`, at most `[runs] trades_per_answer` |
| GET | `/simulation/day?day=[&key=]` | `simulation-day-v1`: the stocks of a day, biggest rise first, with what the rules did |
| GET | `/simulation/stock?day=&symbol=[&key=]` | `simulation-stock-v1`: bars, lines, trades, the rules on the minute of the signal, and when each rule held |
| POST | `/simulation/sets` | Body `{"title", "about", "from_ai", "rules"}`, and `"id"` with `"saved_at"` to replace a set; `200` `simulation-v1` |
| DELETE | `/simulation/sets?id=` | `200` `simulation-v1` without it |

- A rule's `value` is text in the unit of its limit: plain digits, `HH:MM` New York, or `true` for a
  flag. A rule that is off is left out. A value outside its limits is `400`, never adjusted.
- Days without a result are calculated by one child process under `nice`; a request with other rules
  ends the one before it. `state` is `running` until `days_done` reaches `days_total`; read the run
  again to follow it.
- While `[runs] simulation_outside_session_only` holds, a calculation is refused during the bot's
  trading day (`409`, the cause names the time); kept results are shown at any time.
- `409` also when a set with that title exists, when the set was changed since `saved_at`, or when
  the settings files of the simulation cannot be used; `404` for a day, stock, set or `key` that is
  not there. Kept results are a cache: a `key` can be gone, and the same rules sent again bring it
  back.

### GET and POST /lab/replay (simulated, never the bot)

The Lab's "replay the last days", "compare with another version" and "replay one day": a strategy
version (a folder under `strategies/`, the active one unless asked; its module from
`[observers] strategy_modules`) replayed by the backtest (`docs/backtest.md`) over the last
`[api] lab_replay_sessions` sessions of the data already fetched into `[api] lab_replay_data_dir`,
ending at its last pool day, or over one pool day; optionally a second version over the same
window. It never fetches: `summary.last_day` is where the data ends, and the app shows it. Code:
`src/tickr/api/lab_replay.py`.

POST body: `{}`, or any of `version` (folder to replay, default the active one), `compare` (a
second folder, replayed after the first) and `day` (`YYYY-MM-DD`, one of `days`: replay that
session only). It starts `python -m tickr.backtest lab --last-sessions N` (`--last-sessions 1
--end-day D` for one day) as a child process of the API under `nice -n [api] lab_replay_niceness`,
writing into `[api] lab_replay_results_dir`; a comparison starts the second child when the first
ends, never both at once. The bot reads nothing of it. One run at a time, shared by both
listeners; each start deletes the previous run. It is refused (`409 conflict`, one cause) while a
run is going, during the bot's trading day (pre-market open to extended close) when
`[api] lab_replay_outside_session_only = true` (the cause names the extended close it waits for:
"refused during the bot's trading day until <time> (...)"), without fetched data (`pool.csv`), for a day that
is not in it, for a folder that is missing, unreadable or has no module, when `compare` names the
first version again, or when the API was started without its config file path (the demo). Any
other key or a non-string value is `400 bad_request`.

- `state`: `idle` (no run yet), `running`, `done` (with `summary`) or `failed` (with `cause`:
  the backtest's own refusal line, `backtest refused: ...`, paths relative to the repo).
- `available_at`: while `[api] lab_replay_outside_session_only` refuses a start because the
  bot's trading day is on, the extended close (when a start is allowed again); null when the
  session rule allows a start now or the calendar cannot say (a start then refuses with the
  calendar's cause). The apps rest the start button with this time instead of finding out by a
  refused POST. Added after version 1 shipped: a reader takes a document without it as null.
- `strategy`, `version`, `folder`: the first version replayed; `sessions`: the number asked for
  (1 for one day); `day`: the one day replayed, null for the last sessions.
- `compare`: null, or the second version (`folder`, `strategy`, `version`, its own `state`,
  `cause` and `summary`). It is `running` while the first one runs, and `failed` with a cause if
  the API stopped before it started. The run's `state` is `running` until both ended (the first
  version's `summary` and `cause` stay null until then); otherwise it is the first version's.
  An unreadable `current.json` reads as `failed` with that cause, and the next start replaces it.
- `versions`: every folder under `strategies/` a run may name, the active one first, then the
  observers, then the others: `folder`, `strategy` and `version` as its strategy.toml says (null
  when unreadable), `role` (`active`, `observer`, `candidate`) and `cause` (null when it can be
  replayed). `days`: the latest `[api] lab_replay_sessions` session dates of the fetched pool,
  newest first (empty without data): the days "replay one day" offers.
- `folder`, `day`, `compare`, `versions` and `days` were added after version 1 shipped: a reader
  takes a document without them as null or empty.
- `summary`: the window (`first_day` ... `last_day`, `sessions_without_replayed_days`: no gainer
  or incomplete data that day), every signal (`trades`, `win_rate_percent`, `mean_r`, `total_r`,
  `profit_factor`, the day-resampled `mean_r_interval_low`/`high` at `confidence_percent`, null
  when too few days, `max_drawdown_r`) and what the bot's risk limits would have taken
  (`bot_trades`, `bot_total_usd`, `bot_max_drawdown_usd`). Twenty sessions are few: the interval
  is wide by construction.

### GET /trades/whatif (another version on one trade, simulated)

The Trades screen's "Another strategy…": strategy folder `version` (under `strategies/`, its
module from `[observers] strategy_modules`) replayed by the replay engine (`docs/replay.md`, the
same fill and exit rules and `[api] replay_settings_file`) on `symbol`'s captured M1 bars of
`date`, with the prior sessions the bot cached for that symbol that day
(`<history_dir>/<environment>/<date>/<symbol>-<[market_data] history_sessions>.jsonl`) as its
history. Offline and read-only: nothing is fetched or written, the bot reads nothing of it.
Code: `src/tickr/api/trade_whatif.py`.

- All three query parameters are required; `symbol` is a ticker without `/`, `version` a single
  folder name. Anything else is `400 bad_request`.
- Refused (`409 conflict`) during the bot's trading day (pre-market open to extended close)
  when `[api] trade_whatif_outside_session_only = true`.
- `signals`: what the simulation did with each ENTER of that day (`filled`, `missed`,
  `rejected`, `ignored`). `trades`: each simulated trade of that day (`signal_at`, `opened_at`,
  `entry_price`, `stop`, `closed_at`, `exit_price`, `exit_reason`, `result_r` per share, and the
  version's own `quantity` with `result_gross_usd` when it chose one). `result_r`,
  `result_gross_usd`: their sums; USD is null when a trade has no quantity. Gross: slippage in,
  commissions and fees out.
- When it cannot be computed (unreadable or unknown folder, no module, a version that needs more
  history than the bot caches, no captured bars for the symbol that day, no or empty cached
  prior sessions, a refused simulation, a version that raises) `cause` says why, `signals` and the sums are null and `trades`
  is empty. Paths in a cause are relative to the repo.

### GET /chart (read-only, market data)

Candles of any US stock for the apps' chart, read from market data by the API process itself (not
from the bot's capture). Code: `src/tickr/api/chart.py`; settings: `[chart]` in bot.toml.

- Query: exactly `symbol` (upper-case ticker, letters and digits with one optional `.` or `-`
  class suffix, e.g. `BRK.B`), `interval` and `range`, and optionally `before`. Served pairs: `1m`,
  `5m`, `30m`, `1h` with `1d` (the latest session) or `5d` (the latest five); `1d`, `1w`, `1mo`,
  `3mo` (calendar quarters from January) with `1m`, `3m`, `1y`, `5y` (calendar months back from
  today). Anything else is `400 bad_request`.
- Paging back: `before=YYYY-MM-DD` (a New York date from 0007-01-01, at most tomorrow there)
  serves the same range ending on the days before it: the sessions before it for `1d`/`5d`
  (fewer at the session calendar's first days), the months up to the day before it for the daily
  ranges. `before` echoes it (null for the latest page) and `next_before` is the `before` of the
  page just older (both added after version 1 shipped): the oldest session's date while the
  calendar holds the day before it, or the page's first day while the daily data starts within
  `[chart] daily_reach_slack_days` of it; null once a page has no candles, the calendar ends or
  the daily data starts inside the page, so the apps stop asking.
  `previous_after_candles` is served on the latest `1d` page only.
- `chart-v1`: `{symbol, interval, range, source, cached_at, cause, bars[], pending, previous_after_candles,
  before, next_before, api_version}`;
  each bar `{start, open, high, low, close, volume, extended, session}`, oldest first; `session`
  (added after version 1 shipped) is the part of the day by the calendar, `pre`, `regular` or
  `after`, for 1m/5m/30m/1h candles and null for daily ones. `source` names the
  provider (`massive`, or the demo's own). `cached_at` is when the oldest data in the answer was read
  from it (the answer's time when nothing was read). `cause` is null, or says why `bars` is empty
  (no data for that symbol and range).
- `previous_after_candles` (added after version 1 shipped; absent = null): on a `1d` range while
  its session runs, how many after-hours candles of the asked interval the session before it had,
  so the apps reserve as many slots for today's after-hours (mockup v113: those prints are sparse,
  the whole 16:00-20:00 would leave a wide empty band). Read after the answer's own session, from
  the disk cache once that day has settled; null after the session or on other ranges.
- `pending` was removed: the chart's source has no request budget, so an answer is complete or
  refused. Older apps that decode it read null.
- Sessions: a session is the calendar's day from the pre-market open (04:00) to the extended close
  (20:00; 17:00 on half days); a 1d/5d range counts sessions whose pre-market has begun and reads them, one
  request per uncached session. Pre- and
  post-market bars are included and `extended: true`, decided by the session calendar; a bar the
  provider labels differently from the calendar, or one outside the day's sessions, refuses the
  answer (`503`). 5m/30m/1h candles are merged from M1, anchored at the start of each part of the
  day (04:00, the regular open, the regular close), so no candle spans a session edge; the last
  candle of a part can be shorter, and minutes without trades simply have no bar.
- Daily candles: one D bar per New York date; `1w` (from Monday), `1mo` (from the 1st) and `3mo`
  (from January, April, July, October 1st) are merged from them; their `start` is 00:00 New York
  time of the candle's first calendar day and `extended` is false. The range start is moved back to
  the start of its week, month or quarter, so the first candle is whole. One read of five years
  serves every daily range of a page. Daily bars are split-adjusted, minute bars are not.
- Merging: open of the first bar, close of the last, highest high, lowest low, summed volume,
  exact decimals.
- Cache: a session's M1 bars are kept on disk under `<data_dir>/<[chart] cache_dir>/
  <environment>/<SYMBOL>/<date>.json` once `[chart] closed_day_settle_seconds` have passed after
  its extended close, and only if the day has bars (minute bars are unadjusted, so a settled day
  never changes). Before that, a day without bars, the session in progress, and the daily series
  while the day's session is not over are read again after `[chart] live_ttl_seconds`; after the
  session the daily series is kept until the next pre-market opens.
- Pruning: the disk cache grows by one file per symbol and settled day charted (about 100 KB each
  at most); `tickr maintain --apply` deletes day files older than `[chart] cache_max_age_days`
  (docs/operations.md). A pruned day is read from Massive again when charted.
- Source: the chart feed (`python -m tickr.chartfeed`) reads Massive's REST aggregates
  (`tickr.data.massive_history`) with the Massive API key, one request per uncached session or
  per daily range, never a WebSocket and never Webull. Unadjusted minute bars, split-adjusted
  daily bars, each on the UTC date of its stamp (a fresh day's bar comes stamped 21:00 ET of the
  evening before, and may keep that stamp into the next day). A failed read of any session refuses the answer (`503 unavailable`, no chart with
  a gap); the sessions read before it stay cached. Nothing is queued or retried.
- Off: `[chart] massive_enabled = false` answers every chart `503 unavailable` with that cause.
  Until the feed has stated it serves, `/chart` answers `503` "starting"; if it cannot be built,
  `503` with the cause. `tickr demo` serves its simulated world here (regular session only).
- Delayed data (`delay_minutes` not 0), a failed read or a calendar refusal is `503 unavailable`
  with the cause.

### GET /chart/live (read-only, the bot's stream)

The newest minutes of one symbol, for the chart's last candles: GET /chart reads Massive's REST
aggregates, which trail the market by a minute or two, and Massive allows one stocks WebSocket
per account, which the bot holds. Code: `src/tickr/api/chart_live.py` (API) and
`src/tickr/runtime/chart_live.py` (bot); settings: `[chart] live_*`.

- Each answer records that the symbol is asked for now. The API writes
  `<data_dir>/<live_dir>/wants.json` (`chart-wants-v1`: each symbol with the time of its last ask)
  when a symbol is new there and at most every `live_write_seconds` otherwise. A new symbol while
  `live_max_symbols` others were asked for within `live_want_seconds` is `503`.
- A thread of the bot, every `live_write_seconds`, follows the symbols asked for within
  `live_want_seconds` on its stream with their trades, and writes `<live_dir>/minutes.json`
  (`chart-live-v1`) every pass (empty while nothing is charted, so `written_at` says it runs): each symbol's minute in progress, folded from its trades
  (a trade that sets no high or low counts its size only, the watched stop's rule), and its last
  `live_closed_minutes` closed minutes. A minute becomes the stream's own minute bar (`AM`) when
  that arrives (`final`). A wants file that is unreadable or names more than `live_max_symbols`
  symbols is no wants (journaled `chart-live-failed`). While the stream's trades and quotes lag
  more than `live_max_lag_seconds` (below `[massive] discovery_follow_max_lag_seconds`), the chart
  follows nothing and drops its trades until they catch up (journaled `chart-live-lagging` once
  per stretch): the stops read the same stream. Nothing in it reaches a decision.
- The answer: `closed` (oldest first; a /chart 1m candle with the same `start` is replaced by
  it), `forming` (null before the minute's first trade) and `forming_ends_at`, placed in their
  sessions as /chart's candles. The apps watch it on the live socket (`[api]
  live_fast_watch_paths`), so a trade reaches the candle within about `live_write_seconds` +
  `live_fast_watch_seconds`. Coarser intervals are built by the apps from these minutes over the
  candle /chart gave.

### GET /performance (read-only)

`/performance?from=<YYYY-MM-DD>&to=<YYYY-MM-DD>` (both required) summarizes the trades closed
from `from` to `to`, New York dates, both included: the same closed trades as `day-v1` (bot
database, this environment, a trade belongs to the date it closed), in close-time order.
Everything is **gross**: fill prices only, no commissions or fees, as `result_gross_usd` in
`day-v1`. It never reads the broker and is never used by the daily-loss check.

- A trade's R is `result_gross_usd / planned_loss_usd`. A trade whose `planned_loss_usd` is not
  positive has no 1 R: it is left out of **every** number below (USD ones too, so R and USD
  describe the same trades) and counted in `exclusions` (`{cause, trades}`; empty when none).
- `trades` counts the rest. `wins` have a result above 0, `losses` below 0, `scratches` exactly
  0 (the same split as `days-v1`, which counts wins and losses by the same sign; no threshold).
- `win_rate` = wins / trades, a ratio from 0 to 1. `expectancy_gross_r` and
  `expectancy_gross_usd` are the mean R and mean USD per trade. `average_win_gross_r` is the
  mean R of wins, `average_loss_gross_r` the mean R of losses (negative).
  `profit_factor_gross` = USD won / USD lost (in USD, not R; `0` when there are losses and no
  wins).
- `max_drawdown_gross_r` / `max_drawdown_gross_usd`: the largest fall of the running total
  (trade by trade, in close-time order) below its highest point so far, as a number >= 0. The
  running total starts at 0 before the first trade, so a first trade at -1 R is a 1 R drawdown.
- `result_gross_r` / `result_gross_usd`: the totals.
- `days`: one entry per New York date with counted trades, oldest first: `day`, `trades`,
  `result_gross_r`, `result_gross_usd` and `cumulative_gross_r` (the running R total at the
  end of that day, from the first trade of the range). Dates without counted trades are left
  out.

Numbers that come from a division (every R value, `win_rate`, the expectancies, the averages,
`profit_factor_gross`) are computed exactly and rounded half-even to
`[api] performance_decimal_places` only in the answer; USD sums are exact. Each nullable number
`x` has `x_cause`, `null` exactly when `x` is not: `no counted trades in the range` (every
nullable number), `no winning trades in the range` (`average_win_gross_r`),
`no losing trades in the range` (`average_loss_gross_r`, `profit_factor_gross`). Counts, totals
and drawdowns are `0` for a range without trades, never `null`.

`from` after `to`, a range longer than `[api] performance_max_range_days` days (both ends
counted), a missing, repeated, extra or malformed parameter is `400 bad_request`. An
unreadable database is `503 unavailable`, as for `/days`.

### Decider

Who made a decision, so a client can show a strategy and later the trained model the same way:
`decider` `{kind, name, version}`, `kind` `strategy` (a module under `strategies/`) or `model` (a
trained bundle, backlog R26). It sits next to the strategy identity it comes from: GET /status
top level (`status.decider`, who decides this run's entries) and each `trades_today[]` (who
decided its entry; null with a null `strategy`, a manual trade), each `/decisions` row, each
`/skipped` signal, and `/explain`. It is built from the `strategy` name and version beside it when
the document is served: `kind` is `model` when that name is `model-l1`, which only the model's
decisions carry (its version is `<entry bundle>+<exit bundle>`), else `strategy`. GET /settings
has it too, as the API loaded the config when it started: the model while `[model] enabled` is
true, else the active strategy's `[strategy]` name and version from its strategy.toml, null with
`decider_cause` `strategy_file_unreadable` when that file cannot be read. Added after
version 1 shipped: a reader takes a document without it as null; the existing `strategy` keys
stay. It is only in API responses, never in a file the bot writes: status.json has no `decider`
(a reader from before it refuses unknown keys, and the watchdog takes an unreadable status file
as a bot not running), so a rollback or a mixed-version run still reads the file; the API adds
it when it serves the status.

### GET /explain (read-only)

Answers "why did the bot do (or not do) this?" for one symbol, from the decision file the bot
already writes (`<data_dir>/<decisions_dir>/<environment>/<NY date>/decisions.jsonl`); it never
reads the broker and records nothing. "Today" is the New York date of the API's clock. Only
records of the active strategy count (observer records are left out); the last one written wins.
`symbol` must be a ticker in upper case, exactly as the bot records it; nothing is normalized.

`checks` are in the order the strategy evaluated them: `measured` `operator` `threshold` and
`passed`; yes/no rules have operator `"is"` with null `measured` and `threshold`. Every check
shape (here and in `/decisions`, `/skipped`, `/symbols`, `/watching`) also has
`against_trigger` (added later, `false` when absent): `true` for the rules the strategies record
as a price against their setup's trigger, the threshold being the trigger (`ask_above_trigger`,
`breakout_close_above_trigger`; `TRIGGER_RULES` in `api/contract.py`). It is set from the
rule's name, never from the values: a count whose threshold happens to equal the trigger's
number is not a price. The apps read the side the check needs from its operator.
`first_failed_check` is the rule of the first check with `passed` false, or null. `admission` is
`taken` / `refused` for an ENTER that reached admission (`refusal_cause` then holds the single
`CAUSE: detail`), `not_evaluated` for an ENTER made too late to act on, `not_applicable` for
every other verdict. The quote age the admission measured is not recorded in the decision file;
when it was the cause it appears in `refusal_cause`.

No record for the symbol today is `404 not_found` (cause names the symbol and date); a malformed
line for the symbol in the decision file is `503 unavailable` (lines of other symbols are not
parsed); a missing, repeated, extra or non-ticker parameter is
`400 bad_request`. The command line has the same read: `tickr explain SYMBOL` (exit 0 found,
1 none or unreadable).

### Past days: answers built once (`/days/<date>`, `/bars`, `/flow`, `/watching`, `/symbols`, `/movers`, `/observers`, `/skipped`)

For a date before today (New York) these answers are built once and kept on disk under
`[api] settled_cache_dir` (`api/settled.py`), so a picked past day shows at once, also after a
restart or a release:

- `/flow`, `/watching`, `/symbols`, `/movers`, `/observers` and `/skipped`: the first request for a
  day builds all six (the others wait for it) and keeps their encoded answers. The answers are
  kept under the day's records (every file of its decision and capture folders by size and
  modification time, the content of the replay settings, of the session calendar and of the shown
  strategies' files, and its trades in the database): any change there builds the day again before it answers. After a
  release or a config change alone, the kept answers are served as they are until the day is
  built again ahead of a pick, except a route whose schema changed, which is built first. An
  answer a transient failure decided, or a refused read, is never kept.
- `/days/<date>` and `/bars?symbol=&date=`: the trades are read from the database every time
  (fees and net results can be proven days later); only the day's captured bars are indexed by
  symbol once per bars file, so the bars file (hundreds of MB) is not parsed again.

Today is always built live. The API builds past days ahead of their first pick (`api/warm.py`):
the newest one with captured bars on the first request of a New York date (or after a start),
then the others of the `[api] settled_disk_days` newest days, those without captured bars that
were picked before last, one at a time, newest first, only outside
the bot's trading day and while the data volume has `[runtime] disk_clear_free_mb` free. After
a release or a config change the days are built again in the night; while the disk is short of
that space the kept answers stay as they are. A day whose build could not keep every answer (a damaged file) is not built ahead
again until one of its inputs changes. A day picked before its turn is built by its own request.
A kept file that turns out damaged is built again by the request that reads it. Memory keeps `[api]
settled_memory_days` days of answers; the disk keeps the `settled_disk_days` newest days gzipped,
and an older day that was asked for until another day is built.

### GET /observers, GET /decisions and GET /skipped (read-only)

All three serve decisions already in the decision file of one New York date (the same file as
`/explain`; an archived day's `decisions.jsonl.gz` is read the same way). They never read the
broker and record nothing; only `/observers` and `/skipped` simulate (each observer's day
result, below; each skipped row's what-if). `at` is the start (UTC) of the decision's M1 bar;
decisions are oldest first (bar start, then decision time). `action` is the recorded verdict,
the same enum as explain-v1 `verdict`: `IGNORE` `WATCH` `ENTER` `HOLD` `EXIT`. A
date without a decision file answers with empty lists; a last line still being written is not
read yet.

`/observers?date=` (date optional, default today in New York) lists the observers of
`[strategy] observers`, matched by the strategy `name` their `strategy.toml` declares, with
only observer records (`role` `observer`). There is one entry per (name, version) recorded that
day, with the recorded version, so records made before a version bump stay listed under their
old version. A configured observer with no records that day gets one entry with the version of
its current `strategy.toml` and an empty list. Entries are in configuration order, then by
version (numeric versions numerically). `reasons` are the rules of the checks that failed,
in the order evaluated (empty when every check passed); the full checks are in `/decisions`.
`result_gross_usd` is the observer's simulated gross day result in USD: exactly the simulation
of the offline report `python -m tickr.research observers` (every ENTER replayed alone like
`whatif`, an ENTER inside an earlier simulated trade of the same symbol skipped, slippage in,
commissions out, for the recorded quantity), run on that day's captured bars
(`bars.jsonl`, or its archived `.gz`) with `[api] replay_settings_file` and the session
calendar, rounded to its `output_decimal_places`. An observer that recorded no ENTER that day
simulates no trade: `"0"`. When it cannot be computed it is `null` and `result_cause` says why
(otherwise `result_cause` is `null`); it is never guessed or set to 0:
`no decisions recorded that day`, `no captured bars for <date>`, `capture file refused: ...`,
`replay settings unreadable: ...`, `session calendar unreadable: ...`,
`simulation refused: ...`, `N ENTER(s) could not be simulated: ...` (the decision bar is not in
the captured bars), `N simulated trade(s) have no recorded whole quantity`. Today's result is
provisional: it uses the bars captured so far, and a simulated trade still open ends at the last
bar's close. The API simulates on request and keeps the last answer in memory, keyed by the
date, whether it is today, and the size and modification time of the decision file, the capture
file, the replay settings file and the calendar files, so polling the same day re-simulates only
after one of them changed (a demo day of about 40 ENTERs takes well under a second). An answer
decided by a failure that can pass without a file changing (an OSError, a calendar or
simulation refusal) is never kept. Nothing is written to disk. An observer folder whose `strategy.toml` cannot be read
is `503 unavailable`.

`trades` (for the Lab chart "Today if each version traded") lists every ENTER of that same
simulation, so it comes from the same memo and costs no extra simulation: one
`{symbol, at, opened_at, entry_price, closed_at, exit_price, quantity, exit_reason,
result_gross_usd, result_r, cause}` per ENTER, oldest first (`at`, the decision bar start, then
symbol), SIMULATED and display only. A filled trade has `opened_at` / `entry_price` (the
simulated fill, slippage in) and `closed_at` / `exit_price`, `exit_reason` (`stop`,
`strategy_exit`, `flatten`, `end_of_data`; today an open trade ends at the last captured bar,
provisional), `result_r` per share against the simulated entry and the recorded stop, and
`quantity` with `result_gross_usd` for the recorded whole quantity; prices, USD and R are
rounded to the replay settings' `output_decimal_places`, each trade on its own, so their sum may
differ from the observer's `result_gross_usd` in the last place by one unit per trade. Without
a recorded whole quantity the trade is simulated for one share: `quantity` and
`result_gross_usd` are `null` with the cause `no recorded whole quantity: result in R only`. An
ENTER without a trade has every price, time and result `null` and a `cause` of the form
`<outcome>: <detail>`: `missed: ...`, `rejected: ...`, `not_simulated: ...` (no captured bars
for the symbol, decision bar not captured), `skipped_overlap: an earlier simulated trade of
<symbol> was still open`, `skipped_same_signal: the same signal (setup ..., trigger ...) already
made a simulated trade of <symbol> that day`; otherwise `cause` is `null`. At most `[api] observer_trades_max_rows`
are listed; `trades_truncated` is `true` when that cap left later ones out. An observer without
an ENTER that day has `trades: []`. `trades` is `null` with `trades_cause` when the simulation
could not run: the same cause as `result_cause` (no decisions, no captured bars, unreadable
inputs, simulation refused) or, for an unexpected error while listing them, `<Error>: <detail>`;
otherwise `trades_cause` is `null`. The active strategy's trades are not here: `/observers`
holds observers only, and the bot's real trades are in `day-v1`.

Two keys added after version 1 shipped (an older bot's answer has neither; clients read them as
unknown), both display only: `watching_since` is the decision time of the observer's first
recorded decision that day (an observer records one decision per symbol per evaluation, so this
is when it started watching, for example at a restart that added it; the Lab chart starts its
line there), `null` without decisions. `settings_differences` lists every setting where the
observer's `strategy.toml` differs from the active strategy's, as `{key, value, active_value}`:
the dotted TOML key (`indicators.minimum_relative_volume`) and each file's value as written
(JSON text of a number, bool or list; a string as is), `null` when that file lacks the key;
sorted by key, `[strategy]` (name and version) left out, `[]` when the files agree. It is `null`
when the observer is another strategy than the active one, or when no configured folder declares
that version now (its file changed since). The apps name an observer by it: `v3 · rel vol 1.5×`.

`/decisions?symbol=&date=` (both required) lists the active strategy's and the observers'
decisions for the symbol, `observer` true for an observer record, `strategy` its `{name,
version}`. `checks` have the explain-v1 shape (`rule` `measured` `operator` `threshold` `passed`
`note`), as recorded. `entry_price` and `stop_price` are the what-if levels of a skipped ENTER
(admission `refused`, or `not_evaluated` as for every observer ENTER): the top of the recorded
entry window (`entry_high`, the price sizing and the what-if simulation use) and the recorded
stop, each `null` when the record does not hold it, and both `null` for any other decision.
Both are rounded the way the order path rounds the prices it sends (`risk/ticks.py`
`round_to_tick`: down to the cent at or above $1, down to 0.0001 below it), so they are the
limit and stop the bot would have sent; the decision file keeps the strategy's raw prices.
`admission` and `refusal_cause` are the recorded admission, as in explain-v1 (`not_evaluated`
for every observer ENTER, `not_applicable` for every other verdict); `refusal` is the same cause
read into fields (below).

`/skipped?date=` (date optional, default today in New York) lists, for the apps' "Not taken"
list, every record of the active strategy (role `active`, as `/explain`) with verdict `ENTER`
and admission `refused` or `not_evaluated`, oldest first: `at` (bar start), `symbol`,
`strategy {name, version}`, `admission`, `refusal_cause` (the single `CAUSE: detail` of a
refusal, else `null`), `refusal` (below), the what-if `entry_price` and `stop_price` (the same
rule and rounding as `/decisions`), `checks` (explain-v1 shape), and `prices_after`,
`prices_after_cause` and `what_if` (see "Prices after, overshoot and what if"). Taken ENTERs, other verdicts
and observer records are left out. A date without a decision file answers with an empty list.
Every refused minute is its own row: consecutive refusals are not merged.

`refusal` (in `/skipped` and `/decisions`) is `null` unless admission is `refused`; then it is
`{code, message, since, until, params}`, read from the recorded `CODE: detail` at the API (the
decision file keeps the text):
- `code`: the admission cause (`risk/causes.py`, in spec order: `GATE_CLOSED` ...
  `STOP_BUDGET_UNAVAILABLE`), `ENGINE_REFUSED` when admission passed but the engine refused to
  open the trade, `SYMBOL_COOLDOWN` on past days only (a pause after a loss the bot no longer
  has), or `UNKNOWN` (see below). The schema lists the closed set.
- `message`: the detail as a sentence without raw timestamps. For most codes it is the recorded
  detail itself (`1 own position(s) open`); `SYMBOL_COOLDOWN`, `AFTER_LAST_ENTRY`,
  `BEFORE_FIRST_ENTRY`, `OUTSIDE_REGULAR_SESSION` and `SESSION_TIMES_INVALID` get a fixed sentence and their times move
  to the fields below.
- `since` / `until`: wire times (UTC, milliseconds) or `null`. `SYMBOL_COOLDOWN`: `since` is when
  the losing trade closed and `until` when the cooldown ended (no entry in that symbol before it).
  `AFTER_LAST_ENTRY`: `since` is the session's last entry time, `until` is `null`.
  `BEFORE_FIRST_ENTRY`: `until` is the window's first entry time, `since` is `null`. Every other
  code: both `null`.
- `params`: the values in the detail, for a translated sentence (`{}` when the code has none or
  the detail is in no known shape; then show `message`): `POSITION_LIMIT_REACHED` `{open,
  limit}`; `WORKING_ENTRY_LIMIT_REACHED` `{working, limit}`; `OWN_POSITION_OPEN` / `OWN_ORDER_WORKING` `{count}`; `BROKER_READ_STALE` and
  `QUOTE_STALE` `{age, limit}`; `CLOCK_INVALID` `{seconds}` (a broker read in the future);
  `QUOTE_TIME_INVALID` `{seconds, limit}`; `CALENDAR_UNKNOWN` `{calendar}`;
  `CALENDAR_DAY_MISMATCH` `{calendar_day, today}`; `HALF_DAY` `{day}`;
  `OUTSIDE_REGULAR_SESSION` `{open, close}`; `AFTER_LAST_ENTRY` and `BEFORE_FIRST_ENTRY` `{time}`
  (`HH:MM` New York); `STRATEGY_NOT_EXTENDED` `{strategy}`; `SYMBOL_COOLDOWN`
  `{symbol, until}` (`until` as `HH:MM`); `DECISION_NOT_ENTER` `{verdict}`;
  `DECISION_NOT_ACTIVE` `{strategy, version, active}`; `DECISION_INCOMPLETE` `{fields}`;
  `DECISION_INVALID` `{stop, entry_low, entry_high}`; `ORDER_PRICES_INVALID` `{limit, entry_low,
  entry_high}` or `{stop, limit}`; `QUOTE_SYMBOL_MISMATCH` `{quote_symbol, symbol}`;
  `QUOTE_INVALID` `{bid, ask}`; `SPREAD_TOO_WIDE` `{spread, limit}` (both in percent: `3.12`
  for a recorded ratio of `0.0312`); `PRICE_OUTSIDE_WINDOW` `{ask, entry_low, limit}` or `{ask,
  entry_low}` (a resting buy with the ask already under its window);
  `QUANTITY_NOT_WHOLE` `{quantity}`; `QUANTITY_BELOW_ONE` `{quantity, maximum}`;
  `NOTIONAL_OVER_CAP` `{notional, cap}`; `PLANNED_LOSS_OVER_LIMIT` `{planned_loss, limit}`;
  `DAILY_MONEY_UNKNOWN` `{missing}`; `DAILY_CEILING` `{room, ceiling, realized, reserved,
  min_room}` (room below the minimum) or `{realized, reserved, new, total, ceiling}` (the new
  trade would cross the ceiling); `WEEKLY_MONEY_UNKNOWN` `{missing}`; `WEEKLY_CEILING`
  `{realized, reserved, new, total, ceiling}`; `STOP_OUT_STREAK` `{count, limit}`;
  `BUYING_POWER_UNKNOWN` `{}` (no balance read) or `{age,
  limit}`; `BUYING_POWER_SHORT` `{value, buying_power, committed, free}`; `EQUITY_UNKNOWN` `{}` (no equity read), `{age, limit}` or `{value}` (a percent-of-equity limit is on and the equity is unusable); `GATE_CLOSED` `{gate, ...}` (the gate's code and params, as
  `trading_gate` above). Every other code: `{}`.
- A cause that is not exactly one of the shapes admission and the entry path write (no `: `,
  an unknown code, a detail of a timed code that does not match, or a detail of any other code
  that holds an ISO time) is `code` `UNKNOWN` with the recorded text as `message`, never a guess.

`refusal_cause` stays in both documents for older clients (version 1 never removes or renames a
key); new clients read `refusal`.

A missing, repeated, extra, malformed or non-ticker parameter is `400 bad_request`; a malformed
line for the symbol (`/decisions`), an observer line (`/observers`) or an active line
(`/skipped`, `/watching`, `/flow`) of that day is `503 unavailable` with the file, line and cause.

### GET /flow (read-only)

`/flow?date=` (date optional, default today in New York) is the Overview's live flow. Every
value is derived from what the bot already records; nothing is written, the broker is never
read. Archived (`.gz`) files are read the same way; a last line still being written today is
not read yet.

`chips`: one per symbol a screener listed that day, from the captured `screener.jsonl` (every
discovery pass: the regular session's and, when the active strategy decides there, the pre-market's
and post-market's, whose records also name their `session`), most recently listed first (within a discovery pass: gainers, losers, top actives, each by rank).
- `sources`: every screener that listed it that day: `GAINERS` `LOSERS` `TOP_ACTIVES`.
- `ranks`: `{kind, rank}` per screener in `sources` order: its rank (1 is first) in the
  latest list of that screener that held it. Added later; older bots omit it.
- `change_pct`: `(price - pre_close) / pre_close x 100` of its latest captured provider row,
  rounded half-even to `[api] flow_change_pct_decimal_places`. `null` when the row lacks a
  number for either key or `pre_close` is not positive; `change_cause` then says which
  (otherwise `null`). The provider's own `change_ratio` is not used: its unit is unproven.
- `excluded_cause`: why the universe filter refused it in the latest pass that listed it, as
  `CAUSE: measured` (`SECURITY_TYPE_NOT_ALLOWED: ETF`,
  `SECURITY_TYPE_UNKNOWN: missing`, `CONFLICTING_ROWS: ...`); `null` when it passed. It is the
  outcome the bot recorded in that day's `discovery.jsonl`, so a later change of the allowed
  lists never changes a past day. Only a symbol that no record made since its latest row names
  (its pass is still running or failed before its record, or it is the second symbol of an
  instrument with conflicting rows) is judged by the API: it applies the discovery code's own
  `merge` and `universe_cause` to the captured pass (the rows of one screener read share a receipt
  time; a pass reads gainers, losers, top actives in that order), with the allowed lists of
  `[market_data]` as the API loaded them. Those lists name listing-exchange MICs; a row
  captured from the Webull lists (days before the lists came from Massive) names its exchange
  in Webull's codes, which are read as their MICs first (`NSQ`/`NMS`/`NAS` XNAS, `NYSE`/`NYS`
  XNYS, `ASE` XASE, `PSE` ARCX); any other code is judged as captured. The active strategy's liquidity refusals at discovery
  (spread, dollar volume) and halts are not recorded per symbol and are not shown.

`stages`: always six, in this order, each `{stage, count, symbols}` (`symbols`: distinct, sorted):
- `screeners`: every chip; `universe`: the chips with `excluded_cause` `null`;
- `strategy`: symbols with a decision of the active strategy (role `active`) that day;
- `risk`: symbols with an active `ENTER` whose admission is `taken`;
- `order`: trades of this environment opened that day whose entry order filled (the bot
  database);
- `stop`: those whose stop is `verified` or `watched` (below).
`count` is distinct symbols for the first four stages and trades for `order` and `stop` (a
symbol bought twice in a day counts twice; its `symbols` entry stays one), so `order`'s count
equals the number of `stops` and the stop kinds there add up to it. Before this change the
last two also counted distinct symbols.

`stops`: one per trade in `order`, oldest first (then by trade id), `{trade_id, symbol,
state}`. `state` is its own enum, not status-v1's stop state:
- `verified`: a broker Detail read journaled one of the trade's stop orders working after the
  first entry fill read (the same rows as `stop_confirmed_after_seconds`);
- `pending`: no such read yet, and the trade is still open and the date is today;
- `never_verified`: no such read, and the trade is closed (a rejected stop on a flattened
  trade, a stop that filled before any read saw it working) or the date is past;
- `watched`: no such read, and the trade was held outside the regular session, where Webull
  takes no stop that acts: its trading window is pre-market or post-market, or it was handed
  between windows (a `window-handed-over` journal row). The bot watched its stop itself
  (`risk.watched_stop`). Takes the place of `pending` and `never_verified`; added after
  version 1 shipped;
- `refused`: no such read, and the broker refused one of the trade's stops (the place was
  refused, or a Detail read showed it `REJECTED`). Takes the place of `pending` and
  `never_verified` (a regular trade whose stop was refused is `refused` whether it is still
  open or closed); added after version 1 shipped;
- `unknown`: its journal rows cannot be read.
The order of precedence is `verified`, `watched`, `refused`, then `pending` or
`never_verified`. An app shows `pending` as "waiting for the broker" and `never_verified` as
"closed before its stop was confirmed".
The live state of an open position's stop (`missing` included) is in `/status`.
Added after v1 shipped (null in an older document): `filled_at` (the first read showing the
entry filled), `stop_confirmed_at` (the first read showing a stop working after it) and
`closed_at` (the trade's close; null while open). The fill and stop times are null where the
journal cannot be read.

`reconcile`: the bot keeps only its latest reconciliation and status, so only today has them.
`agreement` (`match` / `mismatch`), `read_at` and `mismatch` come from the account file when
its `read_at` is that day; `fences` (status-v1 shape) from the status file when it was written
that day. Otherwise each is `null` and `agreement_cause` / `fences_cause` says why (no file,
invalid file, written on another day, or a past day).

A capture file with a malformed line is `503 unavailable` (`capture file unreadable: ...`), as
is an unreadable database.

### GET /watching (read-only)

`/watching?date=` (date optional, default today in New York) is "Watching closely": from the
decision file, the symbols whose latest record of the active strategy (role `active`) that day
is `WATCH`: the strategy is waiting for its setup. A symbol whose latest verdict is `IGNORE`,
`ENTER`, `HOLD` or `EXIT` is left out. A past day shows the state at the close. Each row: `symbol`, `at` (bar start), `strategy`, `verdict`
(explain-v1 enum), `decisive_check` (explain-v1 check shape: the first failed check in the
order evaluated, the same as explain-v1 `first_failed_check`; `null` when every recorded check
passed, as for a `WATCH` made without a quote), `closeness`, `closeness_cause`,
`quote_age_seconds`, `quote_age_cause`, and (added later, absent from older documents)
`trigger` and `invalidation` (the decision's recorded levels as recorded, `null` when it
recorded none).

Check values are rounded the same way in every document that shows checks (`/watching`,
`/explain`, `/decisions`, `/skipped`): `measured` and `threshold` go to `[api]
check_decimal_places` so the shown pair keeps the recorded verdict. A failed check rounds each
away from passing (for `>` `>=` measured down and threshold up, for `<` `<=` the reverse), a
passed one toward passing (the opposite); a value with no more decimals than that is shown as
recorded, and yes/no checks keep their nulls. `closeness` uses the recorded values.

`closeness` (0..1, rounded down to `[api] watching_closeness_decimal_places`) says how near the
decisive check is to passing:
- a check against the trigger (its `against_trigger`; the threshold is the trigger): where
  measured sits on the way from the row's `invalidation` (0) to the trigger (1),
  `(measured - invalidation) / (threshold - invalidation)`,
  defined when the invalidation lies on the side the check moves away from (below the trigger
  for `>` `>=`, above it for `<` `<=`) and measured is not past it. A price is never scaled
  from zero: 57.10 against a trigger of 57.11 is 0.9998 of the trigger but, with the
  invalidation at 56.80, 0.9677 of the way;
- any other operator `>` or `>=` (passes once measured rises to the threshold): `measured / threshold`,
  defined for `threshold > 0` and `measured >= 0`;
- operator `<` or `<=` (passes once measured falls to the threshold):
  `threshold / measured`, defined for `measured > 0` and `threshold >= 0`.
1 is at the threshold. It is `null` and `closeness_cause` says why for a yes/no check
(operator `is`, nothing measured), an operator without a direction, values outside the domain
above, a check against the trigger without an invalidation on its far side or with measured
past it, a record whose failed check already meets its threshold, or no failed check
(`every recorded check passed`).

`quote_age_seconds` is always `null` with `quote_age_cause`
`not recorded: decision records hold no quote time`: the decision file does not keep the quote
the strategy saw.

Rows are every symbol watched that day, closest first (`null` closeness last), then by symbol;
there is no cap (one row per symbol the strategy decided on that day), and `total` is the
number of rows. The apps choose how many to show (the Overview and Positions
cards show the closest three, "Show all" lists every row).

`latest_size` is the Overview's "next size · binding" line: the size the active strategy gave its
newest sized decision that day (any verdict, entering included), read from the record, never
recomputed. The strategy sizes each signal itself; the platform only
verifies that quantity on admission, so there is no size before a signal. Fields: `symbol`, `at`,
`strategy`, `verdict`, `quantity` (the measured value of the recorded `quantity` check: whole
shares, below 1 means too small to enter), `price` (the price per share it was sized at, the top
of the entry window; `null` when not recorded) and `limits`: what each sizing limit allowed, from
the sizing inputs the strategy recorded (`sizing_risk_per_share`, `sizing_price`,
`planned_loss_limit_usd`, `notional_cap_usd` and, when the platform gave a daily room,
`daily_loss_room_usd`). Each limit is `{limit, limit_usd, per_share_usd, shares}` with `shares` =
floor(`limit_usd` / `per_share_usd`): `planned_loss` (planned loss / risk per share),
`notional_cap` (notional cap / price), `daily_room` (room left / risk per share). Their smallest
is the strategy's quantity, and `binding` names the limit that gave it (`daily_room` first when the
room lowered the planned loss; on a tie, the first in that order). A record without those inputs
(older decisions) has empty `limits`, and its `binding` is `daily_room` only when the record
proves it: a `daily_loss_budget_usd` check (the planned loss was lowered to the room the daily
loss ceiling leaves) and floor(that room / the recorded `sizing_risk_per_share`) equal to the
quantity. Otherwise `binding` is `null` with `binding_cause`. It is the last size given, not a forecast of
the next one (that depends on the next signal's price and stop). `latest_size` is `null` when no
decision that day reached sizing.

### GET /symbols (read-only)

`/symbols?date=` (date optional, default today in New York) is the Symbols screen behind the
Overview funnel: every symbol of the day, one row each, sorted by symbol. Sources: the day's
captured `discovery.jsonl` (one line per discovery pass, written by the bot), the screener
chips of `/flow`, the active strategy's decisions and the bot database. Read incrementally and
archived (`.gz`) files the same way, like `/flow`.

`stages`: always eight, in pipeline order `screeners`, `universe`, `quote`, `bars`, `strategy`,
`risk`, `order`, `stop`, each `{stage, count}`: how many rows have `furthest` at or past it.

Each row:
- `sources`: `{kind, rank}` per screener that listed it, as the `/flow` chip's `ranks` (its
  latest rank in each list); `change_pct` as the chip's.
- `first_seen`: the start of the first discovery pass that listed it.
- `furthest`: the furthest stage it got to that day, judged or waiting there (a refusal at a
  stage got to that stage, a pass candidate and a decision `strategy`, a taken entry `risk`, a
  filled entry `order`, a verified stop `stop`); never before `stage`.
- `stage` and `state`: where it stands now: `passed` (stop verified), `waiting` (nothing
  failed, the next stage has not happened yet: a candidate awaiting the strategy, a `WATCH`,
  a taken entry awaiting its fill, a stop not yet seen working), `dropped` (refused at
  `stage`), `not_reached` (the latest pass stopped before deciding it, or no pass ran since a
  screener listed it). The newer of the latest pass's outcome and the latest decision wins; a
  decision always replaces a pass's `waiting`.
- `cause`: the discovery refusal code (`SECURITY_TYPE_NOT_ALLOWED`, `QUOTE_STALE`,
  `STRATEGY_LIQUIDITY`, ...), `IGNORE`, the admission (`refused`, `not_evaluated`), the stop
  state (`never_verified`, `stop_refused`, `unknown`; `stop_refused` is `waiting` while the
  trade is open and `dropped` once it is closed), or the stopped pass's `<stage> <cause>`; `null` otherwise.
- `check`: the failed strategy check (rounded like `/watching`) when a rule dropped it;
  `detail` otherwise: `measured (needs threshold)` of a platform refusal, the admission's cause
  or the stopped pass's detail.
- `verdict`, `setup`: of its latest decision that day (`null` without one); `at`: when the
  current state was recorded.
- Added after v1 shipped (a reader takes a document without them as null or empty):
  - `price`: the price in the latest screener row that listed it (also on the `/flow` chip).
  - `reached`: every stage up to `furthest`, in pipeline order, as `{stage, at}`: when it first
    got there (`screeners` the start of the first listing pass, a discovery stage the end of the
    pass that judged it, `strategy` the pass that made it a candidate or its first decision,
    `risk` its first taken entry, `order` the first read showing its entry filled, `stop` the
    first read showing its stop working; the `/flow` stop's `filled_at` and `stop_confirmed_at`).
    The `stop` stage's `at` row time is that confirmation too, or the fill while it waits.
  - `decided_at`, `strategy` (`name@version`) and `checks`: the active strategy's latest decision
    on it and every check of that decision, rounded like `check`.
  - `checked_at`: when a discovery pass last decided it past the screeners this session (refused
    at the quote or bars stage, or kept as a candidate); `null` when none has.

`as_of` is the end of the latest pass; `null` with `as_of_cause` when none is recorded for the
day. A malformed capture line is `503 unavailable`.

### GET /movers (read-only)

`/movers?date=` (date optional, default today in New York) lists the day's fast movers: a
symbol whose latest completed one-minute bar, measured by discovery on the bars it already
reads, fired at least one signal against the mean of the previous `lookback_bars` bars. One
row per symbol (its latest such bar), newest bar first, then by symbol: `at` (bar start),
`close`, `bar_dollar_volume`, `volume_ratio`, `move_atr` (signed, in ATRs of the previous bars),
`dollar_volume_ratio`, `fired` (the signals that reached their thresholds), `spike_up` (volume
and an upward move both fired: the strategy's spike setup) and `watching` (its latest decision
of the active strategy that day is `WATCH`).

`rules` are the thresholds of the active strategy's `[spike]` section as the API loaded them;
`null` with `rules_cause` when the strategy defines none. A past day's are those of the settings
version its last decision was made under, `null` with `rules_cause` when that was not recorded:
never today's. An unreadable `[spike]` is
`503 unavailable`.

### Commands

`202` means queued, not executed. The command's result appears later in
`status.recent_commands` (matched by `command_id`) with `outcome` `done` or `refused` and a cause.
`warning` is non-null when the bot does not look alive at the time of the request (the command
is still queued; except for the two below, the bot refuses it if it reads it later than
`[api] command_max_age_seconds`).
Two commands only hold trading back and never expire (`contract.HELD_KINDS`): `entry-stop` on
and `stop-bot`. Sent while the bot is down or restarting, they take effect when it next reads its
inbox (the warning says so). A late `stop-bot` is refused as expired when a trade is open by then:
its mode was chosen for the positions of its own time. A late `entry-stop` on is refused as
superseded when an expired `off` requested after it waits in the same inbox. `entry-stop` off, and everything else, is
never executed late.
The server never relies on anything the client checked (Face ID on the phone is client-side
only): the remote port needs the paired token for every request, and the bot applies its own
preconditions to every command.

`command.symbol` is the ticker of a flatten of one position or of a sold-by-hand, otherwise
`null`. `command.account` (added after version 1 shipped) is a choose-account's handle, otherwise
`null`. `command.mode`
(added after version 1 shipped) is a stop-bot's mode, `close_and_stop` or `leave_open`, otherwise
`null`; a reader takes a command without the key as `null`.

- **cancel-own-orders**: asks the broker to cancel every own working entry order, or only
  those of `symbol` (the apps' Cancel entry); never a stop or a closing order. Each cancel is
  one send through the engine's cancel path; whether it took is what the next broker read
  shows (`working_entries`), never assumed. A part that filled first stays a position under its
  stop. With `symbol`, refused when no entry of it is working ("no working entry in XYZ");
  `{"symbol": null}`, a lower-case ticker or any other key is `400`. A bot older than this
  reads the command as a cancel of every working entry, so the bot and the API are released
  together.
- **flatten**: every open trade, or only the trades of `symbol`, gets an exit request through
  the normal exit path. Refused when `symbol` has no open position ("no open position in
  XYZ"), while a closing order of a chosen trade was refused before (fence
  `exit-refused:<trade>`: look in the Webull app first), while a chosen trade holds the fence
  `market-closed:<trade>` ("a close of <trade> was due outside the regular session and was not
  sent ..."), with a
  regular trade to close outside the regular session ("no closing order is sent now: at or
  after 15:59:00 ET, ...": no MARKET order is sent from `[session] close_order_cutoff_seconds`
  before the regular close until the next open; the stops stay; close in the Webull app), and
  with a pre-market or post-market trade whose window is not the one open now ("no closing
  order is sent now for <trades> outside their trading window"). A pre-market or post-market trade in its open
  window gets its exit request and closes by LIMIT (risk.extended_exit), also after the regular
  close. The emergency's flatten step and a `close_and_stop` are refused or carried out the
  same way. `{"symbol": null}`, a lower-case ticker
  or any other key is `400`: a client bug never widens a one-symbol flatten to everything.
- **sold-by-hand**: the holder sold the bot's position in `symbol` in the broker's own app.
  Nothing is sent. The bot closes the symbol's one open trade (exit cause `sold-by-hand`) from
  the broker's own fills, in one journal write with the command's record: each SELL fill of
  the symbol in today's broker history that is not one of ours, filled after the entry's own
  fill (both times the broker's), is adopted as the trade's exit order (filled, with the
  broker's price and fees; journal `sold-by-hand`, key the fill's client order id), so the result
  and the daily loss count the sale. Refused, with nothing changed, when: the symbol has no
  open trade or more than one; the trade holds no `quantity-mismatch:<trade>` fence (the
  broker agrees with our records); one of the trade's own orders can still act (a working
  stop or close: cancel it in the broker's app or wait); a broker read fails; the broker
  holds any of the symbol (a short is not none) or lists an open order in it; the entry's
  fill is not in today's history (a sale on an earlier day is not read); the hand sales do
  not add up to exactly what the trade holds by our records (its own exit fills deducted; an
  extra sale of the holder's own shares makes it ambiguous); or a hand sale has no order id,
  time, price, fees or an order type the bot knows, or one listed twice, or with a price
  of zero or below or negative fees. A `stop-rejected:<trade>` fence is cleared with the close
  only when it was set after the mismatch (stops refused for shares already sold); one set
  before clears after two more reconciles. A partial hand sale (the broker still
  holds some) is refused too. The apps ask it on a position whose
  `quantity-mismatch:<trade>` fence says the broker holds 0.
- **stop-bot**: a graceful stop, obeyed only when the bot is flat. The bot writes its stop
  marker (`<data_dir>/<[runtime] stop_marker_file>`), journals the command `done`, ends its
  loop at once (no strategy pass after it) and drains as on SIGTERM, status `stopped`, exit 0
  (run end cause `stopped (operator command <id>)`).
  Stop-bot is refused while any trade is not closed: a position open, or an entry working even
  with no fill yet. The cause is "N trade(s) open or entering; flatten first (or send
  emergency), then stop-bot": a broker stop is a DAY order and a stopped bot does not flatten
  at the session's flatten time, so a position (or an entry that fills during the drain)
  could go overnight unprotected. Nothing changes and the bot keeps running. Send emergency
  (it also cancels working entries) or flatten, wait until every trade is closed, then send
  stop-bot again.
  Checked first: stop-bot is refused while any trade has an exit requested or a closing order
  working (an operator flatten, an emergency, the session flatten), with the cause "a close is
  in progress; send stop-bot again after it completes": stopping then would leave an exit
  request that a later start would carry out without anyone asking. Commands the bot reads
  after an obeyed stop-bot, in the same pass, are refused ("read after stop-bot <id>: the bot
  is stopping"), never recorded done.
  **Modes** (backlog V4). With trades open, the body says what to do with
  them; without a mode the rules above stand unchanged. With nothing open a mode changes
  nothing: the stop is obeyed at once.
  - `{"mode": "close_and_stop"}`: in one journal write the bot asks every open trade to exit
    through the flatten path (exit cause `operator-flatten`; the engine records each closing
    order before its one send and never resends it), turns entry-stop on (cause `close-and-stop
    <id>`, so no new trade opens while closing) and journals the step `closing_positions`; then it cancels working entries.
    Refused with nothing changed when that flatten is refused (cause `flatten: <the flatten's
    cause>`). It runs in the bot, pass after pass, whatever the app does (closing the app or
    losing the connection changes nothing). Once no own trade is open: `positions_closed`,
    then the stop exactly as without a mode (marker, command `done` with cause `null`,
    `stopping`, drain, `stopped`), and its own entry-stop ends in the same write: after Start
    the bot may enter again. An entry-stop the operator set, before or while it closes, stays, and
    so does every other block. It ends `refused`, the bot running on with entry-stop on,
    as soon as a trade it began with holds an operator fence on itself or one of its orders,
    the engine's point of no further close without the operator. The cause says, one
    `; `-joined part per kind of fence, what is then true at the broker: `exit-refused`
    ("closing order refused for <trades>: the bot places their stop again; look in the Webull
    app"), `exit-not-filled` after `[orders] max_exit_seconds` ("closing order not filled for
    <trades>: it is still working at the broker and its shares are not under a stop; look in
    the Webull app"), `market-closed` at the session's close-order cutoff ("close not sent for
    <trades> outside the regular session: nothing was sent and the stop stays"), any other
    operator fence (`cancel-failed`, `replace-unresolved`, ...: "close held for <trades>
    (<fences>): look in the Webull app"), then "the bot keeps running and entry-stop stays on".
    A failed close is never resent. It also ends `refused` as soon as a trade it did not begin
    with is open ("trade(s) <trades> opened during close-and-stop: the bot keeps running and
    the closes already asked go on; send stop-bot again"). It has no time-out of its own: every
    close ends in a fill or one of those fences, and a close held by a condition that clears
    itself (a broker read, a Detail read, a quantity mismatch) is waited on as the session
    flatten waits on it, under that condition's own alert. Exit requests already made stay and
    finish on their own. A
    restart in the middle never resumes it: the restarted bot records it `refused` ("close-and-
    stop interrupted by a restart: the bot keeps running and entry-stop stays on; send stop-bot
    again") and runs on.
    While it runs, every other stop-bot is refused ("a close-and-stop is already running
    (<id>)"), and so is entry-stop off (the same cause), so no new trade opens while closing.
  - `{"mode": "leave_open"}`: stops at once without closing anything: the marker, the command
    `done` with cause "N trade(s) left open: nothing closes them; their broker stops are DAY
    orders", then the drain as on SIGTERM (it still cancels a working entry and keeps any fill
    under a broker stop). Refused while a close is in progress (cause as above). Nothing closes
    those positions afterwards: the stopped bot does not flatten, and the watchdog never sends
    an order (it holds read-only broker access) and never starts a bot while the stop marker
    exists (`watchdog-restart-refused`); it still alerts `bot-down-with-open-trade` and, after
    the flatten time, `watchdog-not-flat`. The broker stops are DAY orders and expire at the
    close.

  Progress: `status.stop_progress` (added after version 1 shipped; `null` while none) is the
  stop-bot this run obeyed or is carrying out: `{command_id, mode, step, since, open_trades}`,
  `step` one of `closing_positions`, `positions_closed`, `stopping`, `stopped` (in that
  order; a stop without closes starts at `stopping`), `since` when the step began and
  `open_trades` the bot's own trades not closed at the status time. Each step is also a
  journal row `stop-progress` keyed by the command id. A refused close_and_stop clears it;
  its record in `recent_commands` says why. The command's record appears in
  `recent_commands` when it is done or refused, not before.

  **"Bot stopped, N positions open"**: the last status a stopped bot wrote stays served (`stale`
  grows with its age): `bot_state` `stopped`, `stop_progress` with `step` `stopped`, and
  `positions`, the bot's own positions as its records last agreed with the broker
  (`freshness.last_broker_read_at`). The broker's own list, which also shows manual
  positions, is `GET /account` `positions` as of its `read_at`, with `matches_records`.
  Neither is refreshed while the bot is stopped: show their time, never a guess.

  Nothing restarts the bot job today, but its
  calendar start (`[runtime] bot_start_local` on `launch_weekdays`) would start it the next
  trading day. The marker stops that: while it exists preflight fails with cause
  `stopped-by-operator`, `tickr run` refuses (exit 3) and `tickr status` says so. To trade
  again: `tickr clear-stop` or Start; nothing else removes it, whatever the day or the number of
  restarts, and the same holds for entry-stop and its `off`. A start refused only by the marker
  raises no failure alert; the watchdog's `operator-hold` reminds of a stop, an entry-stop or `stops-refused` once
  a trading day. After `tickr clear-stop`, wait for the next scheduled start, or press Start in the apps. `tickr resume` and `tickr exit`
  still work while the marker exists.
- **emergency**: the apps' "Close all" (the positions header, backlog V4). Two steps in this
  order, each the existing handler and each journaled as a
  `command-step` row: cancel own orders (working entry orders only: one left working would open
  a position right after the close; what of it filled already is sold too), flatten all (exit
  cause `operator-emergency`). It neither pauses nor resumes entries: an entry stop set before
  stays set, and without one the bot may buy again at once, also the same symbol.
  `/commands/entry-stop` pauses entries, `close_and_stop` closes and stops the bot. Records
  from before this rule also name the step `entry-stop-on`. A step that refuses does not stop the others; the command is `done`
  with a cause listing every step, or `refused` with the cause of each refused step. Cancel own
  orders never cancels a broker stop: the flatten's exit path cancels a trade's stop only right
  before it sends the closing sale for the shares no live stop still covers, and restores
  protection whenever that sale cannot be sent. Cancelling the stops in step 1 would leave the
  position unprotected until the sale fills, so it is not done. After a crash in the middle the
  bot reads the command again and runs only the steps not yet journaled; if by then it is
  older than `[api] command_max_age_seconds`, nothing more is run and the command is recorded
  `refused` with the steps done and the steps not run.

#### Start-bot

`POST /commands/start-bot` is the one command the bot does not read: a stopped bot cannot.
The API runs `[api] start_bot_command` and answers `202 bot-start-v1`
(`requested_at`, `stop_marker_cleared`) when it exits 0:

- `python -m tickr.runtime --config
  /app/config/bot.toml request-start --cause start-bot`, which only writes the start request
  file `[runtime] server_start_request_file` under the data folder. The host's
  `tickr-bot-start.service` then runs `docker compose up -d --no-recreate` for the bot: a running
  bot container is never touched, a stopped one is started, a missing one is created
  (docs/deploy-server.md, "Bot start on the server"). On the server `202` means "request
  written", not "bot started": the host unit's status says whether the container started.

The bot job then runs exactly as a scheduled start: preflight first, which may still refuse
(no session today, token, disk); follow `GET /status` and the job log. Nothing runs inside the
API process, and nothing talks to the broker.

- Refused `409 conflict` (nothing changed) while a fresh status says the bot is `starting`,
  `running` or `stopping`. A stale or missing status proves nothing, so the start goes ahead;
  for a bot that does run, the start request does nothing.
- Refused `409 conflict` (nothing changed) while a live process is recorded in the bot's lock
  file (`tickr.lock` under `data_dir`): a fresh `stopped` is written before the process has
  ended, and `tickr trade` holds the same lock. The start would do nothing, or the job
  would end on `AlreadyRunning`, with the owner's stop already gone. On the server the API's
  container does not share the bot's pid namespace, so this check cannot see the bot's pid
  there; the start request is still safe because its host unit never touches a running bot
  container.
  A crashed bot leaves its pid in the file; should the system reuse that pid for another process,
  Start answers `409` until that process ends. A lock file that cannot be read is `503`.
- The operator stop marker left by stop-bot is removed first (pressing Start is the decision
  to trade again, as `tickr clear-stop`), because preflight refuses while it exists. If the
  command then fails (`503`, cause with the exit code, the exception or the timeout
  `[api] start_bot_timeout_seconds`), the marker stays removed and the cause says so: the next
  scheduled start runs. A marker that cannot be removed is `503` with that cause, and nothing
  runs. Removing it is written to the API log with the time. A `stop-bot` still waiting in the
  inbox is withdrawn first (`tickr clear-stop` does the same), or the started bot would obey it;
  the bot records it in `recent_commands` as `refused` once it runs. If it cannot be withdrawn, the
  marker stays too; a waiting `entry-stop` on stays:
  Start never resumes entries.
- Starts run one at a time across both listeners, under their own lock, so a slow start
  command never holds back a queued command such as emergency or flatten.
- `503 unavailable` without running anything when `start_bot_command` is empty (the demo,
  which sets it empty so it can never start the real bot job). On the server a missing control
  folder makes `request-start` exit 1 (`control-folder-missing`): `503` with the exit code.
- An `Idempotency-Key` is checked for its form only: a repeat is harmless.

Stopping stays `POST /commands/stop-bot`: the bot drains itself and is refused while any trade
is not closed, which a SIGTERM would not check.

#### Idempotency-Key

Every `POST /commands/*` takes an optional `Idempotency-Key` header: 1-128 characters from
`A-Z a-z 0-9 . _ : -`, else `400 bad_request`. Keys are case-sensitive. The first request with
a key queues the command and the API remembers the key with its `202` answer for
`[api] idempotency_key_ttl_seconds` (in `<data_dir>/<commands_dir>/idempotency/`, one file per
key, named by the key's SHA-256; written atomically with fsync; expired files are deleted when a
new key is stored). Within that lifetime:

- the same key with the same command (kind, and the symbol of a flatten) answers `202` with the
  first answer, byte for byte, and queues nothing, also after the bot consumed the command and
  also when the inbox is full;
- the same key with another command answers `409 conflict` and queues nothing;
- an unreadable record of the key answers `500 internal` and queues nothing.

`GET /commands/receipt` with the same header reads the key's record without queuing or storing
anything: `200 command-receipt-v1` with `queued: true` and the first answer as `accepted`, or
`queued: false` and `accepted: null` when no command was queued with the key within its
lifetime; an unreadable record answers `500 internal`, never "not queued". The apps use it
when a send's answer was lost (timeout, dropped connection): they keep the key, show the
outcome as unknown and read the receipt until it says queued or not, instead of sending again
under a new key (two commands). It reads under the same lock as the send, so a send of that key
in progress is seen whole or not at all. The crash window below (command file written, key not
yet) reads as "not queued" although the command is in the inbox: the safe side, since a second
send is tolerated and a receipt never claims a command that was not queued.

After its lifetime a key is new again. The lifetime must be above
`[api] command_max_age_seconds` (checked at startup), so a repeat can never queue a second copy of
a command the bot may still execute. The command file is written before the key: if the API dies
between the two, a repeat queues the command again, which every command tolerates (exit requests,
the entry-stop fence and entry cancels are idempotent; a second stop-bot only writes the marker
again).

### Broker keys and live trading

The contract for per-environment broker keys entered on the site and for turning live trading
on from any signed-in app. GET /broker is served now; entering and changing keys
is built and off; the live trading routes answer `404` until an environment that requires owner
authorization is enabled and takes its keys from the site.

- **GET /broker** answers `broker-v1`: per environment (its `[broker]` name) an `active` key and
  a separate pending `change`. Neither carries the key, the secret or the full account id:
  `key_last4`, a masked `account_label` and a `generation` (counts activations). `active` and
  `change` both null is a disconnected environment. `change.kind` is `replace`,
  `remove_when_flat` (waits until the broker shows no position, no working order and no unknown
  outcome) or `remove_now`; `change.state` is `waiting_flat`, `restart_pending`, `applying` or
  `refused`. The active key keeps trading until a change completes. `live_ready` (a checked key
  with a chosen account) and `live_on` are null unless `real_money` is true.
  Today the bot (`runtime/broker_keys.py`) writes it to `[api] broker_file` when it changes, for
  the key it was started with: `generation` 0 for one from its env file, `change` and
  `account_digest` null. For an environment with a `credential_state_file` the API adds what the
  key state says (`api/brokerview.py`), so the row is right while no bot runs too: the connected
  key (`checking` until a bot has read with it), the change under way and the digest. A first key
  is a `replace` with no `active`. During a replacement `active` stays the key the bot still runs
  until it runs the new one; `live_ready` and `live_on` are false until a change is over. Before
  any bot wrote its file only the environments with a `credential_state_file` have a row. An
  unreadable key state is `503`. The running
  environment's key is `working` while the reads of its account list succeed (`checked_at` the
  latest), `checking` before the first or while they fail; a key refused at the start stops the
  bot in its preflight, so `refused` is not written yet. Another environment's key is
  `checking`, never checked, with only the mask as `account_label`; without all of its variables
  it is disconnected. `live_ready` is a working key of the running environment
  whose latest list has the account in use (and no chosen account missing), `live_on` its
  open `trading_gate()`. For an environment with the live trading switch the API says both itself
  (`api/livetrading.py`), with `live_state` and `limits_to_confirm`; `live_ready` is then a
  connected key with a valid authorization for it. The API holds no credential, so a stopped bot leaves the last file: a
  reader checks `/status`. A failed write is journaled `broker-write-failed` once per stretch.
- **POST /broker/key** (`[api] web_broker_keys_enabled`, on as shipped; it takes a key for an
  environment with a `credential_state_file`, `sandbox` today) hands one step of a key
  change to the credentials worker (`docs/broker-keys.md`, `api/keyrelay.py`). Only the site's
  page reaches it, as a `request` on its live socket; over HTTP and from an app it does not
  exist. The body has exactly these text fields, always with `environment` and `grant`:

  | `action` | Also | `grant` from `POST /auth/v1/broker/grant` | Answer |
  |---|---|---|---|
  | `create` | `envelope`: the sealed key | `grant` for `create` | `attempt` |
  | `read` | | `read_grant`, may be used again until it expires | `attempt`, `generation`, `pending` |
  | `select` | `handle`: a choice of the attempt | `grant` for `select` | the new `generation` |
  | `remove` | (the grant says now or when flat) | `grant` for `remove` | all null |

  `200` `broker-key-answer-v1`, also when the worker refused: `refused` then has a `code` for the
  page's own words and the worker's `text`, and nothing was done. `400`: the body is none of these.
  `503`: no answer. The page never sends the same request again, because its grant is spent: it
  reads what came of it. While an attempt is `pending` or a change is under way it asks with
  `read` every few seconds; the worker asks the broker at its own pace whatever the page does.
  An accepted change raises the `risk-command-used` alert, and so does one whose answer was lost,
  because it may have been carried out.
  `owner` in GET /broker is the tickr.bot account the asking device signed in with; the page
  seals the key for it. Null on the local port and for a paired device.
- **Step-up key** (served now). At sign-in (`POST /session`) the app may add `step_up_key`: base64 of a
  P-256 public key (X9.63 uncompressed, 65 bytes) held in the Secure Enclave and usable only
  after Face ID or Touch ID, with no passcode fallback. `session-v1.step_up_key` says whether the
  server registered it. It is never registered on its own route, so a stolen refresh token
  cannot add one; a new key needs a new sign-in, and a sign-in without one leaves the device
  with none. A refresh keeps it. A device without biometry registers none and cannot turn live
  trading on. A public key
  does not show that it lives in the Secure Enclave, so the app adds `step_up_attestation`:
  `{"key_id", "object"}` (base64) from Apple's App Attest (`DCAppAttestService.generateKey`, then
  `attestKey`) with `clientDataHash` = SHA-256 of the UTF-8 text `tickr-step-up-key/v1`, a newline,
  `step_up_key` as sent, a newline, `grant` as sent. The grant is signed for one sign-in and
  redeemed once, so it is the server's challenge. `api/attest.py` checks the proof as Apple
  describes; one that does not hold never stops the sign-in, a malformed or empty one is `400`
  and spends no grant (without a proof, leave the field out). `session-v1.step_up_attested` says
  whether it held: with `[api] step_up_attested_only` live trading is turned on, and its limits
  confirmed, only from a device where it did (`403 biometric_required`, `step_up_unattested`);
  turning it off never needs it. Macs have App Attest from macOS 27.
- **POST /commands/challenge** (served now, remote port) with exactly `{"kind": "live-on"}`
  answers `command-challenge-v1`: a one-use `challenge` (base64url of `[api]
  step_up_challenge_bytes` random bytes) and its `expires_at` (`[api]
  step_up_challenge_seconds` later). A device holds one open challenge; a new one replaces it,
  and a sign-in, a sign-out or a refresh that signs the device out voids it, as does a
  restart. A device without a step-up key gets 403 `biometric_required`
  (`step_up_key_missing`). Nothing is queued.
- **Live trading** (`api/livetrading.py`, the switch itself is in `docs/live-control.md`):

  | Route | Body, texts | Answer |
  |---|---|---|
  | `POST /live-trading/intent` | `environment` | `live-intent-v1`: the text to sign |
  | `POST /live-trading/confirm` | `environment`, `intent_id`, `signature` | `broker-v1` |
  | `POST /live-trading/off` | `environment` | `broker-v1` |

  The first two need a signed-in device with a step-up key (`403 biometric_required`). The app
  shows the intent's `limits`, asks for Face ID or Touch ID, signs the UTF-8 bytes of `message` as
  they are (ECDSA P-256 SHA-256, DER, base64) and sends the signature before `expires_at` (`[live]
  confirm_seconds`). A newer intent replaces an older one, and each is spent by its first valid
  signature. When a limit, the key, the account, the authorization or the sign-in changed in between, the
  answer is `409` `confirmation_stale` and nothing is turned on: ask again. After a lost answer
  the app reads GET /broker.

  `live_state` in GET /broker is `off`, `starting` (the bot moves there once no paper trade is
  open), `on`, `limits_changed` or `turning_off`. While `limits_to_confirm` is true the same two
  requests confirm changed money limits; `confirms` says what the signature is for. In
  `limits_changed` nothing new is bought until then. A change that waits for the next trading day
  can be confirmed ahead (`next_limits`, in force from `next_from`), so that day starts without a
  stop. `changed` names the settings keys of the limits that differ from the confirmed ones, or
  from today's; empty when that is not known.

  Refusals (`409`): `authorization_missing`, `not_owner`, `live_already_on`,
  `live_still_ending` (what an earlier key, account or authorization opened is not closed yet),
  `sign_in_too_old`,
  `confirmation_unknown`, `confirmation_used`, `confirmation_late`, `confirmation_stale`,
  `step_up_invalid`; `503` `live_switch_unreadable`, also when the
  next trading day's limits cannot be told. Turning it on raises the
  `risk-command-used` alert.

The command kinds `live-on` and `live-off` and POST /commands/challenge are from before these
routes and turn nothing on: the bot refuses both kinds as `not_for_bot`.

`settings-v1.decider_trained_at` is when the deciding model bundle was trained; null for a
strategy, and for the model until the bot records its loads.

## Bot side

- Status: after each loop step that changes what `/status` shows, the bot calls
  `contract.write_status(path, StatusV1(...))` (temp file + fsync + rename).
- Account: after each successful reconciliation the bot calls
  `contract.write_account(path, AccountV1(...))` (`runtime/account.py`), the same way. Before
  that it journals `reconcile-checked` when due (`record_reconcile`, see "Clean day").
- Run facts: facts of the running bot that change seldom (`protection_in_force`, the active
  strategy's `settings_version` and those of the trades the status shows, the loss locks'
  `realized_loss_week_usd` and `stop_out_streak`) live in their
  own `run-facts-v1` file (`[runtime] run_facts_file`), not in status.json, which keeps the shape a
  reader from before them accepts (it refuses unknown keys, and the watchdog takes an unreadable
  status file as a bot not running). The bot calls `contract.write_run_facts` (temp file + fsync +
  rename, like status) at its start, after each adoption of a tightening (journal row, then
  the adoption, then the file), when the settings versions of the trades the status shows
  change (a trade closed today first shows) and when a loss lock count changes (both checked as
  status.json is written), never per pass. A failed write never stops the loop nor undoes the
  adoption and is never retried: it is journaled once per stretch of failures
  (`run-facts-write-failed`). The file carries `run_id`; GET /status shows its facts only when it
  matches the `run_id` of status.json, so a stale (previous run), missing or unreadable file shows
  an empty `protection_in_force` and null settings versions. Limitation: when the write after an
  adoption fails, the file this run wrote earlier stays, so GET /status keeps showing the values
  from before that adoption as in force (with their old `adopted_at`) until a later write
  succeeds; new entries are already admitted under the adopted values, and the journal
  (`protection-adopted`, then `run-facts-write-failed`) is the record of what is in force.
- Commands: the bot calls `contract.read_commands(inbox, now, command_max_age_seconds)`. Each item
  is a command or a refusal (unreadable file, expired, dated in the future). For each item the bot
  journals it in one transaction, acts if it is a command, then calls `contract.retire_command`
  (moves the file to `<commands_dir>/processed/`). If the bot crashes between journal and retire,
  the file is read again: a `command_id` already in the journal is retired without acting.
  Commands older than `[api] command_max_age_seconds` are refused, never executed late, except
  those of `contract.HELD_KINDS` (`entry-stop` on, `stop-bot`; see "Commands" above), returned
  with `late` set. A refusal that carries its command (a superseded `entry-stop` on, a withdrawn
  `stop-bot`) is recorded as that command's outcome, `refused` with the cause. Withdrawn commands
  wait in `<commands_dir>/withdrawn/` until the bot reads and retires them.
- Emergency steps are journaled one by one (`command-step`, keyed by `command_id`) and the
  command record comes last, so a command read again after a crash finishes only its missing
  steps.
- A stop-bot's steps are journaled as `stop-progress` rows (keyed by `command_id`); a
  close_and_stop is carried out by `Service.carry_out_stop` on every loop pass, and one whose
  latest step is before `stopping` with no command record is recorded refused at startup.
