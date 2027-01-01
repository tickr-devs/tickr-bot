"""Self-service recovery: the mailed start, the wait anyone can stop, and the new setup
(tickr.auth.selfrecovery)."""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.server import ThreadingHTTPServer

import pytest
from authenticator import OWNER
from test_accountsetup import _joined, _password, _totp
from test_factors import GOOD, _acknowledged, _code, _enrolled, _proof
from test_factors import factors as factors  # noqa: F401 - the fixture
from test_invite import EMAIL, _device, _invited
from test_mail import ADDRESS, OUTBOX_BOX, OWNER_EMAIL, Mailer
from test_site_routes import SITE, _call

from tickr.auth import config, flows, grant, mail, passkey, selfrecovery, server
from tickr.auth.store import RECOVERY_KINDS, Refusal

SAFARI = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Version/26.0 Safari/605.1.15"
FROM = {"browser": "Safari", "system": "macOS"}


@pytest.fixture
def on(cfg):
    return replace(cfg, email=replace(cfg.email, enabled=True),
                   self_recovery=replace(cfg.self_recovery, enabled=True),
                   grant=replace(cfg.grant, web_enabled=True))


@pytest.fixture
def ready(factors, on):  # noqa: F811
    """The owner with all three factors: (factors, mails, store, device, secret, now)."""
    f, store, device = factors
    f = replace(f, cfg=on)
    now = datetime.now(UTC)
    secret = _enrolled((f, store, device), on, device, now)
    return f, mail.Mails(on, store, OUTBOX_BOX), store, device, secret, now + timedelta(
        seconds=on.totp.step_seconds)


def _sent(mails, now):
    mailer = Mailer()
    while mails.send_one(mailer, now=now):
        pass
    return [message.text for _, message in mailer.sent]


def _token(text, path):
    return text.split(f"{SITE}/account/{path}#")[1].split()[0]


def _ask(f, mails, now, email=OWNER_EMAIL):
    selfrecovery.request(f, mails, email, "en", ADDRESS, now=now)


def _started(f, mails, now, email=OWNER_EMAIL):
    """(the start link's token, the cancel link's token) of a recovery started now."""
    _ask(f, mails, now, email)
    (text,) = _sent(mails, now)
    link = _token(text, "recover")
    selfrecovery.start(f, mails, link, FROM, now=now)
    (text,) = _sent(mails, now)
    return link, _token(text, "recover/cancel")


def _refused(run):
    with pytest.raises(Refusal) as refused:
        run()
    return refused.value.code


def _open_rows(store):
    marks = ", ".join("?" * len(RECOVERY_KINDS))
    return store.read().db.execute(f"SELECT COUNT(*) FROM pending WHERE kind IN ({marks})",
                                   RECOVERY_KINDS).fetchone()[0]


def _over(on, now):
    return now + timedelta(seconds=on.self_recovery.wait_seconds)


def test_after_the_wait_a_new_setup_replaces_every_old_factor(ready, on):
    f, mails, store, old, _, now = ready
    link, _ = _started(f, mails, now)
    before = store.read().account(OWNER)
    handle = store.read().user_handle(OWNER)
    opens = _over(on, now)
    assert selfrecovery.status(f, link, now=now) == {
        "state": "waiting", "email": OWNER_EMAIL, "opens_at": opens.isoformat(
            timespec="seconds"), "seconds_left": on.self_recovery.wait_seconds}
    assert _sent(mails, opens - timedelta(seconds=1)) == []
    assert store.read().account(OWNER) == before  # nothing changes during the wait
    (text,) = _sent(mails, opens)
    assert selfrecovery.status(f, link, now=opens)["state"] == "ready"
    assert "expires in 24 hours." in text and "24 hours ago" in text
    setup = _token(text, "recover/setup")
    started = selfrecovery.setup_start(f, setup, now=opens)
    assert started["email"] == OWNER_EMAIL and store.read().passkeys_of(OWNER) != []
    new = _device(started["options"])
    opened = selfrecovery.setup_finish(f, started["registration"], new.registration(
        started["options"]["challenge"]), now=opens)
    held = store.read().account(OWNER)
    assert opened["missing"] == ["password", "totp"] and held.setup_required and held.active
    assert held.security_version == before.security_version + 1
    assert store.read().undelivered()[-1].cause == "recovered"
    (key,) = store.read().passkeys_of(OWNER)
    assert key.credential_id == new.credential_id != old.credential_id
    assert key.user_handle == handle and _open_rows(store) == 0
    assert _refused(lambda: f.password_sign_in(OWNER_EMAIL, GOOD, now=opens)) \
        == flows.PASSWORD_REFUSED
    assert _password(f, opened, opens) == ["totp"]
    _totp(f, on, opened, opens)
    assert not store.read().account(OWNER).setup_required
    for used in (lambda: selfrecovery.setup_start(f, setup, now=opens),
                 lambda: selfrecovery.status(f, link, now=opens)):
        assert _refused(used) == selfrecovery.RECOVERY_REFUSED


def test_the_setup_link_is_refused_before_the_wait_is_over_and_after_its_day(ready, on):
    f, mails, store, _, _, now = ready
    _started(f, mails, now)
    opens = _over(on, now)
    (sealed, row_id, kind), = store.read().db.execute(
        "SELECT sealed, id, kind FROM mails WHERE state = 'queued'").fetchall()
    setup = json.loads(OUTBOX_BOX.open(sealed, row_id, f"{mail.SEAL_PURPOSE}:{kind}"))[
        "values"]["token"]
    late = opens + timedelta(seconds=on.self_recovery.setup_link_seconds)
    for at in (now, opens - timedelta(seconds=1), late):
        assert _refused(lambda at=at: selfrecovery.setup_start(f, setup, now=at)) \
            == selfrecovery.RECOVERY_REFUSED
    selfrecovery.setup_start(f, setup, now=opens)


@pytest.mark.parametrize("which", [0, 1])
def test_either_link_cancels_and_nothing_more_is_mailed(ready, on, which):
    f, mails, store, _, _, now = ready
    links = _started(f, mails, now)
    before = store.read().account(OWNER)
    selfrecovery.cancel(f, links[which], now=now)
    assert _open_rows(store) == 0 and _sent(mails, _over(on, now)) == []
    assert store.read().account(OWNER) == before
    for link in links:
        assert _refused(lambda link=link: selfrecovery.cancel(f, link, now=now)) \
            == selfrecovery.RECOVERY_REFUSED
    _ask(f, mails, now + timedelta(seconds=on.email.resend_seconds))  # may be asked again
    assert _open_rows(store) == 1


def _sign_in_with_a_passkey(f, store, on, device, secret, now):
    asked = passkey.challenge(store, on.passkey, now=now.timestamp())["challenge"]
    passkey.sign_in(store, on.passkey, device.assertion(asked), now=now)


def _sign_in_with_a_code(f, store, on, device, secret, now):
    pending = f.password_sign_in(OWNER_EMAIL, GOOD, now=now)
    f.totp_sign_in(pending, _code(secret, on, now), now=now)


def _confirm_a_change(f, store, on, device, secret, now):
    f.set_password(_proof(store, on, device), GOOD + " again", now=now)


@pytest.mark.parametrize("use", [_sign_in_with_a_passkey, _sign_in_with_a_code,
                                 _confirm_a_change])
def test_any_old_factor_ends_the_recovery(ready, on, use):
    f, mails, store, device, secret, now = ready
    link, _ = _started(f, mails, now)
    use(f, store, on, device, secret, now)
    assert _open_rows(store) == 0 and _sent(mails, _over(on, now)) == []
    assert _refused(lambda: selfrecovery.status(f, link, now=now)) \
        == selfrecovery.RECOVERY_REFUSED


def test_finishing_a_setup_ends_the_recovery_started_during_it(ready, on):
    f, mails, store, device, _, now = ready
    on = replace(on, invite=replace(on.invite, enabled=True))
    f = replace(f, cfg=on)
    account, _, opened = _joined((f, store, device), on, now)
    _password(f, opened, now)
    link, _ = _started(f, mails, now, EMAIL)
    assert selfrecovery.status(f, link, now=now)["state"] == "waiting"
    _totp(f, on, opened, now)
    assert _open_rows(store) == 0 and _sent(mails, _over(on, now)) == []
    lines = [tuple(line) for line in store.read().db.execute(
        "SELECT event, account_id, cause FROM journal")]
    assert ("recovery_ended", account, "the setup was finished") in lines


def test_a_password_without_its_code_ends_nothing(ready, on):
    f, mails, store, _, _, now = ready
    link, _ = _started(f, mails, now)
    pending = f.password_sign_in(OWNER_EMAIL, GOOD, now=now)
    assert _refused(lambda: f.totp_sign_in(pending, "abcdef", now=now)) == flows.CODE_REFUSED
    assert selfrecovery.status(f, link, now=now)["state"] == "waiting"


def test_one_recovery_at_a_time_and_the_same_link_only_shows_it(ready, on):
    f, mails, store, _, _, now = ready
    _ask(f, mails, now)
    later = now + timedelta(seconds=on.email.resend_seconds)
    _ask(f, mails, later)
    first, second = (_token(text, "recover") for text in _sent(mails, later))
    opened = selfrecovery.start(f, mails, first, FROM, now=later)
    assert selfrecovery.start(f, mails, first, FROM, now=later) == opened
    assert len(_sent(mails, later)) == 1  # the start is told once
    assert _refused(lambda: selfrecovery.start(f, mails, second, FROM, now=later)) \
        == selfrecovery.RECOVERY_REFUSED
    _ask(f, mails, later + timedelta(seconds=on.email.resend_seconds))
    assert _sent(mails, later + timedelta(seconds=on.email.resend_seconds)) == []


def test_only_an_account_with_a_factor_is_mailed(ready, on):
    f, mails, store, device, _, now = ready
    f = replace(f, cfg=replace(on, invite=replace(on.invite, enabled=True)))
    invited = _invited(f, store, on, device, now=now)
    for typed in (invited["email"], "nobody@example.invalid", 7):
        _ask(f, mails, now, email=typed)
    with store.ceremony() as work:
        work.disable_account(OWNER)
    _ask(f, mails, now)
    assert _sent(mails, now) == [] and _open_rows(store) == 0


def test_an_expired_start_link_starts_nothing(ready, on):
    f, mails, store, _, _, now = ready
    _ask(f, mails, now)
    link = _token(_sent(mails, now)[0], "recover")
    for wrong in (lambda: selfrecovery.cancel(f, link, now=now),
                  lambda: selfrecovery.status(f, link, now=now),
                  lambda: selfrecovery.start(f, mails, link, FROM, now=now + timedelta(
                      seconds=on.self_recovery.start_link_seconds))):
        assert _refused(wrong) == selfrecovery.RECOVERY_REFUSED


def test_a_refused_new_passkey_leaves_the_account_and_the_link_as_they_were(ready, on):
    f, mails, store, _, _, now = ready
    _started(f, mails, now)
    opens = _over(on, now)
    setup = _token(_sent(mails, opens)[0], "recover/setup")
    before = (store.read().account(OWNER), store.read().passkeys_of(OWNER))
    started = selfrecovery.setup_start(f, setup, now=opens)
    other = passkey.b64url(b"x" * on.passkey.challenge_bytes)
    assert _refused(lambda: selfrecovery.setup_finish(
        f, started["registration"], _device(started["options"]).registration(other),
        now=opens)) == passkey.REFUSED
    assert (store.read().account(OWNER), store.read().passkeys_of(OWNER)) == before
    assert _refused(lambda: selfrecovery.setup_finish(  # one attempt per registration
        f, started["registration"], {}, now=opens)) == passkey.REFUSED
    line = store.read().db.execute(
        "SELECT event, cause FROM journal ORDER BY rowid DESC LIMIT 1").fetchone()
    assert tuple(line) == ("recovery_refused", f"no open {selfrecovery.REGISTER}")
    selfrecovery.setup_start(f, setup, now=opens)


def test_passkeys_that_disagree_on_the_handle_do_not_stop_a_recovery(ready, on):
    f, mails, store, _, _, now = ready
    with store.ceremony() as work:
        work.db.execute("UPDATE accounts SET user_handle = NULL WHERE id = ?", (OWNER,))
    _started(f, mails, now)
    opens = _over(on, now)
    started = selfrecovery.setup_start(
        f, _token(_sent(mails, opens)[0], "recover/setup"), now=opens)
    selfrecovery.setup_finish(f, started["registration"], _device(started["options"])
                              .registration(started["options"]["challenge"]), now=opens)
    (key,) = store.read().passkeys_of(OWNER)
    assert key.user_handle == store.read().user_handle(OWNER)


def test_a_recovery_through_the_service_ends_in_a_sign_in(ready, on, rsa_key):
    f, mails, store, _, _, now = ready
    svc = server.Service.build(on, store, grant.signer(rsa_key, on.grant), f)
    svc.mails = mails
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.handler(svc))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]

    def post(path, body, origin=SITE):
        return _call(port, "POST", path, body, origin, {"User-Agent": SAFARI})

    try:
        ask = {"email": OWNER_EMAIL, "client": "tickr-web", "language": "en"}
        assert post("/recovery/link", ask) == (200, {
            "status": "received", "expires_in": on.self_recovery.start_link_seconds})
        assert post("/recovery/link", ask)[0] == 429
        assert post("/recovery/link", {**ask, "client": "tickr-ios"}, None)[0] == 400
        assert "account_recovery" in post("/methods", {})[1]["methods"]
        link = _token(_sent(mails, now)[0], "recover")
        status, opened = post("/recovery/start", {"recovery": link})
        assert status == 200 and opened["state"] == "waiting"
        assert json.loads(store.read().pending_of(OWNER, "recovery", now.timestamp()))[
            "from"] == FROM
        cancel = _token(_sent(mails, now)[0], "recover/cancel")
        assert post("/recovery/cancel", {"cancel": cancel}, None) == (  # an app sends no Origin
            200, {"status": "cancelled"})
        assert post("/recovery/status", {"recovery": link}) == (
            401, {"error": selfrecovery.RECOVERY_REFUSED})

        # A recovery whose wait is over, from the setup link on.
        past = now - timedelta(seconds=on.self_recovery.wait_seconds + 60)
        with store.ceremony() as work:
            work.db.execute("DELETE FROM mail_requests")
        _started(f, mails, past)
        setup = _token(_sent(mails, now)[0], "recover/setup")
        started = post("/recovery/setup/start", {"setup": setup})[1]
        device = _device(started["options"])
        status, held = post("/recovery/setup/finish", {
            "registration": started["registration"],
            "credential": device.registration(started["options"]["challenge"])})
        assert status == 200 and held["missing"] == ["password", "totp"]
        assert [row[1] for row in store.read().passkey_list(OWNER)] == [FROM["system"]]
        # [invite] is off: the setup routes answer for a recovered account all the same.
        assert post("/setup/password", {"setup": held["setup"], "password": GOOD}) == (
            200, {"missing": ["totp"]})
        asked = post("/passkey/challenge", {"client": "tickr-web"})[1]["challenge"]
        again = post("/passkey/sign-in", {"credential": device.assertion(asked)})[1]
        assert again["missing"] == ["totp"]  # came back half way with the new passkey
        _totp(f, on, again, datetime.now(UTC))
        _acknowledged(store)
        asked = post("/passkey/challenge", {"client": "tickr-web"})[1]["challenge"]
        assert post("/passkey/sign-in", {"credential": device.assertion(asked)})[1]["grant"]
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_self_recovery_needs_mail(cfg):
    raw = config.tomllib.loads(config.Path(config.__file__).parents[3].joinpath(
        "config", "auth.toml").read_text("utf-8"))
    raw["email"]["enabled"] = raw["reset"]["enabled"] = False
    with pytest.raises(config.ConfigError, match=r"\[self_recovery\] enabled: needs \[email\]"):
        config.parse(raw, cfg.root)
