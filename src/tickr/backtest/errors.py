"""Typed refusals of the backtest tool. Each carries one cause; nothing is guessed."""

from __future__ import annotations


class BacktestError(Exception):
    """Bad input, settings or provider data: the step stops and says why."""


class BacktestRefused(BacktestError):
    """A refusal of the backtest of rules. `cause` is a snake_case word for the API and the
    records, `detail` names what was checked (never a path)."""

    def __init__(self, cause: str, detail: str = "") -> None:
        super().__init__(f"{cause}: {detail}" if detail else cause)
        self.cause = cause
        self.detail = detail
