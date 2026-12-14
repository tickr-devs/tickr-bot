# Broker interface

The bot trades through one broker adapter behind `tickr.broker.base.Broker`. Market data does
not come from the broker (it comes from Massive); the adapter carries only trading: account and
balance, positions, open orders, Detail, order history and cash activities, place, cancel,
stop replace, and the tradability check where the broker has one. Only the adapter imports its
broker's SDK.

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
| `display_name` | the broker's name in operator texts and the apps | the adapter (`capabilities.name`) |
| `client_order_id_max_length` | longest client order id the broker takes | the engine and the adapter |
| `open_orders_per_read` | open orders one open-orders read lists | `tests/test_config.py` (slots must fit) |
| `history_fill_max_pages` | order-history pages one engine fill read takes | the adapter's `order_history` and the route-limit check at load |

The probe settings of a broker live under its profile, `[brokers.<name>.probe]`. `[probe]` keeps
what is not a broker's: the evidence folder and the Massive overnight probe (`prev_day_*`).

A broker without an adapter is refused at load (`config.BROKER_PROBES` lists the brokers the
code has an adapter for).

## Keys

Broker keys and tokens live only in processes that no one can reach from the internet: the bot,
its start checks and the credentials worker. The API and the sign-in service hold none.
