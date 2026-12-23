"""The dated stock types: what the lists' read returned, one file per change, never in the way of
the lists."""

from __future__ import annotations

import datetime
from pathlib import Path

import pytest

from tickr import config
from tickr.data import security_types
from tickr.data.massive_lists import MassiveScreeners
from tickr.data.security_types import TYPES_ERROR, TypesLog, folder, read, write
from tickr.model.errors import ModelRefused

ROOT = Path(__file__).resolve().parents[2]
DAY = datetime.date(2026, 12, 7)
AT = datetime.datetime(2026, 12, 7, 9, 0, 5, tzinfo=datetime.UTC)  # 04:00:05 New York
ROW = {"ticker": "BBB", "type": "CS", "primary_exchange": "XNAS", "cik": "0001",
       "composite_figi": "F1", "share_class_figi": "S1", "name": "not kept"}


@pytest.fixture
def cfg(tmp_path):
    return config.load(ROOT / "config" / "bot.toml", root=tmp_path)


def test_a_read_is_kept_once_and_a_change_beside_it(cfg):
    adr = {"ticker": "AAA", "type": "ADRC"}
    path = write(cfg, DAY, [ROW, adr], AT)
    assert path == folder(cfg) / "2026-12-07T040005.json.gz"
    body = read(path)
    assert (body["day"], body["read_at"]) == ("2026-12-07", AT.isoformat())
    assert [tuple(row.values()) for row in body["tickers"]] == [
        ("AAA", "ADRC", None, None, None, None), ("BBB", "CS", "XNAS", "0001", "F1", "S1")]
    later = AT + datetime.timedelta(hours=1)
    assert write(cfg, DAY, [adr, ROW], later) is None  # the same rows in another order
    assert write(cfg, DAY, [ROW], later).name == "2026-12-07T050005.json.gz"
    assert write(cfg, DAY + datetime.timedelta(days=1), [ROW], later) is not None  # a new day
    assert len(list(folder(cfg).iterdir())) == 3


class Reference:
    def listing(self, path, query):
        return [{"ticker": f"{query['type']}1", "cik": "7"}]

    def splits(self, first, last):
        return {}


def test_the_lists_hand_over_their_rows_and_survive_a_failed_write(cfg):
    errors: list[tuple[str, Exception]] = []
    log = TypesLog(cfg, now=lambda: AT, on_error=lambda name, exc: errors.append((name, exc)))
    lists = MassiveScreeners(cfg, object(), Reference(), record=log)
    lists.load(DAY, {"CS1": 1.0})
    [path] = folder(cfg).iterdir()
    assert [(r["ticker"], r["type"], r["cik"]) for r in read(path)["tickers"]] == [
        ("ADRC1", "ADRC", "7"), ("CS1", "CS", "7")]
    path.write_bytes(b"cut short")  # an unreadable earlier file is told, not guessed over
    lists.load(DAY, {"CS1": 1.0})
    assert lists.day == DAY
    assert [(name, type(exc)) for name, exc in errors] == [(TYPES_ERROR, ModelRefused)]


def test_a_folder_outside_the_data_dir_is_refused(cfg):
    from dataclasses import replace

    outside = replace(cfg, massive=replace(cfg.massive, security_types_dir="../x"))
    with pytest.raises(ModelRefused, match="security_types_dir_outside"):
        security_types.folder(outside)
