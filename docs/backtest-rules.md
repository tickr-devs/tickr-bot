# Backtest of rules (simulated)

The operator apps let the owner open a past day of the whole market, see which stocks rose and
fell, and check what a set of rules would have bought and sold. `tickr.backtest.rules` holds the
parts of it that run on the bot's server. It never trades and never changes the bot's own rules.

It is one of the two ways to run the backtest. The other, `docs/backtest.md`, runs a frozen strategy
over stored days and writes a report. This one is interactive: it must answer in seconds for a set
of rules the person has just changed.

## Day files

One file per session, `YYYY-MM-DD.jsonl.gz`, holding every stock a rule could buy that day. Beside it
stands `YYYY-MM-DD.before.jsonl.gz`, the regular hours of the sessions before it for the same stocks: a
strategy's replay needs it (`docs/backtest.md`), rules do not. The
format is in `src/tickr/backtest/days.py`, the limits in `config/backtest.toml`:

- every common stock and ADR that was at least `min_high_percent` above its previous close at some
  minute between 04:00 and 20:00 New York, above the floors of price and money traded;
- the `losers_kept` deepest falls at the close, for the list of losers;
- in the header, how many stocks of the whole market rose, fell and stood still.

The close is the last regular minute traded. A stock that traded only outside regular hours (halted
through them, say) is kept and counted with the last minute it traded. Prices are rounded to 1/10000
dollar on import.

What a day file does not hold, by design:

- quotes: prices are minute bars of trades, so a fill is an assumption, not a fact;
- early closes: the bot does not trade them;
- a stock on the day its split takes effect: its previous close is on another scale;
- a stock without a regular trade on the previous session: it has no previous close;
- days of the sealed exam window (`config/research.toml`): they are refused when written and when
  read, and never listed.

The list of stocks is chosen with the whole day known, which is safe only for rules that ask for at
least `min_high_percent`: below it a stock that never got that far would be missing. The limit is
written into each file's header, so a reader can tell.

## Import

```
python -m tickr.backtest rules-import --bars DIR --splits FILE --types FILE \
  --from 2024-01-03 --to 2024-12-31 --out DIR
```

The inputs are described at the top of `src/tickr/backtest/rules/importer.py`. Each day needs the
minute file of its previous session too, so the first day needs one file from before it; the first
session after a sealed range cannot be built, because its previous session is sealed.

The second file needs the minute files of `[market_data] history_sessions` sessions before the day.
Where one of them is missing, sealed or older than `first_day`, the day is written without it, the
import says "for rules only", and a strategy cannot be replayed on that day. A damaged minute file
is another matter: it stops the import (`bars_unreadable`), whichever day needs it.

Days that already have their files are skipped, so a stopped import is started again with the same
command. A day that lacks only its second file is built again, with both, once the sessions before
it are there. Delete a day's file to build it again.

## Rules

`config/backtest-rules.toml` lists every rule with its limits, the lengths of the indicators and
the built-in sets. A set arrives as `{"entry": {...}, "exit": {...}, "money": {...}}` with the same
names; `book.py` refuses an unknown name or a value outside its limits and never adjusts one. All
entry rules that are on must hold on the same finished minute; the first exit that comes true sells.

Since the list of stocks in a day file is chosen by how far they rose, an entry rule can not ask for
less than the file holds (`rise_percent`, `price_usd`, `traded_usd`).

"Bot now" is close to price-action-v3, not the same: the backtest has minute bars of trades only.
What the strategy itself would do is a question for `docs/replay.md`.

## Money

Each day starts with `cash_usd`, and all stocks share it. `engine.py` says in which order things
happen inside a minute. In short: a decision is made on a finished minute and filled at the open of
the stock's next traded minute, `slippage_percent` worse; a stop acts inside a minute, from the
minute of the buy on, and wins over the profit target when a bar reaches both after its open.

Results are better than real ones would be: spread, fees, trading halts and orders filled in part
are not modelled, and nobody else's order reacts to ours.

## Results and saved sets

```
python -m tickr.backtest rules-run --days DIR --results DIR --rules FILE --from 2024-01-03 --to 2024-12-31
```

calculates the days of the range that have no result yet for these rules. Results are a cache
(`store.py`): one file per day and set of rules, deleted from the one used longest ago when they
take more than `[runs] results_mb`. The sets a person saves are in one file (`sets.py`), which is
never replaced when it cannot be read.

## The AI

```
python -m tickr.backtest --config config/bot.toml rules-assistant
```

answers the questions asked in the apps (`assistant.py`), one at a time, with Claude. It is a
process of its own, because it holds the Anthropic key and the API faces the internet; the two meet
in files (`chat.py`). Claude gets the question, the rules on the screen and four tools: calculate
variants of the rules, look at the best and worst trades, look at the stock open on the screen, and
propose rules. The process runs them with the engine and the limits everything else uses, so a
proposal is never outside the limits, and it becomes a saved set only when a person saves it.

The days of the chosen period are split. Claude works with the first `worked_percent` of them; the
rest are kept from it, and each proposal is calculated on them too. Only that second number says
something about rules picked for the first. It wears out: after many proposals on the same period
the best of them is again partly luck.

Limits: money per question and per day, time and variants per question (`config/backtest.toml`,
`[ai]`). The most a request can cost is set aside before it is sent. No question is answered during
the bot's trading day. Without the key, or while the process is down, the rest of the backtest
works and the apps name the cause.
