"""Shared fixtures of the tickr-auth tests: the shipped config with every route on, a store
with the owner and one passkey, and a grant key."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from authenticator import OWNER, Authenticator
from cryptography.hazmat.primitives.asymmetric import rsa

from tickr.auth import config
from tickr.auth.store import Account, Store

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "config" / "auth.toml"


@pytest.fixture(scope="module")
def rsa_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=3072)


@pytest.fixture
def cfg(tmp_path: Path):
    loaded = config.load(CONFIG, root=tmp_path)
    return replace(loaded, passkey=replace(loaded.passkey, enabled=True),
                   password=replace(loaded.password, enabled=True),
                   totp=replace(loaded.totp, enabled=True),
                   # The site's grants and what needs them off here, whatever is shipped; tests turn
                   # them on themselves.
                   grant=replace(loaded.grant, web_enabled=False),
                   site=replace(loaded.site, enabled=False),
                   email=replace(loaded.email, enabled=False),
                   invite=replace(loaded.invite, enabled=False),
                   reset=replace(loaded.reset, enabled=False),
                   self_recovery=replace(loaded.self_recovery, enabled=False))


@pytest.fixture
def setup(cfg):
    store = Store(cfg.database_path, cfg.store.busy_timeout_seconds)
    store.open()
    device = Authenticator()
    now = datetime.now(UTC)
    with store.ceremony() as work:
        work.add_account(Account(OWNER, "owner@example.invalid", "owner", True), now)
        work.add_passkey(device.passkey(), now)
    return store, device
