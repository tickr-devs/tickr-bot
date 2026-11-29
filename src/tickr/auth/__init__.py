"""tickr-auth: the account service behind api.tickr.bot/auth.

A separate process with its own OS user, store and secret: it signs people in and hands the bot
API a short single-use grant (tickr.auth.grant); it never touches orders, broker credentials or
the bot's data folder, and the trading API never sees a password or a factor.
"""
