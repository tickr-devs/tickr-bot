"""Backtest over past days: of a strategy over past gainers (docs/backtest.md), or of a set of rules
chosen in the apps (`rules`, docs/backtest-rules.md).

The bot process imports only `replay`, the engine behind what its history shows beside a past trade
(api/after.py); it never imports the rest."""
