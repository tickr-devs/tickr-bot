# One bot per user in the cloud

How many people can each have a bot of their own (backlog W6, P3, P4). This is a design: nothing in
it is built, and today's server runs one bot for one account. How a user's broker access is kept
is in [broker-connect.md](broker-connect.md).

## The choice

Each user gets their own copy of today's bot: one process, one broker account, one settings file,
one data folder. The bot itself does not learn about users. Around it are three new parts, each
with one job:

| Part | Copies | Job | Reachable from the internet |
|---|---|---|---|
| Gateway | one | Checks who is asking and passes the request to that person's API | yes |
| Bot, API and watchdog | one set per user | Trades one account and serves its data | no |
| Market process | one | Holds the only market-data connection and the model; sends prices and decisions to every bot | no |
| Fleet | one | Creates, starts, stops, updates and deletes the sets | no |
| Credentials worker | one | Holds the broker access; gives each bot a short-lived token | no |

One process for all users was rejected. A crash, a memory leak or a wrong account number in it
would reach everyone's money at once, and every table and every order path would need a user column
that is safety-critical. Separate processes keep the tested trading code as it is.

## What separates two users

- **Linux user and folder.** Each set runs under its own uid. Its folder holds its settings,
  database and logs, and no other set can open it.
- **Network.** A set has its own network namespace, not `network_mode: host` as today. It can reach
  the broker, the market process and the credentials worker. Two sets cannot reach each other.
- **Secrets.** A set holds no long-lived secret: no market-data key, no refresh token, no signing
  key. It holds its own broker access token in memory.
- **Limits.** Memory, CPU, disk space and open files are capped per set. One set cannot starve
  another.
- **The gateway decides whose data it is.** It takes the account from the signed session, never from
  the address or the body of a request, and picks the set from it. A set also checks that the
  account is its own, so a wrong route is refused twice.

## The market process

The stocks plan allows one WebSocket connection; a second one closes the first
(`src/tickr/model/stream.py`). Many bots therefore cannot each connect. One process connects and
sends on:

- quotes and trades for the symbols a bot asked for, minute bars and the day's lists;
- the acknowledgment and gap state of each symbol, so a bot refuses to act on a gap exactly as
  it does today;
- the model's decisions, computed once, if every user trades the same model. Each bot then applies
  its own user's limits. A model per user would add its memory and computing time to every set.

A bot tells the market process which symbols it holds, never how many shares or whose they are.

Sharing it has two costs that need an answer before the second user:

1. **One failure reaches everyone.** Outside the regular session a bot that sees no price sells the
   position (`watch-blind`). A dead market process would make every bot sell the same stocks in the
   same minute. It needs a standby that takes over within the time the bot allows for a missing
   book. If the plan does not allow a standby connection, positions outside the regular session
   stay switched off for users.
2. **Everyone gets the same signal at once.** Many equal orders in a thin stock push its price
   against the users. The total the fleet may buy in one stock needs a ceiling measured from that
   stock's traded volume, and the order in which users are served has to rotate so that nobody is
   always last.

## Life of a user's bot

The fleet keeps the wanted state of each set in its own database and works towards it. One command
per set runs at a time, under a lock.

| State | What runs | Leaves it by |
|---|---|---|
| `invited` | nothing | the person signs in and connects a broker |
| `paper` | the set, on a paper account | the person turns live trading on, or the trial ends |
| `live` | the set, on the real account | pause, unpaid subscription, cancellation |
| `closing` | the set, without new entries | the account shows no position and no order of the bot |
| `stopped` | nothing; the folder stays | start again, or deletion |
| `deleted` | nothing; the folder and the broker access are gone | – |

- **Start.** The credentials worker gives a lease for the account, the start checks run, the bot
  compares its records with the broker, then entries open. A failed check leaves the bot stopped
  with the reason shown in the app.
- **Stop.** In the regular session the broker's stops stay. Outside it only the bot watches the
  stop, so with a position open the app offers "close all, then stop"; a plain stop is refused.
- **Unpaid or cancelled.** The set goes to `closing`: no new entries, and open positions are managed
  until they are closed. A position is never dropped or sold early because of a payment.
- **One bot per account, always.** Two copies of one bot would buy twice. The lease carries a
  rising number; the worker gives a token only to the newest holder. After a host failure the old
  lease has to run out, and the old token with it, before another host starts the bot.

## Updates

- An update needs three facts read from the broker: no position, no working order, no order with an
  unknown outcome. It runs outside the trading day, 20:00 to 04:00 New York time.
- Order: stop the set, copy its database, start the new image, migrate the database, run the start
  checks, compare with the broker. If a step fails, the old image and the copy come back.
- Images go out in waves: one internal set for a full trading day, then a few users, then the rest.
  A wave stops at the first failed start.
- A set that is not flat keeps its version and is tried again the next night. Two versions
  therefore run side by side, and the market process has to serve both.

## Size and cost

Measured on today's server: the bot uses about 350 to 570 MB and the API about 450 to 560 MB. A set
needs about 1 GB, so memory decides how many users fit on a host, not the processor.

The API is the first thing to shrink. Its memory is spent once per user and holds no trading
state. The number of users per host, and with it the monthly cost, is set after a run with ten sets
on paper accounts for a full trading day. Starting any machine needs its cost approved first.

## What the operator can see

- Health of each set: state, version, memory, last successful broker read, open alerts.
- Not by default: positions, trades and results. Opening them for support needs the user's consent
  for that case and leaves a record the user can see.
- Logs carry a set number, never an e-mail or a broker account number.
- When a user leaves, the broker access is deleted at once. How long trading records must be kept
  by law is a question for the lawyer; until it is answered, nothing is promised to users about it.

## Order of work

1. Split the market process from the bot, for the one bot that exists. It proves the fan-out with
   no new users and can be switched back.
2. Run a set with its own uid, folder and network namespace on the existing server.
3. Lease and short-lived tokens from the credentials worker ([broker-connect.md](broker-connect.md)).
4. The fleet with start, stop and update for two paper sets of one owner.
5. The gateway, with tests in which one account asks for another's data on every route.
6. Ten paper sets for a full day: memory, delay from a price to an order, a killed host, a killed
   market process.
7. Invited users on paper accounts.
8. Live accounts.

Steps 1 to 6 need no other person's data. Step 7 needs the broker's written yes to third-party use
(O3) and the market-data licence for a business (W15). Step 8 also needs the legal work of F4.
