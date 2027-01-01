"""A forgotten password: the emailed link, the authenticator code, the new password and the
sign-in it earns (tickr.auth.reset)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from authenticator import OWNER
from test_factors import GOOD, _acknowledged, _code, _enrolled
from test_factors import factors as factors  # noqa: F401 - the fixture
from test_mail import ADDRESS, OUTBOX_BOX, OWNER_EMAIL, Mailer
from test_site_routes import SITE, _call

from tickr.auth import config, flows, grant, mail, passkey, reset, server
from tickr.auth.store import RESET_LINK, Account, Refusal

NEW = "a wholly different pass phrase"


@pytest.fixture
def on(cfg):
    return replace(cfg, email=replace(cfg.email, enabled=True),
                   reset=replace(cfg.reset, enabled=True),
                   grant=replace(cfg.grant, web_enabled=True))


@pytest.fixture
def ready(factors, on):  # noqa: F811
    """The owner with a password and TOTP one step ago: (factors, mails, store, secret, now)."""
    f, store, device = factors
    f = replace(f, cfg=on)
    now = datetime.now(UTC)
    secret = _enrolled((f, store, device), on, device, now)
    return f, mail.Mails(on, store, OUTBOX_BOX), store, secret, now + timedelta(
        seconds=on.totp.step_seconds)


def _ask(f, mails, now, email=OWNER_EMAIL, address=ADDRESS, language="en"):
    reset.request(f, mails, email, "tickr-web", language, address, now=now)


def _sent(mails, now):
    mailer = Mailer()
    while mails.send_one(mailer, now=now):
        pass
    return mailer.sent


def _link(mails, now):
    (_, message), = _sent(mails, now)
    return message.text.split("/account/reset#")[1].split()[0]


def _refused(run):
    with pytest.raises(Refusal) as refused:
        run()
    return refused.value.code


def test_link_code_and_new_password_replace_the_old_one(ready, on):
    f, mails, store, secret, now = ready
    _ask(f, mails, now, email=f" {OWNER_EMAIL.upper()} ")
    link = _link(mails, now)
    passed = reset.code(f, link, _code(secret, on, now), now=now)
    assert passed["email"] == OWNER_EMAIL and passed["expires_in"] == on.reset.password_seconds
    before = store.read().account(OWNER).security_version
    keys = store.read().passkeys_of(OWNER)
    done = reset.finish(f, mails, passed["reset"], NEW, now=now)
    account = store.read().account(OWNER)
    assert account.security_version == before + 1  # every other sign-in ends
    assert store.read().passkeys_of(OWNER) == keys and store.read().totp(OWNER) is not None
    assert store.read().undelivered()[-1].cause == "password_reset"
    signed = reset.signed(f, done["sign_in"], now=now)
    assert (signed.account, signed.client) == (account, "tickr-web")
    later = now + timedelta(seconds=on.totp.step_seconds)
    assert _refused(lambda: f.password_sign_in(OWNER_EMAIL, GOOD, now=later)) \
        == flows.PASSWORD_REFUSED
    assert f.password_sign_in(OWNER_EMAIL, NEW, now=later)
    (_, notice), = _sent(mails, now)
    assert notice.subject == "Your tickr.bot password was changed"


def test_each_step_works_once(ready, on):
    f, mails, _, secret, now = ready
    _ask(f, mails, now)
    link = _link(mails, now)
    passed = reset.code(f, link, _code(secret, on, now), now=now)
    later = now + timedelta(seconds=on.totp.step_seconds)
    assert _refused(lambda: reset.code(f, link, _code(secret, on, later), now=later)) \
        == reset.RESET_REFUSED
    reset.finish(f, mails, passed["reset"], NEW, now=now)
    assert _refused(lambda: reset.finish(f, mails, passed["reset"], NEW, now=now)) \
        == reset.RESET_REFUSED


def test_a_code_used_for_a_reset_never_signs_in_and_the_other_way_round(ready, on):
    f, mails, _, secret, now = ready
    _ask(f, mails, now)
    pending = f.password_sign_in(OWNER_EMAIL, GOOD, now=now, client="tickr-ios")
    f.totp_sign_in(pending, _code(secret, on, now), now=now)
    assert _refused(lambda: reset.code(f, _link(mails, now), _code(secret, on, now), now=now)) \
        == flows.CODE_REFUSED
    later = now + timedelta(seconds=on.email.resend_seconds)
    _ask(f, mails, later)
    code = _code(secret, on, later)
    reset.code(f, _link(mails, later), code, now=later)
    pending = f.password_sign_in(OWNER_EMAIL, GOOD, now=later, client="tickr-ios")
    assert _refused(lambda: f.totp_sign_in(pending, code, now=later)) == flows.CODE_REFUSED


def test_wrong_codes_end_the_link_on_the_last_one(ready, on):
    f, mails, _, secret, now = ready
    _ask(f, mails, now)
    link = _link(mails, now)
    right = _code(secret, on, now)
    wrong = "000000" if right != "000000" else "111111"
    codes = [_refused(lambda: reset.code(f, link, wrong, now=now))
             for _ in range(on.reset.max_wrong_codes)]
    assert codes == [flows.CODE_REFUSED] * (on.reset.max_wrong_codes - 1) + [reset.RESET_REFUSED]
    assert _refused(lambda: reset.code(f, link, right, now=now)) == reset.RESET_REFUSED


def test_every_address_is_answered_alike_and_only_a_full_account_is_mailed(ready, on):
    f, mails, store, _, now = ready
    with store.ceremony() as work:
        work.add_account(Account("admin-1", "admin@example.invalid", "admin", True), now)
    for typed in ("nobody@example.invalid", "admin@example.invalid", 7):
        assert _ask(f, mails, now, email=typed) is None
    with store.ceremony() as work:
        work.disable_account(OWNER)
    assert _ask(f, mails, now) is None
    assert _sent(mails, now) == []
    assert store.read().db.execute("SELECT COUNT(*) FROM pending").fetchone()[0] == 0


def test_asking_again_waits_and_leaves_the_earlier_link_usable(ready, on):
    f, mails, _, secret, now = ready
    _ask(f, mails, now)
    first = _link(mails, now)
    assert _refused(lambda: _ask(f, mails, now)) == passkey.LIMITED
    later = now + timedelta(seconds=on.email.resend_seconds)
    _ask(f, mails, later)
    passed = reset.code(f, first, _code(secret, on, later), now=later)
    second = _link(mails, later)
    reset.finish(f, mails, passed["reset"], NEW, now=later)
    after = later + timedelta(seconds=on.totp.step_seconds)
    assert _refused(lambda: reset.code(f, second, _code(secret, on, after), now=after)) \
        == reset.RESET_REFUSED  # the finished reset ended it


def test_links_never_take_the_place_of_the_accounts_own_sign_in(ready, on):
    f, mails, _, _, now = ready
    for n in range(on.pending.max_per_account):
        _ask(f, mails, now + timedelta(seconds=on.email.resend_seconds) * n)
    assert f.password_sign_in(OWNER_EMAIL, GOOD, now=now)


def test_the_accounts_budget_sends_nothing_more_and_answers_as_usual(ready, on):
    f, mails, store, _, now = ready
    few = replace(mails, cfg=replace(on, email=replace(on.email, requests_per_account=1)))
    _ask(f, few, now)
    _ask(f, few, now + timedelta(seconds=on.email.resend_seconds))
    assert len(_sent(mails, now + timedelta(seconds=on.email.resend_seconds))) == 1


def test_a_link_and_a_step_expire_and_end_with_a_security_change(ready, on):
    f, mails, store, secret, now = ready
    _ask(f, mails, now)
    link = _link(mails, now)
    late = now + timedelta(seconds=on.reset.link_seconds)
    assert _refused(lambda: reset.code(f, link, _code(secret, on, late), now=late)) \
        == reset.RESET_REFUSED
    passed = reset.code(f, link, _code(secret, on, now), now=now)
    late = now + timedelta(seconds=on.reset.password_seconds)
    assert _refused(lambda: reset.finish(f, mails, passed["reset"], NEW, now=late)) \
        == reset.RESET_REFUSED
    with store.ceremony() as work:
        work.advance(OWNER, "sign_out_everywhere", now)
    assert _refused(lambda: reset.finish(f, mails, passed["reset"], NEW, now=now)) \
        == reset.RESET_REFUSED


def test_a_poor_password_leaves_the_step_open(ready, on):
    f, mails, store, secret, now = ready
    _ask(f, mails, now)
    passed = reset.code(f, _link(mails, now), _code(secret, on, now), now=now)
    assert _refused(lambda: reset.finish(f, mails, passed["reset"], "short", now=now)) \
        == "password_length"
    reset.finish(f, mails, passed["reset"], NEW, now=now)


def test_a_mailed_spanish_request_gets_spanish_mail(ready, on):
    f, mails, _, secret, now = ready
    _ask(f, mails, now, language="es")
    (_, message), = _sent(mails, now)
    assert message.subject == "Restablece tu contraseña de tickr.bot"


@pytest.fixture
def limits(on):
    return on.limits


@pytest.fixture
def served(ready, on, rsa_key, limits):
    import threading
    from http.server import ThreadingHTTPServer

    on = replace(on, limits=limits)
    f, mails, store, secret, _ = ready
    _acknowledged(store)
    svc = server.Service.build(on, store, grant.signer(rsa_key, on.grant), f)
    svc.mails = mails
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.handler(svc))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd.server_address[1], svc
    httpd.shutdown()
    httpd.server_close()


ASK = {"email": OWNER_EMAIL, "client": "tickr-web", "language": "en"}


def test_the_sign_in_waits_for_the_revoke_and_is_spent_once(served, ready, on):
    port, svc = served
    f, mails, store, secret, now = ready
    status, answer = _call(port, "POST", "/password/reset/request", ASK, SITE)
    assert (status, answer) == (200, {"status": "received", "expires_in": on.reset.link_seconds})
    status, answer = _call(port, "POST", "/password/reset/code",
                           {"reset": _link(mails, now), "code": _code(secret, on, now)}, SITE)
    assert status == 200
    status, answer = _call(port, "POST", "/password/reset/finish",
                           {"reset": answer["reset"], "password": NEW}, SITE)
    assert status == 200 and answer["expires_in"] == on.pending.seconds
    asked = {"sign_in": answer["sign_in"]}
    assert _call(port, "POST", "/password/reset/sign-in", asked, SITE) \
        == (503, {"error": "revocation_pending"})
    _acknowledged(store)
    status, answer = _call(port, "POST", "/password/reset/sign-in", asked, SITE)
    assert status == 200 and answer["email"] == OWNER_EMAIL and answer["grant"]
    assert _call(port, "POST", "/password/reset/sign-in", asked, SITE) \
        == (401, {"error": reset.RESET_REFUSED})
    lines = [tuple(line) for line in store.read().db.execute(
        "SELECT event, account_id, cause FROM journal")]
    assert lines.count(("reset_signed_in", OWNER, "ok")) == 1


def test_two_uses_of_one_sign_in_token_at_once_sign_one_grant(served, ready, monkeypatch):
    port, _ = served
    f, mails, store, secret, now = ready
    _ask(f, mails, now)
    passed = reset.code(f, _link(mails, now), _code(secret, f.cfg, now), now=now)
    token = reset.finish(f, mails, passed["reset"], NEW, now=now)["sign_in"]
    _acknowledged(store)
    signed = reset.signed(f, token, now=now)  # the second request read it before the first spent it
    assert _call(port, "POST", "/password/reset/sign-in", {"sign_in": token}, SITE)[0] == 200
    monkeypatch.setattr(reset, "signed", lambda *_: signed)
    assert _call(port, "POST", "/password/reset/sign-in", {"sign_in": token}, SITE) \
        == (401, {"error": reset.RESET_REFUSED})
    assert ("grant_refused", "sign-in token already spent") in [tuple(line) for line in
        store.read().db.execute("SELECT event, cause FROM journal")]


class TestTheAccountsCodeBudget:
    @pytest.fixture
    def limits(self, on):
        """One link's wrong codes are the account's whole budget; the address has room."""
        return replace(on.limits, failures_per_account=on.reset.max_wrong_codes,
                       failures_per_address=on.reset.max_wrong_codes * 3)

    def test_every_wrong_reset_code_is_charged_to_it(self, served, ready, on):
        port, _ = served
        f, mails, _, secret, now = ready
        _ask(f, mails, now)
        first = _link(mails, now)
        later = now + timedelta(seconds=on.email.resend_seconds)
        _ask(f, mails, later)
        second = _link(mails, later)
        right = _code(secret, on, now)
        wrong = "000000" if right != "000000" else "111111"
        pending = f.password_sign_in(OWNER_EMAIL, GOOD, now=now, client="tickr-web")
        answers = [_call(port, "POST", "/password/reset/code", {"reset": first, "code": wrong},
                         SITE)[1]["error"] for _ in range(on.reset.max_wrong_codes)]
        assert answers[-1] == reset.RESET_REFUSED
        limited = (429, {"error": passkey.LIMITED})
        assert _call(port, "POST", "/password/reset/code", {"reset": second, "code": right},
                     SITE) == limited
        assert _call(port, "POST", "/totp/sign-in", {"pending": pending, "code": right},
                     SITE) == limited


def test_only_the_site_asks_and_a_repeat_says_how_long_to_wait(served, on):
    port, svc = served
    assert _call(port, "POST", "/password/reset/request", {**ASK, "client": "tickr-ios"})[0] == 400
    for bad in ({**ASK, "language": "de"}, {**ASK, "language": []}, {"email": OWNER_EMAIL}):
        assert _call(port, "POST", "/password/reset/request", bad, SITE)[0] == 400
    for typed in (OWNER_EMAIL, "nobody@example.invalid"):
        assert _call(port, "POST", "/password/reset/request", {**ASK, "email": typed}, SITE)[0] \
            == 200
        assert _call(port, "POST", "/password/reset/request", {**ASK, "email": typed}, SITE) \
            == (429, {"error": passkey.LIMITED})
    assert "password_reset" in _call(port, "POST", "/methods", {})[1]["methods"]
    svc.mails = None  # mail off
    assert _call(port, "POST", "/password/reset/request", ASK, SITE)[0] == 404
    assert "password_reset" not in _call(port, "POST", "/methods", {})[1]["methods"]


def test_the_shipped_config_keeps_reset_off_and_needs_mail(cfg):
    assert cfg.reset.enabled is False
    raw = config.tomllib.loads(config.Path(config.__file__).parents[3].joinpath(
        "config", "auth.toml").read_text("utf-8"))
    raw["reset"]["enabled"] = True
    with pytest.raises(config.ConfigError, match=r"\[reset\] enabled: needs \[email\]"):
        config.parse(raw, cfg.root)


@pytest.mark.parametrize(("section", "key"), [
    ("email", "notice_seconds"), ("reset", "link_seconds"),
    ("self_recovery", "start_link_seconds"), ("self_recovery", "wait_seconds"),
    ("self_recovery", "setup_link_seconds")])
def test_a_lifetime_no_mail_can_state_is_refused_at_load(cfg, section, key):
    raw = config.tomllib.loads(config.Path(config.__file__).parents[3].joinpath(
        "config", "auth.toml").read_text("utf-8"))
    raw[section][key] = 59
    with pytest.raises(config.ConfigError, match=rf"\[{section}\] {key}: at least 60"):
        config.parse(raw, cfg.root)
    raw[section][key] = 60
    assert config.parse(raw, cfg.root)


def test_a_link_is_one_kind_of_ceremony_only(ready, on):
    f, mails, store, secret, now = ready
    _ask(f, mails, now)
    link = _link(mails, now)
    assert _refused(lambda: f.totp_sign_in(link, _code(secret, on, now), now=now)) \
        == flows.CODE_REFUSED
    assert _refused(lambda: reset.finish(f, mails, link, NEW, now=now)) == reset.RESET_REFUSED
    assert _refused(lambda: reset.signed(f, link, now=now)) == reset.RESET_REFUSED
    assert store.read().db.execute("SELECT kind FROM pending").fetchall() == [(RESET_LINK,)]
