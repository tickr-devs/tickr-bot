"""The emailed code: a first step finished only by TOTP, its outbox and its budgets."""

from __future__ import annotations

import base64
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from authenticator import OWNER
from test_factors import _code, _enrolled
from test_factors import factors as factors  # noqa: F401 - the fixture

from tickr.auth import config, emailcode, flows, passkey, secretbox
from tickr.auth.emailcode import MailBroken, MailRefused, MailUncertain
from tickr.auth.store import Account, Refusal

ADDRESS = "203.0.113.7"
OWNER_EMAIL = "owner@example.invalid"


def _keyring(fill: bytes) -> str:
    return "1:" + base64.b64encode(fill * secretbox.KEY_BYTES).decode()


_VERIFIERS, _NEWEST = secretbox.parse_keys(_keyring(b"v"), "VERIFIER")
KEYS = emailcode.Keys(_VERIFIERS, _NEWEST, secretbox.parse(_keyring(b"o"), "OUTBOX"))


class Mailer:
    def __init__(self, fail=()):
        self.sent: list[tuple[str, str, str]] = []
        self.fail = list(fail)  # exceptions raised by the next sends, in order
        self.expiries: list[float] = []  # the expiry passed with every attempt

    def send(self, recipient, code, expires_at, ceremony):
        self.expiries.append(expires_at)
        if self.fail:
            raise self.fail.pop(0)
        self.sent.append((recipient, code, ceremony))


@pytest.fixture
def mail(factors, cfg):  # noqa: F811
    f, store, device = factors
    on = replace(cfg, email=replace(cfg.email, enabled=True))
    f = replace(f, cfg=on)
    now = datetime.now(UTC)
    secret = _enrolled((f, store, device), on, device, now)
    return (emailcode.EmailCodes(on, f, KEYS), emailcode.Outbox(on, f, KEYS), f, store, secret,
            on, now + timedelta(seconds=on.totp.step_seconds))


def _rows(store, table, where="1"):
    return store.read().db.execute(f"SELECT * FROM {table} WHERE {where}").fetchall()


def test_a_mailed_code_then_totp_signs_in_once(mail):
    codes, outbox, f, store, secret, cfg, now = mail
    ceremony = codes.request(OWNER_EMAIL.upper(), "tickr-ios", ADDRESS, now=now)
    mailer = Mailer()
    assert outbox.send_one(mailer, now=now) and not outbox.send_one(mailer, now=now)
    (recipient, code, _), = mailer.sent
    assert recipient == OWNER_EMAIL and len(code) == cfg.email.code_digits
    assert _rows(store, "mail_outbox", "sealed IS NOT NULL") == []  # erased once sent
    pending = codes.sign_in(ceremony, code, now=now)
    signed = f.totp_sign_in(pending, _code(secret, cfg, now), now=now)
    assert (signed.account.id, signed.client) == (OWNER, "tickr-ios")
    with pytest.raises(Refusal) as refused:  # spent
        codes.sign_in(ceremony, code, now=now)
    assert refused.value.code == flows.CODE_REFUSED


def test_the_code_alone_never_signs_in(mail):
    codes, outbox, f, _, _, _, now = mail
    ceremony = codes.request(OWNER_EMAIL, "tickr-ios", ADDRESS, now=now)
    mailer = Mailer()
    outbox.send_one(mailer, now=now)
    pending = codes.sign_in(ceremony, mailer.sent[0][1], now=now)
    with pytest.raises(Refusal):  # the second step needs the TOTP code, not the mailed one
        f.totp_sign_in(pending, mailer.sent[0][1], now=now)


def test_every_address_gets_the_same_answer_and_only_an_account_with_totp_gets_mail(mail):
    codes, outbox, _, store, _, _, now = mail
    with store.ceremony() as work:
        work.add_account(Account("admin-1", "admin@example.invalid", "admin", True), now)
    answers = [codes.request(typed, "tickr-ios", ADDRESS, now=now)
               for typed in ("nobody@example.invalid", "admin@example.invalid", "", 7)]
    assert {len(a) for a in answers} == {len(passkey.b64url(bytes(emailcode.CEREMONY_BYTES)))}
    assert not outbox.send_one(Mailer(), now=now)  # no TOTP on the admin, no account elsewhere
    for answer in answers:
        with pytest.raises(Refusal) as refused:
            codes.sign_in(answer, "000000", now=now)
        assert refused.value.code == flows.CODE_REFUSED


def test_wrong_codes_void_the_code_on_their_own_budget(mail):
    codes, outbox, _, _, _, cfg, now = mail
    ceremony = codes.request(OWNER_EMAIL, "tickr-ios", ADDRESS, now=now)
    mailer = Mailer()
    outbox.send_one(mailer, now=now)
    right = mailer.sent[0][1]
    wrong = str((int(right) + 1) % emailcode.DECIMAL ** cfg.email.code_digits).zfill(len(right))
    for guess in [wrong, right + "0", "abcdef", None][:cfg.email.max_wrong_codes - 1] + [wrong]:
        with pytest.raises(Refusal):
            codes.sign_in(ceremony, guess, now=now)
    with pytest.raises(Refusal):
        codes.sign_in(ceremony, right, now=now)


def test_a_newer_request_or_a_security_change_supersedes_mail_in_flight(mail):
    codes, outbox, _, store, _, _, now = mail
    first = codes.request(OWNER_EMAIL, "tickr-ios", ADDRESS, now=now)
    mailer = Mailer()
    outbox.send_one(mailer, now=now)  # the first mail is on its way
    second = codes.request(OWNER_EMAIL, "tickr-ios", ADDRESS, now=now)
    with pytest.raises(Refusal):  # it arrives late: its code no longer works
        codes.sign_in(first, mailer.sent[0][1], now=now)
    with store.ceremony() as work:
        work.advance(OWNER, "password_set", now)
    assert outbox.send_one(mailer, now=now) is False  # the unsent second mail was erased
    assert len(mailer.sent) == 1
    with pytest.raises(Refusal):
        codes.sign_in(second, "000000", now=now)
    assert _rows(store, "mail_outbox", "sealed IS NOT NULL") == []


def test_an_expired_code_is_refused_and_its_mail_erased(mail):
    codes, outbox, _, store, _, cfg, now = mail
    ceremony = codes.request(OWNER_EMAIL, "tickr-ios", ADDRESS, now=now)
    late = now + timedelta(seconds=cfg.email.code_seconds)
    assert outbox.send_one(Mailer(), now=late) is False
    assert _rows(store, "mail_outbox", "sealed IS NOT NULL") == []
    with pytest.raises(Refusal):
        codes.sign_in(ceremony, "000000", now=late)


def test_an_unanswered_send_is_retried_with_the_same_code_and_then_given_up(mail):
    codes, outbox, _, store, _, cfg, now = mail
    ceremony = codes.request(OWNER_EMAIL, "tickr-ios", ADDRESS, now=now)
    mailer = Mailer(fail=[MailUncertain()])
    assert outbox.send_one(mailer, now=now)
    assert outbox.send_one(mailer, now=now) is False  # still claimed
    later = now + timedelta(seconds=cfg.email.claim_seconds)
    assert outbox.send_one(mailer, now=later)
    (_, code, _), = mailer.sent
    first, again = mailer.expiries  # the same absolute expiry on the retry
    assert first == again == (now + timedelta(seconds=cfg.email.code_seconds)).timestamp()
    assert codes.sign_in(ceremony, code, now=later)

    codes.request(OWNER_EMAIL, "tickr-mac", ADDRESS, now=later)
    stubborn = Mailer(fail=[MailUncertain()] * cfg.email.max_sends)
    at = later
    for _ in range(cfg.email.max_sends):
        assert outbox.send_one(stubborn, now=at)
        at += timedelta(seconds=cfg.email.claim_seconds)
    assert outbox.send_one(stubborn, now=at)  # attempts spent: dropped, never a new code
    assert stubborn.sent == [] and _rows(store, "mail_outbox", "state = 'queued'") == []


def test_a_refused_send_drops_the_mail(mail):
    codes, outbox, _, store, _, _, now = mail
    codes.request(OWNER_EMAIL, "tickr-ios", ADDRESS, now=now)
    assert outbox.send_one(Mailer(fail=[MailRefused()]), now=now)
    assert _rows(store, "mail_outbox", "state = 'dropped' AND sealed IS NULL") != []


def test_two_simultaneous_redemptions_give_one_pending_sign_in(mail):
    codes, outbox, _, _, _, _, now = mail
    ceremony = codes.request(OWNER_EMAIL, "tickr-ios", ADDRESS, now=now)
    mailer = Mailer()
    outbox.send_one(mailer, now=now)
    code, results, start = mailer.sent[0][1], [], threading.Barrier(2)

    def redeem():
        start.wait()
        try:
            results.append(codes.sign_in(ceremony, code, now=now))
        except Refusal as refusal:
            results.append(refusal.code)
    threads = [threading.Thread(target=redeem) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(r == flows.CODE_REFUSED for r in results) == [False, True]


def test_request_budgets_are_counted_when_asked(mail):
    codes, outbox, _, _, _, cfg, now = mail
    # A typed address may ask more often than its account may be mailed, to reach both limits.
    rules = replace(cfg.email, requests_per_recipient=cfg.email.requests_per_account + 1)
    codes = replace(codes, cfg=replace(cfg, email=rules))
    for _ in range(rules.requests_per_account):
        codes.request(OWNER_EMAIL, "tickr-ios", f"198.51.100.{_}", now=now)
    # The account's budget is spent: the answer is the usual one and nothing more is mailed.
    codes.request(OWNER_EMAIL.title(), "tickr-ios", "198.51.100.99", now=now)
    sent = Mailer()
    while outbox.send_one(sent, now=now):
        pass
    assert len(sent.sent) == 1  # each request superseded the one before it
    with pytest.raises(Refusal) as refused:  # the typed address's budget refuses, known or not
        codes.request(OWNER_EMAIL, "tickr-ios", "198.51.100.100", now=now)
    assert refused.value.code == passkey.LIMITED
    for n in range(rules.requests_per_address):
        codes.request(f"x{n}@example.invalid", "tickr-ios", ADDRESS, now=now)
    with pytest.raises(Refusal) as refused:
        codes.request("y@example.invalid", "tickr-ios", ADDRESS, now=now)
    assert refused.value.code == passkey.LIMITED
    later = now + timedelta(seconds=rules.request_window_seconds)
    codes.request("y@example.invalid", "tickr-ios", ADDRESS, now=later)  # the window moved


def test_a_full_outbox_refuses_every_address_alike(mail):
    codes, _, _, _, _, cfg, now = mail
    full = replace(codes, cfg=replace(cfg, email=replace(cfg.email, max_queued_mail=1)))
    full.request(OWNER_EMAIL, "tickr-ios", ADDRESS, now=now)
    for typed in (OWNER_EMAIL, "nobody@example.invalid"):
        with pytest.raises(Refusal) as refused:
            full.request(typed, "tickr-ios", "198.51.100.1", now=now)
        assert refused.value.code == passkey.BUSY


def test_the_store_holds_no_code_and_mail_opens_only_in_its_row(mail):
    codes, outbox, _, store, _, _, now = mail
    codes.request(OWNER_EMAIL, "tickr-ios", ADDRESS, now=now)
    (row_id, ceremony, sealed, *_), = _rows(store, "mail_outbox")
    with pytest.raises(secretbox.Unsealed):
        KEYS.outbox.open(sealed, "another-row", f"{emailcode.SEAL_PURPOSE}:{ceremony}")
    mailer = Mailer()
    outbox.send_one(mailer, now=now)
    code = mailer.sent[0][1].encode()
    for row in _rows(store, "email_codes") + _rows(store, "journal"):
        assert not any(isinstance(v, (str, bytes)) and code in (v if isinstance(v, bytes)
                                                                 else v.encode()) for v in row)


def test_verifier_fields_never_run_together():
    key = b"k" * secretbox.KEY_BYTES
    one = emailcode.verifier(key, "123", "4", "c", "tickr-ios", 1.0, 1)
    assert one != emailcode.verifier(key, "12", "34", "c", "tickr-ios", 1.0, 1)
    assert one != emailcode.verifier(key, "123", "4", "c", "tickr-ios", 1.0, 2)


def test_the_shipped_config_keeps_email_off_and_refuses_turning_it_on(cfg):
    assert cfg.email.enabled is False
    raw = config.tomllib.loads(config.Path(config.__file__).parents[3].joinpath(
        "config", "auth.toml").read_text("utf-8"))
    raw["email"]["enabled"] = True
    with pytest.raises(config.ConfigError, match="not activated yet"):
        config.parse(raw, cfg.root)
    raw["email"]["enabled"] = False
    raw["email"]["outbox_key_variable"] = raw["secrets"]["data_key_variable"]
    with pytest.raises(config.ConfigError, match="distinct"):
        config.parse(raw, cfg.root)


def test_a_broken_sender_keeps_the_mail_queued_without_spending_an_attempt(mail):
    codes, outbox, _, store, _, cfg, now = mail
    codes.request(OWNER_EMAIL, "tickr-ios", ADDRESS, now=now)
    broken = Mailer(fail=[MailBroken("sender refused")] * (cfg.email.max_sends + 1))
    at = now
    for _ in range(cfg.email.max_sends + 1):
        with pytest.raises(MailBroken):
            outbox.send_one(broken, now=at)
        assert outbox.send_one(broken, now=at) is False  # the claim holds: no busy loop
        at += timedelta(seconds=cfg.email.claim_seconds)
    (sends,), = store.read().db.execute("SELECT sends FROM mail_outbox").fetchall()
    assert sends == 0 and _rows(store, "mail_outbox", "state = 'queued'") != []
    fixed = Mailer()
    assert outbox.send_one(fixed, now=at) and len(fixed.sent) == 1
