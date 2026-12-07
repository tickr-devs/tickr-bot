"""Instrument profiles from Massive's day ticker table; no network (a stand-in reference)."""

from __future__ import annotations

import datetime
import json
from pathlib import Path

import pytest

from tickr import config
from tickr.data.base import read_without_refused
from tickr.data.massive_profiles import (
    PROVIDER,
    TICKERS_PATH,
    MassiveProfiles,
    ProfilesUnavailable,
    UnknownSymbols,
)
from tickr.model.errors import ModelRefused

ROOT = Path(__file__).resolve().parents[2]
UTC = datetime.UTC
# 2026-12-07 23:41Z is 18:41 ET on the 7th; 05:00Z on the 8th is still the 7th in New York.
EVENING = datetime.datetime(2026, 12, 7, 23, 41, tzinfo=UTC)
LATE = datetime.datetime(2026, 12, 8, 4, 59, tzinfo=UTC)
NEXT_DAY = datetime.datetime(2026, 12, 8, 9, 0, tzinfo=UTC)

ROWS = [
    {"ticker": "AAPL", "type": "CS", "primary_exchange": "XNAS", "active": True,
     "currency_name": "usd", "composite_figi": "BBG000B9XRY4"},
    {"ticker": "NIO", "type": "ADRC", "primary_exchange": "XNYS", "active": True},
    {"ticker": "SPY", "type": "ETF", "primary_exchange": "ARCX", "active": True},
    {"ticker": "ODD", "primary_exchange": "XNAS", "active": True},
]


class FakeReference:
    def __init__(self, rows=None, refusal=None):
        self.rows = ROWS if rows is None else rows
        self.refusal = refusal
        self.calls = []

    def listing(self, path, query):
        self.calls.append((path, dict(query)))
        if self.refusal:
            raise ModelRefused(self.refusal, path)
        return self.rows


class Clock:
    def __init__(self, at):
        self.at = at

    def __call__(self):
        return self.at


def cfg_at(tmp_path: Path) -> config.Config:
    return config.load(ROOT / "config" / "bot.toml", root=tmp_path)


def folder(cfg) -> Path:
    return cfg.root / cfg.run.data_dir / cfg.massive.profile_cache_dir


def test_types_map_to_the_universe_filter_words_and_others_stay_as_named(tmp_path):
    cfg = cfg_at(tmp_path)
    ref = FakeReference()
    got = MassiveProfiles(cfg, ref, Clock(EVENING)).profiles(["AAPL", "NIO", "SPY", "ODD"])
    assert [(p.instrument_id, p.symbol, p.security_type) for p in got] == [
        ("AAPL", "AAPL", "COMMON_STOCK"), ("NIO", "NIO", "COMMON_STOCK"),
        ("SPY", "SPY", "ETF"), ("ODD", "ODD", None)]
    allowed = set(cfg.market_data.allowed_security_types)
    assert [p.security_type in allowed for p in got] == [True, True, False, False]
    assert got[0].fields["primary_exchange"] == "XNAS"
    assert got[0].fields["active"] == "true"
    assert ref.calls == [(TICKERS_PATH, {"market": "stocks", "active": "true"})]


def test_the_table_is_downloaded_once_per_new_york_day_and_cached(tmp_path):
    cfg = cfg_at(tmp_path)
    ref = FakeReference()
    clock = Clock(EVENING)
    source = MassiveProfiles(cfg, ref, clock)
    assert source.provider == PROVIDER
    source.profiles(["AAPL"])
    clock.at = LATE
    source.profiles(["NIO"], budget_reserve=3)
    assert len(ref.calls) == 1
    assert (folder(cfg) / "2026-12-07.json").is_file()
    # a new process the same day reads the file, not Massive
    again = FakeReference()
    MassiveProfiles(cfg, again, Clock(LATE)).profiles(["SPY"])
    assert again.calls == []
    # the next New York day downloads again and deletes the earlier day's file
    clock.at = NEXT_DAY
    source.profiles(["AAPL"])
    assert len(ref.calls) == 2
    assert sorted(p.name for p in folder(cfg).iterdir()) == ["2026-12-08.json"]


def test_an_unknown_symbol_is_a_typed_refusal_that_splitting_isolates(tmp_path):
    source = MassiveProfiles(cfg_at(tmp_path), FakeReference(), Clock(EVENING))
    with pytest.raises(UnknownSymbols) as exc:
        source.profiles(["AAPL", "ZZZZ"])
    assert exc.value.symbols == ("ZZZZ",)
    found: list[str] = []
    rows = read_without_refused(source.profiles, ["AAPL", "ZZZZ", "NIO"], found.append)
    assert [p.symbol for p in rows] == ["AAPL", "NIO"]
    assert found == ["ZZZZ"]


def test_a_failed_download_refuses_and_caches_nothing(tmp_path):
    cfg = cfg_at(tmp_path)
    with pytest.raises(ProfilesUnavailable) as exc:
        MassiveProfiles(cfg, FakeReference(refusal="credential_missing"),
                        Clock(EVENING)).profiles(["AAPL"])
    assert exc.value.cause == "credential_missing"
    assert not folder(cfg).exists()
    for rows in ([{"type": "CS"}], ["AAPL"],
                 [{"ticker": "A", "type": "CS"}, {"ticker": "A", "type": "ETF"}]):
        with pytest.raises(ProfilesUnavailable) as exc:
            MassiveProfiles(cfg, FakeReference(rows), Clock(EVENING)).profiles(["A"])
        assert exc.value.cause == "reference_unreadable"
        assert not folder(cfg).exists()


@pytest.mark.parametrize("damaged", ["{not json", "[]", '[{"ticker": "AAPL"}, {"type": "CS"}]',
                                     '{"ticker": "AAPL"}'])
def test_a_cache_file_not_readable_whole_is_downloaded_again(tmp_path, damaged):
    cfg = cfg_at(tmp_path)
    folder(cfg).mkdir(parents=True)
    (folder(cfg) / "2026-12-07.json").write_text(damaged)
    ref = FakeReference()
    got = MassiveProfiles(cfg, ref, Clock(EVENING)).profiles(["AAPL"])
    assert got[0].security_type == "COMMON_STOCK"
    assert len(ref.calls) == 1
    assert json.loads((folder(cfg) / "2026-12-07.json").read_text())[0]["ticker"] == "AAPL"


def test_an_empty_listing_is_refused_and_not_cached(tmp_path):
    cfg = cfg_at(tmp_path)
    source = MassiveProfiles(cfg, FakeReference([]), Clock(EVENING))
    with pytest.raises(ProfilesUnavailable) as exc:
        source.profiles(["AAPL"])
    assert exc.value.cause == "reference_empty"
    assert not folder(cfg).exists()
    source.reference = FakeReference()
    assert source.profiles(["AAPL"])[0].symbol == "AAPL"  # the next read tries again


def test_an_unknown_symbol_downloads_the_table_again_at_most_once_per_interval(tmp_path):
    cfg = cfg_at(tmp_path)
    ref = FakeReference()
    ticks = [100.0]
    source = MassiveProfiles(cfg, ref, Clock(EVENING), clock=lambda: ticks[0])
    source.profiles(["AAPL"])
    ref.rows = [*ROWS, {"ticker": "NEWCO", "type": "CS"}]  # listed after the download
    with pytest.raises(UnknownSymbols):
        source.profiles(["NEWCO"])
    assert len(ref.calls) == 1
    ticks[0] += float(cfg.massive.profile_unknown_refresh_seconds)
    assert source.profiles(["NEWCO"])[0].security_type == "COMMON_STOCK"
    assert len(ref.calls) == 2
    assert "NEWCO" in (folder(cfg) / "2026-12-07.json").read_text()
    with pytest.raises(UnknownSymbols):
        source.profiles(["ZZZZ"])
    assert len(ref.calls) == 2


def test_a_cache_that_cannot_be_written_is_a_typed_refusal(tmp_path):
    cfg = cfg_at(tmp_path)
    folder(cfg).parent.mkdir(parents=True)
    folder(cfg).write_text("a file where the folder should be")
    with pytest.raises(ProfilesUnavailable) as exc:
        MassiveProfiles(cfg, FakeReference(), Clock(EVENING)).profiles(["AAPL"])
    assert exc.value.cause == "cache_not_written"


def test_the_cache_folder_must_stay_under_the_data_dir(tmp_path):
    from dataclasses import replace
    cfg = cfg_at(tmp_path)
    for bad in ("", "/tmp/x", "../x"):
        bent = replace(cfg, massive=replace(cfg.massive, profile_cache_dir=bad))
        with pytest.raises(ProfilesUnavailable) as exc:
            MassiveProfiles(bent, FakeReference(), Clock(EVENING))
        assert exc.value.cause == "cache_dir_outside"


def test_a_failed_refresh_keeps_the_table_and_waits_the_pause(tmp_path):
    cfg = cfg_at(tmp_path)
    ref = FakeReference()
    ticks = [100.0]
    source = MassiveProfiles(cfg, ref, Clock(EVENING), clock=lambda: ticks[0])
    source.profiles(["AAPL"])
    ticks[0] += float(cfg.massive.profile_unknown_refresh_seconds)
    ref.refusal = "http_failed"
    for _ in range(3):
        with pytest.raises(UnknownSymbols) as exc:
            source.profiles(["AAPL", "NEWCO"])
        assert exc.value.symbols == ("NEWCO",)
    assert len(ref.calls) == 2  # one refresh attempt, then the pause
    rows = read_without_refused(source.profiles, ["AAPL", "NEWCO"], lambda s: None)
    assert [p.symbol for p in rows] == ["AAPL"]


def test_a_negative_refresh_pause_is_refused_at_load(tmp_path):
    text = (ROOT / "config" / "bot.toml").read_text("utf-8").replace(
        "profile_unknown_refresh_seconds = 300", "profile_unknown_refresh_seconds = -1", 1)
    path = tmp_path / "bot.toml"
    path.write_text(text, "utf-8")
    with pytest.raises(config.ConfigError, match="profile_unknown_refresh_seconds"):
        config.load(path, root=ROOT)
