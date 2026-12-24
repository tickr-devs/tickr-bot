"""Sign-ins bound to a key of their device (api/dpop.py): the proof's checks, the refresh token
that stays the same, and a refresh whose answer was lost."""

from __future__ import annotations

import base64
import json
import secrets
from dataclasses import replace
from datetime import timedelta

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from tickr import config
from tickr.api import devices, dpop
from tickr.api.dpop import BadProof, NonceNeeded, ProofBook
from tickr.api.server import settings_from_config
from tickr.config import ConfigError

from .test_remote import remote
from .test_server import ROOT, Clock, doc
from .test_session import (  # noqa: F401 (fixtures)
    APNS_TOKEN,
    GRANTS,
    ISSUED,
    NAME,
    PUSH,
    alerts,
    kinds,
    push_body,
    push_tokens,
    refresh,
    serve,
    settings,
    sign_in,
)

ORIGIN = "https://api.tickr.bot"
NOW = ISSUED + timedelta(seconds=1)
REFRESH = "/session/refresh"
BOOK = {"origin": ORIGIN, "nonce_seconds": 60}


def b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class Phone:
    """A device's key and the proofs it signs."""

    def __init__(self):
        self.private = ec.generate_private_key(ec.SECP256R1())
        numbers = self.private.public_key().public_numbers()
        x, y = numbers.x.to_bytes(32), numbers.y.to_bytes(32)
        self.jwk = {"kty": "EC", "crv": "P-256", "x": b64(x), "y": b64(y)}
        self.stored = base64.b64encode(b"\x04" + x + y).decode()

    def proof(self, nonce, path=REFRESH, header=None, **claims):
        head = {"typ": "dpop+jwt", "alg": "ES256", "jwk": self.jwk, **(header or {})}
        body = {"jti": b64(secrets.token_bytes(16)), "htm": "POST", "htu": ORIGIN + path,
                "iat": 0, **({} if nonce is None else {"nonce": nonce}), **claims}
        text = f"{b64(json.dumps(head).encode())}.{b64(json.dumps(body).encode())}"
        r, s = decode_dss_signature(self.private.sign(text.encode(), ec.ECDSA(hashes.SHA256())))
        return f"{text}.{b64(r.to_bytes(32) + s.to_bytes(32))}"


@pytest.fixture
def phone():
    return Phone()


@pytest.fixture
def on(settings):  # noqa: F811
    return replace(settings, bound_sessions=replace(settings.bound_sessions, enabled=True))


def post(server, path, body, proof):
    return remote(server, "POST", path, body=body, headers={} if proof is None else {
        "DPoP": proof})


def nonce_of(server, phone, path, body):
    resp, payload = post(server, path, body, phone.proof(None, path))
    assert resp.status == 400 and doc(payload)["error"] == "use_dpop_nonce", payload
    return resp.getheader("DPoP-Nonce")


def bound_sign_in(server, phone, name=NAME, case="valid"):
    body = {"grant": GRANTS["tokens"][case], "name": name}
    nonce = nonce_of(server, phone, "/session", body)
    resp, payload = post(server, "/session", body, phone.proof(nonce, "/session"))
    assert resp.status == 200, payload
    return doc(payload)


def bound_refresh(server, phone, token):
    body = {"refresh_token": token}
    return post(server, REFRESH, body, phone.proof(nonce_of(server, phone, REFRESH, body)))


def listed(settings):  # noqa: F811
    return devices.parse(settings.devices_path.read_text("utf-8"))


# ------------------------------------------------------------------ the proof


def test_a_valid_proof_names_its_key(phone):
    book = ProofBook(**BOOK)
    proof = book.check([phone.proof(book.nonce(NOW))], "POST", REFRESH, NOW)
    assert proof.key == phone.stored
    assert book.check([], "POST", REFRESH, NOW) is None


def _tampered(phone, nonce):
    head, body, signature = phone.proof(nonce).split(".")
    claims = json.loads(base64.urlsafe_b64decode(body + "=="))
    return ".".join((head, b64(json.dumps({**claims, "iat": 1}).encode()), signature))


@pytest.mark.parametrize("make", [
    lambda p, n: "x", lambda p, n: "a.b.c", lambda p, n: "", lambda p, n: "a" * 3000,
    lambda p, n: p.proof(n) + ".x",
    lambda p, n: p.proof(n)[:-8],
    _tampered,
    lambda p, n: p.proof(n, header={"alg": "none"}),
    lambda p, n: p.proof(n, header={"alg": "HS256"}),
    lambda p, n: p.proof(n, header={"typ": "JWT"}),
    lambda p, n: p.proof(n, header={"jwk": None}),
    lambda p, n: p.proof(n, header={"jwk": {**p.jwk, "crv": "P-384"}}),
    lambda p, n: p.proof(n, header={"jwk": {**p.jwk, "d": "AA"}}),
    lambda p, n: p.proof(n, header={"jwk": {**p.jwk, "x": "AA"}}),
    lambda p, n: p.proof(n, header={"jwk": {**p.jwk, "x": b64(bytes(32))}}),
    lambda p, n: p.proof(n, header={"jwk": Phone().jwk}),
    lambda p, n: p.proof(n, path="/session"),
    lambda p, n: p.proof(n, htu="https://other.example" + REFRESH),
    lambda p, n: p.proof(n, htm="GET"),
    lambda p, n: p.proof(n, jti="short"),
    lambda p, n: p.proof(n, jti=7),
    lambda p, n: p.proof(n, iat="now"),
])
def test_a_proof_that_is_not_one_is_refused(phone, make):
    book = ProofBook(**BOOK)
    with pytest.raises(BadProof):
        book.check([make(phone, book.nonce(NOW))], "POST", REFRESH, NOW)


def test_two_proofs_in_one_request_are_refused(phone):
    book = ProofBook(**BOOK)
    good = phone.proof(book.nonce(NOW))
    with pytest.raises(BadProof, match="more than one"):
        book.check([good, good], "POST", REFRESH, NOW)


@pytest.mark.parametrize("nonce", [None, "", "x", 5, "1.2", "é.é"])
def test_an_unknown_nonce_is_answered_with_a_current_one(phone, nonce):
    book = ProofBook(**BOOK)
    with pytest.raises(NonceNeeded) as needed:
        book.check([phone.proof(nonce)], "POST", REFRESH, NOW)
    assert book.check([phone.proof(needed.value.nonce)], "POST", REFRESH, NOW) is not None


def test_a_nonce_is_current_for_its_time_only_and_in_one_process_only(phone):
    book = ProofBook(**BOOK)
    nonce = book.nonce(NOW)
    assert book.check([phone.proof(nonce)], "POST", REFRESH, NOW + timedelta(seconds=59))
    for other, now in ((book, NOW + timedelta(seconds=60)), (book, NOW - timedelta(seconds=1)),
                       (ProofBook(**BOOK), NOW)):
        with pytest.raises(NonceNeeded):
            other.check([phone.proof(nonce)], "POST", REFRESH, now)


def test_a_proof_is_taken_once_and_forgotten_with_its_nonce(phone):
    book = ProofBook(**BOOK)
    nonce = book.nonce(NOW)
    first = book.check([phone.proof(nonce)], "POST", REFRESH, NOW)
    second = book.check([phone.proof(nonce)], "POST", REFRESH, NOW)
    assert book.take(first, NOW) and book.take(second, NOW) and not book.take(first, NOW)
    later = NOW + timedelta(seconds=60)
    assert book.take(book.check([phone.proof(book.nonce(later))], "POST", REFRESH, later), later)
    assert len(book._taken) == 1


def test_a_clock_set_back_never_lets_a_taken_proof_in_again(phone):
    book = ProofBook(**BOOK)
    proof = phone.proof(book.nonce(NOW))
    assert book.take(book.check([proof], "POST", REFRESH, NOW), NOW)
    ahead = NOW + timedelta(hours=1)
    book.take(book.check([phone.proof(book.nonce(ahead))], "POST", REFRESH, ahead), ahead)
    with pytest.raises(NonceNeeded) as needed:
        book.check([proof], "POST", REFRESH, NOW)
    assert book.check([phone.proof(needed.value.nonce)], "POST", REFRESH, NOW)  # and it goes on


# ------------------------------------------------------------------ the sign-in


def test_a_sign_in_with_a_proof_is_bound_to_its_key(on, serve, phone, alerts):  # noqa: F811
    server = serve(on)
    answer = bound_sign_in(server, phone)
    assert answer["refresh_bound"] is True
    (device,) = listed(on)
    assert device.session.refresh_key == phone.stored
    assert devices.parse(devices.render((device,))) == (device,)
    assert "bound to its device" in alerts.shown[-1][1]


def test_a_bad_proof_leaves_the_grant_unspent(on, serve, phone):  # noqa: F811
    server = serve(on)
    body = {"grant": GRANTS["tokens"]["valid"], "name": NAME}
    resp, payload = post(server, "/session", body, "junk")
    assert resp.status == 400 and doc(payload)["error"] == "invalid_dpop_proof"
    assert not on.signin_used_path.exists() and not on.devices_path.exists()
    assert bound_sign_in(server, phone)["refresh_bound"] is True


def test_a_sign_in_takes_its_proof_once(on, serve, phone):  # noqa: F811
    server = serve(on)
    body = {"grant": GRANTS["tokens"]["valid"], "name": NAME}
    proof = phone.proof(nonce_of(server, phone, "/session", body), "/session")
    assert post(server, "/session", body, proof)[0].status == 200
    before = listed(on)
    other = {"grant": GRANTS["tokens"]["valid_mac_list_audience"], "name": "Mac"}
    resp, payload = post(server, "/session", other, proof)
    assert resp.status == 400 and doc(payload)["error"] == "invalid_dpop_proof"
    assert listed(on) == before
    bound_sign_in(server, phone, "Mac", "valid_mac_list_audience")  # the grant was not spent


@pytest.mark.parametrize("bad", [None, True, 1, "", "BAAA"])
def test_a_device_file_with_a_bad_refresh_key_is_refused_never_guessed(
        on, serve, phone, bad):  # noqa: F811
    bound_sign_in(serve(on), phone)
    raw = json.loads(on.devices_path.read_text("utf-8"))
    raw["devices"][0]["session"]["refresh_key"] = bad
    with pytest.raises(devices.DeviceFileError):
        devices.parse(json.dumps(raw))


def test_an_app_without_a_proof_keeps_rotation(on, serve):  # noqa: F811
    server = serve(on)
    first = doc(sign_in(server)[1])
    assert first["refresh_bound"] is False
    second = doc(refresh(server, first["refresh_token"])[1])
    assert second["refresh_token"] != first["refresh_token"]
    assert second["refresh_bound"] is False
    assert refresh(server, first["refresh_token"])[0].status == 401
    assert listed(on) == ()


def test_a_proof_at_a_refresh_never_binds_an_unbound_sign_in(on, serve, phone):  # noqa: F811
    server = serve(on)
    first = doc(sign_in(server)[1])
    resp, payload = bound_refresh(server, phone, first["refresh_token"])
    assert resp.status == 200 and doc(payload)["refresh_bound"] is False
    assert doc(payload)["refresh_token"] != first["refresh_token"]
    assert listed(on)[0].session.refresh_key is None


def test_while_off_the_proof_is_ignored_at_sign_in(on, serve, phone):  # noqa: F811
    server = serve(replace(on, bound_sessions=replace(on.bound_sessions, enabled=False)))
    body = {"grant": GRANTS["tokens"]["valid"], "name": NAME}
    resp, payload = post(server, "/session", body, phone.proof(None, "/session"))
    assert resp.status == 200 and doc(payload)["refresh_bound"] is False


# ------------------------------------------------------------------ the refresh


def test_a_lost_answer_costs_nothing_however_often(on, serve, phone, alerts):  # noqa: F811
    clock = Clock(NOW)
    server = serve(on, clock=clock)
    token = bound_sign_in(server, phone)["refresh_token"]
    lost = []
    for _ in range(3):  # each answer is dropped: the phone still holds the same token
        resp, payload = bound_refresh(server, phone, token)
        assert resp.status == 200, payload
        lost.append(doc(payload))
        clock.now += timedelta(seconds=30)
    resp, payload = bound_refresh(server, phone, token)
    answer = doc(payload)
    assert resp.status == 200 and answer["refresh_token"] == token
    assert remote(server, "GET", "/status", token=answer["access_token"])[0].status != 401
    for dead in lost:  # one access token at a time
        assert remote(server, "GET", "/status", token=dead["access_token"])[0].status == 401
    assert kinds(alerts) == ["device-session"]  # the sign-in's only


def test_a_restart_between_two_refreshes_costs_nothing(on, serve, phone):  # noqa: F811
    token = bound_sign_in(serve(on), phone)["refresh_token"]
    restarted = serve(replace(on, bound_sessions=replace(on.bound_sessions, enabled=False)))
    resp, payload = bound_refresh(restarted, phone, token)  # bound stays bound, switch off too
    assert resp.status == 200 and doc(payload)["refresh_bound"] is True


def test_a_captured_request_is_worth_nothing(on, serve, phone):  # noqa: F811
    server = serve(on)
    token = bound_sign_in(server, phone)["refresh_token"]
    body = {"refresh_token": token}
    proof = phone.proof(nonce_of(server, phone, REFRESH, body))
    resp, payload = post(server, REFRESH, body, proof)
    access = doc(payload)["access_token"]
    resp, payload = post(server, REFRESH, body, proof)
    assert resp.status == 400 and doc(payload)["error"] == "invalid_dpop_proof"
    assert remote(server, "GET", "/status", token=access)[0].status != 401
    assert bound_refresh(server, phone, token)[0].status == 200


@pytest.mark.parametrize("thief", [None, Phone()])
def test_a_copied_token_buys_nothing_and_ends_nothing_but_is_reported(
        on, serve, phone, alerts, thief):  # noqa: F811
    clock = Clock(NOW)
    server = serve(on, clock=clock)
    first = bound_sign_in(server, phone)
    remote(server, "POST", PUSH, token=first["access_token"], body=push_body())
    assert push_tokens(on) == {NAME: {"alert": APNS_TOKEN}}
    token = first["refresh_token"]
    before = listed(on)

    def stolen():
        resp, payload = refresh(server, token) if thief is None \
            else bound_refresh(server, thief, token)
        assert resp.status == 400 and doc(payload)["error"] == "invalid_dpop_proof"
        assert token not in payload.decode("utf-8")

    for _ in range(3):
        stolen()
    assert listed(on) == before and push_tokens(on) == {NAME: {"alert": APNS_TOKEN}}
    assert kinds(alerts) == ["device-session"] * 2  # the sign-in, and one for the three copies
    text = alerts.shown[-1][1]
    assert "without the key of the device" in text and token not in text
    assert bound_refresh(server, phone, token)[0].status == 200
    clock.now += timedelta(seconds=on.bound_sessions.alert_seconds)
    stolen()
    assert kinds(alerts) == ["device-session"] * 3


def test_an_invented_token_of_a_known_family_ends_nothing(on, serve, phone, alerts):  # noqa: F811
    server = serve(on)
    token = bound_sign_in(server, phone)["refresh_token"]
    assert refresh(server, token.split(".")[0] + ".x")[0].status == 401
    assert kinds(alerts) == ["device-session"]
    assert bound_refresh(server, phone, token)[0].status == 200


def test_signing_out_ends_a_bound_token(on, serve, phone):  # noqa: F811
    server = serve(on)
    answer = bound_sign_in(server, phone)
    bound_refresh(server, phone, answer["refresh_token"])  # its answer is lost
    access = doc(bound_refresh(server, phone, answer["refresh_token"])[1])["access_token"]
    assert remote(server, "DELETE", "/session", token=access)[0].status == 204
    assert bound_refresh(server, phone, answer["refresh_token"])[0].status == 401


def test_a_bound_token_runs_out_when_unused_and_with_its_sign_in(on, serve, phone):  # noqa: F811
    clock = Clock(NOW)
    server = serve(on, clock=clock)
    token = bound_sign_in(server, phone)["refresh_token"]
    life = on.session_lifetimes
    end = NOW + timedelta(seconds=life.session_seconds)
    step = timedelta(seconds=life.refresh_seconds - 1)
    while clock.now + step < end:
        clock.now += step
        resp, payload = bound_refresh(server, phone, token)
        assert resp.status == 200, payload
        assert doc(payload)["refresh_expires_in"] <= (end - clock.now).total_seconds()
    clock.now = end
    assert bound_refresh(server, phone, token)[0].status == 401
    assert listed(on) == ()


def test_an_unused_bound_token_runs_out(on, serve, phone):  # noqa: F811
    clock = Clock(NOW)
    server = serve(on, clock=clock)
    token = bound_sign_in(server, phone)["refresh_token"]
    clock.now += timedelta(seconds=on.session_lifetimes.refresh_seconds)
    assert bound_refresh(server, phone, token)[0].status == 401


def test_asking_for_nonces_counts_against_no_budget(on, serve, phone):  # noqa: F811
    server = serve(replace(on, pair_failures=1))
    token = bound_sign_in(server, phone)["refresh_token"]
    for _ in range(3):
        nonce_of(server, phone, REFRESH, {"refresh_token": token})
    assert bound_refresh(server, phone, token)[0].status == 200


def test_a_blocked_address_renews_a_bound_token_only_with_its_key(on, serve, phone, alerts):  # noqa: F811
    server = serve(replace(on, pair_failures=1))
    token = bound_sign_in(server, phone)["refresh_token"]
    assert refresh(server, "nodot")[0].status == 401
    assert refresh(server, "nodot")[0].status == 429
    assert doc(bound_refresh(server, phone, token)[1])["refresh_token"] == token
    assert refresh(server, "nodot")[0].status == 429  # the renewal freed no guess
    invented = token.split(".")[0] + ".x"
    assert refresh(server, invented)[0].status == 429  # a guess at a known family
    assert post(server, REFRESH, {"refresh_token": invented},
                phone.proof(None))[0].status == 429
    assert refresh(server, token)[0].status == 400
    assert "without the key of the device" in alerts.shown[-1][1]
    assert bound_refresh(server, phone, token)[0].status == 200


@pytest.mark.parametrize("change", [
    {"bound_session_nonce_seconds": 0}, {"bound_session_alert_seconds": 0},
    {"bound_session_origin": "http://api.tickr.bot"},
    {"bound_session_origin": "https://api.tickr.bot/"},
])
def test_a_wrong_setting_is_refused_at_start(tmp_path, change):
    cfg = config.load(ROOT / "config" / "bot.toml", root=tmp_path)
    with pytest.raises(ConfigError, match=next(iter(change))):
        settings_from_config(replace(cfg, api=replace(cfg.api, **change)))
    assert settings_from_config(cfg).bound_sessions.origin == ORIGIN
    assert dpop.TYPE == "dpop+jwt"
