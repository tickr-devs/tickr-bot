# Webull facts

What we know about Webull OpenAPI, with the source of each fact. Ported from the old `Trading` project (2026-11-14).
Sources: **SDK** = webull-openapi-python-sdk 3.0.3 source (3.1.4, the pinned release, differs in the `core` and `trade` code Tickr runs only by masking credentials in the SDK's own logs); **docs** = developer.webull.com (as read on the date given); **probe** = observed on our Sandbox account.
A fact marked UNPROVEN must not be relied on by trading code until a probe proves it.
Questions for Webull support that these facts leave open: `docs/webull-questions.md`.

## Hosts, credentials, auth
- Production hosts (SDK): `api.webull.com`, `data-api.webull.com`, `events-api.webull.com`. Sandbox hosts (docs): `api.sandbox.webull.com`, `data-api.sandbox.webull.com`, `events-api.sandbox.webull.com`. Ports: HTTPS 443, MQTT 1883 (TLS), gRPC 443. Probe: only allowlisted hosts were contacted.
- Credentials by environment variable NAME: Sandbox `WEBULL_SANDBOX_APP_KEY`, `WEBULL_SANDBOX_APP_SECRET`, `WEBULL_SANDBOX_ACCOUNT_ID`; Production `WEBULL_APP_KEY`, `WEBULL_APP_SECRET`, `WEBULL_ACCOUNT_ID`. Separate token directory per environment.
- Requests are HMAC-signed by the SDK. Token states PENDING / NORMAL / INVALID / EXPIRED. PENDING requires the owner to confirm in the Webull app within about 5 minutes (SDK). Sandbox reported token checking disabled; Production requires it (probe 2026-11-01).
- SDK HTTP defaults: connect 5 s, read 10 s; GETs auto-retried up to 3 times, POSTs not (SDK `core/data/retry_config.json`).
- A key that is not accepted (UNPROVEN): Tickr takes HTTP 401 or 403 on `/openapi/config`, the token calls and `/trading/accounts/list` as Webull's refusal of the App Key and secret (`broker/webull/keycheck.py`); every other status is no verdict. Not probed: which status and `error_code` a wrong key, a wrong secret and a revoked key get on each of these calls, and whether 401 or 403 also comes for something that is not the key (the server's address not on the key's allowlist, a rate limit, a missing permission). Probe (Sandbox, read only, before keys may be entered on the site): the four calls with one character of the secret changed, then of the key; record status and `error_code`, never the values.

## Market data: none read from Webull
Tickr reads no market data from Webull: lists, profiles for discovery, bars, quotes and trades come from Massive
(the stream and its REST reads), and the manual probe commands take their quotes from Massive's last NBBO
(`data/massive_quote.py`). The Webull market-data routes (screeners, snapshot, bars, depths, ticks), the L1 stream and
the facts probed about them (M2-M6, M3/M3b, C, Q1, K) were removed with the code that read them; they are in the git
history of this file. Webull is read for orders, positions, fills, balance, and stops
only; the instrument profile facts (M1 below) are kept as probed, nothing reads them.

## Rate limits
- Sandbox: 30 requests per 60 s per route (docs; probe: Detail polled about once per second returned HTTP 429 `TOO_MANY_REQUESTS` after about 33 calls).
- Token create/check: 10 per 10 s (docs).
- Production (docs, unverified): place/replace/cancel 600/60 s; preview 150/10 s; Detail, open orders, history, positions 2 per 2 s; accounts 10/30 s. Docs conflict with each other in places; never assume the looser value.
- Our request budget (`broker/budget.py`, per process, per route) mirrors these from config: Sandbox `requests_per_route_per_minute = 30`; Production 20 per minute by default and `route_limits` 2 per 2 s for Detail, open orders and positions. Each process has its own budget, so two processes on one account can together exceed a limit. The probe-day read script (docs/manual-trade.md) uses its own budget built the same way; the runbook therefore keeps it to one open-orders read per 10 s and single Detail reads while a trade command runs.

## Trading endpoints (SDK, v3)
| Purpose | Route | Notes |
|---|---|---|
| Place | POST `/trading/orders/place` | `account_id`, `new_orders[]` |
| Preview | POST `/trading/orders/preview` | same body as place |
| Replace | POST `/trading/orders/replace` | `account_id`, `modify_orders[]`; a working STOP_LOSS's stop price is edited in place, same ids, no new order (F5 below, probed 2026-11-27) |
| Cancel | POST `/trading/orders/cancel` | by `client_order_id` |
| Detail | GET `/trading/orders/get` | by `client_order_id` |
| Open orders | GET `/trading/orders/open-orders/list` | empty account returns `{"data": []}` (probe); one page holds at least 90 rows (H2d, below) |
| History | GET `/trading/orders/historical-orders/list` | no window = last 7 days (SDK; UNPROVEN); `start_time` needs `end_time`, both UTC `yyyy-MM-dd'T'HH:mm:ss.SSS'Z'` (H2b) |
| Accounts | GET `/trading/accounts/list` | bare array; rows `account_id, account_number, account_type, account_label, account_class, user_id` (probe 2026-11-16) |
| Balance | GET `/trading/assets/balances/get` | `total_asset_currency=USD`; shape below (probe 2026-11-16) |
| Positions | GET `/trading/assets/positions/list` | bare array; long row recorded 2026-11-16 |
| Calendar | GET `/trade/calendar` | 404 on Sandbox (probe); read from Production, read-only; does not list temporary closures (SDK) |

Not usable for US accounts: per-execution list (HK only), position details (JP only) (SDK docstrings). Fills come only as cumulative aggregates in Detail.

## Account and balance (probe 2026-11-16, flat account)
- Accounts list (one App Key): five rows, each `account_id, account_number, account_type` (CASH / MARGIN), `account_label`, `account_class`, `user_id`. Classes seen: EVENTS_CASH, INDIVIDUAL_CASH, FUTURES, INDIVIDUAL_MARGIN, CRYPTO. The configured Sandbox account is `INDIVIDUAL_MARGIN` ("Individual Margin"). We read only the own row's `account_label`; ids and numbers never leave the adapter.
- A reset of the Sandbox margin account (Webull app, 2026-12-15) gives it a new `account_id`; the old id then gets HTTP 403 `ACCOUNT_ACCESS_DENIED` ("Invalid account or insufficient permissions.") on positions and open orders, and the list no longer names it. The adapter reads the list (budgeted) at start: it names the account in use, else the configured one, while listed. With `follow_account_class` (Sandbox on, Production off) it otherwise trades the one listed `INDIVIDUAL_MARGIN` account (`TRADED_ACCOUNT_CLASS`) and re-reads the list after an `ACCOUNT_ACCESS_DENIED` read, at most once per `account_relist_seconds`. Nothing to trade at start (no such account, several, or following off): the start is refused. The gRPC events name the adapter's account at each subscription.
- Balance body (`tests/fixtures/webull/balance.json`), all values strings: `total_asset_currency, total_net_liquidation_value, total_market_value, total_cash_balance, total_unrealized_profit_loss, total_day_profit_loss, day_trades_left` ("UNLIMITED" on this account), `maintenance_margin, open_margin_calls` (list, empty), and `account_currency_assets[]` with one row per currency: `currency, net_liquidation_value, market_value, cash_balance, option_buying_power, day_buying_power, overnight_buying_power, night_trading_buying_power, unrealized_profit_loss, day_profit_loss`. Flat Sandbox account: cash 1,000,000; day buying power 4,000,000 (4x); overnight 2,000,000 (2x).
- With a position open (TSCO 64 long, 2026-11-16 15:17 UTC, `balance_with_position.json`): `market_value` and the P&L fields move with the position; `maintenance_margin` 614.56 (25% of the 2,466.56 position); day buying power fell by cost plus the stop's reserve. UNPROVEN: the shape of an `open_margin_calls` element.
- UNPROVEN: which buying power pays for a pre-market or post-market buy (`day_buying_power`, `overnight_buying_power` or `night_trading_buying_power`). Admission checks `day_buying_power` in every session; prove this before relying on extended-hours entries.

## First position, working stop and fill (probe 2026-11-16 15:17 UTC, the bot's TSCO trade)
- Positions row (`positions_one_long.json`), all strings: `symbol, quantity, cost, cost_price` (average cost), `currency, instrument_type, last_price, market_value, proportion, position_id, unrealized_profit_loss, unrealized_profit_loss_rate, day_profit_loss, day_realized_profit_loss`.
- Working stop (`open_orders_working_stop.json`): STOP_LOSS SELL DAY CORE listed with `status` SUBMITTED, `filled_quantity` "0", `stop_price`, no `limit_price`, and `fees[]` already filled with the broker's estimate (`SEC_FEE` 0.06, `FINRA_FEE` 0.01: `type, actual_value, receivable_value`); `commission` is `{}`. Listed about 3 s after the entry filled.
- Filled LIMIT BUY in history (`historical_orders_fill_and_stop.json`): `status` FILLED, `filled_quantity` = `total_quantity`, `filled_price` (average), `filled_time`/`filled_time_at`, `limit_price`, `fees` empty (no fee on this buy; some buys have one, below), `commission` `{}`. Placed 15:17:02.993, filled 15:17:03.293 UTC. History without `start_time`: the SDK says the window defaults to the last 7 days (`order_operation_v3.get_order_history`); the 2026-11-04 probe order (12 days old) was not listed, which fits either. The bot keeps only rows whose `filled_time_at` falls on the New York date it asks for. Pages: `pagination_key`, absent on the last page (SDK `list_order_history`, same route); no multi-page body recorded yet.
- Fees on a filled sell (history after the close, 2026-11-16): each filled SELL lists `fees[]` with `type`, `actual_value` and `receivable_value`, equal on both fills: TSCO MARKET 64 at 38.41, `SEC_FEE` 0.06 and `FINRA_FEE` 0.01; CYAB STOP_LOSS 918, `SEC_FEE` 0.01 and `FINRA_FEE` 0.18. `actual_value` is what the account was charged: the cash activities' `net_amount` is the fill's value less exactly their sum (TSCO 64 × 38.41 − 0.07 = 2458.17; CYAB 918 × 0.1814 − 0.19 = 166.3352). `commission` stays `{}` (no commission on this account). A working (unfilled) SELL already lists the same `fees[]` as an estimate; the buys seen then list none.
- Fees on buys (254 filled LIMIT buys, 2026-11-16 to 2026-12-16, fees from the order history and proven by the cash activities): 227 had none. 18 paid $0.003 a share, all on 2026-12-14 to 2026-12-16 (of 71 buys on those days). That is the amount of the broker's published "Microcap Orders" fee, $0.0030 per share, at least $0.01 and at most $50 an order, on "select microcap and nanocap symbols" (webull.com/pricing, read 2026-12-23; the symbols are not listed there, and whether that is the fee's name on these orders is not recorded, since Tickr keeps the sum). By the published amount alone, it is 0.03 % of the value of a $10 share and 0.3 % of a $1 share. The page names no side; sells pay it too: for all 16 trades whose buy clearly paid it, only a sum with $0.003 a share gives the sell's fee, and the 5 of those sells of 500 shares and more paid $0.003000 a share beside the SEC fee. No price bound is published, and it is no "below $1" rule (12 of the 18 buys were below $1, 5 from $1 to $5, 1 above). UNPROVEN: which symbols carry it (the page points to each symbol's quote page), since when, and whether Production charges the same. 9 paid $0.01, which fits the published Consolidated Audit Trail fee, $0.000003 a share on buys and sells, rounded up to a cent.
- FINRA Trading Activity Fee: paused by FINRA from 2026-10-01 to 2026-12-31 and back on 2027-01-01 (Federal Register 2026-09-23, SR-FINRA-2026-021); webull.com/pricing shows it at $0 (read 2026-12-23). The Sandbox still charged it in November 2026 ($0.000196 a share on the 2 sells of 500 shares and more) and no longer from 2026-12-01 to 2026-12-11 ($0.000001 a share beside the SEC fee, 33 sells). So a fee seen in the Sandbox is no proof of the Production fee.
- Fill quality of the bot's own Sandbox trades (`python -m tickr.research fill-quality`, 254 trades on 20 days, 2026-11-16 to 2026-12-16; operational evidence only, never an input of a model or a replay, config/research.toml `[sealed]`): stops filled 0.210 % worse than the stop price (171 stops), against `slippage_percent` 0.05 % in config/replay.toml; entries 0.906 % better than their limit; median time from sending an order to seeing it filled 3.6 s for entries and 10.7 s for exits. Against the captured quotes of 2026-11-16 to 2026-11-19 only: entries 0.016 % worse than the ask (26 trades), exits 0.021 % worse than the bid (12 trades). Production fills are not measured.

## Sub-dollar prices are rounded to cents in order rows (2026-11-16, CYAB)
- The bot sent LIMIT BUY 918 CYAB at 0.2333 and STOP_LOSS SELL at 0.1815. Detail and history return `limit_price` "0.23", `stop_price` "0.18", `filled_price` "0.23" and "0.18". Fees on the filled sell: SEC_FEE 0.01, FINRA_FEE 0.18 (`actual_value` = `receivable_value`).
- A replaced sub-dollar stop reads back the same way (2026-12-08, AUID): STOP_LOSS sent at 0.3967, replaced to 0.4054, Detail and the open-orders list then showed 0.41, so the rows round half up, not down. The regular-session trail therefore sends whole cents on another cent than the row shows (`Engine._trail_broker`), and the not-taken check takes a row within a cent of the old price (no tie has been measured, so half up versus half even is open).
- The account's cash and day P&L say the trade lost 42.23 after fees (day P&L −44.22 with TSCO's −1.99), not the 46.09 the rounded prices give: the broker holds sub-cent fill prices the API does not return.
- The exact amounts are in the cash activities (`GET /trading/activities/cash-activities/list`, SDK `trade/trade/activity.py` `list_activities`, "US only"; recorded `cash_activities_trades.json`): one TRADE row per fill with `activity_sub_type` (BUY/SELL), `symbol`, `trade_date`, `biz_time` (equal to the fill's `filled_time_at`) and `net_amount` to 4 decimals, fees included: CYAB BUY −208.5696 (918 × 0.2272), SELL +166.3352 (918 × 0.1814 − 0.19). The sell filled at 0.1814, above 0.18: the 0.1815 stop worked as sent. The entry filled at 0.2272 under the 0.2333 limit.
- `GET /trading/orders/executions/list` (SDK: Webull HK only) answers 404 on this US account.
- UNPROVEN: an order filled in several executions. Whether the cash activities then list one TRADE row per execution (each with its own `biz_time`) or one row per order is not recorded. Tickr takes a cash row as an order's exact amount only when it is the one row at the fill time and the price it implies, rounded to the cent, is the order row's `filled_price`; otherwise it keeps the order row's rounded price.
- UNPROVEN: when an order's `fees[]` are final. The working stop (`open_orders_working_stop.json`, SUBMITTED, 0 filled) already lists 0.07 (`actual_value` = `receivable_value`), so the fees Detail shows at the moment a fill is first seen may be the broker's estimate; a MARKET SELL may show an empty list (read as 0). Tickr records an order's fees from the Detail read that shows it finished, else from the order history, and treats the cash activity as the truth: once a cash row proves the fill (the rules above), the history row's fees, with which that row's amount implies the order row's price, replace the recorded ones when they differ (`order-fees-corrected`, alert `fees-corrected`), and the trade's result becomes the sum of its orders' cash amounts (`orders.net_cash_usd`). The cash row holds fees and price together, so for a sub-dollar fill it cannot tell fee errors smaller than about half a cent per share apart from price rounding. Probe (read only, after a filled MARKET SELL and a triggered STOP_LOSS): read Detail at once and again a minute later, the order history and the cash activities; record `fees[]` in each (absent, empty, values, `actual_value` vs `receivable_value`) and whether `|net_amount|` = quantity × `filled_price` ∓ fees for a fill above 1 USD.

## Order vocabulary (SDK)
- Types: MARKET, LIMIT, STOP_LOSS, STOP_LOSS_LIMIT, TRAILING_STOP_LOSS. Sides: BUY, SELL, SHORT. TIF: DAY, GTC, IOC. Entrust type: QTY, AMOUNT. Combo types exist (OTO, OCO, OTOCO): all UNPROVEN.
- Request body accepted by Sandbox (probe 2026-10-12 and 2026-11-04, LIMIT BUY 1 share AAPL): `client_order_id, combo_type="NORMAL", entrust_type="QTY", instrument_type="EQUITY", market="US", limit_price, order_type, quantity, side, support_trading_session, symbol, time_in_force`.
- `support_trading_session`: CORE (regular), ALL (extended), NIGHT. ALL accepted in PRE and POST (probe). NIGHT UNPROVEN.
- `client_order_id`: at most 32 characters for US stock (docs 2026-11-09; an SDK docstring says 40, use 32).
- TIF by type (docs): DAY/GTC for MARKET and non-trailing stops; trailing stops DAY only.
- Statuses (SDK enum): SUBMITTED, CANCELLED, FAILED, FILLED, `"PARTIAL FILLED"` (with a space; docs write PARTIAL_FILLED). PENDING and EXPIRED are not in the enum; whether they are emitted is UNPROVEN.
- Ticks: 0.01 at or above 1 USD, 0.0001 below (SEC Rule 612). Webull's own tick validation UNPROVEN. Round BUY limits down, SELL limits up.

## Observed Sandbox behaviour (probe)
- LIMIT BUY DAY, session ALL, accepted in PRE (2026-10-12) and POST (2026-11-04); Detail showed it within about 0.2 s; cancel -> CANCELLED, filled 0. Place acknowledgement alone is not proof; Detail is.
- Sandbox follows real market hours: weekend placement -> HTTP 417 `OPENAPI_CAN_NOT_TRADING_FOR_NON_TRADING_HOURS`, no order created.
- Detail or cancel of an unknown id -> HTTP 417 `OPENAPI_PARAM_ERR` ("Order not present").
- Latency (single samples): place ack 180-210 ms, Detail 130-170 ms, cancel 180 ms.
- Observed 2026-11-16 (below): a fill, a working stop, a non-empty position and open-order list. Not yet: a stop that triggered, fees on a filled sell.

## M1 — security type in instrument profiles (probed 2026-11-14, Sandbox, read-only)

Route: `GET /trading/instruments/stocks/profiles/list` (SDK `list_instruments`, version v3), `category=US_STOCK`.

- `category` is `US_STOCK` for every row, including the ETF and warrants. It is not the security type.
- The security type is `sub_category`:
  - AAPL (common stock): `COMMON_STOCK`
  - SPY (ETF): `ETF` (ETF rows also carry `crypto_etf`, `single_stock_etf`, `etf_leveraged_factor`)
  - GRABW, SOUNW, OPENW (warrants): `WARRANT`
  - TSM and BABA (ADRs): `COMMON_STOCK` — Webull does not mark ADRs (ADRs are allowed, so no ADR filter is needed).
- One symbol can return more than one row: OPENW returned two `instrument_id`s (one `status=NT`, one `status=CO`). Identity must be by `instrument_id`, and a symbol with several rows must be resolved (or refused), not taken first-match.
- `status` values seen: `OC` (AAPL, SPY, TSM, BABA), `CO` (warrants), `NT` (stale OPENW row). Meaning not documented; treat as unverified.
- Warrant rows: `marginable=false`, `shortable=false`, `fractionable=false`, margin fields `1.0`; the `NT` row omits margin fields entirely (optional fields).
- Short terms in the profile: `shortable`, `easy_to_borrow`, `marginable` (booleans) and `intraday_margin_short`, `maintenance_margin_short`, `margin_requirement_short` (decimal strings). No row states a borrow or locate quantity or a borrow fee, and no route in the SDK reads one: what is borrowable beyond "easy to borrow" is unknown. Discovery takes its profiles from Massive; nothing reads these rows.
- `exchange_code` values seen: `NSQ`, `NYSE`, `PSE` (SPY), `NMS` (SOUNW).
- Numbers are decimal strings (`"0.2500000000"`).

- A halted stock is not visible here: the profile `status` of stocks halted at their exchange stayed `OC`, and `GET /trade/instrument` (the SDK's `trade_policy` / `forbid_reason`) answered 404 for every symbol, AAPL included (probed 2026-12-22, Sandbox).

## F5 — replace (SDK reading 2026-11-14; probed 2026-11-27, Sandbox)

What the SDK 3.0.3 source says (`trade/v3/order_operation_v3.py` `replace_order`, `trade/request/v3/replace_order_request.py`, `samples/trade/trade_client_v3.py`):
- `POST /trading/orders/replace` (v3), body `{account_id, modify_orders: [...]}`, optional `client_combo_order_id`. No `category` header (unlike place).
- Each `modify_orders[]` element names the order by its EXISTING `client_order_id`; the request has no field for a new id. Samples always send `quantity` with the new price (`limit_price`; by analogy `stop_price` for a stop). After a replace the samples cancel by the same `client_order_id`.
- Docs (unverified): Production limit for place/replace/cancel 600 per 60 s; Sandbox 30 per 60 s per route.

**Answered 2026-11-27 (~15:52Z, Sandbox, owner's Mac, `tickr probe-replace-stop`): `confirmed`.** A working SELL STOP_LOSS on 1 SOFI was replaced from 13.13 to 13.20 (bid 13.38):
- the replace answer echoed the same `client_order_id` and `order_id`;
- Detail showed SUBMITTED throughout, with `stop_price` 13.20 (the field is named `stop_price`);
- open orders listed the one order, and the Webull app's cancelled list was empty.

So Webull edits a STOP_LOSS's stop price in place: same ids, no cancel and no new order, the stop working throughout (no unprotected gap, no pending-replace status seen). One sample, one share, a SELL STOP_LOSS in the regular session.

Still UNPROVEN:
- the error codes of a refused replace; until a refusal code is proven, every non-success answer except "order not present" is treated as OutcomeUnknown;
- whether `quantity` is required (we send the unchanged quantity);
- how long after the request the new price is listed in open orders (the `stop-held` release assumes Webull lists it within two reads `[orders] reconcile_interval_seconds` apart);
- a replace of any other order type (LIMIT, TRAILING_STOP_LOSS) or a quantity change.

How Tickr uses it now: the manual `probe-replace-stop` command, and the regular-session trail of a trade's broker stop (`Engine._trail_broker`, `[session] regular_stop_trails`). The trail sends one replace per decision with the unchanged quantity, journals it before the send, and settles it only on a Detail read that shows the same order working at the new price; any answer but OK is decided by Detail: the old price still shown past `regular_trail_confirm_seconds` is a replace not taken (no fence), while an order that ends unfilled, or neither price shown within `regular_trail_escalate_seconds`, sets the operator fence `replace-unresolved`. The open points above stay open; they are why every replace is confirmed by Detail and never assumed.

Whether Webull accepts a closing SELL while a stop reserves the shares is unproven. The probe (regular session, Sandbox): with a STOP_LOSS SELL for N shares working on a position of N, place a SELL LIMIT for N (refused, and which code, or accepted); then on a position of N + M, with the stop on N, a SELL LIMIT for M. F5 above proved a replace of a STOP_LOSS only; a LIMIT order is still to probe.

## F7 — stops outside the regular session (probed 2026-11-16 19:06 ET and 2026-12-02 16:46 ET, Sandbox, post-market, `tickr probe-extended SOFI`; pre-market 2026-12-07 07:26 ET, below)

- Every session-ALL stop is refused outside the regular session, and in the post-market every DAY stop too, at PLACE,
  with HTTP 417 and nothing working afterwards (Detail read); a GTC stop with session CORE is accepted (2026-12-02,
  below). The pre-market differs in two answers (2026-12-07, below). Post-market answers:
  - BUY STOP_LOSS, DAY, session ALL: `OPENAPI_GTX_NOT_SUPPORT_MARKET` (a stop becomes a market order; extended hours take none).
  - BUY STOP_LOSS_LIMIT, DAY, session ALL: `OPENAPI_STOP_ORDER_NOT_SUPPORT_EXTEND_HOUR`.
  - BUY STOP_LOSS, DAY, session CORE placed in the post-market: `OPENAPI_DAY_ORDER_NOT_ALLOWED_AFT_CORE_TIME_STOP_LIMIT` (no DAY stop can be placed after the regular close for later).
- The Webull app offers a stop-limit in extended hours, but refused one whose price was above the stock's close, with a
  message that a stop-limit price cannot be above the close (seen in the app, not through OpenAPI). The OpenAPI refusals
  above were all BUY stops priced above the ask, so above the close as well. Step 3 of `tickr probe-extended`
  (2026-12-02 16:46 ET, Sandbox, post-market, SOFI held, 1 share, evidence `data/probes/2026-12-02/extended-214637/`
  on the server) asked protective SELL stops 20 % under the bid (stop 10.98, bid about 13.7):
  - SELL STOP_LOSS_LIMIT, DAY, session ALL: refused, `OPENAPI_STOP_ORDER_NOT_SUPPORT_EXTEND_HOUR`. The refusal is
    for the order type in extended hours, not for its price: a far SELL under the close is refused too.
  - SELL STOP_LOSS_LIMIT, GTC, session ALL: refused, `OPENAPI_STOP_ORDER_NOT_SUPPORT_EXTEND_HOUR`.
  - SELL STOP_LOSS, GTC, session CORE: accepted (`SUBMITTED`), cancelled 3 s later (`CANCELLED`).
  - SELL STOP_LOSS_LIMIT, GTC, session CORE (limit 10.76): accepted (`SUBMITTED`), cancelled 3 s later.
  So a GTC CORE stop can be placed after the close. Not yet seen: whether it waits until the next 09:30 and works
  there, and how Detail and open orders show it overnight.
- Pre-market, 2026-12-07 07:26-07:30 ET, Sandbox, server, release 465691b (evidence
  `data/probes/2026-12-07/extended-122605/` SOFI, entry not filled, and `extended-122744/` NIO, 1 share held).
  The same as in the post-market: every session-ALL stop refused (BUY STOP_LOSS DAY ALL:
  `OPENAPI_GTX_NOT_SUPPORT_MARKET`; BUY STOP_LOSS_LIMIT DAY ALL and, with NIO held, SELL STOP_LOSS_LIMIT DAY ALL and GTC
  ALL: `OPENAPI_STOP_ORDER_NOT_SUPPORT_EXTEND_HOUR`), and SELL STOP_LOSS GTC CORE accepted. Two differences: BUY
  STOP_LOSS DAY CORE is accepted (`SUBMITTED`) before the open, where the post-market refuses it; SELL STOP_LOSS_LIMIT
  GTC CORE was refused with `OPENAPI_ORDER_RISK_RULE_PRICE_AGGRESSIVE`, a price refusal, so whether the pre-market takes
  that type at another price is UNPROVEN. Every accepted stop has session CORE and can act only from 09:30. BUY LIMIT DAY ALL at the ask filled (NIO, 2.40); the closing SELL LIMIT,
  session ALL, did not fill in the probe's wait and was cancelled, leaving 1 share to sell by hand (as with the slow
  post-market fills below). So no broker stop acts in the pre-market either.
- BUY LIMIT, DAY, session ALL at the ask filled (1 share at 14.87); the closing SELL LIMIT, session ALL, below the bid filled; the final read showed position 0 and no working order.
- Snapshot quotes after the close are minutes old even for active stocks (9-3400 s at 17:55-19:06 ET; SOFI 17 s, NIO 13 s at 19:06): the 5 s entry rule (`[risk] max_quote_age_seconds`) cannot be met there by that read. That read never sends `extend_hour_required` (SDK `get_snapshot`), so these ages may describe the read, not the market: probe Q1 below answers which read is fresh outside the regular session.
- Sandbox post-market fills are slow and uneven (2026-12-02, SOFI): the probe's closing SELL LIMIT, session ALL, 13.45
  against a bid near 13.7 stayed `SUBMITTED` with 0 filled for 30 s and was cancelled; the same order 4 minutes later
  filled at once at 13.76. A post-market exit cannot count on a fill within `[orders] max_exit_seconds`.
- The same over the bot's own exits outside the regular session, from its order and fill records only (2026-12-07 to
  2026-12-16, SELL LIMIT, session ALL, 32 trades): 31 of 123 attempts filled, the others were cancelled and sent again.
  A lower limit did not fill sooner: in the longest case 25 attempts at falling limits stayed unfilled over 25 minutes,
  and the 26th filled 3.1 % above its limit. So these exits say nothing about the exit price rule; it is measured again
  in Production.
- So no broker-side stop works outside the regular session (both extended sessions probed): protection there is the bot's own (decisions.md
  2026-11-16 and 2026-12-02). A GTC CORE stop is accepted after the close; whether it survives to the next regular session and
  works there is UNPROVEN. Evidence: the Mac, `data/probes/2026-11-16/extended-000643/` (2026-11-16); the server,
  `data/probes/2026-12-02/extended-214637/` (2026-12-02).

## F8 — an entry with an attached stop (probed 2026-11-17, Sandbox, SOFI, RTH)

What the docs say: a place request may carry a combo, one `client_combo_order_id` and one
`new_orders[]` element per leg, each with its own `client_order_id` and its role as
`combo_type`: MASTER plus attached STOP_LOSS and/or STOP_PROFIT (OTO, OCO, OTOCO are named
too). Time in force is DAY or GTC only: there is no GTD (expire at a time), so a resting entry
cannot end itself at the broker.

Probe `tickr probe-attached-stop SOFI`, 2026-11-17 15:18–15:20 UTC (evidence
`data/probes/2026-11-17/attached-151847` on the owner's Mac), exit 0, account flat after:
- Sandbox accepts both shapes: a MASTER LIMIT BUY with only a STOP_LOSS leg, and the bracket
  (STOP_PROFIT LIMIT SELL + STOP_LOSS SELL). No refusal was seen, so refusal codes are still
  unknown.
- The success body of a combo place is `{client_combo_order_id, combo_order_id}`: it echoes the
  combo id only and names no leg (no `client_order_id`, no `order_id`). Each leg is read by its
  own `client_order_id` in Detail. `read_combo_acknowledgement` reads that shape; any other body
  is OutcomeUnknown (the probe's first run read the plain-order shape, so every combo there was
  OutcomeUnknown and settled by Detail, as rule 3 requires).
- Before the MASTER fills, every leg shows in Detail as ACCEPTED (status SUBMITTED, full
  quantity), the same as a working order: Detail alone cannot tell a waiting leg from an active
  one. Whether a waiting leg is listed in open orders was not checked.
- Cancelling the MASTER ends its legs: each leg read CANCELLED within one Detail poll (about
  3 s), and open orders were empty after.
- After the MASTER (LIMIT BUY 1 at the ask, 14.58) filled, its STOP_LOSS leg (14.28) was
  ACCEPTED / SUBMITTED for quantity 1 and listed in open orders 0.26 s after the fill was
  first seen. The fill was seen on the first Detail poll, about 3 s after the place, so any gap
  between the fill and a working stop is under one Detail poll; how short is not measured. The stop was cancelled and the share
  sold before it could trigger, so a triggered attached stop is not yet observed.

How Tickr uses it now: only the probe (`WebullBroker.place_combo`; tests/test_invariants.py
names the one sender). The engine sends no combo yet. An entry path that uses it is new work,
with its own review.

## M3 trade events — gRPC order and position events (SDK reading 2026-11-25; NOT probed yet)

From SDK 3.0.3 (`webull/trade/trade_events_client.py`, `trade/events/*`), read, not run:
- One server-streaming gRPC call `/grpc.trade.event.EventService/Subscribe` on `events_host`
  (`events-api.sandbox.webull.com` / `events-api.webull.com`), port 443, TLS. Request
  `SubscribeRequest{subscribeType, timestamp ms, contentType, payload, accounts[]}`; the SDK sends
  `subscribeType` 7 (ORDER_STATUS_CHANGED 1 | POSITION_STATUS_CHANGED 2 | OPTION_STATUS_CHANGED 4)
  and our account id in `accounts`.
- Signed in gRPC metadata only: App Key, HMAC-SHA256 signature over the request's SHA-256, nonce
  and timestamp (`trade/events/signature_composer.py`). No token: the token folder is not read.
- Responses `SubscribeResponse{eventType, subscribeType, contentType, payload, requestId,
  timestamp}`. Control `eventType`s: SubscribeSuccess 0, Ping 1, AuthError 2, NumOfConnExceed 3,
  SubscribeExpired 4; anything else is a trade event whose `payload` is text (JSON when
  `contentType` is `application/json`). `types.py` names EVENT_TYPE_ORDER 1024,
  EVENT_TYPE_POSITION 1028, EVENT_TYPE_OPTION 1032; the payload's fields are not documented in
  the SDK.
- The SDK's client resubscribes forever, 5 s apart, after gRPC UNAVAILABLE, INTERNAL or UNKNOWN or
  a closed stream, and prints the request, signature and metadata to stdout (KD-3). Tickr never
  constructs it: probe M3's `SdkTradeEventsSource` (broker/webull/events.py) sends the same signed
  request through the SDK's stub and signer, once per connection, and leaves resubscribing to the
  probe.

Probe M3 run 2026-12-07 15:58-16:33 ET (Sandbox, bot running, `bot-journal` mode): one
subscription held for 35 min without ending; 104 Ping, 1 SubscribeSuccess and 7 order events
(type 1024, JSON). Each order event named its order by `client_order_id`, and each came 1.1 to
6.9 s before the bot's polling journaled the change.
- **How Tickr uses it:** with `[orders] trade_event_wakes` on, `runtime.trade_events` holds one
  subscription (`[orders] event_wake_connect_seconds`, reopened `event_wake_reconnect_seconds`
  after any end) and passes each `client_order_id` an event names to `Engine.wake_detail`: that
  order's Detail read gets a head start of `event_wake_head_start_seconds` within its rank, so
  it is read next unless another order has waited longer than that (an order named before every
  pass never starves the others; `detail-woken` journal row).
  The loop's spacing and `detail_reads_per_step` are unchanged, so the request budget is too.
  Nothing is sent and nothing is recorded from an event; Detail stays the truth.
  Whether Webull accepts the subscription is in the journal: `trade-events` rows hold the state
  (`accepted`, `refused`, `off`), the cause, the last acceptance and the code of the last end; a
  refusal is a log warning too.

Open questions (probe `tickr probe-trade-events`, docs/manual-trade.md):
- E1 latency vs polling: seconds an event arrives before the Detail / open-orders poll (or the
  bot's `order-observed` row) that sees the same change, for accepted, partly filled, filled,
  cancelled.
- E2 missed events: does every change polling sees come as an event? Does a payload name the
  order by `client_order_id`?
- E3 reconnect: how often the stream ends and with which code; does a new subscription work at
  once, and are events lost or repeated across it? NumOfConnExceed: how many subscriptions per
  App Key?
- E4 ordering: do one order's events arrive in the order of its changes (and position events
  after the fill)?
- E5 the payload's shape per event type (raw bodies in `events.jsonl`).

How Tickr uses it now: nothing; the engine keeps polling until E1-E4 are answered.

## Known SDK defects (3.0.3)
- KD-1: streaming `SnapshotResult.close` is filled from `open`. Never use it.
- KD-2: tick request docstring/default disagree. Use measured limits only.
- KD-3: `TradeEventsClient` prints signature metadata to stdout. Do not construct it.
- KD-4: data and trade clients attach their own file/stream log handlers. Remove/redirect them before constructing any client.
- KD-5: `OrderStatus` in `trade/common/position_intent.py` is a misnamed enum; import by module.
- `PlaceOrderRequest` raises TypeError if `market` or `instrument_type` is missing.

## Calendar
- `/trade/calendar` works only on Production (read-only, the single allowed Production call). We keep `config/calendar/us-equity-<year>.json` with standard hours and exceptions (half days 2026-11-27 and 2026-12-24 close RTH at 13:00, POST at 17:00), cross-checked daily. Unknown or contradictory day = no trading. Next year's exceptions must be added before 1 December.

## Two processes, one token (UNPROVEN)
- UNPROVEN: the bot (`tickr run`) and the watchdog (`python -m tickr.runtime watchdog`) are two processes with the same App Key and the same token folder (`[brokers.webull.*] token_dir`), each with its own SDK client, running at the same time. In Production (token checking on) one process may create, refresh or replace the token and so invalidate or disturb the other's token, or put a new token into PENDING that waits for the owner in the Webull app. Sandbox reports token checking disabled (see above), so Sandbox cannot prove or disprove this.
- Check before Production (owner, on the Mac, Production read-only, market closed is fine): with a NORMAL token, start a read-only process that holds the SDK client and reads positions every 30 s (`tickr status`-style reads, or the bot with the trading gate closed); while it runs, start `python -m tickr.runtime watchdog` (or a one-off read in a second process) twice; then confirm (1) neither process logs a token error or a PENDING wait, (2) the token file in `token_dir` is not rewritten (compare modification time and size before and after; never print its content), (3) the first process's reads keep succeeding for 10 minutes afterwards. If any fails, give the watchdog its own token folder or App Key before Production.
- The same question holds for the credentials worker, which makes a new token for every key it checks. Until it is proven, `keyprocess move-in` for the App Key a bot uses runs only with that bot stopped and the account flat (docs/broker-keys.md).

## An order placed in the Webull app (UNPROVEN)
- UNPROVEN: what a history row of an order placed in the Webull app (not through the API) carries. No such row is recorded. The sold-by-hand command (`Engine.hand_sale`, docs/api.md) reads it with our own rows' field names (`client_order_id`, `side`, `order_type`, `filled_price`, `filled_time_at`, `fees[]`). Without a `client_order_id`, or with an order type the bot does not know, the command refuses (safe, but then it never closes a hand sale). A recorded row of a hand sale (history after one, read only) belongs in `tests/fixtures/webull/`.
- UNPROVEN: whether a STOP_LOSS SELL is refused when the account holds none of the symbol (the API has a separate SHORT side). After a hand sale the engine places a stop for the quantity in our records (`_protect` sizes from Detail, never from positions). If the broker refuses it, no order of ours can act and sold-by-hand closes the trade; if it accepts it, the command refuses ("can still act") until that order ends.

## Open broker questions (to prove by probe)
Probe T, first run (2026-11-17, Sandbox, SOFI, regular session; evidence `data/probes/2026-11-17/trailing-150438`): T1 a SELL TRAILING_STOP_LOSS, `trailing_type` PERCENTAGE, DAY, CORE, `trailing_stop_step` 0.2 is accepted (SUBMITTED); T2 the step is a ratio: 0.2 = 20 %; T4 it is listed in open orders; T5 a cancel ends it (CANCELLED). A second step of 0.005 (0.5 %) was refused at once with HTTP 417 `OPENAPI_PARAM_ERR` (smallest accepted step: open, T7). Webull refuses an order identical to one already working (same symbol, side, type, quantity and stop price): four BUY STOP_LOSS orders sent right after a first identical one each got HTTP 417 `OPENAPI_ORDER_RISK_RULE_DUPLICATE_ORDER_CHECK` and were not created; whether a different quantity at the same price is accepted is open (D1). The one stop of that batch was listed by the first open-orders read, 3.7 s after its place answer (L2: one sample, not yet several placed together). T3 not answered: Detail showed the wide stop at 11.73 (the 14.66 fill × 0.8) in all 41 reads from 15:07:42 to 15:09:55 UTC while the bid rose; whether Detail shows a fixed level or the trail did not move is open, and the next run reads a tight stop's level too (`t3_tight_follows`). Still open: T6, H1, L1. The AMOUNT trailing type (step in USD; the Webull app offers it, SDK `TrailingType.AMOUNT`) is probed from the next run on (A1-A3).

Probe T, second run (2026-11-17, Sandbox, SOFI, regular session; evidence `data/probes/2026-11-17/trailing-170739`; it ended flat, no OPERATOR line):
- **L2 answered:** 5 BUY STOP_LOSS orders sent back to back were each listed 3.1-3.8 s after their own place answer (3.83, 3.66, 3.49, 3.33, 3.13 s in send order), so all five appeared in the same open-orders read, about 4 s after the first was answered. BUY stops; the bot's stops are SELLs.
- **D1 answered:** two working stops at one stop price with different quantities (quantity and 2 x quantity) are both accepted (SUBMITTED). The duplicate refusal of the first run needs the same quantity too: only an order identical to a working one is refused.
- **T7 answered:** the smallest accepted PERCENTAGE step of the ladder 0.5/1/2/3 % is 1 %; 0.5 % (0.005) was not created (HTTP 417 `OPENAPI_PARAM_ERR`, as in the first run).
- **A1/A2 answered:** a SELL TRAILING_STOP_LOSS with `trailing_type` AMOUNT is accepted (SUBMITTED); its `trailing_stop_step` is in USD: a step of 2.88 put the stop at 11.52 with the bid at 14.39 (20 % of the bid, quantized to the cent).
- **A3 answered:** the smallest AMOUNT step of the ladder 0.01/0.02/0.05/0.1 USD is 0.01 USD; that stop triggered and filled before its cancel (it sold the probe's share). So an AMOUNT trailing stop is live at the broker and triggers.
- **T3 still open:** with a 1 % stop the price rose but Detail showed the same stop price again (`t3_tight_follows`: price-rose-but-stop-did-not). Detail most likely shows the initial stop level, not the trailed one; whether the trail moves is not proven. T6 open: the 1 % stop did not trigger during the run.
- **H1 (one sample):** the entry fill showed in the order history 0.76 s after Detail showed it (`h1_history_lag_seconds` {"entry": 0.758925}); the closing sell (the A3 trigger) was not measured.
- **L1 (one sample):** the SELL trailing stop on held shares was listed in open orders 3.47 s after its place answer.

T trailing stop (probe `tickr probe-trailing`, docs/manual-trade.md): T1 SELL TRAILING_STOP_LOSS PERCENTAGE DAY CORE accepted; T2 unit of `trailing_stop_step` (SDK sample sends "0.1": 10 % or 0.1 %?); T3 the stop price Detail shows rises with the price; T4 listed in open orders; T5 cancel; T6 triggers and fills. P1 how many seconds after Detail shows a fill the positions read shows it (the engine's Detail priority for a moved symbol relies on it). H1 (same probe, read only, measured after the trailing stop is placed) how many seconds after Detail shows a fill (the entry, then the closing sell) the order history shows it with the same filled quantity (0.76 s behind Detail, one sample above). Since then the engine also reads the history for fills while an entry works and more orders wait for Detail than one step reads (`[orders] history_fill_poll_seconds`, `Engine._read_history`): a row only brings a fill forward, Detail still reads and finishes every order. H2 (probed 2026-11-17 20:58 UTC, Sandbox, `python -m tickr.probes history`, bot flat): one page of 44 rows (one row per order, no combos split), no `pagination_key`, oldest 2026-11-16T15:17:02.993Z, newest 2026-11-17T20:25:01.544Z; all 18 orders the bot had acknowledged were listed, so the read was complete. Rows are not in one time order: grouped, newest first within a group. The page size is still UNPROVEN: the v3 route takes only `start_time`, `end_time` and `pagination_key` (no `page_size`; the SDK's v2 `page_size`, default 10, is deprecated), so a page holds at least 44 rows. H2b (probed 2026-11-17, Sandbox, `python -m tickr.probes history-since`, bot flat): `start_time` alone is refused in every format, HTTP 417 `OPENAPI_PARAM_ERR`, "Parameter error, invalid start_time,end_time, value: 2026-11-17T05:00:00.000Z,null" (first run 21:33 UTC: also `+0000` and epoch ms alone). With `end_time` too, UTC `2026-11-17T05:00:00.000Z` to `2026-11-17T21:50:17.000Z` (the API reference's yyyy-MM-dd'T'HH:mm:ss.SSS'Z') answered HTTP 200: 37 rows, all ours, oldest `place_time_at` 2026-11-17T14:34:17.436Z, no next page, so only orders placed inside the window. The same pair as `+0000` ("invalid start_time, value: 2026-11-17T05:00:00.000+0000") and as epoch ms ("invalid start_time, value: 1794891600000") is refused. How Tickr uses it: `WebullBroker.fills_today(day)` and `order_history` (the engine's fills-together read, for today's New York date) send the day's New York midnight to the next New York midnight, with every page; a day that has not begun on our clock is refused (`HISTORY_DAY_NOT_BEGUN`). H2b edges (2026-11-17 22:26 UTC, `history-since`, bot flat, evidence `history-since-222611`): an end at the next New York midnight, a time in the future, is accepted and lists at least what an end at now lists (`future_end_ok` true), so the window never depends on our clock against the broker's; a window starting 1 ms after the oldest listed order's `place_time_at` leaves that order out (`filters_on_placing` true): the window filters on placing time, and an order placed today stays listed after it fills or is cancelled. H2c (2026-11-17 22:46 UTC, post-market, `tickr probe-history-paging SOFI`, bot stopped, evidence `paging-224618`): 50 far BUY LIMIT DAY orders placed and cancelled one by one, none filled, account left clean. Today's window then answered one page of 87 rows (the day's 37 earlier orders and the 50), no next page; all 50 listed exactly once. So a page holds at least 87 rows. Rows run newest first by `place_time_at` except at 8 of 86 steps (rows 4, 6, 17, 28, 39, 58, 67, 74 are newer than the row before), so Tickr never relies on row order. Still unproven: paging with a window (no second page has been seen) and the exact page size. Until then the fills-together start-time check still counts one Detail read per fill. H2d (2026-11-27 18:36 UTC, Sandbox, post-market, owner's Mac, `tickr probe-open-orders-paging SOFI`, bot stopped, evidence `data/probes/2026-11-27/open-orders-183635/summary.json`): with 90 far BUY LIMIT orders working, one open-orders page listed all 90, each once, with no next page (`pagination_key`) and no page-size field. So an open-orders page holds at least 90 rows, at least the 86 the bot can hold at 20 slots (20 x `[orders] max_stops_per_trade` 4 stops + `[risk] max_working_entries` 6 entries); the bot's open-orders reads are one request each at 20 slots. The exact page size and a second page are still unseen (the adapter follows `pagination_key` up to `open_orders_max_pages` and refuses a longer list as incomplete). L1 (same probe, read only; a SELL stop on held shares) seconds from the trailing stop's place answer to the first open-orders read that lists it (the bulk stop check assumes one poll). L2 (same probe, before the entry; BUY stops, while the bot's stops are SELLs, so record the side with each number) per stop of `[brokers.webull.probe] listing_stops` BUY STOP_LOSS orders sent back to back, seconds from its place answer to the first open-orders read listing it (recorded 2026-11-17, second run above: 3.1-3.8 s; `[brokers.webull] stop_listing_polls` 2 and `[risk] max_open_positions` 6 since then; it was held at 3 or below until then, review of the bulk stop check). F1 a Sandbox order fills, Detail shape of a fill and fees; F2 STOP_LOSS SELL accepted and visible in RTH; F3 stop triggers and fills; F4 cancel of a working stop, cancel-vs-fill race; F5 replace of a stop (answered 2026-11-27, section F5 above); F6 MARKET SELL in RTH; F6b a MARKET SELL, DAY, session CORE sent after the regular close (or before the open): rejected (which code), or accepted and queued for the next open (Tickr refuses to send one until this is proven, see `[session] close_order_cutoff_seconds`; no probe-day step sends one); F7 (answered for the post-market 2026-11-16 and the pre-market 2026-12-07, section above: no stop acts outside the regular session; a DAY CORE stop is refused after the close and accepted before the open, acting only from 09:30): the engine keeps calling `_protect` on an open trade after its DAY stop expires at the close, so a bot running after the close (for example with a `market-closed` fence) is refused with `OPENAPI_DAY_ORDER_NOT_ALLOWED_AFT_CORE_TIME_STOP_LIMIT`; F9 (answered 2026-11-16: positions, open orders, balance with a position); F10 DAY expiry status; a closing SELL while a stop reserves the shares; how long a newly placed stop takes to be listed in open orders.
The Monday 2026-11-16 probe day (docs/manual-trade.md, "Probe day", step 4) lists the output that answers each of these it can.
