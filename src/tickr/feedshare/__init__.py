"""tickr-feed: one Massive stocks connection shared by several bots (docs/feed-share.md).

A process of its own, off by default. It speaks Massive's protocol to the bots, so a bot joins or
leaves it by its `[massive]` hosts and key alone and no trading code knows it exists. Nothing
outside this package imports it, and it imports nothing of the bot.
"""
