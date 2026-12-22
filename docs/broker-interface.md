# Broker interface

The bot trades through one broker adapter behind `tickr.broker.base.Broker`. Market data does
not come from the broker (it comes from Massive); the adapter carries only trading: account and
balance, positions, open orders, Detail, order history and cash activities, place, cancel,
stop replace, and the tradability check where the broker has one. Only the adapter imports its
broker's SDK.

The Webull adapter is the package `tickr.broker.webull`: `wire` (Webull's vocabulary, the
`Transport` boundary, the tolerant readers and the order bodies, no I/O), `adapter`
(`WebullBroker` and the instrument reads), `events` (gRPC trade events), `sdk` (the SDK transport)
and the package itself (the factories built from config). Only `sdk` and `events` import the
SDK, and only lazily. `tickr.broker.registry` maps a broker name to its adapter package
(`ADAPTER_PACKAGES`) and returns the active environment's (`adapter(config)`); the CLI and the
runtime build every broker through it and never name a broker.

One running bot trades with one broker and one account. An environment names its broker:

```toml
[environments.sandbox]
broker = "webull"
```

## Profile

Every broker has a profile, `[brokers.<name>]` in `config/bot.toml`, with the facts of that
broker that code outside the adapter depends on. Each value is proven by a probe of that broker
(Webull's: `docs/webull-facts.md`); a value without a probe takes the strict side. The adapter
carries the profile as `Broker.capabilities` (`BrokerCapabilities`), so the engine asks the
broker it trades with instead of knowing which broker that is.

| Key | Meaning | Read by |
|---|---|---|
| `display_name` | the broker's name in operator texts and the apps ("close it in the Webull app") | the engine (`Engine.broker_name`), the watchdog, the service and the alerts |
| `client_order_id_max_length` | longest client order id the broker takes | the engine and the adapter |
| `open_orders_per_read` | open orders one open-orders read lists | `tests/test_config.py` (slots must fit) |
| `history_fill_max_pages` | order-history pages one engine fill read takes | the adapter's `order_history` and the route-limit check at load |
| `stop_listing_polls` | open-orders reads a new stop may be missing from after its place answer | the fills-together check at start (`runtime.jobtimes`) |
| `row_price_step` | price step (a power of ten, at most 1) the broker's order rows show stop, limit and fill prices at, rounded half up | the engine (row checks, the regular stop trail's target) and the exact-fill check (`capabilities.shown_price`) |
| `refuses_identical_stops` | a stop identical to a working one is refused as a duplicate | the engine: an equal stop piece is split or moved a tick only then |
| `replaces_stops` | a working stop's price changes on a replace request | the load check: `[session] regular_stop_trails` needs it |

Operator texts (fences, alerts, command refusals) name the broker from `display_name`. The API
reads them into codes whatever that name is (`api/reasons.py` matches any name there) and passes
the name as the code's `broker` param; GET /status carries it as `broker_name` (from the run
facts), for the apps' own texts.

What the engine still assumes of every broker, and why that stays safe: no broker stop acts
outside the regular session (outside it the bot-watched stop protects, which needs nothing of
the broker but a marketable LIMIT), and a replace may answer with the same order or a new one
(both are handled).

How the adapter connects in one environment (hosts, credential variable names, token folder,
request limits, pages) lives under the broker too, one table per environment that trades with
it: `[brokers.webull.sandbox]`, `[brokers.webull.production]` (`Config.webull_connections`,
the active one `Config.connection`). `[environments.<name>]` keeps only what any broker shares:
`broker`, the trading gate (`trading_enabled`, `requires_owner_authorization`,
`authorization_file`) and the broker keys entered on the site (`credential_state_file`,
`generation_variable`). A missing connection table, or one for no environment trading with the
broker, is refused at load.

The probe settings of a broker live under its profile, `[brokers.<name>.probe]`. `[probe]` keeps
what is not a broker's: the evidence folder and the Massive overnight probe (`prev_day_*`).

A broker without an adapter is refused at load (`config.BROKER_PROBES` lists the brokers the
code has an adapter for).

## Keys

Broker keys and tokens live only in processes that no one can reach from the internet: the bot,
its start checks and the credentials worker. The API and the sign-in service hold none.
How a key entered on the site gets there: `docs/broker-keys.md`.
