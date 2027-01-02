# History simulation (simulated)

The operator apps let the owner open a past day of the whole market, see which stocks rose and
fell, and check what a set of rules would have bought and sold. `tickr.simulation` holds the parts
of it that run on the bot's server. It never trades and never changes the bot's own rules.

It differs from the other two tools: `docs/replay.md` runs one strategy over chosen bars files,
`docs/backtest.md` runs a frozen strategy over stored days and writes a report. The simulation is
interactive: it must answer in seconds for a set of rules the person has just changed.

## Day files

One file per session, `YYYY-MM-DD.jsonl.gz`, holding every stock a rule could buy that day. The
format is in `src/tickr/simulation/days.py`, the limits in `config/simulation.toml`:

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
python -m tickr.simulation import --bars DIR --splits FILE --types FILE \
  --from 2024-01-03 --to 2024-12-31 --out DIR
```

The inputs are described at the top of `src/tickr/simulation/importer.py`. Each day needs the
minute file of its previous session too, so the first day needs one file from before it; the first session after a sealed range cannot be built,
because its previous session is sealed. Days that
already have a file are skipped, so a stopped import is started again with the same command.
Delete a day's file to build it again.
