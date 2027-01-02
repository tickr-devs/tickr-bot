"""Backtest settings from `config/backtest.toml` (one comment per key, tested).

Exactly the keys in `KEYS` under `[backtest]`; missing, unknown, mistyped or out-of-range values
are refused. Platform values (universe lists, request sizes, risk limits) are read from
`config/bot.toml`, simulation values from `config/replay.toml`, never duplicated. Liquidity rules
are the strategy's own. The other tables are the backtest of rules' (rules/settings.py).
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from tickr.backtest.errors import BacktestError

# The tables of the file; each of the two loaders checks its own.
TABLES = frozenset({"backtest", "days", "runs"})
KEYS = frozenset({
    "gainer_change_percent",
    "max_pool_per_day",
    "minute_max_pages_per_run",
    "symbols_per_wave",
    "read_failures_in_a_row",
    "read_failure_wait_seconds",
    "limited_reads_per_minute",
    "workers",
    "bootstrap_samples",
    "bootstrap_seed",
    "confidence_percent",
    "price_bucket_edges_usd",
    "split_tolerance_percent",
    "holdout_percent",
    "exchanges",
    "symbols_per_read",
    "minute_bars_per_page",
    "minute_page_limit",
    "liquid_top_count",
    "liquid_min_price_usd",
    "all_min_price_usd",
    "nightly_window_sessions",
    "nightly_start_sessions",
    "nightly_max_new_sessions",
    "nightly_min_free_disk_mb",
    "nightly_stop_minutes_before_open",
})


@dataclass(frozen=True)
class BacktestSettings:
    gainer_change_percent: Decimal
    max_pool_per_day: int
    minute_max_pages_per_run: int
    symbols_per_wave: int
    read_failures_in_a_row: int
    read_failure_wait_seconds: int
    limited_reads_per_minute: int
    workers: int
    bootstrap_samples: int
    bootstrap_seed: int
    confidence_percent: Decimal
    price_bucket_edges_usd: tuple[Decimal, ...]
    split_tolerance_percent: Decimal
    holdout_percent: Decimal
    exchanges: tuple[str, ...]
    symbols_per_read: int
    minute_bars_per_page: int
    minute_page_limit: int
    liquid_top_count: int
    liquid_min_price_usd: Decimal
    all_min_price_usd: Decimal
    nightly_window_sessions: int
    nightly_start_sessions: int
    nightly_max_new_sessions: int
    nightly_min_free_disk_mb: int
    nightly_stop_minutes_before_open: int


def _count(key: str, raw: Any, minimum: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < minimum:
        raise BacktestError(f"[backtest] {key} must be an integer >= {minimum}, got {raw!r}")
    return raw


def _number(key: str, raw: Any) -> Decimal:
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        raise BacktestError(f"[backtest] {key} must be a number, got {raw!r}")
    value = Decimal(str(raw))
    if value <= 0:
        raise BacktestError(f"[backtest] {key} must be positive, got {raw!r}")
    return value


def settings_from_mapping(data: dict[str, Any]) -> BacktestSettings:
    if set(data) != TABLES or not isinstance(data["backtest"], dict):
        raise BacktestError(f"settings must contain exactly the tables {sorted(TABLES)}")
    table = data["backtest"]
    missing, unknown = sorted(KEYS - set(table)), sorted(set(table) - KEYS)
    if missing or unknown:
        raise BacktestError(f"[backtest] keys mismatch: missing={missing} unknown={unknown}")
    confidence = _number("confidence_percent", table["confidence_percent"])
    if confidence >= 100:
        raise BacktestError("[backtest] confidence_percent must be below 100")
    window = _count("nightly_window_sessions", table["nightly_window_sessions"], 1)
    start = _count("nightly_start_sessions", table["nightly_start_sessions"], 1)
    if start > window:
        raise BacktestError("[backtest] nightly_start_sessions must not be above "
                            "nightly_window_sessions")
    return BacktestSettings(
        gainer_change_percent=_number("gainer_change_percent", table["gainer_change_percent"]),
        max_pool_per_day=_count("max_pool_per_day", table["max_pool_per_day"], 1),
        minute_max_pages_per_run=_count(
            "minute_max_pages_per_run", table["minute_max_pages_per_run"], 1),
        symbols_per_wave=_count("symbols_per_wave", table["symbols_per_wave"], 1),
        read_failures_in_a_row=_count(
            "read_failures_in_a_row", table["read_failures_in_a_row"], 1),
        read_failure_wait_seconds=_count(
            "read_failure_wait_seconds", table["read_failure_wait_seconds"], 1),
        limited_reads_per_minute=_count(
            "limited_reads_per_minute", table["limited_reads_per_minute"], 1),
        workers=_count("workers", table["workers"], 1),
        bootstrap_samples=_count("bootstrap_samples", table["bootstrap_samples"], 1),
        bootstrap_seed=_count("bootstrap_seed", table["bootstrap_seed"], 0),
        confidence_percent=confidence,
        price_bucket_edges_usd=_edges(table["price_bucket_edges_usd"]),
        split_tolerance_percent=_number("split_tolerance_percent",
                                        table["split_tolerance_percent"]),
        holdout_percent=_percent("holdout_percent", table["holdout_percent"]),
        exchanges=_texts("exchanges", table["exchanges"]),
        symbols_per_read=_count("symbols_per_read", table["symbols_per_read"], 1),
        minute_bars_per_page=_count("minute_bars_per_page", table["minute_bars_per_page"], 1),
        minute_page_limit=_count("minute_page_limit", table["minute_page_limit"], 1),
        liquid_top_count=_count("liquid_top_count", table["liquid_top_count"], 1),
        liquid_min_price_usd=_number("liquid_min_price_usd", table["liquid_min_price_usd"]),
        all_min_price_usd=_number("all_min_price_usd", table["all_min_price_usd"]),
        nightly_window_sessions=window,
        nightly_start_sessions=start,
        nightly_max_new_sessions=_count("nightly_max_new_sessions",
                                        table["nightly_max_new_sessions"], 1),
        nightly_min_free_disk_mb=_count("nightly_min_free_disk_mb",
                                        table["nightly_min_free_disk_mb"], 0),
        nightly_stop_minutes_before_open=_count("nightly_stop_minutes_before_open",
                                                table["nightly_stop_minutes_before_open"], 0),
    )


def _texts(key: str, raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw or not all(isinstance(x, str) and x for x in raw):
        raise BacktestError(f"[backtest] {key} must be a non-empty list of strings")
    return tuple(raw)


def _percent(key: str, raw: Any) -> Decimal:
    value = _number(key, raw)
    if value >= 100:
        raise BacktestError(f"[backtest] {key} must be below 100")
    return value


def _edges(raw: Any) -> tuple[Decimal, ...]:
    if not isinstance(raw, list) or not raw:
        raise BacktestError("[backtest] price_bucket_edges_usd must be a non-empty list")
    edges = tuple(_number("price_bucket_edges_usd", x) for x in raw)
    if list(edges) != sorted(set(edges)):
        raise BacktestError("[backtest] price_bucket_edges_usd must be strictly increasing")
    return edges


def load_settings(path: Path) -> BacktestSettings:
    try:
        with open(path, "rb") as handle:
            data = tomllib.load(handle)
    except tomllib.TOMLDecodeError as exc:
        raise BacktestError(f"{path}: invalid TOML: {exc}") from exc
    return settings_from_mapping(data)
