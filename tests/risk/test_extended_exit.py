"""Prices and spacing of an extended-hours trade's exit (risk.extended_exit)."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path

import pytest

from tickr import config
from tickr.risk import extended_exit

ROOT = Path(__file__).resolve().parents[2]
S = replace(config.load(ROOT / "config" / "bot.toml").session,
            extended_exit_offset_percent=D("0.5"), extended_exit_offset_step_percent=D("0.5"),
            extended_exit_max_offset_percent=D(3), extended_exit_reprice_seconds=D(20),
            extended_exit_slow_after_attempts=3, extended_exit_slow_seconds=D(60))


@pytest.mark.parametrize(("attempt", "offset"), [(0, "0.5"), (1, "1.0"), (5, "3.0"), (50, "3")])
def test_offset_grows_to_its_largest(attempt: int, offset: str) -> None:
    assert extended_exit.offset_percent(attempt, S) == D(offset)


def test_price_rounds_down_on_the_tick_grid() -> None:
    assert extended_exit.exit_price(D("9.70"), 0, S) == D("9.65")
    assert extended_exit.exit_price(D("0.5000"), 0, S) == D("0.4975")


@pytest.mark.parametrize("base", [D(0), D(-1), D("0.0001")])
def test_no_price_from_a_base_at_or_near_zero(base: D) -> None:
    assert extended_exit.exit_price(base, 5, S) is None


def test_spacing_slows_after_the_set_number_of_attempts() -> None:
    assert [extended_exit.spacing_seconds(n, S) for n in range(5)] == [
        D(20), D(20), D(20), D(60), D(60)]


@pytest.mark.parametrize(("key", "value"), [
    ("extended_exit_offset_percent", 0), ("extended_exit_offset_percent", 4),
    ("extended_exit_max_offset_percent", 100), ("extended_exit_offset_step_percent", -1),
    ("extended_exit_reprice_seconds", 0), ("extended_exit_reprice_seconds", 61),
    ("extended_exit_slow_after_attempts", 0)])
def test_config_refuses_unusable_exit_settings(key: str, value: int) -> None:
    raw = (ROOT / "config" / "bot.toml").read_text()
    lines = [f"{key} = {value}" if line.startswith(f"{key} = ") else line
             for line in raw.split("\n")]
    with pytest.raises(config.ConfigError):
        config.loads("\n".join(lines).encode(), ROOT / "config" / "bot.toml", ROOT)
