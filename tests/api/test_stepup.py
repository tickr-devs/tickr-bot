from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from tickr.api import reasons, stepup
from tickr.api.stepup import BadStepUpKey, ChallengeBook, StepUpCause, StepUpRefused

T0 = datetime(2026, 11, 30, 15, 0, tzinfo=UTC)
DIGEST = "a" * 64


def _key() -> tuple[ec.EllipticCurvePrivateKey, str]:
    private = ec.generate_private_key(ec.SECP256R1())
    point = private.public_key().public_bytes(serialization.Encoding.X962,
                                              serialization.PublicFormat.UncompressedPoint)
    return private, base64.b64encode(point).decode("ascii")


def _sign(private: ec.EllipticCurvePrivateKey, text: bytes) -> str:
    return base64.b64encode(private.sign(text, ec.ECDSA(hashes.SHA256()))).decode("ascii")


def _book(**kw) -> ChallengeBook:
    return ChallengeBook(**{"lifetime_seconds": 60, "challenge_bytes": 32, "max_open": 4, **kw})


def test_a_signature_over_the_bound_text_verifies():
    private, encoded = _key()
    key = stepup.parse_key(encoded)
    text = stepup.signed_text("c1", "production", 3, DIGEST, "iPhone")
    assert text == b"tickr-live-on\nc1\nproduction\n3\n" + DIGEST.encode() + b"\niPhone"
    stepup.verify(key, _sign(private, text), text)


@pytest.mark.parametrize("change", [
    ("c2", "production", 3, DIGEST, "iPhone"),
    ("c1", "sandbox", 3, DIGEST, "iPhone"),
    ("c1", "production", 4, DIGEST, "iPhone"),
    ("c1", "production", 3, "b" * 64, "iPhone"),
    ("c1", "production", 3, DIGEST, "Mac"),
])
def test_a_signature_never_carries_to_another_challenge_key_account_or_device(change):
    private, encoded = _key()
    signature = _sign(private, stepup.signed_text("c1", "production", 3, DIGEST, "iPhone"))
    with pytest.raises(StepUpRefused) as refused:
        stepup.verify(stepup.parse_key(encoded), signature, stepup.signed_text(*change))
    assert refused.value.cause is StepUpCause.INVALID


def test_another_devices_key_or_garbage_does_not_verify():
    private, _ = _key()
    _, other = _key()
    text = stepup.signed_text("c1", "production", 3, DIGEST, "iPhone")
    for signature in (_sign(private, text), "not base64!", base64.b64encode(b"x").decode()):
        with pytest.raises(StepUpRefused):
            stepup.verify(stepup.parse_key(other), signature, text)


def test_a_field_with_a_newline_or_empty_is_refused():
    for parts in (("c\n1", "p", 1, DIGEST, "d"), ("c", "", 1, DIGEST, "d"),
                  ("c", "p", 1, DIGEST, "d\nx")):
        with pytest.raises(StepUpRefused):
            stepup.signed_text(*parts)


@pytest.mark.parametrize("text", [
    "not base64!", base64.b64encode(b"\x04" + b"\x00" * 63).decode(),
    base64.b64encode(b"\x02" + b"\x01" * 64).decode(),
    base64.b64encode(b"\x04" + b"\x01" * 64).decode(),  # right size, not on the curve
])
def test_a_bad_step_up_key_is_refused(text):
    with pytest.raises(BadStepUpKey):
        stepup.parse_key(text)


def test_a_challenge_is_used_once_by_its_own_device_before_it_expires():
    book = _book()
    one = book.issue("iPhone", T0)
    assert one.expires_at == T0 + timedelta(seconds=60)
    assert len(base64.urlsafe_b64decode(one.text)) == 32
    book.redeem(one.text, "iPhone", T0 + timedelta(seconds=59))
    with pytest.raises(StepUpRefused) as used:
        book.redeem(one.text, "iPhone", T0 + timedelta(seconds=59))
    assert used.value.cause is StepUpCause.EXPIRED


def test_an_expired_foreign_or_unknown_challenge_is_refused_and_spent():
    book = _book()
    late = book.issue("iPhone", T0)
    with pytest.raises(StepUpRefused):
        book.redeem(late.text, "iPhone", T0 + timedelta(seconds=60))
    foreign = book.issue("iPhone", T0)
    with pytest.raises(StepUpRefused):
        book.redeem(foreign.text, "Mac", T0)
    with pytest.raises(StepUpRefused):  # the failed try spent it
        book.redeem(foreign.text, "iPhone", T0)
    with pytest.raises(StepUpRefused):
        book.redeem("never-issued", "iPhone", T0)


def test_a_new_challenge_replaces_the_devices_open_one_and_the_book_is_bounded():
    book = _book(max_open=2)
    first = book.issue("iPhone", T0)
    second = book.issue("iPhone", T0)
    with pytest.raises(StepUpRefused):
        book.redeem(first.text, "iPhone", T0)
    mac = book.issue("Mac", T0 + timedelta(seconds=1))
    ipad = book.issue("iPad", T0 + timedelta(seconds=2))  # evicts the oldest, the iPhone's
    with pytest.raises(StepUpRefused):
        book.redeem(second.text, "iPhone", T0)
    book.redeem(mac.text, "Mac", T0)
    book.redeem(ipad.text, "iPad", T0)


@pytest.mark.parametrize("bad", [0, -1, 1.5, True])
def test_book_parameters_must_be_positive_whole_numbers(bad):
    for name in ("lifetime_seconds", "challenge_bytes", "max_open"):
        with pytest.raises(ValueError):
            _book(**{name: bad})


def test_every_refusal_text_has_its_code():
    for cause, text in stepup.CAUSE_TEXT.items():
        assert [r.code for r in reasons.prose_reasons(text)] == [cause.value]
