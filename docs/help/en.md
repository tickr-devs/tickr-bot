# Tickr.bot help

Help for a person who uses the bot, not for whoever runs its server (that is
[operations.md](../operations.md) and [reference.md](../reference.md)). The same rows in Spanish:
[es.md](es.md). No app or page shows these texts yet. "Set up" describes the first run as it is
designed (backlog P2); the rest describes the bot as it works today.

`tests/test_help_docs.py` checks that every setting, reason and alert is in exactly one row, in both
languages. The codes in the first column are for the apps; a person never sees them.

"Your broker's app" is where you see and close positions without the bot. "ET" is New York time.

## Set up

1. **Sign in.** Use the account your invitation was sent to and add a passkey.
2. **Connect your broker.** You sign in on the broker's own page and choose what to allow. The bot
   never sees your broker password.
3. **Choose the account.** The bot starts with paper trading: real prices, no real money.
4. **Check the account.** The bot reads your balance, positions and open orders. It sends nothing.
   A position you opened yourself stays yours: the bot does not sell it and does not trade that
   stock while you hold it.
5. **Set your limits.** Start with the loss per trade and the loss per day. See "Settings".
6. **Check the notifications.** Send a test alert. If it does not reach your phone, allow
   notifications for Tickr.bot in the phone's settings and send it again.
7. **Start the bot.** It checks itself first and says what is missing if it cannot start.

## Three things to know

- **The stop.** From 9:30 to 16:00 ET each position has a stop order at your broker. It works even
  if the bot goes quiet. Before 9:30 and after 16:00 the broker takes no such order, so the bot
  watches the price itself. If the bot goes quiet in those hours, nothing limits the loss.
- **A stop is not a promise of price.** After a halt or a sharp move the sale can fill well below
  the stop. A loss can be larger than planned.
- **Pause, stop and close are different.** Pausing entries stops new purchases and keeps the
  positions. Stopping the bot also ends its own watching of the price. "Close all" sells.

## Settings

A stricter limit works at once. A looser one asks for Face ID or Touch ID and works from the next
session. The lines below say otherwise where that differs.

| Code | What it does | How to choose |
| --- | --- | --- |
| `risk.planned_loss_usd` | The loss you accept on one trade if its stop is hit. The bot buys fewer shares when the stop is far away. | Pick a sum you can lose several times in one day. It is a plan, not a ceiling: a gap can lose more. |
| `risk.position_notional_cap_usd` | The most money in one position when it is opened. | Lower it to spread money over more stocks. |
| `risk.max_daily_loss_usd` | The most the bot plans to lose in a day. It counts closed trades, the risk of open ones and the risk of the next one. | When it is reached, no new trades today. Open positions keep their stops. |
| `risk.min_daily_room_usd` | How much of the daily limit must be left for a new trade. | Raise it if you do not want tiny trades near the limit. |
| `risk.max_weekly_loss_usd` | The same limit for the week, Monday to today. 0 turns it off. | Use it together with the daily limit. |
| `risk.stop_out_streak_limit` | How many stops in a row at a loss end the day. 0 turns it off. | A low number ends bad days early and also skips recoveries. |
| `risk.max_open_positions` | The most positions open at once. | Fewer positions are easier to follow and close by hand. |
| `risk.max_working_entries` | The most buy orders waiting at once. | Leave it unless many orders wait without filling. |
| `risk.symbol_cooldown_after_loss_enabled` | Leaves a stock alone for a while after it closed at a loss. | Keep it on to avoid buying the same falling stock again. |
| `risk.symbol_cooldown_minutes_after_loss` | How long that pause lasts. | A longer pause means fewer repeat trades. |
| `risk.max_entry_rest_bars` | How many minutes a buy order may wait before it is cancelled. | A shorter wait means fewer purchases at an old price. |
| `risk.max_quote_age_seconds` | How old a price may be when the bot decides. | Leave it. A higher number lets the bot act on older prices. |
| `risk.max_clock_skew_seconds` | How far a price's time may be ahead of the bot's clock. | Leave it. It guards against wrong time stamps. |
| `risk.buying_power_max_age_seconds` | How old the last reading of your buying power may be. | Leave it. A higher number risks refused orders. |
| `risk.entry_snapshot_interval_seconds` | How often the bot asks for a fresh price while a buy order waits and its live price is too old. | Leave it. A change waits until no position is open. |
| `session.premarket_enabled` | Lets the bot trade before 9:30 ET. A change works from the next session. | Turn it on only if you accept trades with no stop at the broker. |
| `session.postmarket_enabled` | Lets the bot trade after 16:00 ET. A change works from the next session. | The same: the bot watches the stop itself. |

### When a setting is not accepted

Nothing changes when the bot refuses a value.

| Code | What it means | What to do |
| --- | --- | --- |
| `BELOW_MINIMUM`, `ABOVE_MAXIMUM`, `OFF_STEP` | The number is outside the allowed range or step. | Enter a number the screen allows. |
| `RULE_BROKEN` | The value does not fit another setting. | Change the other setting too. The message names it. |
| `WRONG_TYPE`, `VALUE_MISSING` | The value is empty or of the wrong kind. | Enter it again. |
| `UNKNOWN_KEY` | This version of the bot has no such setting. | Update the app. |
| `ENGINEERING_KEY`, `CLOSED_KEY` | The setting cannot be changed from an app. | Nothing to do. |

## Why the bot is not buying

Most of these need nothing from you: no trade is often the right result. None of them stops the
bot from protecting and closing what is already open.

### The bot or the day

| Code | What it means | What to do |
| --- | --- | --- |
| `bot_stopped` | The bot is stopped. | Start it when you want it to trade. |
| `bot_starting`, `startup_reconcile`, `RECONCILIATION_NOT_DONE` | The bot is starting and comparing its records with your broker. | Wait. If it lasts, contact support. |
| `bot_stopping`, `shutting_down` | The bot is stopping. | Wait for it to stop. |
| `entry_stop`, `ENTRY_STOP_SET` | New entries are paused. | Press "Resume entries" when you are ready. |
| `watchdog_started` | The bot was started automatically to look after an open trade. New entries wait for you. | Check your positions, then contact support to allow entries again. |
| `no_session_today`, `HALF_DAY` | The market is closed today, or it is a short day the bot skips. | Nothing. |
| `outside_regular_session`, `OUTSIDE_REGULAR_SESSION`, `market_closed` | The market is closed now, or trading in this part of the day is off. If a close is waiting, the stop stays. | Nothing. To close a position now, use your broker's app. |
| `before_first_entry`, `BEFORE_FIRST_ENTRY`, `after_last_entry`, `AFTER_LAST_ENTRY` | It is too early or too late in the day for a new trade. | Nothing. |
| `strategy_not_extended`, `STRATEGY_NOT_EXTENDED` | The bot does not open trades in this part of the day. | Nothing. |
| `calendar_unknown`, `CALENDAR_UNKNOWN`, `CALENDAR_DAY_MISMATCH`, `SESSION_TIMES_INVALID` | The bot cannot tell when the market is open today, so it does not trade. | Contact support. |
| `strategy_not_loaded`, `entries_not_wired`, `DECISION_NOT_ACTIVE` | The trading model is not loaded or is not the active one. | Contact support. |
| `CLOCK_INVALID`, `disk_low` | The bot's server has a problem with its clock or its disk. | Contact support. |

### Your limits

| Code | What it means | What to do |
| --- | --- | --- |
| `daily_ceiling`, `DAILY_CEILING` | There is no room left under today's loss limit. | Nothing. Trading resumes on the next trading day. |
| `weekly_ceiling`, `WEEKLY_CEILING` | There is no room left under this week's loss limit. | Nothing. Trading resumes next week. |
| `stop_out_streak`, `STOP_OUT_STREAK` | Too many stops in a row today. | Nothing. Trading resumes on the next trading day. |
| `daily_money_unknown`, `DAILY_MONEY_UNKNOWN`, `DAILY_MONEY_INVALID`, `weekly_money_unknown`, `WEEKLY_MONEY_UNKNOWN`, `WEEKLY_MONEY_INVALID` | A price or a fee of a closed trade is not known yet, so the bot cannot count the loss. | Wait. If it is still there the next day, contact support. |
| `POSITION_LIMIT_REACHED`, `WORKING_ENTRY_LIMIT_REACHED` | The most positions or waiting orders is reached. | Nothing, or raise the limit. |
| `own_trade_open`, `OWN_POSITION_OPEN`, `OWN_ORDER_WORKING` | The bot already holds this stock or has an order in it. | Nothing. |
| `SYMBOL_COOLDOWN` | This stock just closed at a loss. | Nothing. The pause ends by itself. |
| `NOTIONAL_OVER_CAP`, `PLANNED_LOSS_OVER_LIMIT` | The trade would be larger than your limits allow. | Nothing. |
| `QUANTITY_BELOW_ONE` | Your limits do not allow even one share. | Nothing. If it happens often, your loss per trade or position limit is low for these prices. |
| `BUYING_POWER_SHORT` | There is not enough buying power. | Add money, or close a position. |
| `BUYING_POWER_UNKNOWN`, `EQUITY_UNKNOWN` | The broker has not said how much money is available. | Wait. If it lasts, check the broker connection. |

### The stock or its price

| Code | What it means | What to do |
| --- | --- | --- |
| `DECISION_NOT_ENTER`, `SETUP_INVALIDATED`, `PRICE_OUTSIDE_WINDOW` | The model did not choose this stock, or the price moved away before the order. | Nothing. |
| `SPREAD_TOO_WIDE`, `PRICE_COLLAR_BREACH`, `PRICE_COLLAR_UNKNOWN` | The gap between buyers and sellers is too wide, or the price jumped. | Nothing. |
| `QUOTE_MISSING`, `QUOTE_STALE`, `QUOTE_INVALID`, `QUOTE_TIME_INVALID`, `QUOTE_SYMBOL_MISMATCH` | There is no fresh, valid price for this stock. | Nothing. |
| `market_feed_down`, `watch_blind` | The live prices are not reaching the bot. Outside 9:30 to 16:00 ET it sells a position whose price it cannot see. | Wait. If you hold a position, look at it in your broker's app. |
| `INSTRUMENT_HALTED`, `INSTRUMENT_CLOSE_ONLY`, `INSTRUMENT_DENIED`, `INSTRUMENT_NOT_TRADABLE`, `TRADABILITY_UNKNOWN` | The stock is halted, or the broker does not let you buy it now. | Nothing. |
| `COUNT_INVALID`, `DECISION_INCOMPLETE`, `DECISION_INVALID`, `ORDER_PRICES_MISSING`, `ORDER_PRICES_INVALID`, `QUANTITY_NOT_WHOLE`, `ENGINE_REFUSED` | The bot's own check of the trade failed, so it did not send it. | Contact support if you see it more than once. |

### The broker and your orders

| Code | What it means | What to do |
| --- | --- | --- |
| `broker_read_failed`, `BROKER_READ_MISSING`, `BROKER_READ_STALE`, `detail_budget`, `detail_unreadable` | The bot cannot read fresh data from your broker. | Wait. If it lasts, check that your broker's app works. |
| `cancel_not_sent`, `ENTRY_BUDGET_UNAVAILABLE`, `STOP_BUDGET_UNAVAILABLE`, `TRADABILITY_BUDGET_UNAVAILABLE` | The broker limits how many requests the bot may send. It keeps room for stops first. | Nothing. |
| `unknown_order`, `cancel_unknown`, `replace_unresolved`, `UNRESOLVED_EXPOSURE` | The result of an order is not known yet. The bot asks the broker and never sends it twice. | Do not repeat the order by hand. Look at it in your broker's app. |
| `order_missing`, `order_conflict`, `status_unknown`, `resurrected`, `cancel_failed` | The broker shows an order differently from what the bot expects. | Look at the order in your broker's app. If it stays, contact support. |
| `foreign_position`, `foreign_order`, `FOREIGN_EXPOSURE` | The account has a position or an order the bot did not open. | Nothing if it is yours. The bot leaves it alone. |
| `quantity_mismatch` | The broker shows a different number of shares than the bot's orders explain. | If you bought more of the same stock yourself, sell those shares yourself. If not, contact support. |
| `unprotected`, `over_protected`, `closing` | The bot is placing, correcting or replacing a stop, or closing a position. | Wait. An alert follows if it does not finish. |
| `unprotected_timeout`, `stop_rejected`, `stop_held` | A position has no confirmed stop. | Open your broker's app now. Set a stop or close the position. |
| `exit_refused`, `exit_not_filled`, `extended_exit_slow` | A sale was refused or is not filling. | Open your broker's app. Check for a trading halt and close by hand if you need to. |
| `held_outside_sessions` | A position is open while no trading session is open. | Nothing can be sold now. The bot sells it when the next session opens. |
| `broker_account`, `account_changing` | The chosen broker account is missing, or it is being changed. | Choose the account in Settings and wait for the bot to restart. |

### Trading is not switched on

| Code | What it means | What to do |
| --- | --- | --- |
| `trading_enabled`, `authorization_valid` | Trading is allowed. This is not a problem. | Nothing. |
| `trading_gate_closed`, `GATE_CLOSED`, `trading_disabled` | Trading is not switched on for this account. | Check that the broker is connected and the right account is chosen. |
| `no_broker_key` | No broker is connected. | Connect your broker. |
| `credentials_changing`, `restart_pending` | The broker connection is being changed. | Wait for the bot to restart. |
| `authorization_file_not_set`, `authorization_file_missing`, `authorization_not_toml`, `authorization_keys_wrong`, `authorization_other_environment`, `authorization_other_key`, `authorization_digest_mismatch` | Live trading has no valid permission for this account and these settings. | Turn live trading on again. If it does not help, contact support. |
| `generation_variable_missing`, `credential_state_missing`, `credential_state_unreadable`, `credential_state_malformed`, `credential_state_other_environment` | The bot cannot confirm which broker connection is active. | Contact support. |

## Why a stock was not considered

| Code | What it means | What to do |
| --- | --- | --- |
| `EXCHANGE_NOT_ALLOWED`, `CURRENCY_NOT_ALLOWED`, `SECURITY_TYPE_NOT_ALLOWED`, `SECURITY_TYPE_UNKNOWN`, `SYMBOL_REFUSED` | It is not a common stock on a main US exchange, or the bot cannot tell. | Nothing. |
| `STRATEGY_LIQUIDITY` | Too few shares trade to buy and sell it safely. | Nothing. |
| `NO_QUOTE`, `NO_BARS`, `QUOTE_STALE`, `QUOTE_FROM_FUTURE`, `QUOTE_INVALID`, `CONFLICTING_ROWS`, `DELAYED_DATA` | The price data for it is missing, old or contradictory. | Nothing. |

## What to do on each alert

**Now**: open your broker's app at once. **Today**: look before the next session. **For
information**: nothing to do.

| Code | When | What happened | What to do |
| --- | --- | --- | --- |
| `unprotected-position` | Now | A position has no confirmed stop. The bot keeps trying to place one. | If the stop does not appear, set one or close the position in your broker's app. |
| `stop-rejected` | Now | The broker refused the stop. | Set a stop or close the position in your broker's app. |
| `exit-refused` | Now | The broker refused to sell. | Close the position in your broker's app. |
| `exit-not-filled` | Now | A sale is not filling. | Check for a trading halt in your broker's app. Do not add a second sell order while the first is open. |
| `flatten-after-close` | Now | A position had to be closed, but the market was already shut. No sale was sent. | Decide in your broker's app whether to hold it or sell it when trading opens. |
| `not-flat-after-flatten`, `watchdog-not-flat` | Now | The day is over and a position or an order is still open. | Close it or cancel it in your broker's app. |
| `unknown-order-status` | Now | The result of an order is not known. The bot does not send it again. | Look at the order in your broker's app. Do not repeat it before you know. |
| `stream-lost-with-position`, `market-feed-down` | Now | Live prices stopped. Before 9:30 and after 16:00 ET the bot then cannot watch the stop. | Watch your positions in your broker's app until the prices are back. |
| `bot-crashed`, `bot-down-with-open-trade`, `watchdog-restart-failed` | Now | The bot is not running and a position may be open. | Check the position and its stop in your broker's app. Close it by hand if you do not want to wait. |
| `bot-down`, `bot-did-not-start`, `preflight-failed`, `watchdog-restart-refused` | Today | The bot is not running, so it does not trade. | Open the app and read the reason. Start the bot again or contact support. |
| `bot-did-not-stop` | Today | You stopped the bot and it is still running. | Wait a minute, then check its status. Contact support if it still runs. |
| `watchdog-cannot-check` | Today | The safety check could not tell whether everything is closed. | Look at your positions in your broker's app. |
| `broker-reads-failing` | Today | The bot cannot read your account. | Check that your broker's app works and that the connection was not removed there. |
| `token-needs-confirmation` | Today | The broker asks you to confirm the connection. | Confirm it in your broker's app. |
| `foreign-exposure` | Today | The account has a position or an order the bot did not open. | Nothing if it is yours. If not, check who has access to your broker account. |
| `strategy-not-loaded` | Today | The trading model did not load. The bot protects open positions and opens nothing new. | Contact support. |
| `fees-unknown` | Today | The broker has not reported a fee yet, so today's result is not final and entries wait. | Wait. Contact support if it is still there the next day. |
| `disk-low`, `api-credentials-unexpected`, `auth-authority` | Today | The bot's server needs attention. | Contact support. |
| `protection-change-ignored` | Today | The settings changed while the bot was running and the change was not taken. The earlier protection still works. | Open Settings and check the values. |
| `risk-command-used` | Today | Someone resumed entries or started the bot from one of your devices. | If it was not you, sign that device out and change your sign-in. |
| `device-session` | Today | A device signed in or was signed out. | If it was not you, sign that device out and change your sign-in. |
| `remote-auth-blocked` | Today | Too many failed sign-in attempts from one address. It is blocked for a while. | Nothing if it was not you. If it was, wait and sign in again. |
| `daily-ceiling-reached` | For information | Today's loss limit is reached. No new trades today. | Nothing. Open positions keep their stops. |
| `watchdog-restarted-bot` | For information | The bot was started again so that it closes the day's positions. | Nothing. |
| `observers-stopped` | For information | Extra recording is off for today. Trading goes on. | Nothing. |
| `fees-corrected` | For information | A fee was corrected from the broker's records. Today's result may change a little. | Nothing. |
