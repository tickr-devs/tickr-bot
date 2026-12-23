"""The sealed key files (broker/keystore.py) on a real disk."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from tickr.broker import keystore
from tickr.broker.enrollment import Candidate
from tickr.broker.keystore import KeyStoreRefused, SealedKeyStore

KEY = bytes(range(32))
FIRST = Candidate("first-app-key", "first-app-secret")
SECOND = Candidate("second-app-key", "second-app-secret")


@pytest.fixture
def folder(tmp_path):
    made = tmp_path / "keys"
    made.mkdir(mode=0o700)
    return made


@pytest.fixture
def store(folder):
    return SealedKeyStore(folder, "paper", KEY)


def _names(folder):
    return sorted(path.name for path in folder.iterdir())


def test_a_key_comes_back_as_it_was_put_and_is_sealed_on_disk(store, folder):
    store.put(1, FIRST, "ACC-1", "TOKEN-1")
    found = SealedKeyStore(folder, "paper", KEY).get(1)
    assert (found.candidate, found.account_id, found.token) == (FIRST, "ACC-1", "TOKEN-1")
    assert "ACC-1" not in repr(found) and "TOKEN-1" not in repr(found)
    assert FIRST.app_key not in repr(found)
    raw = (folder / "1.key").read_bytes()
    assert not any(text.encode() in raw for text in (FIRST.app_key, FIRST.app_secret, "ACC-1",
                                               "TOKEN-1"))
    assert (folder / "1.key").stat().st_mode & 0o777 == 0o600


def test_a_generation_is_stored_once(store, folder):
    store.put(1, FIRST, "ACC-1", "TOKEN-1")
    with pytest.raises(KeyStoreRefused, match="already"):
        store.put(1, SECOND, "ACC-2", "TOKEN-1")
    assert store.get(1).candidate == FIRST
    assert _names(folder) == ["1.key"]
    with pytest.raises(KeyStoreRefused, match="needs a generation"):
        store.put(0, FIRST, "ACC-1", "TOKEN-1")
    for account in ("", None):
        with pytest.raises(KeyStoreRefused, match="needs its account"):
            store.put(2, FIRST, account, None)
    assert _names(folder) == ["1.key"]


def test_a_key_that_needs_no_token_is_stored_without_one(store, folder):
    with pytest.raises(KeyStoreRefused, match="access token is not"):
        store.put(1, FIRST, "ACC-1", "")
    assert _names(folder) == []
    store.put(1, FIRST, "ACC-1", None)
    assert store.get(1).token is None


@pytest.mark.parametrize("bad", ["a'b", "a\nb", "\u0430"])
def test_an_account_or_a_token_the_bots_start_could_not_read_back_is_not_stored(store, folder,
                                                                                bad):
    with pytest.raises(KeyStoreRefused, match="needs its account"):
        store.put(1, FIRST, bad, None)
    with pytest.raises(KeyStoreRefused, match="access token is not"):
        store.put(1, FIRST, "ACC-1", bad)
    assert _names(folder) == []


def test_a_file_opens_only_as_what_it_was_stored_as(store, folder):
    store.put(1, FIRST, "ACC-1", "TOKEN-1")
    raw = (folder / "1.key").read_bytes()
    (folder / "2.key").write_bytes(raw)  # another generation
    (folder / "3.key").write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))  # changed
    (folder / "4.key").write_bytes(b"")
    for generation in (2, 3, 4):
        with pytest.raises(KeyStoreRefused, match="does not open"):
            store.get(generation)
    for other in (SealedKeyStore(folder, "other", KEY), SealedKeyStore(folder, "paper", KEY[::-1])):
        with pytest.raises(KeyStoreRefused, match="does not open"):
            other.get(1)
    with pytest.raises(KeyStoreRefused, match="no key"):
        store.get(5)


def test_only_the_named_key_is_kept(store, folder):
    for generation in (1, 2, 10):
        store.put(generation, FIRST, "ACC-1", "TOKEN-1")
    (folder / ".half.tmp").write_bytes(b"left by a crash")
    store.keep_only(10)
    assert _names(folder) == ["10.key"]
    store.keep_only(10)
    store.keep_only(0)
    assert _names(folder) == []


def test_nothing_is_deleted_when_the_key_to_keep_does_not_open(store, folder):
    store.put(1, FIRST, "ACC-1", "TOKEN-1")
    with pytest.raises(KeyStoreRefused, match="no key"):
        store.keep_only(2)
    (folder / "2.key").write_bytes(b"damaged")
    with pytest.raises(KeyStoreRefused, match="does not open"):
        store.keep_only(2)
    assert store.get(1).candidate == FIRST


@pytest.mark.parametrize("step", [(os, "link"), (keystore, "fsync_dir")])
def test_a_failed_write_leaves_nothing_and_says_nothing_of_the_key(
        store, folder, monkeypatch, step):
    def fails(*_args):
        raise OSError(f"disk full writing {FIRST.app_secret}")

    monkeypatch.setattr(*step, fails)
    with pytest.raises(KeyStoreRefused, match="could not be written") as refused:
        store.put(1, FIRST, "ACC-1", "TOKEN-1")
    assert refused.value.__context__ is None
    assert _names(folder) == []
    with pytest.raises(KeyStoreRefused, match="no key"):
        store.get(1)


@pytest.mark.parametrize("content", [
    ["app_key", "app_secret", "account_id", "token"],
    {"app_key": "k", "app_secret": "s"},
    {"app_key": "k", "app_secret": "s", "account_id": "a", "token": None, "extra": "x"},
    {"app_key": "k", "app_secret": "s", "account_id": "a"},
    {"app_key": "k", "app_secret": "", "account_id": "a", "token": None},
    {"app_key": "k", "app_secret": "s", "account_id": 1, "token": None},
    {"app_key": "k", "app_secret": "s", "account_id": None, "token": None},
    {"app_key": "k", "app_secret": "s", "account_id": "a", "token": ""},
])
def test_a_well_sealed_file_of_another_shape_is_refused(store, folder, content):
    nonce = bytes(12)
    (folder / "1.key").write_bytes(nonce + AESGCM(KEY).encrypt(
        nonce, json.dumps(content).encode(), store._context(1)))
    with pytest.raises(KeyStoreRefused, match="does not open"):
        store.get(1)


def test_an_unreadable_file_is_refused(store, folder):
    (folder / "1.key").mkdir()
    with pytest.raises(KeyStoreRefused, match="unreadable"):
        store.get(1)


def test_a_failed_deletion_is_refused_and_can_be_repeated(store, folder, monkeypatch):
    def fails(*_args, **_kwargs):
        raise OSError("busy")

    store.put(1, FIRST, "ACC-1", "TOKEN-1")
    store.put(2, SECOND, "ACC-2", "TOKEN-1")
    with monkeypatch.context() as broken:
        broken.setattr(Path, "unlink", fails)
        with pytest.raises(KeyStoreRefused, match="could not be deleted"):
            store.keep_only(2)
    assert store.get(2).candidate == SECOND
    store.keep_only(2)
    assert _names(folder) == ["2.key"]


def test_a_folder_of_another_account_is_refused(folder, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: folder.stat().st_uid + 1)
    with pytest.raises(KeyStoreRefused, match="another account"):
        SealedKeyStore(folder, "paper", KEY)


def test_a_folder_another_account_can_enter_is_refused(folder, tmp_path):
    folder.chmod(0o750)
    with pytest.raises(KeyStoreRefused, match="another account"):
        SealedKeyStore(folder, "paper", KEY)
    folder.chmod(0o700)
    (tmp_path / "link").symlink_to(folder)
    for path in (tmp_path / "link", tmp_path / "missing"):
        with pytest.raises(KeyStoreRefused, match="not a folder"):
            SealedKeyStore(path, "paper", KEY)
    with pytest.raises(KeyStoreRefused, match="32 bytes"):
        SealedKeyStore(folder, "paper", KEY[:-1])


def test_a_failed_clean_up_never_changes_the_outcome(store, folder, monkeypatch):
    def fails(*_args, **_kwargs):
        raise OSError("read-only file system")

    monkeypatch.setattr(Path, "unlink", fails)
    store.put(1, FIRST, "ACC-1", "TOKEN-1")  # only its temporary file could not be removed
    assert store.get(1).candidate == FIRST
    monkeypatch.setattr(keystore, "fsync_dir", fails)
    with pytest.raises(KeyStoreRefused, match="could not be written") as refused:
        store.put(2, SECOND, "ACC-2", "TOKEN-1")
    assert refused.value.__context__ is None
    monkeypatch.undo()
    store.keep_only(1)
    assert _names(folder) == ["1.key"]
