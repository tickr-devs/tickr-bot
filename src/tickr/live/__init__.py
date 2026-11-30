"""Live control: the owner's switch for opening risk in an environment that requires owner
authorization, and the admission fence every broker send passes (docs/live-control.md).

Nothing here is wired into the API, the engine or the broker adapter yet: the store and its
rules are tested on their own, with a temporary store and an injected broker.
"""
