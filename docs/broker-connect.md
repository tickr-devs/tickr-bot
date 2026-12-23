# Other people's broker access

How the bot may trade a user's account without a leak of one part giving away everyone's money
(backlog W7). This is a design: nothing in it is built. It extends
[broker-keys.md](broker-keys.md), which covers the owner's own key pair.

## The choice

Users connect through Webull's Connect API (OAuth). They sign in on Webull's page, choose what to
allow, and Webull gives us a permission that can be ended. We never see their Webull password or an
app key.

A user's own app key is not accepted. Webull issues those for a natural person's own trading, the
key does not expire by itself, and a leaked one has to be reset by hand. It becomes an
option only if Webull allows it in writing.

What Webull documents (read December 2026):

| Item | Value |
|---|---|
| Authorization code | valid 60 seconds |
| Access token | valid 30 minutes |
| Refresh token | valid 15 days; each use gives a new one |
| Permissions | set when the application is registered |
| Ending a permission at once | not documented; asked in O3 |

## Who holds what

| Process | Reachable from the internet | Holds |
|---|---|---|
| The user's browser | – | Webull's page; nothing of ours to steal |
| Gateway | yes | The authorization code while it passes it on |
| Credentials worker | no | The application's secret; every refresh token, sealed |
| A user's bot | no | That user's access token, in memory |
| Database copies and backups | no | Sealed refresh tokens only |

- The worker accepts requests on a local socket and connects out to Webull's hosts only.
- Each refresh token is sealed with a data key of its own user. The data keys are wrapped by a key
  in the cloud key service that only the worker may use and nobody can export. The seal names the
  user, the environment and the generation, so a record moved to another user does not open.
- The bot asks for a token with its lease ([cloud-bots.md](cloud-bots.md)). It can get the token of
  its own account and no other.
- No token, code or account number is written to a log, an alert, a crash report or the database of
  a bot.

## Connecting

1. The user confirms with a fresh passkey. The worker makes a random `state` for this user and this
   attempt, usable once, valid for a few minutes.
2. The browser goes to Webull with it. The user signs in and allows access there.
3. Webull sends the browser back with the code. The gateway checks that the session is the one that
   started and passes code and `state` to the worker.
4. The worker checks `state`, exchanges the code with the application's secret and seals the
   refresh token.
5. The worker reads the account list and the balance. It sends no order.
6. The user picks the account. The connection starts on paper if Webull offers paper accounts
   through Connect. Live trading takes a second passkey confirmation and starts next session.
7. A mail and a push say that a broker was connected, with a link to disconnect.

The code passes through a process the internet can reach. Alone it is useless: the exchange also
needs the application's secret. If Webull supports PKCE, the worker keeps the verifier too.

## Keeping the access alive

- One process refreshes: the worker. It starts long before the access token ends, so a failed try
  leaves time for another while the bot still trades.
- A refresh token is replaced on each use. The worker records that a refresh is under way before the
  call and stores the new token before it uses the new access token. If it stops in between, the
  outcome is unknown and the old token may be dead. Whether Webull accepts the old one for a grace
  period is asked in O3; without one, the user has to connect again.
- A stopped bot's access is refreshed too, well inside the 15 days. Otherwise a pause of two weeks
  would silently disconnect the user.
- When the access cannot be renewed, new entries stop at once and the user gets an urgent alert. In
  the regular session the broker's stops stay in place. Outside it the bot sells what it holds while
  the last access token still works, because after that nobody watches the stop.

## Disconnecting

- The user can end the access in the app, on the site or at Webull. All three are shown to them.
- With no position open, the worker deletes the refresh token and its data key and asks Webull to end
  the permission, if Webull offers that call.
- With a position open the user chooses: close it first, or disconnect now and look after it alone.
  The screen says which stops stay at the broker.
- An access token already given out lives up to 30 minutes. The bot is stopped at once, so nothing
  of ours uses it.

## If something leaks

| What leaks | What the thief can do | What we do |
|---|---|---|
| A database or a backup | Nothing: the tokens in it are sealed | Replace the wrapping key, look for how it got out |
| One bot's memory | Trade one account for up to 30 minutes | Stop that bot, end that user's access, call the user |
| The gateway | Read what passes through and send commands as signed-in users; no broker token | Take it offline. Bots and broker stops go on. End all sessions |
| The application's secret | Little without tokens or a fresh code | Have Webull replace it; refreshes stop until then |
| The worker | Trade every connected account | The worst case, below |

**The worker is taken over.** One command, prepared and rehearsed, does four things in this order:
stops new entries everywhere, stops the worker, takes away its right to use the wrapping key, asks
Webull to switch the application off. Stops already at the broker stay. Users are told what
happened and how to end the access at Webull themselves.

Registered advisers have legal deadlines for telling customers about a leak of their data. The
lawyer confirms which apply before the first user connects.

## Alarms

Each one goes to the operator at once:

- the worker opens more tokens than there are running bots, or opens one for a stopped bot;
- a token is asked for with an old lease or for another account;
- the wrapping key is used by anything but the worker;
- the broker shows an order in a user's account that neither the bot nor the user's own app placed,
  where Webull says which app placed it;
- many failed connections or disconnections within an hour.

## What limits the damage even then

- The application asks for account reading and stock orders only. No withdrawals, no transfers, no
  options, no margin change. Whether Webull can enforce each of these is asked in O3.
- The bot's own limits per trade, per day and per position still apply to orders sent through it.
- If Webull can bind the application to fixed addresses, a stolen token does not work elsewhere.

## Before the first user

1. Webull's written answers (O3) and an approved application.
2. The worker, its socket and the sealed store, tested with the sandbox application.
3. Tests that ask for another user's token on every path, and a test that stops the worker between
   a refresh and its storage.
4. A rehearsal of the worst case on paper accounts, with the time it took written down.
5. An outside security review of the worker, the gateway and the fleet.
6. The sign-in, connect and disconnect screens, approved as a mockup first.
