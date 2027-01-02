"""Backtest of rules: rules tried on past days of the whole market (docs/backtest-rules.md).

It reads packed day files (`days`), written once by `importer` from whole-market minute files.
Nothing here reads a broker, sends an order or changes a setting of the bot."""
