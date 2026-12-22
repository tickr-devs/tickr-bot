"""The sealed broker key (broker/keyentry.py), sealed here the way a browser's WebCrypto does."""

from __future__ import annotations

import base64
import json

import pytest
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

from tickr.broker import keyentry
from tickr.broker.keyentry import EnvelopeRefused, Opener

PAIR = {"app_key": "k" * 28 + "8K2Q", "app_secret": "s" * 64}
FOR = ("1", "sandbox", 3)


def _pem(key) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


OPENER = Opener(_pem(rsa.generate_private_key(public_exponent=65537, key_size=3072)))


def _seal(content: object = PAIR, context: bytes | None = None, opener: Opener = OPENER) -> str:
    public = serialization.load_der_public_key(base64.b64decode(opener.public_key()))
    data = content if isinstance(content, bytes) else json.dumps(content).encode()
    sealed = public.encrypt(data, padding.OAEP(
        mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(),
        label=context or keyentry.label(*FOR)))
    return base64.b64encode(sealed).decode()


def _open(envelope: str, *change: object):
    return OPENER.open(envelope, keyentry.digest(envelope), *(change or FOR))


def test_a_sealed_key_opens_for_its_own_change():
    candidate = _open(_seal())
    assert (candidate.app_key, candidate.app_secret) == (PAIR["app_key"], PAIR["app_secret"])
    first = _seal(context=keyentry.label("1", "sandbox", None))
    assert _open(first, "1", "sandbox", None).last4 == "8K2Q"


def test_the_label_is_the_text_the_page_builds():
    assert keyentry.label("1", "sandbox", 3) == b"tickr-broker-key/v1\n1\nsandbox\n3"
    assert keyentry.label("1", "sandbox", None) == b"tickr-broker-key/v1\n1\nsandbox\nnone"
    with pytest.raises(EnvelopeRefused):
        keyentry.label("1\nproduction", "sandbox", 3)


@pytest.mark.parametrize("change", [("2", "sandbox", 3), ("1", "production", 3),
                                    ("1", "sandbox", 4), ("1", "sandbox", None)])
def test_an_envelope_opens_for_no_other_change(change):
    with pytest.raises(EnvelopeRefused, match="cannot be opened"):
        _open(_seal(), *change)


def test_an_envelope_the_grant_does_not_name_is_not_opened():
    with pytest.raises(EnvelopeRefused, match="another envelope"):
        OPENER.open(_seal(), keyentry.digest(_seal()), *FOR)


@pytest.mark.parametrize("content", [
    b"not json", json.dumps(PAIR).encode()[:-1], json.dumps(PAIR).encode() + b"\xff", b"null",
    ["a"], {"app_key": "a"}, {**PAIR, "account": "1"}, {**PAIR, "app_secret": 7},
    {**PAIR, "app_key": " "}])
def test_anything_but_a_key_pair_is_refused_without_its_content(content):
    with pytest.raises(EnvelopeRefused) as refused:
        _open(_seal(content))
    error: BaseException | None = refused.value
    while error is not None:  # the chain too: a parser's error holds the text it failed on
        assert not any(value in repr(vars(error)) + str(error) for value in PAIR.values())
        assert not isinstance(error, ValueError)
        error = error.__context__


def test_a_broken_or_foreign_envelope_is_refused():
    for text in ("***", "\ud800", "\u00e9"):
        with pytest.raises(EnvelopeRefused, match="not base64"):
            OPENER.open(text, "e" * 43, *FOR)
    other = Opener(_pem(rsa.generate_private_key(public_exponent=65537, key_size=3072)))
    with pytest.raises(EnvelopeRefused, match="cannot be opened"):
        _open(_seal(opener=other))


@pytest.mark.parametrize("pem", [
    b"nothing", _pem(ec.generate_private_key(ec.SECP256R1())),
    _pem(rsa.generate_private_key(public_exponent=65537, key_size=2048))])
def test_a_weak_or_unreadable_worker_key_is_refused(pem):
    with pytest.raises(EnvelopeRefused, match="worker's key"):
        Opener(pem)


def test_a_worker_key_of_an_unsupported_kind_is_refused(monkeypatch):
    def unsupported(*_args, **_kwargs):
        raise UnsupportedAlgorithm("curve")

    monkeypatch.setattr(keyentry.serialization, "load_pem_private_key", unsupported)
    with pytest.raises(EnvelopeRefused, match="not a readable"):
        Opener(b"any")
