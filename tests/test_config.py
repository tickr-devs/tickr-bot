from __future__ import annotations

import json
import re
import shutil
import tomllib
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest
from baseline import env_keys, env_keys_text, pinned_text

from tickr import config
from tickr.api.reasons import gate_reason
from tickr.broker.webull import Route
from tickr.cli import main
from tickr.runtime import jobtimes

ROOT = Path(__file__).resolve().parent.parent
BOT = ROOT / "config" / "bot.toml"
CEILING = config.load(BOT).risk.max_daily_loss_usd


def _copy(tmp_path: Path, text: str | None = None) -> Path:
    (tmp_path / "config").mkdir()
    target = tmp_path / "config" / "bot.toml"
    target.write_text(text if text is not None else BOT.read_text("utf-8"), "utf-8")
    shutil.copy(ROOT / "config" / "settings_schema.toml", tmp_path / "config")
    return target


def test_the_shipped_config_keeps_twenty_slots_and_six_working_entries():
    """20 slots, the trading rule's position cap (docs/decisions.md), and as many entries
    working at once as the fills-together bound allows."""
    risk = config.load(BOT).risk
    assert (risk.max_open_positions, risk.max_working_entries) == (20, 6)


def test_the_shipped_slots_fit_one_open_orders_page_and_the_read_budget():
    """At the shipped slot count every open order the bot can hold (each slot's stops plus the
    working entries) fits what one open-orders read of the active broker lists (`[brokers.*]
    open_orders_per_read`; Webull's from probe H2d, docs/webull-facts.md), so each open-orders
    read stays one request. The loop makes at most one pass per `[orders] detail_poll_seconds`, and
    a pass reads positions once and Detail at most `detail_reads_per_step` times whatever the slot
    count: those reads fit every environment's route limit."""
    cfg = config.load(BOT)
    held = (cfg.risk.max_open_positions * cfg.orders.max_stops_per_trade
            + cfg.risk.max_working_entries)
    assert held <= cfg.broker.open_orders_per_read
    assert cfg.connection.open_orders_max_pages >= 1
    passes = Decimal(config.SECONDS_PER_MINUTE) / cfg.orders.detail_poll_seconds
    for env in cfg.webull_connections.values():
        for route, per_pass in ((Route.POSITIONS, 1),
                                (Route.ORDER_DETAIL, cfg.orders.detail_reads_per_step)):
            count, window = env.route_limits.get(
                route.path, (env.requests_per_route_per_minute, config.SECONDS_PER_MINUTE))
            assert passes * per_pass <= Decimal(count) * config.SECONDS_PER_MINUTE / window


def test_bot_toml_loads():
    cfg = config.load(BOT)
    assert cfg.environment_name in cfg.environments
    assert cfg.root == ROOT
    assert len(cfg.digest) == 64


COMMENTED_TOML = [
    BOT,
    ROOT / "config" / "replay.toml",
    ROOT / "config" / "backtest.toml",
    ROOT / "config" / "demo.toml",
    ROOT / "config" / "simulation.toml",
    ROOT / "config" / "simulation-rules.toml",
    ROOT / "config" / "settings_schema.toml",
    *sorted((ROOT / "strategies").glob("*/strategy.toml")),
]


@pytest.mark.parametrize("path", COMMENTED_TOML,
                         ids=lambda p: str(p.relative_to(ROOT)))
def test_every_key_is_commented(path: Path):
    assert config.uncommented_keys(path.read_text("utf-8")) == []


# The planned loss and the notional cap per trade live only in bot.toml [risk]
# (backlog T2/T3): no other file may set them again, under any name they had.
SIZING_KEYS = {"planned_loss_usd", "max_position_notional_usd", "position_notional_cap_usd"}
SIZING_HOME = {(BOT, ("risk", "planned_loss_usd")), (BOT, ("risk", "position_notional_cap_usd"))}


def _sizing_keys(table: object, path: tuple[str, ...] = ()) -> list[tuple[str, ...]]:
    """Every key path in a parsed TOML document that is a sizing key or a [sizing] table."""
    if isinstance(table, dict):
        items = list(table.items())
    elif isinstance(table, list):
        items = list(enumerate(table))
    else:
        return []
    found: list[tuple[str, ...]] = []
    for key, value in items:
        here = (*path, str(key))
        if key in SIZING_KEYS or key == "sizing":
            found.append(here)
        found.extend(_sizing_keys(value, here))
    return found


def test_sizing_limits_live_only_in_the_bot_risk_table():
    found = {(path, keys) for path in COMMENTED_TOML + [ROOT / "config" / "research.toml"]
             for keys in _sizing_keys(tomllib.loads(path.read_text("utf-8")))}
    assert found == SIZING_HOME


def test_a_strategy_sizing_key_that_reappears_is_detected():
    text = "[liquidity]\nmax_spread_ratio = 1\n\n[sizing]\nplanned_loss_usd = 50\n"
    assert _sizing_keys(tomllib.loads(text)) == [("sizing",), ("sizing", "planned_loss_usd")]
    text = "[entry]\nmax_position_notional_usd = 1000\n"
    assert _sizing_keys(tomllib.loads(text)) == [("entry", "max_position_notional_usd")]


def test_uncommented_key_is_detected():
    text = "# a\nx = 1\n\ny = 2\nz = 3 # inline\n"
    assert config.uncommented_keys(text) == [(4, "y")]


def test_hash_inside_string_is_not_a_comment():
    text = '# ok\na = "x"\nprefix = "ap-#"\nb = \'it#\' # real\nc = "q\\"#"\n'
    assert config.uncommented_keys(text) == [(3, "prefix"), (5, "c")]


def test_environments_have_identical_keys():
    data = tomllib.loads(BOT.read_text("utf-8"))
    envs = data["environments"]
    key_sets = {name: set(table) for name, table in envs.items()}
    assert len({frozenset(k) for k in key_sets.values()}) == 1, key_sets
    connections = {name: set(data["brokers"]["webull"][name]) for name in envs}
    assert len({frozenset(k) for k in connections.values()}) == 1, connections


# Every setting has one source of truth (backlog T7). A key name that sits in two
# different homes (file + table) is refused unless the name is listed below with the reason the
# two keys mean different things. The Sandbox and Production tables repeat equal values on
# purpose (spec section 4): they count as one home. Every strategy.toml counts as one file, and
# settings_schema.toml only describes keys that live elsewhere, so it is not scanned.
# Add a name here only after checking that the two keys really are different settings.
TWO_WORKERS = "two processes under two accounts: tickr-auth, [broker_keys] credentials worker"
TWO_LISTENERS = "two services behind the proxy: tickr-auth and tickr-feed, a port each"
THE_FEEDS_UPSTREAM = ("tickr-feed's side of Massive; a bot's own [massive] key names the feed "
                      "instead once it reads through it (docs/feed-share.md)")
RULE_LIMIT = "structural key of the rule limits in config/simulation-rules.toml, not a setting"
SAME_NAME_DIFFERENT_MEANING = {
    "api_key_variable": "different services: [advisor] Anthropic, [massive] Massive",
    "request_timeout_seconds": "different servers: [advisor] one proposal, [api] one idle client",
    "history_dir": "different caches: [market_data] live bars, [massive] model minute files",
    "history_max_pages": "different routes: [brokers.webull.probe] probe H2, "
                         "[brokers.webull.<environment>] display read",
    "enabled": "different switches: [model], [live_activity], [offsite_alarm]",
    "proof_audience": "different tokens of tickr-auth: [live] the Live proof, [places] the "
                      "places proof",
    "proof_lifetime_seconds": "different tokens of tickr-auth: [live] the Live proof, [places] the "
                              "places proof",
    "grant_lifetime_seconds": "different tokens of tickr-auth: [broker] the broker grant, [site] "
                              "the site grant",
    "origin": "different addresses in config/auth.toml: [passkey] the page the passkeys belong to, "
              "[bots.*] the public address of one user's bot",
    "atr_period": "research.toml measures moves in ATR itself, not the strategy indicator",
    "environment": "config/demo.toml names the demo run, bot.toml [run] the real one",
    "observers": "config/demo.toml is the demo copy of bot.toml [strategy] observers",
    "max_open_positions": "config/demo.toml is the demo copy of bot.toml [risk]",
    "lookback_bars": "different strategy features: [breakout] and [spike]",
    "window_minutes": "different strategy features: [no_progress] and [signal]",
    "block": "structural key of strategy rule lists, not a setting",
    "percent": "structural key of strategy rule lists, not a setting",
    "kind": "structural key of demo scenario lists, not a setting",
    "legs": "structural key of demo scenario lists, not a setting",
    "role": "structural key of demo scenario lists, not a setting",
    "low": RULE_LIMIT,
    "high": RULE_LIMIT,
    "step": RULE_LIMIT,
    "start": RULE_LIMIT,
    "unit": RULE_LIMIT,
    "optional": RULE_LIMIT,
    "symbol": "structural key of demo scenario lists, not a setting",
    "development": "the APNs environment names keying [alerts] apns_hosts (push) and "
                   "apns_channel_hosts (channel management): different hosts",
    "listen_host": TWO_LISTENERS,
    "listen_port": TWO_LISTENERS,
    "api_host": THE_FEEDS_UPSTREAM,
    "stream_host": THE_FEEDS_UPSTREAM,
    "stream_path": THE_FEEDS_UPSTREAM,
    "store_dir": TWO_WORKERS,
    "data_key_variable": TWO_WORKERS,
    "handle_bytes": TWO_WORKERS,
    "socket_dir": TWO_WORKERS,
    "reader_uid": TWO_WORKERS,
    "answer_timeout_seconds": TWO_WORKERS,
    "max_request_bytes": TWO_WORKERS,
    "grant_audience": "signer and checker, two processes that read no shared file; "
                      "tests/auth/test_broker_grant.py keeps the values equal",
    "production": "the APNs environment names keying [alerts] apns_hosts (push) and "
                  "apns_channel_hosts (channel management): different hosts",
}


Home = tuple[str, str]  # (source file, table path)


def _key_homes(table: dict, source: str, path: tuple[str, ...] = ()) -> list[tuple[str, Home]]:
    """(key name, home) for every setting; environment tables and list items collapse."""
    found: list[tuple[str, Home]] = []
    for key, value in table.items():
        if isinstance(value, dict):
            # One environment's table: [environments.<name>] or a broker's connection table
            # [brokers.<broker>.<name>] (every table under a broker but its probe settings).
            # So do the rule sets of the simulation, [sets.<name>]: alternatives of one thing.
            per_environment = (path[-1:] in (("environments",), ("sets",))
                               or (len(path) == 2 and path[0] == "brokers" and key != "probe"))
            name = "*" if per_environment else key
            found += _key_homes(value, source, (*path, name))
        elif isinstance(value, list) and value and all(isinstance(v, dict) for v in value):
            for item in value:
                found += _key_homes(item, source, (*path, f"{key}[]"))
        else:
            found.append((key, (source, ".".join(path))))
    return found


def _repeated_keys(files: list[tuple[str, str]]) -> dict[str, set[Home]]:
    """Key names that sit in more than one home; `files` is (source name, TOML text) pairs.

    Pairs with one source name (every strategy.toml) count as one file."""
    homes: dict[str, set[Home]] = {}
    for source, text in files:
        for key, home in _key_homes(tomllib.loads(text), source):
            homes.setdefault(key, set()).add(home)
    return {key: found for key, found in homes.items() if len(found) > 1}


def _scanned_config() -> list[tuple[str, str]]:
    paths = [p for p in sorted((ROOT / "config").glob("*.toml"))
             if p.name != "settings_schema.toml"]
    files = [(str(p.relative_to(ROOT)), p.read_text("utf-8")) for p in paths]
    files += [("strategies/*", p.read_text("utf-8"))
              for p in sorted((ROOT / "strategies").glob("*/strategy.toml"))]
    return files


def test_no_setting_is_repeated_under_the_same_name():
    repeated = _repeated_keys(_scanned_config())
    unexplained = {k: sorted(h) for k, h in repeated.items()
                   if k not in SAME_NAME_DIFFERENT_MEANING}
    assert unexplained == {}, (
        "one source of truth: a key sits in two places; keep one, or list it in "
        "SAME_NAME_DIFFERENT_MEANING with the reason they differ"
    )
    stale = sorted(set(SAME_NAME_DIFFERENT_MEANING) - set(repeated))
    assert stale == [], f"SAME_NAME_DIFFERENT_MEANING has keys no longer repeated: {stale}"


def test_the_output_rounding_has_one_home():
    replay = tomllib.loads((ROOT / "config" / "replay.toml").read_text("utf-8"))
    homes = {home for key, home in _key_homes(replay, "replay") if key == "output_decimal_places"}
    assert homes == {("replay", "replay")}
    assert "output_decimal_places" not in _repeated_keys(_scanned_config())


def test_a_key_repeated_in_two_files_or_tables_is_detected_but_environments_are_not():
    files = [
        ("a.toml", "[x]\nspeed = 1\n[environments.sandbox]\nlimit = 2\n"
                   "[environments.production]\nlimit = 2\n"),
        ("b.toml", "[y]\nspeed = 1\n"),
    ]
    assert _repeated_keys(files) == {"speed": {("a.toml", "x"), ("b.toml", "y")}}
    assert _repeated_keys([("a.toml", "[x]\nspeed = 1\n[y]\nspeed = 1\n")]) == {
        "speed": {("a.toml", "x"), ("a.toml", "y")}}


def test_unknown_key_refused(tmp_path):
    text = BOT.read_text("utf-8").replace("[risk]\n", "[risk]\n# x\nsurprise = 1\n", 1)
    with pytest.raises(config.ConfigError, match="unknown keys: surprise"):
        config.load(_copy(tmp_path, text))


def test_missing_key_refused(tmp_path):
    text = re.sub(r"(?m)^max_open_positions = .*$", "", BOT.read_text("utf-8"))
    with pytest.raises(config.ConfigError, match="missing keys: max_open_positions"):
        config.load(_copy(tmp_path, text))


def test_wrong_type_refused(tmp_path):
    text = re.sub(r"(?m)^max_open_positions = \d+", 'max_open_positions = "1"',
                  BOT.read_text("utf-8"))
    with pytest.raises(config.ConfigError, match="expected an integer"):
        config.load(_copy(tmp_path, text))


@pytest.mark.parametrize("value", ["-1", str(CEILING), str(CEILING + 1)])
def test_min_daily_room_must_sit_below_the_ceiling(tmp_path, value):
    text = re.sub(r"(?m)^min_daily_room_usd = \S+", f"min_daily_room_usd = {value}",
                  BOT.read_text("utf-8"))
    with pytest.raises(config.ConfigError, match="min_daily_room_usd"):
        config.load(_copy(tmp_path, text))


def test_the_live_feature_wait_stays_unmeasured_until_set():
    """#796 measures it; until then no number is guessed (tickr.model.live refuses to wait)."""
    model = config.load(BOT).model
    assert model.live_wait_after_minute_seconds == "" and config.live_wait_seconds(model) is None


@pytest.mark.parametrize("key", ["live_table_workers", "tick_enter_symbols",
                                 "history_step_seconds", "backfill_workers",
                                 "backfill_look_seconds"])
@pytest.mark.parametrize("value", ["0", "-1"])
def test_live_model_counts_and_paces_must_be_above_zero(tmp_path, key, value):
    text = re.sub(rf"(?m)^{key} = \S+", f"{key} = {value}", BOT.read_text("utf-8"))
    with pytest.raises(config.ConfigError, match=key):
        config.load(_copy(tmp_path, text))


@pytest.mark.parametrize("key", ["backfill_wait_seconds", "stream_gap_hold_seconds"])
@pytest.mark.parametrize("value", ["0", "-1"])
def test_a_close_may_wait_for_nothing_but_not_a_negative_time(tmp_path, key, value):
    text = re.sub(rf"(?m)^{key} = \S+", f"{key} = {value}",
                  BOT.read_text("utf-8"))
    path = _copy(tmp_path, text)
    if value == "0":
        assert getattr(config.load(path).model, key) == 0
    else:
        with pytest.raises(config.ConfigError, match=key):
            config.load(path)


@pytest.mark.parametrize(("key", "value"), [
    *((key, "0") for key in (
        "grant_max_lifetime_seconds", "read_grant_max_lifetime_seconds",
        "answer_timeout_seconds", "socket_backlog", "max_request_bytes", "loop_seconds",
        "approve_seconds", "choose_seconds", "handle_bytes", "shown_digits",
        "report_max_age_seconds", "reader_uid", "worker_uid",
        "relay_timeout_seconds")),
    ("loop_seconds", "-5"), ("worker_uid", "-1"), ("relay_timeout_seconds", "-5"),
    ("report_max_age_seconds", "5"),
    *((key, '"run/keys"') for key in (
        "socket_dir", "store_dir", "state_dir", "handover_dir", "report_dir")),
    ("data_key_variable", '""'), ("digest_key_variable", '"TICKR_KEYS_DATA_KEY"')])
def test_values_the_credentials_worker_could_not_work_with_are_refused(tmp_path, key, value):
    head, keys = BOT.read_text("utf-8").split("[broker_keys]\n", 1)
    changed, count = re.subn(rf"(?m)^{key} = \S+", f"{key} = {value}", keys, count=1)
    assert count == 1
    with pytest.raises(config.ConfigError, match=rf"\[broker_keys\].*{key}"):
        config.load(_copy(tmp_path, f"{head}[broker_keys]\n{changed}"))


@pytest.mark.parametrize("key", ["relay_max_waiting_bytes", "relay_mark_seconds"])
def test_the_model_relay_needs_a_bound_and_a_pace(tmp_path, key):
    text = re.sub(rf"(?m)^{key} = \S+", f"{key} = 0", BOT.read_text("utf-8"))
    with pytest.raises(config.ConfigError, match=key):
        config.load(_copy(tmp_path, text))


@pytest.mark.parametrize(("key", "value"), [
    ("process_lead_minutes", "0"), ("process_nice", "-1"), ("process_nice", "20"),
    ("live_tick_dir", '"../data"'), ("live_tick_dir", '""')])
def test_the_model_process_keys_are_bounded(tmp_path, key, value):
    text = re.sub(rf"(?m)^{key} = \S+", f"{key} = {value}", BOT.read_text("utf-8"))
    with pytest.raises(config.ConfigError, match=key):
        config.load(_copy(tmp_path, text))


@pytest.mark.parametrize(("value", "ok"), [('"2.5"', True), ('"0"', True), ('"-1"', False),
                                           ('"soon"', False), ('"NaN"', False)])
def test_a_set_live_feature_wait_must_be_seconds(tmp_path, value, ok):
    text = re.sub(r'(?m)^live_wait_after_minute_seconds = ""',
                  f"live_wait_after_minute_seconds = {value}", BOT.read_text("utf-8"))
    if ok:
        assert config.live_wait_seconds(config.load(_copy(tmp_path, text)).model) is not None
        return
    with pytest.raises(config.ConfigError, match="live_wait_after_minute_seconds"):
        config.load(_copy(tmp_path, text))


@pytest.mark.parametrize("value", ["0", "-5"])
def test_backup_retry_delay_must_be_positive(tmp_path, value):
    text = re.sub(r"(?m)^backup_retry_seconds = \S+", f"backup_retry_seconds = {value}",
                  BOT.read_text("utf-8"))
    with pytest.raises(config.ConfigError, match="backup_retry_seconds must be above 0"):
        config.load(_copy(tmp_path, text))


@pytest.mark.parametrize(("key", "value", "cause"), [
    ("stale_after_seconds", "15", "stale_after_seconds must be above"),
    ("keepalive_seconds", "-1", "keepalive_seconds must be 0"),
    ("keepalive_seconds", "3", r"keepalive_seconds must be above \[api\] poll_seconds"),
    ("routine_priority", "7", "routine_priority must be 5 or 10")])
def test_the_stale_date_must_outlast_the_keep_alive(tmp_path, key, value, cause):
    text = re.sub(rf"(?m)^{key} = \S+", f"{key} = {value}", BOT.read_text("utf-8"))
    with pytest.raises(config.ConfigError, match=cause):
        config.load(_copy(tmp_path, text))


@pytest.mark.parametrize("value", ["0", "-5"])
def test_api_memory_limit_must_be_positive(tmp_path, value):
    text = re.sub(r"(?m)^api_memory_limit_mb = \S+", f"api_memory_limit_mb = {value}",
                  BOT.read_text("utf-8"))
    with pytest.raises(config.ConfigError, match="api_memory_limit_mb must be above 0"):
        config.load(_copy(tmp_path, text))


@pytest.mark.parametrize(("value", "cause"), [
    ("0", "evaluation_slice_seconds must be above 0"),
    ("7", "must be below \\[session\\] extended_watch_max_gap_seconds"),
])
def test_evaluation_slice_leaves_room_for_the_watched_stop(tmp_path, value, cause):
    # A pass sleeps detail_poll_seconds (3) and evaluates up to the slice: with 7 the watched
    # stop's checks could be 10 s apart, its blind limit.
    text = re.sub(r"(?m)^evaluation_slice_seconds = \S+", f"evaluation_slice_seconds = {value}",
                  BOT.read_text("utf-8"))
    with pytest.raises(config.ConfigError, match=cause):
        config.load(_copy(tmp_path, text))


@pytest.mark.parametrize("value", ["0", "-5"])
def test_stop_held_proof_interval_must_be_positive(tmp_path, value):
    text = re.sub(r"(?m)^stop_held_proof_seconds = \S+", f"stop_held_proof_seconds = {value}",
                  BOT.read_text("utf-8"))
    with pytest.raises(config.ConfigError, match="stop_held_proof_seconds"):
        config.load(_copy(tmp_path, text))


@pytest.mark.parametrize("key", ["event_wake_connect_seconds", "event_wake_reconnect_seconds",
                                 "event_wake_head_start_seconds"])
@pytest.mark.parametrize("value", ["0", "-5"])
def test_trade_event_wake_seconds_must_be_positive(tmp_path, key, value):
    text = re.sub(rf"(?m)^{key} = \S+", f"{key} = {value}", BOT.read_text("utf-8"))
    with pytest.raises(config.ConfigError, match=f"{key} must be above 0"):
        config.load(_copy(tmp_path, text))


@pytest.mark.parametrize("value", ["0", "-0.1", "1.5"])
def test_the_stop_split_tick_share_is_a_share(tmp_path, value):
    text = re.sub(r"(?m)^stop_split_tick_share = \S+", f"stop_split_tick_share = {value}",
                  BOT.read_text("utf-8"))
    with pytest.raises(config.ConfigError, match="stop_split_tick_share"):
        config.load(_copy(tmp_path, text))


@pytest.mark.parametrize(("key", "value"), [("history_fill_poll_seconds", "2"),
                                          ("history_fill_max_pages", "0"),
                                          ("history_fill_poll_seconds", "5")])
def test_the_engine_history_reads_must_follow_detail_and_fit_the_route(tmp_path, key, value):
    """Below a Detail poll, no page, or (5 s: 12 reads of Sandbox 10 per 60 s) over the
    route limit on their own."""
    text = re.sub(rf"(?m)^{key} = \S+", f"{key} = {value}", BOT.read_text("utf-8"))
    with pytest.raises(config.ConfigError, match="history_fill"):
        config.load(_copy(tmp_path, text))


@pytest.mark.parametrize("value", ["0", "-0.01", "0.05", "0.25", "10"])
def test_the_row_price_step_is_a_power_of_ten(tmp_path, value):
    text = re.sub(r"(?m)^row_price_step = \S+", f"row_price_step = {value}",
                  BOT.read_text("utf-8"))
    with pytest.raises(config.ConfigError, match="row_price_step"):
        config.load(_copy(tmp_path, text))


def test_the_stop_listing_polls_are_not_negative(tmp_path):
    text = re.sub(r"(?m)^stop_listing_polls = \S+", "stop_listing_polls = -1",
                  BOT.read_text("utf-8"))
    with pytest.raises(config.ConfigError, match="stop_listing_polls"):
        config.load(_copy(tmp_path, text))


@pytest.mark.parametrize(("key", "value"), [
    ("store_file", '"../live.sqlite3"'), ("record_keep_days", "0"),
    ("holding_max_age_seconds", "0"), ("absent_after_request_times", "0"),
    ("environment_file", '"../in-use.txt"'), ("follow_seconds", "0"),
    ("confirm_seconds", "0")])
def test_each_live_switch_value_has_its_own_refusal(tmp_path, key, value):
    text, changed = re.subn(rf"(?m)^{key} = \S+", f"{key} = {value}", BOT.read_text("utf-8"))
    assert changed == 1
    with pytest.raises(config.ConfigError, match=rf"\[live\] {key} must be"):
        config.load(_copy(tmp_path, text))


def test_the_regular_trail_needs_a_broker_that_replaces_stops(tmp_path):
    text = re.sub(r"(?m)^replaces_stops = \S+", "replaces_stops = false",
                  re.sub(r"(?m)^regular_stop_trails = \S+", "regular_stop_trails = true",
                         BOT.read_text("utf-8")))
    with pytest.raises(config.ConfigError, match="regular_stop_trails needs a broker"):
        config.load(_copy(tmp_path, text))
    off = re.sub(r"(?m)^regular_stop_trails = \S+", "regular_stop_trails = false", text)
    assert not config.load(_copy_in(tmp_path, "off", off)).broker.replaces_stops


@pytest.mark.parametrize("value", ["0", "-5"])
def test_detail_unreadable_wait_must_be_positive(tmp_path, value):
    text = re.sub(r"(?m)^detail_unreadable_seconds = \S+", f"detail_unreadable_seconds = {value}",
                  BOT.read_text("utf-8"))
    with pytest.raises(config.ConfigError, match="detail_unreadable_seconds"):
        config.load(_copy(tmp_path, text))


def test_account_stale_must_exceed_the_reconcile_interval(tmp_path):
    text = re.sub(r"(?m)^account_stale_seconds = \S+", "account_stale_seconds = 10",
                  BOT.read_text("utf-8"))
    with pytest.raises(config.ConfigError, match="account_stale_seconds"):
        config.load(_copy(tmp_path, text))


@pytest.mark.parametrize("value", ["10", "5", "30", "45"])
def test_broker_read_warning_sits_between_reconcile_and_block(tmp_path, value):
    """Above the reconcile interval (else every read warns) and below the entry block age."""
    text = re.sub(r"(?m)^broker_read_warn_seconds = \S+", f"broker_read_warn_seconds = {value}",
                  BOT.read_text("utf-8"))
    with pytest.raises(config.ConfigError, match="broker_read_warn_seconds"):
        config.load(_copy(tmp_path, text))


@pytest.mark.parametrize("key", ["quotes_write_seconds", "quotes_poll_seconds",
                                 "live_quote_max_age_seconds"])
@pytest.mark.parametrize("value", ["0", "-1"])
def test_live_quote_timings_must_be_above_zero(tmp_path, key, value):
    """A zero write interval would spin the bot's quotes thread; zero poll or age is meaningless."""
    text = re.sub(rf"(?m)^{key} = \S+", f"{key} = {value}", BOT.read_text("utf-8"))
    with pytest.raises(config.ConfigError, match=key):
        config.load(_copy(tmp_path, text))


def test_quotes_file_must_be_named(tmp_path):
    text = re.sub(r'(?m)^quotes_file = \S+', 'quotes_file = ""', BOT.read_text("utf-8"))
    with pytest.raises(config.ConfigError, match="quotes_file"):
        config.load(_copy(tmp_path, text))


def test_unknown_environment_refused(tmp_path):
    text = re.sub(r'(?m)^environment = ".*"', 'environment = "staging"', BOT.read_text("utf-8"))
    with pytest.raises(config.ConfigError, match="not one of"):
        config.load(_copy(tmp_path, text))


def _with_environment(tmp_path: Path, name: str) -> Path:
    text = re.sub(r'(?m)^environment = ".*"', f'environment = "{name}"', BOT.read_text("utf-8"))
    return _copy(tmp_path, text)


def _gated_name(cfg: config.Config) -> str:
    """The environment that requires owner authorization, found from config, not by name."""
    return next(n for n, e in cfg.environments.items() if e.requires_owner_authorization)


def _open_name(cfg: config.Config) -> str:
    return next(n for n, e in cfg.environments.items()
                if e.trading_enabled and not e.requires_owner_authorization)


def test_gate_open_for_environment_without_authorization(tmp_path):
    cfg = config.load(BOT)
    loaded = env_keys(config.load(_with_environment(tmp_path, _open_name(cfg))))
    assert config.trading_gate(loaded).open
    assert gate_reason(config.trading_gate(loaded).cause).code == "trading_enabled"


def test_gate_closed_when_trading_disabled(tmp_path):
    cfg = config.load(BOT)
    loaded = config.load(_with_environment(tmp_path, _gated_name(cfg)))
    gate = config.trading_gate(loaded)
    assert not gate.open
    assert "disabled" in gate.cause
    assert gate_reason(gate.cause).params == {"environment": loaded.environment_name}


def _enabled_gated(tmp_path: Path) -> config.Config:
    cfg = config.load(BOT)
    name = _gated_name(cfg)
    text = _with_environment(tmp_path, name).read_text("utf-8")
    header = f"[environments.{name}]"
    head, tail = text.split(header, 1)
    tail = tail.replace("trading_enabled = false", "trading_enabled = true", 1)
    path = tmp_path / "config" / "bot.toml"
    path.write_text(head + header + tail, "utf-8")
    return config.load(path)


def _authorize(cfg: config.Config, **overrides: str) -> None:
    record = {"environment": cfg.environment_name,
              "config_digest": config.config_digests(cfg).fixed,
              "approved_on": "2026-11-14", "statement": "I approve."}
    record.update(overrides)
    path = cfg.root / cfg.environment.authorization_file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("revision = 1\n"
                    + "".join(f'{k} = "{v}"\n' for k, v in record.items()), "utf-8")


@pytest.mark.parametrize("revision", ["0", "-1", "true", '"1"', "1.0"])
def test_gate_refuses_an_authorization_without_a_revision_number(tmp_path, revision):
    cfg = _enabled_gated(tmp_path)
    _authorize(cfg)
    path = cfg.root / cfg.environment.authorization_file
    path.write_text(path.read_text("utf-8").replace("revision = 1", f"revision = {revision}"),
                    "utf-8")
    assert _code(cfg) == "authorization_no_revision"


def _changed(cfg: config.Config, old: str, new: str) -> config.Config:
    path = cfg.root / "config" / "bot.toml"
    text = path.read_text("utf-8")
    assert text.count(old) == 1
    path.write_text(text.replace(old, new), "utf-8")
    return config.load(path)


def test_an_authorization_outlives_only_changes_the_owner_makes_in_an_app(tmp_path):
    cfg = _enabled_gated(tmp_path)
    _authorize(cfg)
    before = config.config_digests(cfg)
    slots = _changed(cfg, f"max_open_positions = {cfg.risk.max_open_positions}",
                     "max_open_positions = 1")
    assert config.trading_gate(slots).open
    after = config.config_digests(slots)
    assert (after.fixed == before.fixed, after.limits == before.limits) == (True, False)
    rest = _changed(slots, f"max_entry_rest_bars = {cfg.risk.max_entry_rest_bars}",
                    f"max_entry_rest_bars = {cfg.risk.max_entry_rest_bars + 1}")
    assert config.config_digests(rest) == after  # an app may change it, and it is no money limit
    noted = _changed(rest, "\n[run]\n", "\n# a comment changes no value\n[run]\n")
    assert config.config_digests(noted) == after
    own = _changed(noted, f'data_dir = "{cfg.run.data_dir}"', 'data_dir = "elsewhere"')
    assert config.config_digests(own).limits == after.limits
    assert _code(own) == "authorization_digest_mismatch"


def test_an_unreadable_settings_schema_closes_an_authorized_gate(tmp_path):
    cfg = _enabled_gated(tmp_path)
    _authorize(cfg)
    lost = replace(cfg, api=replace(cfg.api, settings_schema_file="config/none.toml"))
    assert _code(lost) == "authorization_not_checked"


def test_gate_requires_authorization_file(tmp_path):
    cfg = _enabled_gated(tmp_path)
    gate = config.trading_gate(cfg)
    assert not gate.open and "not found" in gate.cause
    assert gate_reason(gate.cause).params == {"file": cfg.environment.authorization_file}


def test_gate_opens_with_matching_authorization(tmp_path):
    cfg = _enabled_gated(tmp_path)
    _authorize(cfg)
    assert config.trading_gate(cfg).open
    assert gate_reason(config.trading_gate(cfg).cause).code == "authorization_valid"


def test_gate_refuses_stale_digest(tmp_path):
    cfg = _enabled_gated(tmp_path)
    _authorize(cfg, config_digest="0" * 64)
    gate = config.trading_gate(cfg)
    assert not gate.open and "digest" in gate.cause
    assert gate_reason(gate.cause).code == "authorization_digest_mismatch"


def test_gate_refuses_other_environment(tmp_path):
    cfg = _enabled_gated(tmp_path)
    _authorize(cfg, environment="elsewhere")
    assert not config.trading_gate(cfg).open
    assert gate_reason(config.trading_gate(cfg).cause).code == "authorization_other_environment"


def test_gate_refuses_extra_fields(tmp_path):
    cfg = _enabled_gated(tmp_path)
    path = cfg.root / cfg.environment.authorization_file
    _authorize(cfg)
    path.write_text(path.read_text("utf-8") + 'extra = "x"\n', "utf-8")
    assert not config.trading_gate(cfg).open
    assert gate_reason(config.trading_gate(cfg).cause).params == {
        "keys": "approved_on, config_digest, environment, revision, statement"}


def test_source_never_names_environments():
    cfg = config.load(BOT)
    pattern = re.compile("|".join(re.escape(n) for n in cfg.environments), re.IGNORECASE)
    offenders = [str(p.relative_to(ROOT)) for p in (ROOT / "src").rglob("*.py")
                 if pattern.search(p.read_text("utf-8"))]
    assert offenders == []


def test_every_config_field_has_a_reader():
    """A key nobody reads is a number that looks configurable but changes nothing."""
    import dataclasses
    import inspect

    source = "".join(p.read_text("utf-8") for p in (ROOT / "src").rglob("*.py")
                     if p.name != "config.py")
    # Readers inside config.py too (the gate, helpers); a declaration `name: type` never
    # matches `.name`.
    own = (ROOT / "src" / "tickr" / "config.py").read_text("utf-8")
    unread = [f"{cls.__name__}.{field.name}"
              for _, cls in inspect.getmembers(config, dataclasses.is_dataclass)
              if cls.__module__ == config.__name__
              for field in dataclasses.fields(cls)
              if not re.search(rf"\.{field.name}\b", source + own)]
    assert unread == []


def test_only_webull_adapter_imports_sdk():
    pattern = re.compile(r"^\s*(from|import)\s+webull", re.MULTILINE)
    package = ROOT / "src" / "tickr" / "broker" / "webull"
    allowed = {package / "sdk.py", package / "events.py"}
    offenders = [str(p.relative_to(ROOT)) for p in (ROOT / "src").rglob("*.py")
                 if p not in allowed and pattern.search(p.read_text("utf-8"))]
    assert offenders == []


def test_cli_check_config(capsys):
    assert main(["--config", str(BOT), "check-config"]) == 0
    assert "trading gate" in capsys.readouterr().out


def test_cli_check_config_reports_too_little_history(tmp_path, capsys):
    shutil.copytree(ROOT / "strategies", tmp_path / "strategies")
    # price-action-v3 needs 5 prior sessions (the baseline's active strategy, tests/baseline.py)
    path = _copy(tmp_path, pinned_text(BOT.read_text("utf-8")).replace("history_sessions = 5",
                                                                        "history_sessions = 4", 1))
    assert main(["--config", str(path), "check-config"]) == 1
    assert "needs 5 prior sessions, [market_data] history_sessions = 4" in capsys.readouterr().out


def test_cli_reports_config_error(tmp_path, capsys):
    _copy(tmp_path, "[run]\n")
    assert main(["--config", str(tmp_path / "config" / "bot.toml"), "check-config"]) == 2


def test_cli_status_without_database(tmp_path, capsys):
    path = _copy(tmp_path)
    assert main(["--config", str(path), "status"]) == 0
    out = capsys.readouterr().out
    assert "bot: not running" in out and "not created yet" in out


def test_cli_status_with_run(tmp_path, capsys):
    from tickr.cli import data_paths
    from tickr.store import Store
    path = _copy(tmp_path)
    cfg = config.load(path)
    database, _ = data_paths(cfg)
    store = Store.open(database, busy_timeout_seconds=0)
    store.start_run(environment=cfg.environment_name, config_digest=cfg.digest,
                    strategy="s", strategy_version="1", code_version="x")
    store.close()
    assert main(["--config", str(path), "status"]) == 0
    out = capsys.readouterr().out
    assert "1 runs" in out and "still open" in out


def test_route_limits_parsed():
    cfg = config.load(BOT)
    gated = next(cfg.webull_connections[n] for n, e in cfg.environments.items()
                 if e.requires_owner_authorization)
    assert gated.route_limits["/trading/orders/get"] == (2, config.Decimal(2))


# The Sandbox table's route_limits line in config/bot.toml, replaced by the tests below.
SANDBOX_ROUTE_LIMITS = ('route_limits = { "/trading/orders/historical-orders/list" = [10, 60], '
                        '"/trading/activities/cash-activities/list" = [10, 60] }')


@pytest.mark.parametrize("bad", ["[0, 30]", "[10]", '["10", 30]', "[10, -1]", "5"])
def test_bad_route_limit_refused(tmp_path, bad):
    new = f'route_limits = {{ "/x" = {bad} }}'
    text = BOT.read_text("utf-8").replace(SANDBOX_ROUTE_LIMITS, new, 1)
    with pytest.raises(config.ConfigError, match="route_limits"):
        config.load(_copy(tmp_path, text))


def test_cli_status_is_read_only(tmp_path, capsys):
    from tickr.cli import data_paths
    from tickr.lock import SingleInstanceLock
    from tickr.store import Store
    path = _copy(tmp_path)
    cfg = config.load(path)
    database, lock_path = data_paths(cfg)
    Store.open(database, busy_timeout_seconds=0).close()
    before = database.read_bytes()
    with SingleInstanceLock(lock_path):
        assert main(["--config", str(path), "status"]) == 0
        assert "process exists (lock not verified)" in capsys.readouterr().out
    assert database.read_bytes() == before


def test_cli_status_refuses_schema_mismatch(tmp_path, capsys):
    import sqlite3

    from tickr.cli import data_paths
    path = _copy(tmp_path)
    database, _ = data_paths(config.load(path))
    database.parent.mkdir(parents=True)
    db = sqlite3.connect(database)
    db.execute("PRAGMA user_version = 99")
    db.close()
    assert main(["--config", str(path), "status"]) == 1
    out = capsys.readouterr().out
    assert "expects" in out
    db = sqlite3.connect(database)
    assert db.execute("PRAGMA user_version").fetchone()[0] == 99
    db.close()


@pytest.mark.parametrize("old,new", [
    ("stream_ticks_buffer = 50000", "stream_ticks_buffer = 0"),
])
def test_stream_ticks_buffer_must_be_positive(tmp_path, old, new):
    text = BOT.read_text("utf-8")
    assert old in text
    path = _copy(tmp_path, text.replace(old, new))
    with pytest.raises(config.ConfigError, match="stream_ticks_buffer"):
        config.load(path)


def test_observer_watching_seconds_must_be_positive(tmp_path):
    text = BOT.read_text("utf-8").replace("watching_seconds = 180", "watching_seconds = 0")
    path = _copy(tmp_path, text)
    with pytest.raises(config.ConfigError, match="watching_seconds"):
        config.load(path)


def _observers(tmp_path: Path, names: str) -> Path:
    text = re.sub(r"(?m)^observers = \[.*\]", f"observers = [{names}]", BOT.read_text("utf-8"))
    return _copy(tmp_path, text)


def test_an_observer_listed_twice_is_refused(tmp_path):
    with pytest.raises(config.ConfigError, match="observers lists price-action-v2 more than once"):
        config.load(_observers(tmp_path, '"price-action-v2", "noise-band-v1", "price-action-v2"'))


def test_the_active_strategy_as_an_observer_is_refused(tmp_path):
    active = config.load(BOT).strategy.active
    with pytest.raises(config.ConfigError, match="cannot also be an observer"):
        config.load(_observers(tmp_path, f'"{active}"'))


def test_distinct_observers_load(tmp_path):
    cfg = config.load(_observers(tmp_path, '"price-action-v2", "noise-band-v1"'))
    assert cfg.strategy.observers == ("price-action-v2", "noise-band-v1")


def _copy_in(tmp_path: Path, name: str, text: str) -> Path:
    (tmp_path / name).mkdir()
    return _copy(tmp_path / name, text)


def test_one_massive_read_must_end_before_the_api_stops_waiting(tmp_path):
    text = BOT.read_text("utf-8").replace("read_timeout_seconds = 15", "read_timeout_seconds = 20",
                                          1)
    with pytest.raises(config.ConfigError, match="feed_answer_timeout_seconds must be above"):
        config.load(_copy_in(tmp_path, "slow", text))
    zero = BOT.read_text("utf-8").replace("read_timeout_seconds = 15", "read_timeout_seconds = 0",
                                          1)
    with pytest.raises(config.ConfigError, match="read_timeout_seconds must be at least 1"):
        config.load(_copy_in(tmp_path, "zero", zero))


@pytest.mark.parametrize("retry,top", [("0", "900"), ("60", "59")])
def test_the_refused_stream_pause_is_positive_and_bounded_above_itself(tmp_path, retry, top):
    text = BOT.read_text("utf-8").replace(
        "stream_refused_retry_seconds = 60", f"stream_refused_retry_seconds = {retry}", 1).replace(
        "stream_refused_retry_max_seconds = 900", f"stream_refused_retry_max_seconds = {top}", 1)
    with pytest.raises(config.ConfigError, match="stream_refused_retry_seconds above 0"):
        config.load(_copy(tmp_path, text))


@pytest.mark.parametrize("bad", ["/tmp/chart", "../chart", "a/b", "..", ".", "", "a\\\\b"])
def test_chart_cache_dir_must_be_one_plain_folder(tmp_path, bad):
    text = BOT.read_text("utf-8").replace('cache_dir = "chart-massive"', f'cache_dir = "{bad}"',
                                          1)
    with pytest.raises(config.ConfigError, match="cache_dir must be one plain folder"):
        config.load(_copy(tmp_path, text))


def test_chart_cache_must_outlive_the_session_lookback(tmp_path):
    text = BOT.read_text("utf-8").replace("cache_max_age_days = 30", "cache_max_age_days = 13", 1)
    with pytest.raises(config.ConfigError, match="cache_max_age_days"):
        config.load(_copy(tmp_path, text))


def test_chart_daily_reach_slack_must_not_be_negative(tmp_path):
    text = BOT.read_text("utf-8").replace("daily_reach_slack_days = 7",
                                          "daily_reach_slack_days = -1", 1)
    with pytest.raises(config.ConfigError, match="daily_reach_slack_days"):
        config.load(_copy(tmp_path, text))


def test_old_check_places_key_loads_with_a_warning(tmp_path):
    """An old local bot.toml with the pre-#248 key name keeps loading, warns, keeps its value."""
    text = re.sub(r"(?m)^check_decimal_places = \d+", "watching_check_decimal_places = 3",
                  BOT.read_text("utf-8"))
    with pytest.warns(config.RenamedKeyWarning, match="watching_check_decimal_places"):
        cfg = config.load(_copy(tmp_path, text))
    assert cfg.api.check_decimal_places == 3
    assert cfg.renamed_keys == ("[api] watching_check_decimal_places -> check_decimal_places",)


def test_old_and_new_check_places_keys_together_are_refused(tmp_path):
    text = re.sub(r"(?m)^(check_decimal_places = \d+)", r"\1\nwatching_check_decimal_places = 3",
                  BOT.read_text("utf-8"))
    with pytest.raises(config.ConfigError, match="both watching_check_decimal_places"):
        config.load(_copy(tmp_path, text))


def test_current_bot_toml_uses_no_old_key_names():
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("error", config.RenamedKeyWarning)
        assert config.load(BOT).renamed_keys == ()


@pytest.mark.parametrize("key, value, match", [
    ("premarket_size_fraction", "5", "premarket_size_fraction"),
    ("postmarket_size_fraction", "0", "postmarket_size_fraction"),
    ("postmarket_flatten_minutes_before_close", "300", "postmarket: needs"),
    ("premarket_flatten_minutes_before_close", "0", "premarket: needs"),
    ("premarket_first_entry_minutes_after_open", "-1", "premarket: needs"),
    ("postmarket_max_quote_age_seconds", "0", "postmarket_max_quote_age_seconds"),
    ("premarket_max_spread_ratio", "1", "premarket_max_spread_ratio"),
    ("extended_stop_confirm_checks", "0", "extended_stop_confirm_checks"),
    ("extended_watch_max_gap_seconds", "0", "extended_watch_max_gap_seconds"),
    ("handover_max_unwatched_seconds", "0", "handover_max_unwatched_seconds"),
    ("extended_blind_seconds", "10", "extended_blind_seconds"),
    ("extended_exit_max_spread_ratio", "0.01", "extended_exit_max_spread_ratio"),
    ("extended_exit_max_spread_ratio", "1", "extended_exit_max_spread_ratio"),
])
def test_extended_sessions_refused_at_load(tmp_path, key, value, match):
    text = re.sub(rf"(?m)^{key} = \S+", f"{key} = {value}", BOT.read_text("utf-8"))
    with pytest.raises(config.ConfigError, match=match):
        config.load(_copy(tmp_path, text))


@pytest.mark.parametrize(("pattern", "value", "match"), [
    (r'(?m)^apns_team_id_variable = "\S+"', 'apns_team_id_variable = ""',
     "must all name a variable or all be empty"),
    (r"(?m)^apns_topics = .+$", "apns_topics = []", "apns_topics must list"),
    (r"(?m)^apns_hosts = .+$", "apns_hosts = {}", "apns_hosts must name a host"),
    (r"(?m)^apns_token_lifetime_seconds = \S+", "apns_token_lifetime_seconds = 0",
     "apns_token_lifetime_seconds must be above 0"),
])
def test_a_half_apns_setup_is_refused(tmp_path, pattern, value, match):
    text = re.sub(pattern, value, BOT.read_text("utf-8"), count=1)
    assert text != BOT.read_text("utf-8")
    with pytest.raises(config.ConfigError, match=match):
        config.load(_copy(tmp_path, text))


def test_apns_off_needs_no_hosts_or_topics(tmp_path):
    text = BOT.read_text("utf-8")
    for name in ("apns_key_id_variable", "apns_team_id_variable", "apns_key_variable"):
        text = re.sub(rf'(?m)^{name} = "\S+"', f'{name} = ""', text, count=1)
    text = re.sub(r"(?m)^apns_topics = .+$", "apns_topics = []", text, count=1)
    # The Live Activity needs APNs, so it goes off with it.
    text = re.sub(r"(?m)^(\[live_activity\]\n(?:#.*\n)*)enabled = true$", r"\1enabled = false",
                  text, count=1)
    assert config.load(_copy(tmp_path, text)).alerts.apns_topics == ()


# ------------------------------------------------------- broker key generation (trading gate)

STATE = "broker-state.json"
DIGEST = "ab" * 32


def _with_state(cfg: config.Config) -> config.Config:
    env = replace(cfg.environment,
                  credential_state_file=str(cfg.root / cfg.run.data_dir / STATE))
    return replace(cfg, environments={**cfg.environments, cfg.environment_name: env})


def _write(cfg: config.Config, **overrides: object) -> None:
    record: dict[str, object] = {"format": 1, "environment": cfg.environment_name, "owner": "1",
                                 "generation": 3, "issued": 4, "account_digest": DIGEST,
                                 "key_last4": "8K2Q", "account_label": "••••4821",
                                 "pending": None, "changing_since": None}
    record.update(overrides)
    path = cfg.root / cfg.run.data_dir / STATE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), "utf-8")


@pytest.fixture
def paper(tmp_path, monkeypatch):
    cfg = _with_state(config.load(_with_environment(tmp_path, _open_name(config.load(BOT)))))
    monkeypatch.setenv(cfg.environment.generation_variable, "3")
    return cfg


def _code(cfg: config.Config) -> str:
    gate = config.trading_gate(cfg)
    assert gate.open is (gate_reason(gate.cause).code in ("trading_enabled",
                                                           "authorization_valid"))
    return gate_reason(gate.cause).code


def _with_key_states(tmp_path, states: list[str]) -> Path:
    text = env_keys_text(BOT.read_text("utf-8"))
    for state in states:  # each takes the next environment
        text = text.replace('\ncredential_state_file = ""\n',
                            f'\ncredential_state_file = "{state}"\n', 1)
    return _copy(tmp_path, text)


@pytest.mark.parametrize("states", [
    ["keys.json"], ["/srv/tickr-keys/keys.json"], ["/srv/tickr-keys/state/deep/keys.json"],
    ["/srv/tickr-keys/state/.."], ["/srv/tickr-keys/state/a.json"] * 2,
    ["/srv/tickr-keys/state/a.json", "/srv/tickr-keys/state/./a.json"],
    ["/srv/tickr-keys/state/a.json", "/srv/tickr-keys/state//a.json/"]])
def test_a_key_state_outside_its_folder_or_shared_is_refused_at_load(tmp_path, states):
    with pytest.raises(config.ConfigError, match="credential_state_file"):
        config.load(_with_key_states(tmp_path, states))


def test_each_environment_may_have_its_own_key_state(tmp_path):
    states = ["/srv/tickr-keys/state/a.json", "/srv/tickr-keys/state/b.json"]
    cfg = config.load(_with_key_states(tmp_path, states))
    assert [e.credential_state_file for e in cfg.environments.values()] == states


def test_only_the_environment_switched_over_takes_its_key_from_the_site():
    """The other one still starts with the env file's key and checks no generation."""
    cfg = config.load(BOT)
    assert {name: e.credential_state_file for name, e in cfg.environments.items()} == {
        "sandbox": f"{cfg.broker_keys.state_dir}/sandbox.json", "production": ""}


def test_the_committed_generation_opens_the_gate(paper):
    _write(paper)
    assert _code(paper) == "trading_enabled"


@pytest.mark.parametrize(("overrides", "code"), [
    ({"pending": "replace"}, "credentials_changing"),
    ({"pending": "remove_when_flat"}, "credentials_changing"),
    ({"generation": 4}, "restart_pending"),
    ({"generation": 0}, "no_broker_key"),
    ({"environment": "elsewhere"}, "credential_state_other_environment"),
    ({"format": 2}, "credential_state_malformed"),
    ({"generation": "3"}, "credential_state_malformed"),
    ({"generation": True}, "credential_state_malformed"),
    ({"issued": 2}, "credential_state_malformed"),
    ({"issued": None}, "credential_state_malformed"),
    ({"account_digest": "short"}, "credential_state_malformed"),
    ({"owner": ""}, "credential_state_malformed"),
    ({"pending": "a b"}, "credential_state_malformed"),
    ({"extra": 1}, "credential_state_malformed"),
])
def test_entries_wait_for_the_committed_key(paper, overrides, code):
    _write(paper, **overrides)
    assert _code(paper) == code


def test_a_missing_or_unreadable_state_closes_the_gate(paper):
    assert _code(paper) == "credential_state_missing"
    path = paper.root / paper.run.data_dir / STATE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{", "utf-8")
    assert _code(paper) == "credential_state_unreadable"


@pytest.mark.parametrize("running", [None, "", "x", "-3", "2", "\u00b2", "\u0663"])
def test_a_process_without_the_committed_generation_waits(paper, monkeypatch, running):
    _write(paper)
    variable = paper.environment.generation_variable
    if running is None:
        monkeypatch.delenv(variable)
        assert _code(paper) == "generation_variable_missing"
        assert gate_reason(config.trading_gate(paper).cause).params == {"variable": variable}
    else:
        monkeypatch.setenv(variable, running)
        assert _code(paper) == "restart_pending"


@pytest.fixture
def live(tmp_path, monkeypatch):
    cfg = _with_state(_enabled_gated(tmp_path))
    monkeypatch.setenv(cfg.environment.generation_variable, "3")
    _write(cfg)
    return cfg


def _authorize_key(cfg: config.Config, **overrides: object) -> None:
    _authorize(cfg)
    path = cfg.root / cfg.environment.authorization_file
    bound = {"owner": "1", "account_digest": DIGEST, "generation": 3, **overrides}
    path.write_text(path.read_text("utf-8") + "".join(
        f"{k} = {json.dumps(v)}\n" for k, v in bound.items()), "utf-8")


def test_a_live_authorization_bound_to_the_committed_key_opens_the_gate(live):
    _authorize_key(live)
    assert _code(live) == "authorization_valid"


@pytest.mark.parametrize("overrides", [
    {"generation": 2}, {"account_digest": "cd" * 32}, {"owner": "2"}, {"generation": "3"},
])
def test_a_live_authorization_for_another_key_is_refused(live, overrides):
    _authorize_key(live, **overrides)
    assert _code(live) == "authorization_other_key"


def test_a_live_authorization_with_true_for_generation_one_is_refused(live, monkeypatch):
    _write(live, generation=1)
    monkeypatch.setenv(live.environment.generation_variable, "1")
    _authorize_key(live, generation=True)  # TOML true equals 1 in Python
    assert _code(live) == "authorization_other_key"


def test_a_live_authorization_without_the_key_binding_is_refused(live):
    _authorize(live)
    assert _code(live) == "authorization_keys_wrong"


def test_a_pending_change_closes_even_an_authorized_live_gate(live):
    _authorize_key(live)
    _write(live, pending="replace")
    assert _code(live) == "credentials_changing"


def _protects(cfg: config.Config) -> bool:
    return config.trading_gate(cfg, protective=True).open


@pytest.mark.parametrize(("overrides", "protects"), [
    ({}, True),
    ({"pending": "replace"}, True),
    ({"pending": "replace", "generation": 4}, True),  # the bot still runs 3
    ({"generation": 4}, True),
    ({"pending": "remove_when_flat"}, True),
    ({"format": 2}, True),
    ({"pending": "remove_now"}, False),
    ({"pending": "remove_now", "generation": 0}, False),
    ({"pending": "remove_when_flat", "generation": 0}, False),
    ({"generation": 0}, False),
])
def test_positions_stay_protected_until_the_owner_takes_the_key_out(paper, overrides, protects):
    _write(paper, **overrides)
    assert _protects(paper) is protects


def test_a_lost_or_damaged_state_leaves_positions_protected(paper):
    assert not config.trading_gate(paper).open
    assert _protects(paper)
    _write(paper)
    (paper.root / paper.run.data_dir / STATE).write_text("{", "utf-8")
    assert not config.trading_gate(paper).open
    assert _protects(paper)


@pytest.mark.parametrize("running", [None, "", "x", "0", "-3", "\u0663"])
def test_a_process_that_does_not_know_its_key_protects_nothing(paper, monkeypatch, running):
    _write(paper, pending="replace")
    variable = paper.environment.generation_variable
    if running is None:
        monkeypatch.delenv(variable)
    else:
        monkeypatch.setenv(variable, running)
    assert not _protects(paper)


def test_a_protective_send_still_needs_trading_enabled(paper):
    _write(paper, pending="replace")
    env = replace(paper.environment, trading_enabled=False)
    off = replace(paper, environments={**paper.environments, paper.environment_name: env})
    assert not _protects(off)


def test_a_protective_live_send_needs_the_authorization_of_the_running_key(live):
    _write(live, pending="replace", generation=4, account_digest="cd" * 32)
    assert not _protects(live)  # no authorization at all
    _authorize_key(live)
    assert _protects(live)
    assert not config.trading_gate(live).open
    (live.root / live.environment.authorization_file).unlink()
    _authorize_key(live, generation=4)
    assert not _protects(live)


@pytest.mark.parametrize(("old", "new", "match"), [
    ('live_dir = "chart-live"', 'live_dir = "../x"', "live_dir must be one plain folder"),
    ('live_dir = "chart-live"', 'live_dir = "chart-feed"', "other than cache_dir and feed_dir"),
    ("live_write_seconds = 1", "live_write_seconds = 0", "live_write_seconds must be above 0"),
    ("live_max_symbols = 20", "live_max_symbols = 0", "live_max_symbols and"),
    ("live_closed_minutes = 5", "live_closed_minutes = 0", "live_closed_minutes at least 1"),
    ("live_want_seconds = 30", "live_want_seconds = 1", "live_want_seconds must be above"),
    ("live_stale_seconds = 10", "live_stale_seconds = 1", "live_stale_seconds must be above"),
    ("live_max_lag_seconds = 2", "live_max_lag_seconds = 5", "live_max_lag_seconds must be"),
    ("live_max_lag_seconds = 2", "live_max_lag_seconds = 0", "live_max_lag_seconds must be"),
])
def test_the_chart_live_settings_are_checked(tmp_path, old, new, match):
    text = BOT.read_text("utf-8")
    assert old in text
    with pytest.raises(config.ConfigError, match=match):
        config.load(_copy_in(tmp_path, "live", text.replace(old, new, 1)))


def test_the_account_list_is_re_read_at_most_once_a_second(tmp_path):
    text = re.sub(r"(?m)^account_relist_seconds = \S+", "account_relist_seconds = 0",
                  BOT.read_text("utf-8"))
    with pytest.raises(config.ConfigError, match="account_relist_seconds must be at least 1"):
        config.load(_copy(tmp_path, text))


def test_the_nightly_fetch_starts_after_the_day_is_published():
    """Massive opens a day's bars to a key without a paid stocks plan at 20:15 ET; a night that
    asks before is refused with HTTP 403."""
    nightly = jobtimes.schedule(config.load(ROOT / "config" / "bot.toml").runtime).nightly
    assert (nightly.hour, nightly.minute) > (20, 15)
