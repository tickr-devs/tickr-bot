"""Apple's proof of a step-up key (api/attest.py): Apple's own sample, and a stand-in for Apple."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tickr.api import attest
from tickr.api.attest import AttestRefused, AttestRules

from .fake_apple import FakeApple, cbor

SAMPLE = json.loads((Path(__file__).parents[1] / "fixtures" / "appattest"
                     / "apple-guide.json").read_text("utf-8"))
SAMPLE_DAY = datetime(2026, 4, 21, tzinfo=UTC)
NOW = datetime(2026, 12, 1, 15, tzinfo=UTC)
PHONE, MAC = "TEAM.app.ios", "TEAM.app.mac"
RULES = AttestRules(frozenset({PHONE}), frozenset({MAC}), frozenset({"appattestdevelop"}))
DATA = attest.client_data("the-key", "the-grant")


@pytest.fixture
def apple(monkeypatch):
    made = FakeApple(NOW)
    monkeypatch.setattr(attest, "APPLE_ROOT", made.root)
    return made


def _check(proof, data=DATA, rules=RULES, now=NOW):
    return attest.check(proof["key_id"], proof["object"], hashlib.sha256(data).digest(), rules, now)


def _sample(rules=None, now=SAMPLE_DAY, attestation=SAMPLE["attestation"]):
    rules = rules or AttestRules(frozenset({SAMPLE["app"]}), frozenset(), frozenset({"appattest"}))
    # Apple's sample appends the challenge itself, not its hash.
    return attest.check(SAMPLE["key_id"], attestation,
                        SAMPLE["client_data_hash_as_text"].encode(), rules, now)


def test_apples_own_sample_holds_under_apples_root(monkeypatch):
    with pytest.raises(AttestRefused, match="not signed as our builds"):
        _sample()  # the sample says "part of the system"
    monkeypatch.setattr(attest, "OUR_CATEGORIES", frozenset({1}))
    assert _sample() == SAMPLE["app"]
    with pytest.raises(AttestRefused, match="not valid now"):
        _sample(now=SAMPLE_DAY + timedelta(days=3))


def test_no_changed_byte_of_apples_sample_is_accepted(monkeypatch):
    monkeypatch.setattr(attest, "OUR_CATEGORIES", frozenset({1}))
    raw = base64.b64decode(SAMPLE["attestation"])
    # The receipt between these is for asking Apple about fraud later; it is not used here.
    receipt, auth = raw.index(b"receipt"), raw.index(b"authData")
    for at in [*range(0, receipt, 13), *range(auth, len(raw), 5)]:
        changed = raw[:at] + bytes([raw[at] ^ 1]) + raw[at + 1:]
        with pytest.raises(AttestRefused):
            _sample(attestation=base64.b64encode(changed).decode())


@pytest.mark.parametrize("category", [None, 2, 3, 4, 6])
def test_our_app_on_a_phone_is_accepted(apple, category):
    assert _check(apple.attest(DATA, PHONE, category=category)) == PHONE


def test_a_mac_must_show_its_full_protections(apple):
    assert _check(apple.attest(DATA, MAC, mac=attest.MAC_ACCESS)) == MAC
    with pytest.raises(AttestRefused, match="full system protections"):
        _check(apple.attest(DATA, MAC, mac=attest.MAC_ACCESS[:-1] + b"\x00"))
    with pytest.raises(AttestRefused, match="malformed"):
        _check(apple.attest(DATA, MAC))


@pytest.mark.parametrize("change,cause", [
    ({"app": "TEAM.other"}, "another app"), ({"counter": 1}, "used before"),
    ({"environment": "appattest"}, "another App Attest environment"),
    ({"category": 1}, "not signed as our builds"), ({"category": 10}, "not signed as our builds"),
    ({"extra": b"\x00"}, "malformed"), ({"fmt": "packed"}, "not an App Attest object")])
def test_anything_else_about_the_app_is_refused(apple, change, cause):
    with pytest.raises(AttestRefused, match=cause):
        _check(apple.attest(DATA, **{"app": PHONE, **change}))


def test_a_proof_serves_only_its_key_and_its_sign_in(apple):
    proof = apple.attest(DATA, PHONE)
    for other in (attest.client_data("other-key", "the-grant"),
                  attest.client_data("the-key", "other-grant")):
        with pytest.raises(AttestRefused, match="another key or sign-in"):
            _check(proof, data=other)
    with pytest.raises(AttestRefused, match="key id"):
        _check({**proof, "key_id": apple.attest(DATA, PHONE)["key_id"]})


def test_only_apples_chain_counts(apple, monkeypatch):
    with pytest.raises(AttestRefused, match="not Apple's"):
        _check(FakeApple(NOW).attest(DATA, PHONE))
    not_a_ca = FakeApple(NOW, ca=False)
    monkeypatch.setattr(attest, "APPLE_ROOT", not_a_ca.root)
    with pytest.raises(AttestRefused, match="not Apple's"):
        _check(not_a_ca.attest(DATA, PHONE))


@pytest.mark.parametrize("made", [
    b"", b"\xa1", cbor({"fmt": "apple-appattest"}), cbor([1, -2, "x"]), b"\x81" * 40, b"\xf6",
    b"\xa2\x01\x01\x01\x02", b"\x5f", b"\x9b" + b"\xff" * 8, b"\x62\xff\xff",
    cbor({"fmt": "apple-appattest", "authData": b"", "attStmt": {"x5c": [b"x", b"y"]}}),
    cbor({"fmt": "apple-appattest", "authData": b"", "attStmt": {"x5c": []}})])
def test_what_is_no_attestation_is_refused_and_never_raises_another_way(made):
    with pytest.raises(AttestRefused):
        _check({"key_id": "AA==", "object": base64.b64encode(made).decode()})
    with pytest.raises(AttestRefused, match="malformed"):
        _check({"key_id": "not base64!", "object": ""})
