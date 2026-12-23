"""The owner's settings over config/bot.toml (tickr.overrides)."""

from __future__ import annotations

import hashlib
import re
import shutil
from decimal import Decimal
from pathlib import Path

import pytest

from tickr import config, overrides
from tickr import settings_schema as schema

ROOT = Path(__file__).resolve().parents[1]
BOT = ROOT / "config" / "bot.toml"
SLOTS = "risk.max_open_positions"
QUOTE_AGE = "risk.max_quote_age_seconds"


@pytest.fixture
def owner(tmp_path):
    (tmp_path / "config").mkdir()
    shutil.copy(ROOT / "config" / "settings_schema.toml", tmp_path / "config")
    path = overrides.location(BOT.read_bytes(), tmp_path)
    assert path is not None
    path.parent.mkdir(parents=True)
    return path


def test_without_the_file_the_config_is_the_shipped_one_byte_for_byte(tmp_path):
    assert config.effective(BOT, tmp_path) == BOT.read_bytes()


def test_the_values_stand_over_the_file_and_the_digest_covers_both(owner, tmp_path):
    owner.write_text(overrides.text_of({
        SLOTS: "7", QUOTE_AGE: "4.50",
        "risk.symbol_cooldown_after_loss_enabled": "false"}), "utf-8")
    cfg = config.load(BOT, tmp_path)
    assert cfg.risk.max_open_positions == 7
    assert cfg.risk.max_quote_age_seconds == Decimal("4.5")
    assert cfg.risk.symbol_cooldown_after_loss_enabled is False
    assert cfg.digest == hashlib.sha256(config.effective(BOT, tmp_path)).hexdigest()
    assert cfg.digest != hashlib.sha256(BOT.read_bytes()).hexdigest()


@pytest.mark.parametrize(("text", "cause"), [
    ('[platform]\n"run.environment" = 1\n', "run.environment is not a setting"),
    ('[platform]\n"environments.production.trading_enabled" = true\n', "is not a setting"),
    ('[platform]\n"market_data.no_such" = 1\n', "is not a setting"),
    ('[platform.risk]\nmax_open_positions = 7\n', "risk is not a setting"),
    ('[run]\nenvironment = "production"\n', "only a [platform] table"),
    ('platform = 1\n', "only a [platform] table"),
    (f'[platform]\n"{SLOTS}" = 0\n', "must be >= 1"),
    (f'[platform]\n"{SLOTS}" = "7"\n', "expected int"),
    (f'[platform]\n"{SLOTS}" = 7.5\n', "expected int"),
    ('[platform]\n"risk.max_daily_loss_usd" = nan\n', "expected decimal"),
    (f'[platform]\n"{QUOTE_AGE}" = 4.95\n', "not a multiple of 0.1"),
    ('[platform\n', "owner-settings.toml: "),
])
def test_anything_but_a_usable_owner_setting_refuses_the_whole_config(owner, tmp_path, text, cause):
    owner.write_text(text, "utf-8")
    with pytest.raises(config.ConfigError) as refused:
        config.load(BOT, tmp_path)
    assert cause in str(refused.value)


def test_a_kept_value_of_a_removed_setting_is_ignored(owner, tmp_path):
    assert not schema.RETIRED & {s.key for s in schema.RECORDS}
    for key in schema.RETIRED:
        owner.write_text(f'[platform]\n"{key}" = 7\n"{SLOTS}" = 7\n', "utf-8")
        assert config.load(BOT, tmp_path).risk.max_open_positions == 7


def test_a_value_above_the_schema_files_maximum_is_refused(owner, tmp_path):
    numbers = tmp_path / "config" / "settings_schema.toml"
    text, found = re.subn(rf'(\[platform\."{re.escape(SLOTS)}"\]\n)', r"\1maximum = 6\n",
                          re.sub(r"(?m)^maximum = .*\n", "", numbers.read_text("utf-8")))
    assert found == 1
    numbers.write_text(text, "utf-8")
    owner.write_text(overrides.text_of({SLOTS: "6"}), "utf-8")
    assert config.load(BOT, tmp_path).risk.max_open_positions == 6
    owner.write_text(overrides.text_of({SLOTS: "7"}), "utf-8")
    with pytest.raises(config.ConfigError, match="7 must be <= 6"):
        config.load(BOT, tmp_path)


def test_without_the_schema_the_owners_values_are_refused(owner, tmp_path):
    owner.write_text(overrides.text_of({SLOTS: "7"}), "utf-8")
    (tmp_path / "config" / "settings_schema.toml").unlink()
    with pytest.raises(config.ConfigError, match="settings schema unreadable"):
        config.load(BOT, tmp_path)


def test_a_config_file_that_is_not_utf8_comes_back_as_it_is(owner, tmp_path):
    """Its own validation then refuses it, as without the owner's settings."""
    owner.write_text(overrides.text_of({SLOTS: "7"}), "utf-8")
    base = tmp_path / "bot.toml"
    base.write_bytes(BOT.read_bytes() + b"# \xff\n")
    read = overrides.Effective(tmp_path)
    assert read(base) == base.read_bytes()


def test_a_value_the_loader_refuses_stays_refused(owner, tmp_path):
    owner.write_text(overrides.text_of({"risk.min_daily_room_usd": "999999"}), "utf-8")
    with pytest.raises(config.ConfigError, match="min_daily_room_usd"):
        config.load(BOT, tmp_path)


def test_the_overrides_file_is_one_plain_file_name(tmp_path):
    raw = BOT.read_bytes().replace(b'"owner-settings.toml"', b'"../owner-settings.toml"')
    with pytest.raises(config.ConfigError, match="settings_overrides_file"):
        config.loads(raw, BOT, tmp_path)


def test_the_running_reader_sees_a_change_of_either_file(owner, tmp_path):
    base = tmp_path / "bot.toml"
    base.write_bytes(BOT.read_bytes())
    read = overrides.Effective(tmp_path)
    assert read(base) == BOT.read_bytes()
    owner.write_text(overrides.text_of({SLOTS: "7"}), "utf-8")
    first = read(base)
    assert b"max_open_positions = 7" in first and read(base) is first  # not built again
    owner.write_text("[platform", "utf-8")
    for _ in range(2):
        with pytest.raises(overrides.OverridesRefused):
            read(base)
    owner.unlink()
    assert read(base) == BOT.read_bytes()
