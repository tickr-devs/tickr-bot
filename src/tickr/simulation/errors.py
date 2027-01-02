"""Typed refusals of the simulation: one stable cause word each, nothing is guessed."""

from __future__ import annotations


class SimulationRefused(Exception):
    """`cause` is a snake_case word for the API and the records, `detail` names what was checked
    (never a path)."""

    def __init__(self, cause: str, detail: str = "") -> None:
        super().__init__(f"{cause}: {detail}" if detail else cause)
        self.cause = cause
        self.detail = detail
