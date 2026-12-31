# The shared market feed (tickr-feed)

One process holds the one Massive stocks connection an individual plan allows and serves several
bots from it. It is a temporary piece for paper testing with more than one bot, ships switched off,
and is removed by pointing each bot back at Massive.

```
Massive  <- one connection, one key ->  tickr-feed  <- Massive's protocol, one token each ->  bots
```

## Limits

- **Paper accounts only** for every bot but the first. It is replaced before another user trades
  real money: by a Massive plan per user, or a plan or permission that covers all of them.
- **One failure reaches every bot.** When the feed or its connection stops, no bot has prices.
  Outside the regular session a bot that sees no price sells its position (`extended_blind_seconds`).
- After an upstream drop a bot is without prices for Massive's release pause and its own (30 s each,
  running at the same time), then the login.
- Flat files (`[massive] files_host`, read by the model and by the previous-closes check) do not go
  through the feed.

## What a bot sees

Exactly Massive's protocol, so no trading code differs:

| Event | What the bot gets |
|---|---|
| Subscribe | Massive's acknowledgment, never earlier than Massive gave it |
| Upstream drop | its own connection closes; its gap handling runs as for a Massive drop |
| Massive refuses the plan or key | the same status and text, then the connection closes |
| It reads too slowly | its connection is cut; the other bots are not delayed |
| A second connection with the same token | the older one ends with `max_connections` |
| Every symbol's trades or quotes (`T.*`, `Q.*`) | `error`: not carried |
| REST | Massive's answer and status, on the paths `[massive] rest_paths` lists |

The feed knows which symbols a bot follows. It never learns positions, orders or accounts.

## Turning it on

Each step on a server is the owner's.

1. The server has a `tickr-feed` account, and the HTTPS proxy serves `[server] public_host` to
   `127.0.0.1:8780`, open only to the bots' servers (tickr-infra `ops/aws/bot`, "Shared market feed").
2. `python -m tickr.feedshare new-token --out <file>` once per name in `[bots] names`. The feed's env
   file holds Massive's key as `TICKR_FEED_MASSIVE_KEY` and each `TICKR_FEED_TOKEN_<NAME>`.
3. Set `[server] enabled = true` and start `ops/feedshare/compose.yaml`. Stop the first bot before
   this: while it still connects to Massive itself, the two end each other's connection.
4. In each bot's `[massive]`, set `api_host` and `stream_host` to the public name, and its
   `MASSIVE_API_KEY` to its own token. Start the bot.

Back: stop the feed, restore the bot's two hosts and Massive's key, start the bot.

## Measured

On a development machine, 10,000 quotes a second for 20 s to two bots (all of them to one, about
60% to the other): 31 MiB of memory and 8% of one core. Measure it again on the server with a real
open before relying on it.
