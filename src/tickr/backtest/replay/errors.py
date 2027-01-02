"""Typed refusals of the replay tool. Each carries one cause; nothing is guessed or clipped."""

from __future__ import annotations


class ReplayError(Exception):
    """Base class: the replay refused to run or to continue."""


class SettingsError(ReplayError):
    """The replay settings file is missing a key, has an unknown key, or a bad value."""


class StrategyContractError(ReplayError):
    """The strategy returned a decision that breaks the interface contract."""


class MeasuredSlippageError(SettingsError):
    """The measured slippage file the settings select is missing, malformed, or holds too few
    measured stopped trades."""
