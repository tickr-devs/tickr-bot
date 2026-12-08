# Webull facts

What we know about Webull OpenAPI, with the source of each fact. Ported from the old `Trading` project (2026-11-14).
Sources: **SDK** = webull-openapi-python-sdk 3.0.3 source; **docs** = developer.webull.com (as read on the date given); **probe** = observed on our Sandbox account.
A fact marked UNPROVEN must not be relied on by trading code until a probe proves it.
Questions for Webull support that these facts leave open: `docs/webull-questions.md`.

## Hosts, credentials, auth
- Production hosts (SDK): `api.webull.com`, `data-api.webull.com`, `events-api.webull.com`. Sandbox hosts (docs): `api.sandbox.webull.com`, `data-api.sandbox.webull.com`, `events-api.sandbox.webull.com`. Ports: HTTPS 443, MQTT 1883 (TLS), gRPC 443. Probe: only allowlisted hosts were contacted.
- Credentials by environment variable NAME: Sandbox `WEBULL_SANDBOX_APP_KEY`, `WEBULL_SANDBOX_APP_SECRET`, `WEBULL_SANDBOX_ACCOUNT_ID`; Production `WEBULL_APP_KEY`, `WEBULL_APP_SECRET`, `WEBULL_ACCOUNT_ID`. Separate token directory per environment.
- Requests are HMAC-signed by the SDK. Token states PENDING / NORMAL / INVALID / EXPIRED. PENDING requires the owner to confirm in the Webull app within about 5 minutes (SDK). Sandbox reported token checking disabled; Production requires it (probe 2026-11-01).
- SDK HTTP defaults: connect 5 s, read 10 s; GETs auto-retried up to 3 times, POSTs not (SDK `core/data/retry_config.json`).

## Market data entitlement (critical)
- Sandbox market data is **15 minutes delayed by default**; if the Production account has a real-time market-data subscription, Sandbox is upgraded too (docs, overview, read 2026-11-07).
- Stocks need an OpenAPI market-data subscription: Nasdaq Basic (L1) or TotalView (L2). L1 is free, L2 paid (2026-10-16). App/desktop subscriptions do NOT carry over to OpenAPI (docs FAQ #3).
- Only one device may access L1/L2 at a time (docs FAQ #8). Stream notice 1002 = entitlement taken by another device.
- UNPROVEN: whether our Sandbox quotes are real time. Check: compare snapshot `quote_time` with the clock during market hours. Delayed quotes = the bot never enters (5 s quote-age rule).

## Rate limits
- Sandbox: 30 requests per 60 s per route (docs; probe: Detail polled about once per second returned HTTP 429 `TOO_MANY_REQUESTS` after about 33 calls).
- Token create/check: 10 per 10 s (docs).
- Production (docs, unverified): market data 60/60 s (display) or 300/60 s (non-display); place/replace/cancel 600/60 s; preview 150/10 s; Detail, open orders, history, positions 2 per 2 s; accounts 10/30 s. Docs conflict with each other in places; never assume the looser value.
- Streaming: at most 5 concurrent connections per App Key (docs). Symbols per connection: 100, cumulative (probe M3, below). Two connections giving 2 x 100: untested.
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
- Balance body (`tests/fixtures/webull/balance.json`), all values strings: `total_asset_currency, total_net_liquidation_value, total_market_value, total_cash_balance, total_unrealized_profit_loss, total_day_profit_loss, day_trades_left` ("UNLIMITED" on this account), `maintenance_margin, open_margin_calls` (list, empty), and `account_currency_assets[]` with one row per currency: `currency, net_liquidation_value, market_value, cash_balance, option_buying_power, day_buying_power, overnight_buying_power, night_trading_buying_power, unrealized_profit_loss, day_profit_loss`. Flat Sandbox account: cash 1,000,000; day buying power 4,000,000 (4x); overnight 2,000,000 (2x).
- With a position open (TSCO 64 long, 2026-11-16 15:17 UTC, `balance_with_position.json`): `market_value` and the P&L fields move with the position; `maintenance_margin` 614.56 (25% of the 2,466.56 position); day buying power fell by cost plus the stop's reserve. UNPROVEN: the shape of an `open_margin_calls` element.
- UNPROVEN: which buying power pays for a pre-market or post-market buy (`day_buying_power`, `overnight_buying_power` or `night_trading_buying_power`). Admission checks `day_buying_power` in every session; prove this before relying on extended-hours entries.

## First position, working stop and fill (probe 2026-11-16 15:17 UTC, the bot's TSCO trade)
- Positions row (`positions_one_long.json`), all strings: `symbol, quantity, cost, cost_price` (average cost), `currency, instrument_type, last_price, market_value, proportion, position_id, unrealized_profit_loss, unrealized_profit_loss_rate, day_profit_loss, day_realized_profit_loss`.
- Working stop (`open_orders_working_stop.json`): STOP_LOSS SELL DAY CORE listed with `status` SUBMITTED, `filled_quantity` "0", `stop_price`, no `limit_price`, and `fees[]` already filled with the broker's estimate (`SEC_FEE` 0.06, `FINRA_FEE` 0.01: `type, actual_value, receivable_value`); `commission` is `{}`. Listed about 3 s after the entry filled.
- Filled LIMIT BUY in history (`historical_orders_fill_and_stop.json`): `status` FILLED, `filled_quantity` = `total_quantity`, `filled_price` (average), `filled_time`/`filled_time_at`, `limit_price`, `fees` empty (no fee on a buy), `commission` `{}`. Placed 15:17:02.993, filled 15:17:03.293 UTC. History without `start_time`: the SDK says the window defaults to the last 7 days (`order_operation_v3.get_order_history`); the 2026-11-04 probe order (12 days old) was not listed, which fits either. The bot keeps only rows whose `filled_time_at` falls on the New York date it asks for. Pages: `pagination_key`, absent on the last page (SDK `list_order_history`, same route); no multi-page body recorded yet.
- Fees on a filled sell (history after the close, 2026-11-16): each filled SELL lists `fees[]` with `type`, `actual_value` and `receivable_value`, equal on both fills: TSCO MARKET 64 at 38.41, `SEC_FEE` 0.06 and `FINRA_FEE` 0.01; CYAB STOP_LOSS 918, `SEC_FEE` 0.01 and `FINRA_FEE` 0.18. `actual_value` is what the account was charged: the cash activities' `net_amount` is the fill's value less exactly their sum (TSCO 64 × 38.41 − 0.07 = 2458.17; CYAB 918 × 0.1814 − 0.19 = 166.3352). `commission` stays `{}` (no commission on this account). A working (unfilled) SELL already lists the same `fees[]` as an estimate; buys list none.

## Sub-dollar prices are rounded to cents in order rows (2026-11-16, CYAB)
- The bot sent LIMIT BUY 918 CYAB at 0.2333 and STOP_LOSS SELL at 0.1815. Detail and history return `limit_price` "0.23", `stop_price` "0.18", `filled_price` "0.23" and "0.18". Fees on the filled sell: SEC_FEE 0.01, FINRA_FEE 0.18 (`actual_value` = `receivable_value`).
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
- Latency (single samples): place ack 180-210 ms, Detail 130-170 ms, cancel 180 ms, screeners 160-255 ms, snapshot 100-130 ms.
- Observed 2026-11-16 (below): a fill, a working stop, a non-empty position and open-order list. Not yet: a stop that triggered, fees on a filled sell.

## Market data shapes (probe 2026-11-10)
- Screeners (`/market-data/screeners/gainers-losers/list`, `/market-data/screeners/top-actives/list`): bare JSON array of exactly 200 rows, not paginated; 20 keys: `amplitude, change, change_ratio, close, currency, currency_code, exchange_code, high, instrument_id, low, market_value, name, open, pe_ttm, pre_close, price, relative_volume_10d, symbol, turnover_rate, volume`; all values strings; no provider timestamp; `turnover` absent; `relative_volume_10d` missing in 33-68 of 200 rows. Losers = gainers route with `direction=ASC`.
- Gainers/losers `rank_type` values that answer (200 rows each, same 20 keys): `PRE_MARKET`, `DAY_1`, `AFTER_MARKET` (`tests/fixtures/webull/market_data/screener_gainers_losers_keys.json`). Which change each ranks by is the name's reading, not documented; the bot uses `DAY_1` in discovery and the session's one in the pre-market and post-market recorder (`[market_data] *_gainers_losers_rank_type`). Top actives: only `RELATIVE_VOLUME_10D` was probed.
- Snapshot (`/market-data/stocks/snapshots/list`, up to 100 symbols): strings except `last_trade_time`, `quote_time` (epoch ms numbers); keys include `ask, ask_size, bid, bid_size, price, volume, open, high, low, pre_close, trade_status, list_status, quote_time, last_trade_time`; `extend_hour_*` with `extend_hour_required` (sometimes missing in PRE); `trade_status` seen `ATH`, `CLS`; on weekends returns HTTP 200 with Friday's quote.
- Bars (POST `/market-data/stocks/bars/list`): 20 symbols per request (docs; probe M6); count per symbol, max 1200 (SDK, probe M6) vs 1650 (docs), request at most 1200; shape `result[] {delay_minutes, instrument_id, symbol, result[] {time, open, high, low, close, volume, trading_session}}`; unadjusted; default RTH only. `delay_minutes` reveals delayed data.
- L1 stream (not used by Tickr since 2026-12-07: quotes and trades come from the Massive stream; every "How Tickr uses it" line about `StreamSession` below describes the removed adapter): MQTT + POST `/market-data/streaming/subscribe`; protobuf, all-string fields: `Quote {basic{symbol, instrument_id, timestamp ms, trading_session}, asks[], bids[]}`; `notice` JSON 1001 (status), 1002 (entitlement pre-empted). The SDK reconnects every 10 s forever but does NOT resubscribe; the adapter must resubscribe the full set on every connect.
- Categories (SDK `webull/data/common/category.py`): US_STOCK, US_OPTION, HK_STOCK, US_ETF, HK_ETF, CN_STOCK, US_CRYPTO, US_FUTURES, US_EVENT, HK_FUTURES. Screeners take `category` (docstring: "Enum values: US_STOCK"). ETFs have their own category, but that a US_STOCK screener never lists ETFs or warrants is UNPROVEN. No screener or snapshot row states a security type (fixtures `market_data/`); the adapter looks it up in the instrument profile `sub_category` (M1 below).
- Bars request (SDK): `symbols, category, timespan (M1...), count`, optional `real_time_required` (default off: only finalized minute bars), `trading_sessions`, `start_time`/`end_time` in epoch ms. Bar `time` format: see M2 below.
- Parse all prices and quantities with `Decimal`, never float.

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
- Short terms in the profile: `shortable`, `easy_to_borrow`, `marginable` (booleans) and `intraday_margin_short`, `maintenance_margin_short`, `margin_requirement_short` (decimal strings). No row states a borrow or locate quantity or a borrow fee, and no route in the SDK reads one: what is borrowable beyond "easy to borrow" is unknown. The bot captures these rows for the screeners' instruments (runtime/profiles.py).
- `exchange_code` values seen: `NSQ`, `NYSE`, `PSE` (SPY), `NMS` (SOUNW).
- Numbers are decimal strings (`"0.2500000000"`).

Fixture: `tests/fixtures/webull/market_data/instruments_stocks_profiles_list_mixed_types.json`.

## M2 — M1 bar timestamp format (probed 2026-11-14, Sandbox, read-only)

Route: SDK `get_history_bar("AAPL","US_STOCK","M1",count=5)` → `POST /market-data/stocks/bars/list` (v3; market-data read, not trading).

- Envelope: `{"result":[{"symbol","instrument_id","delay_minutes","result":[bars]}]}`; `delay_minutes=0`.
- Bar `time`: ISO-8601 string with millisecond precision and a `+0000` offset (no colon), e.g. `"2026-11-13T20:59:00.000+0000"`. Parse with `strptime(..., "%Y-%m-%dT%H:%M:%S.%f%z")` (verified); `datetime.fromisoformat` accepts it on Python 3.14, rejects it on 3.9.
- Order: newest first.
- The label is the bar start: the last RTH bar of Friday 2026-11-13 is `20:59` UTC = 15:59 ET. Its volume (6,884,218 vs ~200k for neighbours) includes the closing auction.
- Each bar has `trading_session` (`RTH` here; `PRE`/`ATH` are the other requested values in the old bot).
- OHLC and volume are decimal strings.

Fixture: `tests/fixtures/webull/market_data/stocks_bars_list_aapl_m1.json`.

## M4 — M1 history by end_time / start_time (probed 2026-11-14, Sandbox, read-only)

Route: SDK `get_batch_history_bar(["AAPL"], "US_STOCK", "M1", ...)` → `POST /market-data/stocks/bars/list` (v3). Six requests; all returned HTTP OK, `delay_minutes=0`. Times below are America/New_York (EST from 2026-11-01, EDT before).

- **end_time is honored and exclusive.** Every request returned its newest bar at exactly `end_time − 1 min` (end 15:00 → newest bar 14:59; end 10:00 → 09:59). Bar `time` is the bar start (see M2).
- **start_time is honored, but returns one extra bar before it.** Window start 09:00, end 10:00 (2026-11-12) returned 61 bars, 08:59 … 09:59. Consistent with filtering on bar end inclusive on both sides (`start_time ≤ bar_start + 1 min ≤ end_time`). A caller wanting `[start, end)` by bar start must drop the bar labelled `start − 1 min`.
- **count is honored exactly up to 1200** (SDK doc maximum); there is no pagination key. To go further back, repeat with `end_time` = oldest returned bar time (exclusive end means no duplicate).
- **Order:** newest first.
- **Depth:** a 3-month-old window (end 2026-08-14 15:00 EDT) returned full bars. **Minute bars stop at 180 days:** a request whose `end_time` is older than 180 days is refused with HTTP `417`, `ILLEGAL_PARAMETER`, "end_time cannot be earlier than 180 days ago for minute-level timespan." (seen 2026-11-15 by the backtest minutes fetch for May 2026). The limit moves daily, so a long fetch must start its window with margin. Daily bars (D) reached back past it.
- **Sessions:**
  - `trading_sessions` omitted → RTH only, 09:30–15:59 (count 1200 from 2026-11-10 10:00 reached back to 2026-11-05 09:30, skipping the weekend with no bars).
  - `["PRE","RTH","ATH"]` → PRE 04:00–09:29, RTH 09:30–15:59, ATH 16:00–19:59. No overnight bars (20:00–03:59) are returned with these values.
  - Each bar carries `trading_session`; the day boundary in a mixed response is 19:59 (prior day ATH) → 04:00 (PRE).
- **Missing minutes:** extended-hours minutes with no trades have no bar (e.g. 2026-11-12 04:44 ET absent; several 1-minute holes in 2026-11-09 ATH). RTH minutes without trades have no bar either: the liquid early sample had none, but the bot's 2026-11-16 capture (`bars.jsonl`, 718 symbols with regular-session bars, 0 bars of zero volume) has 27% of RTH minutes missing between a symbol's first and last bar, 64% for the 197 symbols under $0.8M session dollar volume (16% at $0.8M and over). 10.2% of those thin symbols (20 of 197) had no 09:30 bar, their first bar at 09:31 to 10:06 ET; 2.7% of the others. Consumers must not assume a dense minute grid, in RTH included, nor a 09:30 bar.

Fixtures:
- `tests/fixtures/webull/market_data/stocks_bars_list_aapl_m1_window_pre_rth.json` — 09:00–10:00 window (PRE→RTH boundary, extra 08:59 bar); trimmed to 6 of 61 bars (full file is on the owner's Mac evidence folder).
- `tests/fixtures/webull/market_data/stocks_bars_list_aapl_m1_end_time_all_sessions_trimmed.json` — 12 representative bars of a 1200-bar all-sessions response; `_meta.trimmed` says so.
- **How Tickr uses it:** `WebullMarketData.bars_before` sends `end_time` only (never `start_time`, so the extra bar never arrives) and omits `trading_sessions` (RTH only; any other session is refused). `data.history` pages back with `end_time` = oldest bar start (for a batch of symbols, the latest of their oldest bars, see M6); its INCOMPLETE and NO_PROGRESS refusals remain as guards should the behaviour change.

## M6 — bars route batch limits (probed 2026-11-16 Sandbox read-only)

Route: `POST /market-data/stocks/bars/list` (M1, `end_time` given, no `start_time`).
- **At most 20 symbols per request:** 21 or more are refused whole with HTTP `417`, `ILLEGAL_PARAMETER`, "symbols size must be between 1 and 20".
- **`count` is per symbol:** a request of 20 symbols with count 1200 and `end_time` returned 1200 M1 bars for each of the 20 symbols in one response.
- **Served maximum 1200 M1 bars per symbol:** asked 1650 (the docs' M1 maximum), got 1200. Tickr asks at most 1200 (`[market_data] history_bars_per_request`).
- `end_time` exclusive as in M4.
- Rate limits: Sandbox 30 requests per 60 s per route (our config); docs say Production market data 60/min (Display) or 300/min (Non-Display), unverified. Quotas stay config values per environment (`requests_per_route_per_minute`, `route_limits`), never code.
- **How Tickr uses it:** `data.history` reads the prior sessions of up to 20 symbols per request and pages each batch back together (`MarketData.bars_before(symbols, end, count)`); the backtest's `WebullHistory.minute_bars` does the same offline.

## M5 — a screener symbol the snapshot and bars routes refuse (seen live 2026-11-16, Sandbox, read-only)

- From 09:31 ET the losers screener listed DJT (instrument_id 950188431, NMS, USD). The instrument profile of DJT answered 200 with the same instrument_id, exchange NMS, category US_STOCK, status OC, type COMMON_STOCK. Yet the snapshot and the M1 bars routes, with the same `category`, answered HTTP `417`, `INVALID_SYMBOL`, "The symbols does not exist in the category. [DJT]." both for DJT alone and for any request holding it: the whole request is refused, not just that symbol. Our request matches the profile, so the gap is on the provider side (why Webull refuses this one symbol is unknown; not seen on earlier days, DJT was not on the screeners then). The same code was seen 2026-11-14 for the bars of odd symbols such as 1ESC011 (backtest).
- The symbol is named only in the free-text message, so callers find it by splitting the request in halves (`data.discovery`, `backtest.fetch`), never by parsing the message.
- **How Tickr uses it:** `WebullMarketData` and `WebullHistory` raise `SymbolsRefused` (data.base) on `INVALID_SYMBOL`; discovery refuses the symbol as `SYMBOL_REFUSED`, reads the rest of the chunk, and remembers the symbol for `[market_data] refused_symbol_recheck_seconds` (and at most until the next session) so it costs the split once per period, then asks again. Before this, one such symbol failed every discovery pass (2026-11-16 09:30-10:5x ET: no candidates).
- **Across restarts (2026-11-16):** every discovery pass record (the day's `discovery.jsonl`) carries `session_open` and `refused_symbols` (symbol, stage, refused_at) still remembered; a restarted bot seeds the memory from the day's latest record, so its first pass does not split the same chunks again (before this, the first pass after each restart stopped on the snapshot budget). Each refusal keeps its own time for `[market_data] refused_symbol_recheck_seconds`; an unreadable record is journaled (`refused-symbols-unread`) and the memory starts empty.

## M3 — L1 QUOTE subscription capacity per stream connection (probed 2026-11-14, Sandbox, read-only, market closed)

One MQTT session; QUOTE subscribes via `POST /market-data/streaming/subscribe` (SDK `MarketDataStreaming.subscribe`), each request carrying only new symbols (never more than 100 in one request), cumulative 5 → 10 → 20 → 40 → 80 → 100 → 150.

- **The limit is 100 symbols per connection (session), cumulative**, not only per request. Steps up to 100 returned HTTP 200 with an empty body. The step to 150 sent only 50 new symbols and was refused:
  - HTTP `417`, error code `TOO_MANY_SYMBOLS_SUBSCRIPTION`, message `Maximum number of subscribe tickers:100`.
  - The refusal is a REST error on the subscribe call (SDK raises `ServerException`); no stream notice reports it. The already-subscribed 100 stayed (unsubscribe of exactly those 100 then succeeded).
- Success gives no per-symbol confirmation: an empty 200 body. A caller cannot learn from the response which symbols are live.
- Unsubscribe by explicit symbol list (≤100, `unsubscribe_all=false`) raised no error (the SDK does not surface its status on success).
- Stream `notice` messages arrive about once a minute, type `1001`, fields `drop`, `rtt`, `sent` (e.g. `{'drop': 0, 'rtt': 43, 'sent': 0, 'type': '1001'}`); no other notice types were seen.
  - **How Tickr uses it:** `StreamSession` turns each 1001 into a `StreamNotice` (every counter a whole number >= 0, else `MalformedResponse`, journaled as a stream error, stream unaffected); capture writes it to `notices.jsonl`; `python -m tickr.research latency` summarises it per hour. Units and per-interval vs cumulative counting are unproven.
- **Not measured (market closed):** whether quotes actually flow for all 100 symbols, update rates, and silent drops under load. Zero quote messages arrived in ~90 s, as expected on a Saturday. Repeat during RTH for that half.
- Not tested: the number of concurrent connections per App Key (docs claim ≤5) and whether two connections give 2 × 100.

Fixture: `tests/fixtures/webull/market_data/streaming_subscribe_capacity_ramp.json` (event log of the ramp; the universe filter excluded BK, EA, FI, MMC as ambiguous or not `COMMON_STOCK`/`OC`).
- **How Tickr uses it:** `[market_data] stream_max_symbols` (100, never above) caps one connection; `StreamSession` refuses a subscribe that would pass it before sending (`SubscriptionLimit`). A provider 417 `TOO_MANY_SYMBOLS_SUBSCRIPTION` under our cap would mean Webull counts differently (not expected since M3b; fallback only): the refused symbols are taken back out, the transport is reported down and a reconnect is requested (a fresh connection resets the count), and `SubscriptionLimit` is raised. `stream_reserved_symbols` keeps slots free of discovery candidates for the position and WATCH symbols. Discovery candidates and observer symbols use `StreamSession.subscribe_optional` / `unsubscribe_optional`: sent only on a live, in-sync connection, never past the budget reserve, and a failure is raised without a reconnect. Symbols the provider may still hold after a failed or refused optional request are kept as maybe-held: counted against `max_symbols`, never sent by the required sync (whose failure reconnects), unsubscribed optionally before the next optional subscribe, and forgotten on a new connection; a required subscribe that would pass the cap counting them unsubscribes them first. Only subscribing the position, entry and WATCH symbols uses the required path, whose failure reconnects; every unsubscribe goes the optional way.

## M3b — unsubscribe frees slots (probed 2026-11-14, Sandbox, read-only, market closed)

One MQTT session, `MarketDataStreaming.subscribe/unsubscribe`, QUOTE, US_STOCK. Every step returned HTTP 200 with an empty body:
1. subscribe 100 symbols in **one** request (accepted on a fresh connection);
2. unsubscribe 20 of them by explicit list (`unsubscribe_all=false`);
3. subscribe 20 new symbols → **accepted** (no `417 TOO_MANY_SYMBOLS_SUBSCRIPTION`): explicit unsubscribe frees slots;
4. `unsubscribe_all=true` (symbols, category and sub_types omitted) → accepted;
5. subscribe 100 symbols not currently subscribed (92 never used on this session) → **accepted**: `unsubscribe_all` frees all 100;
6. unsubscribe those 100 explicitly → accepted.

So the 100-symbol cap is on the current subscribed set per session, not on total symbols ever subscribed. Rotation inside one connection is possible. Not re-probed: a fresh 417 at the boundary after reuse (e.g. a 101st symbol after step 3); quote flow (market closed).

Fixture: `tests/fixtures/webull/market_data/streaming_subscribe_slot_reuse.json`.
- **How Tickr uses it:** `StreamSession` counts the current desired set against `stream_max_symbols` and sends unsubscribes before subscribes, so candidates rotate on one connection. The reconnect on a provider 417 under our cap stays only as a fallback.

## C — chart bars for GET /chart (SDK reading 2026-11-15; NOT probed beyond M1)

What is established:
- Route: the same `POST /market-data/stocks/bars/list` the bot uses (SDK `get_batch_history_bar`, v3). `count` max 1200 (SDK docstring; M4 proved it for M1); `end_time` exclusive, newest first (M4).
- M1 with `trading_sessions` `PRE,RTH,ATH` returns pre-market 04:00-09:29, regular and post-market 16:00-19:59 ET, each bar labelled in `trading_session`; extended minutes without trades have no bar (M4). The SDK sends the list comma-joined (`BatchHistoricalBarsRequest.set_trading_sessions`).
- How Tickr uses it outside the chart: a pre-market or post-market discovery or evaluation bars read sends `PRE,RTH,ATH` with `count` and keeps only the bars labelled with its own session (`broker.webull.read_bars`); a read with one extended label alone (`PRE` or `ATH`) is UNPROVEN and not sent. With the newest `count` bars across sessions, a session's own bars come first, so `[market_data] bars_per_symbol` (390) covers the whole pre-market (at most 330 bars) or post-market (at most 240).
- SDK `Timespan` enum (`webull/data/common/timespan.py`): S5, S15, M1, M5, M15, M30, M60, M120, M240, D, W, M, Y. The docstring says daily and longer bars are forward-adjusted, minute bars unadjusted. Only M1 has been probed; D is read by the backtest's daily fetch (`WebullHistory.daily_bars`), but no raw D body is recorded.
- Rate limits: Sandbox 30 per 60 s per route (docs, probe). Whether the count is per App Key (shared by every process using the key) or per connection/process is not documented; Production docs give "market data 60/60 s" without saying whether that is per route or for all market-data routes together.

Charts no longer read Webull: GET /chart reads Massive REST aggregates in the chart feed (`[chart] massive_enabled`, `tickr.data.massive_history`), so the bot keeps the whole Webull bars budget, and the chart probes and the chart client below are removed. The rest of this section is kept as the record of what was measured. Unproven, to be answered on the owner's Mac (read-only, any time; C4 needs the regular session). The gate for `[chart] webull_enabled = true` (the same words are in the key's comment in `config/bot.toml`):
- **Hard gate: C1 and C2.** C1 must pass in the environment being enabled: a Sandbox pass does not prove Production (other host, other token rules), so Production stays off until C1 passes there. C2 decides whether the chart's slice of the bars limit is needed (it is built and on either way).
- **C3 gates daily bars only** (ranges 1m, 3m, 1y). **C4 gates trusting the newest minute and half days** (1d/5d ranges on a running or half session). **C5 is optional.**
- C1 the API process as a second Webull client: the "Two processes, one token" check below, with `python -m tickr.api` (chart on) as the second process while the bot runs, in the environment to be enabled. Ready command for the client side: `python -m tickr.probes chart-client SYMBOL` (reads next to the running bot inside the chart's slice, needs `[chart] webull_enabled = true` from before the bot's start, refuses while the bot has a trade open; evidence in `data/probes/`). The API builds no chart client until the newest such run recorded for the environment says `passed`.
- C2 whether the bars-route limit is per App Key across processes: with the bot idle, two processes each send 20 bars requests within 60 s; a 429 in either proves the limit is shared (the chart's slice is then required, as built), none proves it is not. Ready command: `python -m tickr.probes chart-limit SYMBOL` (`[probe] chart_limit_*`; refuses while a bot process is recorded in the lock and during the regular session; evidence in `data/probes/`).
  - **C2 answered 2026-11-16 (Sandbox): `shared`.** `chart-limit SOFI` at 19:49 ET, bot stopped: 2 processes × 20 bars requests within one 60 s window against the Sandbox bars limit of 30 drew an HTTP 429, so Webull counts the bars-route limit per App Key across processes. The chart's own slice (`[chart] requests_per_minute`, taken from the bot's bars budget) is therefore required, as built. Evidence: `data/probes/2026-11-16/chart-limit-004941/summary.json`. Production not yet measured.
  - **C1 answered 2026-11-17 (Sandbox): `passed`.** `python -m tickr.probes chart-client` ran 01:19–01:28Z next to the running bot, with `[chart] webull_enabled = true`: the second Webull client (market data only, no account id, the same token folder) read its bars while the bot kept reading the broker and the token folder did not change. Evidence: `data/probes/2026-11-16/chart-client-011920/summary.json`. Production not yet measured: Production charts stay off until C1 passes there.
- C3 a raw D body for AAPL (count 30, `end_time` now): the `time` label (which UTC hour marks a New York date), whether a `trading_session` is present, whether today's partial bar is included during the session, and whether it includes extended-hours volume. Record it as `stocks_bars_list_aapl_d.json`. **Precondition for enabling:** the chart maps each D bar to `ny_date_of(time)`. If Webull labels a day at 00:00 UTC (19:00 or 20:00 ET of the day before), every daily candle would land one New York date early. Enable the chart only after this record shows the label falls on the bar's own New York date (for example 04:00/05:00 UTC, or later); otherwise the mapping must change first.
- C4 an M1 `PRE,RTH,ATH` body during the regular session with `end_time` = now: is the minute in progress ever returned (`real_time_required` off), and a half day (2026-11-27): does ATH end at 17:00 ET as the calendar says.
- C5 whether M5, M30, M60, W and M are accepted on this route (not needed: we aggregate from M1 and D ourselves; a check only).

How Tickr used it until charts moved to Massive: `WebullMarketData.history_bars` (M1 with all sessions, or D), called only by `tickr.api.chart`, through `chart_market_data_from_config`: its own market-data-only SDK transport (never reads the account id; refuses every non-market-data route before sending) and its own request budget of `[chart] requests_per_minute` per 60 s. With `[chart] webull_enabled` the bot's own budget for the bars route is lowered by the same number, so the bot and the API together stay within one route limit. While no session runs the slice is `[chart] quiet_requests_per_minute` instead: the bot side lowers its bars limit by it from the extended close to the next pre-market open, and the chart takes it only from a 60 s window after the first to a window before the second, so requests either side took under the other split have left the window (`budget_from_config`, `chart_budget_from_config`). A chart refused by its budget answers 429 at once; nothing is queued or retried. Everything else (5m/30m/1h from M1, W/M from D, the extended flag from the session calendar) is computed by us. `webull_enabled` ships false: GET /chart answers 503 until the gate above is met. With it on, the API builds the chart's client in a background thread after it starts serving, so status and commands never wait for a token confirmation; GET /chart answers 503 until the client is ready, or with the cause if building it failed.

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

The limit-exit chase (`[exit_chase]`, `tickr.engine.chase`, backlog X3, shipped off) therefore re-prices by cancel-then-place: the working chase LIMIT SELL is cancelled, and the next one is placed only after a Detail read shows the cancel took (or the order finished). It starts only when the trade has no live stop and no other close working, because a closing SELL while a stop reserves the shares is unproven; otherwise it refuses (`stop-resting`, `close-working`) and the close is one MARKET as before. Probe that would lift this (regular session, Sandbox): with a STOP_LOSS SELL for N shares working on a position of N, place a SELL LIMIT for N (refused, and which code, or accepted); then on a position of N + M, with the stop on N, a SELL LIMIT for M. A proven replace of a LIMIT SELL (F5 above proved a STOP_LOSS only; a LIMIT order is still to probe) would let the chase re-price without the cancel gap.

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
- So no broker-side stop works outside the regular session (both extended sessions probed): protection there is the bot's own (decisions.md
  2026-11-16 and 2026-12-02). A GTC CORE stop is accepted after the close; whether it survives to the next regular session and
  works there is UNPROVEN. Evidence: the Mac, `data/probes/2026-11-16/extended-000643/` (2026-11-16); the server,
  `data/probes/2026-12-02/extended-214637/` (2026-12-02).

## Q1 — which read is fresh outside the regular session (post-market probed 2026-11-19; pre-market and the 09:30 open probed 2026-12-02)

`tickr probe-quote-sources SYM...` (read only, sends no orders; docs/manual-trade.md) reads each
symbol four ways and prints the age of every time field in each answer: the snapshot as the bot
reads it; the snapshot with `extend_hour_required=true` (adds `extend_hour_*` fields, names in
`tests/fixtures/webull/market_data/snapshot_bars_keys.md`); the top of the book
(`/market-data/stocks/depths/list`, depth 1, SDK `get_quotes`); the newest trades
(`/market-data/stocks/ticks/list`, count 5, `trading_sessions` PRE,RTH,ATH, SDK `get_tick`).
Answers to record: which reads Sandbox serves (depths and ticks may need a data permission);
whether `quote_time`, bid and ask move with `extend_hour_required`; how old the freshest of them
is in the pre-market and the post-market. The extended-hours entry rule is set from this.

Post-market, 2026-11-19 18:29:57-18:30:01 ET, Sandbox, SOFI NIO AAPL SPY QQQ (evidence
`data/probes/2026-11-19/quote-sources-232957/sources.jsonl` in release 27753e64 on the owner's
Mac):
- All four reads answered HTTP 200 for every symbol: Sandbox serves depths and ticks with no
  extra data permission.
- `quote_time` is the same value in the snapshot, the extended snapshot and the depths read
  (the book's last change), and so are bid and ask. `extend_hour_required` does not change the
  book; it adds `extend_hour_change`, `_change_ratio`, `_high`, `_last_price`,
  `_last_trade_time`, `_low` and `_volume`, and turns `price` into the extended last
  (SPY: 715.0816) instead of the 16:00 close. `trade_status` reads `ATH`.
- `extend_hour_last_trade_time` equals the newest tick's `time` (SOFI, NIO, SPY, QQQ; AAPL's
  newest tick printed after the snapshot read; the snapshot matches its second tick). One extended snapshot therefore gives the book
  and the newest extended trade (time and price).
- Book ages at the read: AAPL 1.0 s, SPY 1.3 s, QQQ 0.7 s, SOFI 23.8 s, NIO 178.3 s; newest
  trade ages: SPY 0.9 s, AAPL 3.5 s, QQQ 4.4 s, SOFI 7.1 s, NIO 86.8 s. So the F7 ages were the
  market (thin books that do not change), not the read: an old `quote_time` on a fresh answer
  means an unchanged book.
- SPY and QQQ traded every few seconds (5 ticks within 8 s and 11 s): candidates for the
  liveness signal. Liveness still has to be proven per symbol for the watched stop (review of
  #707): an answered extended snapshot read for the trade's own symbol at the watch check.
- Ticks: `time` is a string of epoch ms (every other time is an integer), `side` N,
  `trading_session` ATH.

Pre-market, 2026-12-02 04:06:29 and 07:00:54 ET, Sandbox, the same five symbols, run on the
server in a one-off compose job next to the running bot (evidence
`data/probes/2026-12-02/quote-sources-*/sources.jsonl` on the server's data disk):
- All four reads answered HTTP 200 for every symbol at both times. Ticks carry
  `trading_session` PRE.
- The plain snapshot is stale in the pre-market: `price` is the previous 16:00 close for all five
  symbols, and `last_trade_time` stays at that close (about 43,600 s old at 04:06). The extended
  snapshot's `price` equals `extend_hour_last_price` and the newest tick. Its
  `extend_hour_last_trade_time` equals the newest tick's time. Its bid and ask equal the depths
  read. So the pre-market needs the extended snapshot, as the post-market does.
- Book ages (`quote_time`) at 04:06: SOFI 2.8 s, NIO 69.8 s, AAPL 25.1 s, SPY 1.5 s, QQQ 1.2 s.
  At 07:00: SOFI 88.0 s, NIO 72.4 s, AAPL 14.5 s, SPY 0.8 s, QQQ 0.6 s. Newest trade ages at
  04:06: SOFI 7.2 s, NIO 37.7 s, AAPL 2.2 s, SPY 2.7 s, QQQ 3.5 s. At 07:00: SOFI 14.8 s,
  NIO 4.2 s, AAPL 5.7 s, SPY 0.7 s, QQQ 0.6 s. As in the post-market, an old `quote_time` on a
  fresh answer is a book that has not changed. At 04:06 and 07:00 the newest SPY and QQQ trades were 0.6-3.5 s old.

The 09:30 open, 2026-12-02 09:30:00-09:30:07 ET, Sandbox, the same five symbols, run on the server
next to the running bot (evidence `data/probes/2026-12-02/quote-sources-143005/sources.jsonl`):
- `last_trade_time` of both snapshots becomes a regular-session time within seconds (ages
  0.2-2.4 s), and the newest ticks carry RTH. `price` is then not the newest trade: it is the book's
  midpoint (NIO 2.595 with bid 2.59 and ask 2.60; AAPL 351.605 with bid 351.57 and ask 351.64) or
  the ask (SOFI 13.73, SPY 738.23), while the newest ticks print NIO 2.6098, AAPL 352.07,
  SOFI 13.75 and SPY 738.26. A trade price at the open comes from the ticks read.
- `extend_hour_last_trade_time` stops at the last pre-market print (6-16 s before the read) and
  does not move after 09:30. A read that keeps using `extend_hour_last_*` after the open sees an
  aging last trade while the book is fresh. After the hand-over to the regular session, the newest
  trade time is `last_trade_time`, and its price is not in the snapshot.
- The extended snapshot read for SPY got HTTP 429 (`RateLimited`). That was the probe's eighth
  snapshot request in about 5 s, with the bot running on the same app key. The local budget then
  refused both QQQ snapshot reads (`BudgetExhausted`). The depths and ticks reads all answered.
  The Webull snapshot limit is shared by every process on the key. A probe at the open takes
  budget from the bot.

How Tickr uses it: no longer for the watched stop. The Webull quote stream is a partial tape
(Nasdaq Basic: in the regular session about 13% of SIP trades and 33% of volume, the minute's low
missed in 5 of 9 two-minute windows compared with Massive on 2026-12-07), and the HTTP reads cost
the per-key budget at the open. The bot-watched stop takes its NBBO and trades from the Massive
stocks stream instead (`runtime/massive_feed.py`, `runtime/extended_watch.py`); the extended
snapshot and ticks reads were removed from `WebullMarketData`.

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
  constructs it: probe M3's `SdkTradeEventsSource` (broker/webull.py) sends the same signed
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
- UNPROVEN: the bot (`tickr run`) and the watchdog (`python -m tickr.runtime watchdog`) are two processes with the same App Key and the same token folder (`[environments.*] token_dir`), each with its own SDK client, running at the same time. In Production (token checking on) one process may create, refresh or replace the token and so invalidate or disturb the other's token, or put a new token into PENDING that waits for the owner in the Webull app. Sandbox reports token checking disabled (see above), so Sandbox cannot prove or disprove this.
- Check before Production (owner, on the Mac, Production read-only, market closed is fine): with a NORMAL token, start a read-only process that holds the SDK client and reads positions every 30 s (`tickr status`-style reads, or the bot with the trading gate closed); while it runs, start `python -m tickr.runtime watchdog` (or a one-off read in a second process) twice; then confirm (1) neither process logs a token error or a PENDING wait, (2) the token file in `token_dir` is not rewritten (compare modification time and size before and after; never print its content), (3) the first process's reads keep succeeding for 10 minutes afterwards. If any fails, give the watchdog its own token folder or App Key before Production.

## K — trade-by-trade TICK on the L1 stream (probed 2026-11-17 19:08 UTC, Sandbox, regular session, `python -m tickr.probes tick SOFI NIO AAPL SPY QQQ`)

The SDK (3.0.3) has stream sub-types QUOTE, SNAPSHOT and TICK; a TICK message decodes to `TickResult {basic{symbol, instrument_id, timestamp ms, trading_session}, time, price, volume, side}`. The bot holds QUOTE, and TICK for some symbols (`set_ticks`, below); it never subscribes SNAPSHOT (KD-1). Evidence: `data/probes/2026-11-17/tick-190844` (events.jsonl, summary.json).

- **K1 answered: TICK streams on our OpenAPI L1 (Nasdaq Basic, free) entitlement.** TICK and QUOTE subscribes for 5 symbols were both accepted; in 60 s 660 ticks of all 5 symbols and 579 quotes arrived.
- **Tick fields as received:** `price` as sent (`2.843` for NIO: sub-cent digits are kept, not rounded to the cent); `volume` in shares (40 to 1231 in the first ticks); `side` `N` or `S` in the first ticks (`B` presumably for buys; the meaning of `N` is unproven, perhaps neutral or unknown aggressor); `time` a clock time without a date or milliseconds (`14:08:45`, New York time at 19:08 UTC), so the exact time of a tick is `basic.timestamp` (epoch ms), not `time`.
- **K2 answered: one connection holds at most 100 symbols for TICK.** Cumulative TICK subscribes to 20, 50 and 100 symbols were accepted; the 101st was refused with HTTP 417 `TOO_MANY_SYMBOLS_SUBSCRIPTION`, the same code and number as QUOTE (M3).
- **While TICK held 100 symbols, a QUOTE subscribe for one of them was accepted.** So adding a second type for a symbol already held does not count as a 101st entry. Whether TICK and QUOTE each have their own 100 (200 different symbols on one connection) or share 100 symbols across both types is NOT proven: a QUOTE for a symbol not already held for TICK was not tried.
- **How Tickr uses it now:** with `[market_data] stream_ticks_enabled` the bot holds TICK for its position, entry and WATCH symbols (each already held for QUOTE, so no extra slot) and writes every trade to `ticks.jsonl` (data/capture.py). Nothing trades on them yet. A TICK request is separate from the QUOTE ones; its failure never touches the quote subscriptions or the connection. A malformed TICK message is counted, and each capture flush writes one `ticks-refused` event. A new connection holds no TICK until the bot asks again. Research on trade-level features can rely on ticks being delivered for up to 100 symbols per connection.
- UNPROVEN, measured from that capture before the watch may use it:
  - whether TICK streams in the pre-market and the post-market, and with which `trading_session` labels;
  - whether it carries every print the HTTP ticks route has for the same minutes (pass rule: one HTTP print with no stream print of the same time, price and volume means not complete). Our entitlement is Nasdaq Basic, which may carry Nasdaq-venue prints only, so a missing stream print is never evidence;
  - whether `basic.timestamp` and the HTTP tick `time` share one clock and resolution;
  - order and duplicates after a reconnect.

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

T trailing stop (probe `tickr probe-trailing`, docs/manual-trade.md): T1 SELL TRAILING_STOP_LOSS PERCENTAGE DAY CORE accepted; T2 unit of `trailing_stop_step` (SDK sample sends "0.1": 10 % or 0.1 %?); T3 the stop price Detail shows rises with the price; T4 listed in open orders; T5 cancel; T6 triggers and fills. P1 how many seconds after Detail shows a fill the positions read shows it (the engine's Detail priority for a moved symbol relies on it). H1 (same probe, read only, measured after the trailing stop is placed) how many seconds after Detail shows a fill (the entry, then the closing sell) the order history shows it with the same filled quantity (0.76 s behind Detail, one sample above). Since then the engine also reads the history for fills while an entry works and more orders wait for Detail than one step reads (`[orders] history_fill_poll_seconds`, `Engine._read_history`): a row only brings a fill forward, Detail still reads and finishes every order. H2 (probed 2026-11-17 20:58 UTC, Sandbox, `python -m tickr.probes history`, bot flat): one page of 44 rows (one row per order, no combos split), no `pagination_key`, oldest 2026-11-16T15:17:02.993Z, newest 2026-11-17T20:25:01.544Z; all 18 orders the bot had acknowledged were listed, so the read was complete. Rows are not in one time order: grouped, newest first within a group. The page size is still UNPROVEN: the v3 route takes only `start_time`, `end_time` and `pagination_key` (no `page_size`; the SDK's v2 `page_size`, default 10, is deprecated), so a page holds at least 44 rows. H2b (probed 2026-11-17, Sandbox, `python -m tickr.probes history-since`, bot flat): `start_time` alone is refused in every format, HTTP 417 `OPENAPI_PARAM_ERR`, "Parameter error, invalid start_time,end_time, value: 2026-11-17T05:00:00.000Z,null" (first run 21:33 UTC: also `+0000` and epoch ms alone). With `end_time` too, UTC `2026-11-17T05:00:00.000Z` to `2026-11-17T21:50:17.000Z` (the API reference's yyyy-MM-dd'T'HH:mm:ss.SSS'Z') answered HTTP 200: 37 rows, all ours, oldest `place_time_at` 2026-11-17T14:34:17.436Z, no next page, so only orders placed inside the window. The same pair as `+0000` ("invalid start_time, value: 2026-11-17T05:00:00.000+0000") and as epoch ms ("invalid start_time, value: 1794891600000") is refused. How Tickr uses it: `WebullBroker.fills_today(day)` and `order_history` (the engine's fills-together read, for today's New York date) send the day's New York midnight to the next New York midnight, with every page; a day that has not begun on our clock is refused (`HISTORY_DAY_NOT_BEGUN`). H2b edges (2026-11-17 22:26 UTC, `history-since`, bot flat, evidence `history-since-222611`): an end at the next New York midnight, a time in the future, is accepted and lists at least what an end at now lists (`future_end_ok` true), so the window never depends on our clock against the broker's; a window starting 1 ms after the oldest listed order's `place_time_at` leaves that order out (`filters_on_placing` true): the window filters on placing time, and an order placed today stays listed after it fills or is cancelled. H2c (2026-11-17 22:46 UTC, post-market, `tickr probe-history-paging SOFI`, bot stopped, evidence `paging-224618`): 50 far BUY LIMIT DAY orders placed and cancelled one by one, none filled, account left clean. Today's window then answered one page of 87 rows (the day's 37 earlier orders and the 50), no next page; all 50 listed exactly once. So a page holds at least 87 rows. Rows run newest first by `place_time_at` except at 8 of 86 steps (rows 4, 6, 17, 28, 39, 58, 67, 74 are newer than the row before), so Tickr never relies on row order. Still unproven: paging with a window (no second page has been seen) and the exact page size. Until then the fills-together start-time check still counts one Detail read per fill. H2d (2026-11-27 18:36 UTC, Sandbox, post-market, owner's Mac, `tickr probe-open-orders-paging SOFI`, bot stopped, evidence `data/probes/2026-11-27/open-orders-183635/summary.json`): with 90 far BUY LIMIT orders working, one open-orders page listed all 90, each once, with no next page (`pagination_key`) and no page-size field. So an open-orders page holds at least 90 rows, at least the 86 the bot can hold at 20 slots (20 x `[orders] max_stops_per_trade` 4 stops + `[risk] max_working_entries` 6 entries); the bot's open-orders reads are one request each at 20 slots. The exact page size and a second page are still unseen (the adapter follows `pagination_key` up to `open_orders_max_pages` and refuses a longer list as incomplete). L1 (same probe, read only; a SELL stop on held shares) seconds from the trailing stop's place answer to the first open-orders read that lists it (the bulk stop check assumes one poll). L2 (same probe, before the entry; BUY stops, while the bot's stops are SELLs, so record the side with each number) per stop of `[probe] listing_stops` BUY STOP_LOSS orders sent back to back, seconds from its place answer to the first open-orders read listing it (recorded 2026-11-17, second run above: 3.1-3.8 s; `[orders] stop_listing_polls` 2 and `[risk] max_open_positions` 6 since then; it was held at 3 or below until then, review of the bulk stop check). F1 a Sandbox order fills, Detail shape of a fill and fees; F2 STOP_LOSS SELL accepted and visible in RTH; F3 stop triggers and fills; F4 cancel of a working stop, cancel-vs-fill race; F5 replace of a stop (answered 2026-11-27, section F5 above); F6 MARKET SELL in RTH; F6b a MARKET SELL, DAY, session CORE sent after the regular close (or before the open): rejected (which code), or accepted and queued for the next open (Tickr refuses to send one until this is proven, see `[session] close_order_cutoff_seconds`; no probe-day step sends one); F7 (answered for the post-market 2026-11-16 and the pre-market 2026-12-07, section above: no stop acts outside the regular session; a DAY CORE stop is refused after the close and accepted before the open, acting only from 09:30): the engine keeps calling `_protect` on an open trade after its DAY stop expires at the close, so a bot running after the close (for example with a `market-closed` fence) is refused with `OPENAPI_DAY_ORDER_NOT_ALLOWED_AFT_CORE_TIME_STOP_LIMIT`; F9 (answered 2026-11-16: positions, open orders, balance with a position); F10 DAY expiry status; real-time vs delayed Sandbox quotes; a closing SELL while a stop reserves the shares; a raw bars body and a snapshot during the regular session (M1/M2 above were probed on a closed market); L1 stream: a 417 at the boundary after slot reuse (101st symbol after a rotation); during RTH (M3 second half): a recorded quote frame (is bids[0]/asks[0] the best level, how many levels arrive), do quotes flow for all 100 symbols, notice 1002, resubscribe after a forced reconnect; how long a newly placed stop takes to be listed in open orders; how a halt or a non-tradable instrument shows in the snapshot (`trade_status`, `list_status`), the profile `status` (OC/CO/NT seen) and `GET /trade/instrument` (`trade_policy`, `forbid_reason`; never read by us yet; `tickr probe-tradability`, docs/manual-trade.md, records all three; the entry check `[risk] tradability_check_enabled` stays off until it has); chart bars C1-C5 (section C above: the API as a second client of one token, whether the bars limit is per App Key, a raw D body and its date label, the minute in progress and the half-day post-market in M1, other timespans).
The Monday 2026-11-16 probe day (docs/manual-trade.md, "Probe day", step 4) lists the output that answers each of these it can.
