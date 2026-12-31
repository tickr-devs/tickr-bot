"""Recovery codes: made behind a proof for that change, shown once, and a saved code plus the
password opens a recovery request and nothing more."""

from __future__ import annotations

import threading
from dataclasses import replace

import pytest
from authenticator import OWNER
from test_factors import GOOD, _proof
from test_factors import factors as factors  # noqa: F401 - the fixture

from tickr.auth import flows, passkey, recovery, recoverycodes
from tickr.auth.store import Refusal

CODE_KEYS = recoverycodes.CodeKeys({1: b"r" * 32}, 1)


@pytest.fixture
def codes(factors, cfg):  # noqa: F811
    f, store, device = factors
    f.set_password(_proof(store, cfg, device), GOOD)
    return recoverycodes.RecoveryCodes(cfg, f, CODE_KEYS), store, device


def _new(rc, cfg, store, device):
    return rc.new_set(_proof(store, cfg, device, passkey.PROOF_CODES))


def _requests(store):
    return store.read().db.execute("SELECT account_id FROM recovery_requests").fetchall()


def test_a_set_is_made_behind_its_own_proof_shown_once_and_stored_as_verifiers(codes, cfg):
    rc, store, device = codes
    for wrong in (passkey.PROOF_PASSWORD, passkey.PURPOSE):
        with pytest.raises(Refusal):
            rc.new_set(_proof(store, cfg, device, wrong))
    before = store.read().account(OWNER).security_version
    made = _new(rc, cfg, store, device)
    assert len(made) == cfg.recovery.codes_count == len(set(made))
    assert store.read().account(OWNER).security_version == before + 1
    rows = store.read().db.execute("SELECT * FROM recovery_codes").fetchall()
    for code in made:
        assert not any(code.encode() in (v if isinstance(v, bytes) else str(v).encode())
                       for row in rows for v in row)


def test_password_and_one_code_open_a_request_and_nothing_more(codes, cfg):
    rc, store, device = codes
    made = _new(rc, cfg, store, device)
    version = store.read().account(OWNER).security_version
    typed = "-".join(made[0][i:i + 4] for i in range(0, len(made[0]), 4)).upper()
    assert rc.open_request("owner@example.invalid", GOOD, typed) is None
    assert _requests(store) == [(OWNER,)]
    work = store.read()
    assert work.account(OWNER).security_version == version  # no factor or session changed
    assert len(work.passkeys_of(OWNER)) == 1
    with pytest.raises(Refusal):  # spent
        rc.open_request("owner@example.invalid", GOOD, made[0])
    rc.open_request("owner@example.invalid", GOOD, made[1])
    assert len(_requests(store)) == 2


@pytest.mark.parametrize("email, password, pick", [
    ("owner@example.invalid", "wrong password entirely", 0),
    ("nobody@example.invalid", GOOD, 0),
    ("owner@example.invalid", GOOD, None),
])
def test_every_failure_is_the_same_refusal(codes, cfg, email, password, pick):
    rc, store, device = codes
    made = _new(rc, cfg, store, device)
    with pytest.raises(Refusal) as refused:
        rc.open_request(email, password, made[pick] if pick is not None else "a" * 26)
    assert refused.value.code == flows.PASSWORD_REFUSED
    assert _requests(store) == []


def test_a_new_set_or_a_recovery_voids_the_old_codes(codes, cfg):
    rc, store, device = codes
    first = _new(rc, cfg, store, device)
    second = _new(rc, cfg, store, device)
    with pytest.raises(Refusal):
        rc.open_request("owner@example.invalid", GOOD, first[0])
    on = replace(cfg, recovery=replace(cfg.recovery, enabled=True))
    recovery.approve(on, store, OWNER)
    # The second set's codes are void with the rest.
    assert store.read().db.execute("SELECT COUNT(*) FROM recovery_codes WHERE state = 'open'"
                                   ).fetchone()[0] == 0
    with pytest.raises(Refusal):
        rc.open_request("owner@example.invalid", GOOD, second[0])


def test_a_code_is_bound_to_its_account(codes, cfg):
    rc, store, device = codes
    made = _new(rc, cfg, store, device)
    other = recoverycodes.verifier(CODE_KEYS.keys[1], "2", made[0])
    assert other != recoverycodes.verifier(CODE_KEYS.keys[1], OWNER, made[0])


def test_two_simultaneous_requests_spend_one_code_once(codes, cfg):
    rc, store, device = codes
    code = _new(rc, cfg, store, device)[0]
    results, start = [], threading.Barrier(2)

    def ask():
        start.wait()
        try:
            rc.open_request("owner@example.invalid", GOOD, code)
            results.append("ok")
        except Refusal:
            results.append("refused")
    threads = [threading.Thread(target=ask) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == ["ok", "refused"] and len(_requests(store)) == 1


def test_an_older_key_still_checks_its_codes(codes, cfg):
    rc, store, device = codes
    made = _new(rc, cfg, store, device)
    rotated = replace(rc, keys=recoverycodes.CodeKeys({1: CODE_KEYS.keys[1], 2: b"s" * 32}, 2))
    rotated.open_request("owner@example.invalid", GOOD, made[0])
    assert len(_requests(store)) == 1


def test_the_codes_key_is_its_own_and_codes_carry_128_bits(cfg):
    from tickr.auth import config

    raw = config.tomllib.loads(config.Path(config.__file__).parents[3].joinpath(
        "config", "auth.toml").read_text("utf-8"))
    for key, value, match in (("codes_key_variable", raw["secrets"]["data_key_variable"],
                               "same variable as"), ("code_bytes", 15, "at least")):
        changed = {**raw, "recovery": {**raw["recovery"], key: value}}
        with pytest.raises(config.ConfigError, match=match):
            config.parse(changed, cfg.root)


def test_wrong_codes_from_many_addresses_spend_the_accounts_budget(codes, cfg, rsa_key):
    import http.client
    import json
    from http.server import ThreadingHTTPServer

    from test_factors import _acknowledged

    from tickr.auth import grant, server

    rc, store, device = codes
    _new(rc, cfg, store, device)
    _acknowledged(store)
    on = replace(cfg, recovery=replace(cfg.recovery, enabled=True))
    svc = server.Service.build(on, store, grant.signer(rsa_key, on.grant),
                               replace(rc.factors, cfg=on))
    svc.codes = replace(rc, cfg=on, factors=svc.factors)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.handler(svc))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def post(forwarded):
        conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
        body = {"email": "owner@example.invalid", "password": GOOD, "code": "a" * 26}
        conn.request("POST", "/auth/v1/recovery/request", json.dumps(body).encode(),
                     {"Host": "api.tickr.bot", "Content-Type": "application/json",
                      "X-Forwarded-For": forwarded})
        response = conn.getresponse()
        return response.status, json.loads(response.read())

    try:
        for n in range(cfg.limits.failures_per_account):
            assert post(f"198.51.100.{n}") == (401, {"error": flows.PASSWORD_REFUSED})
        assert post("198.51.100.250") == (429, {"error": "rate_limited"})
    finally:
        httpd.shutdown()
        httpd.server_close()
