"""The mail outbox: request budgets, sealing, claims and retries, and the texts."""

from __future__ import annotations

import base64
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from authenticator import OWNER
from test_factors import factors as factors  # noqa: F401 - the fixture

from tickr.auth import config, mail, mailtext, passkey, secretbox
from tickr.auth.mail import MailBroken, MailRefused, MailUncertain
from tickr.auth.store import Refusal

ADDRESS = "203.0.113.7"
OWNER_EMAIL = "owner@example.invalid"
KIND = mailtext.PASSWORD_RESET
TOKEN = "tok-3f9c"
SITE = "https://tickr.bot"
OUTBOX_BOX = secretbox.parse(
    "1:" + base64.b64encode(b"o" * secretbox.KEY_BYTES).decode(), "OUTBOX")


class Mailer:
    def __init__(self, fail=()):
        self.sent: list[tuple[str, mailtext.Message]] = []
        self.fail = list(fail)  # exceptions raised by the next sends, in order

    def send(self, recipient, message):
        if self.fail:
            raise self.fail.pop(0)
        self.sent.append((recipient, message))


@pytest.fixture
def mails(factors, cfg):  # noqa: F811
    _, store, _ = factors
    on = replace(cfg, email=replace(cfg.email, enabled=True))
    return mail.Mails(on, store, OUTBOX_BOX), store, on, datetime.now(UTC)


def _queue(box, store, now, kind=KIND, version=0, due_at=None, language="en"):
    with store.ceremony() as work:
        box.queue(work, work.account(OWNER), kind, {"token": TOKEN, "language": language},
                  now.timestamp() + 3600, now, version, due_at)


def _allow(box, store, now, typed=OWNER_EMAIL, address=ADDRESS, kind=KIND):
    with store.ceremony() as work:
        box.allow(work, kind, typed, address, now)


def _refused(box, store, now, **asked):
    with pytest.raises(Refusal) as refused:
        _allow(box, store, now, **asked)
    return refused.value.code, refused.value.retry_after


def _rows(store, where="1"):
    return store.read().db.execute(f"SELECT * FROM mails WHERE {where}").fetchall()


def test_a_queued_mail_is_sent_once_and_erased(mails):
    box, store, _, now = mails
    _queue(box, store, now)
    mailer = Mailer()
    assert box.send_one(mailer, now=now) and not box.send_one(mailer, now=now)
    (recipient, message), = mailer.sent
    assert recipient == OWNER_EMAIL and f"{SITE}/account/reset#{TOKEN}" in message.text
    assert _rows(store, "sealed IS NOT NULL") == [] and _rows(store, "state = 'sent'") != []


def test_the_store_and_the_journal_hold_no_link_and_a_mail_opens_only_in_its_row(mails):
    box, store, _, now = mails
    _queue(box, store, now)
    row_id, _, kind, sealed, *_ = _rows(store)[0]
    for wrong in (("another-row", f"{mail.SEAL_PURPOSE}:{kind}"),
                  (row_id, f"{mail.SEAL_PURPOSE}:another-kind")):
        with pytest.raises(secretbox.Unsealed):
            OUTBOX_BOX.open(sealed, *wrong)
    everything = str(_rows(store)) + str(store.read().journal_lines())
    assert TOKEN not in everything and OWNER_EMAIL not in everything


def test_a_mail_waits_until_it_is_due(mails):
    box, store, _, now = mails
    _queue(box, store, now, due_at=now.timestamp() + 600)
    assert box.send_one(Mailer(), now=now) is False
    mailer = Mailer()
    assert box.send_one(mailer, now=now + timedelta(seconds=600)) and len(mailer.sent) == 1


def test_a_security_change_erases_link_mail_and_keeps_a_notice(mails):
    box, store, _, now = mails
    _queue(box, store, now)
    _queue(box, store, now, kind=mailtext.PASSWORD_CHANGED, version=None)
    with store.ceremony() as work:
        work.advance(OWNER, "password_set", now)
    mailer = Mailer()
    while box.send_one(mailer, now=now):
        pass
    assert [m.subject for _, m in mailer.sent] == ["Your tickr.bot password was changed"]
    assert _rows(store, "sealed IS NOT NULL") == []


def test_a_mail_of_an_account_disabled_since_is_dropped(mails):
    box, store, _, now = mails
    _queue(box, store, now)
    with store.ceremony() as work:
        work.disable_account(OWNER)  # the version check is the send's own, not only advance's
    mailer = Mailer()
    assert box.send_one(mailer, now=now) and mailer.sent == []
    assert _rows(store, "state = 'dropped' AND sealed IS NULL") != []


def test_an_expired_mail_is_erased_unsent_and_forgotten_after_the_window(mails):
    box, store, cfg, now = mails
    _queue(box, store, now)
    late = now + timedelta(seconds=3600)
    assert box.send_one(Mailer(), now=late) is False
    assert _rows(store, "sealed IS NOT NULL") == []
    box.send_one(Mailer(), now=late + timedelta(seconds=cfg.email.request_window_seconds))
    assert _rows(store) == []


def test_an_unanswered_send_is_retried_after_the_claim_and_then_given_up(mails):
    box, store, cfg, now = mails
    _queue(box, store, now)
    mailer = Mailer(fail=[MailUncertain()])
    assert box.send_one(mailer, now=now)
    assert box.send_one(mailer, now=now) is False  # still claimed
    at = now + timedelta(seconds=cfg.email.claim_seconds)
    assert box.send_one(mailer, now=at) and TOKEN in mailer.sent[0][1].text

    _queue(box, store, at)
    stubborn = Mailer(fail=[MailUncertain()] * cfg.email.max_sends)
    for _ in range(cfg.email.max_sends):
        assert box.send_one(stubborn, now=at)
        at += timedelta(seconds=cfg.email.claim_seconds)
    assert box.send_one(stubborn, now=at)  # attempts spent: dropped
    assert stubborn.sent == [] and _rows(store, "state = 'queued'") == []


def test_a_refused_send_drops_the_mail(mails):
    box, store, _, now = mails
    _queue(box, store, now)
    assert box.send_one(Mailer(fail=[MailRefused()]), now=now)
    assert _rows(store, "state = 'dropped' AND sealed IS NULL") != []


def test_a_broken_sender_keeps_the_mail_queued_without_spending_an_attempt(mails):
    box, store, cfg, now = mails
    _queue(box, store, now)
    broken = Mailer(fail=[MailBroken("sender refused")] * (cfg.email.max_sends + 1))
    at = now
    for _ in range(cfg.email.max_sends + 1):
        with pytest.raises(MailBroken):
            box.send_one(broken, now=at)
        assert box.send_one(broken, now=at) is False  # the claim holds: no busy loop
        at += timedelta(seconds=cfg.email.claim_seconds)
    fixed = Mailer()
    assert box.send_one(fixed, now=at) and len(fixed.sent) == 1


def test_one_address_waits_between_two_requests_of_a_kind(mails):
    box, store, cfg, now = mails
    wait = cfg.email.resend_seconds
    for typed in (OWNER_EMAIL, "nobody@example.invalid"):  # known or not
        _allow(box, store, now, typed=typed)
        code, after = _refused(box, store, now + timedelta(seconds=1), typed=typed.upper())
        assert code == passkey.LIMITED and after == wait
    _allow(box, store, now, kind="another-kind")
    _allow(box, store, now + timedelta(seconds=wait))


def test_request_budgets_are_counted_when_asked_and_free_with_the_window(mails):
    box, store, cfg, now = mails
    rules = cfg.email
    step = timedelta(seconds=rules.resend_seconds)
    for n in range(rules.requests_per_recipient):
        _allow(box, store, now + step * n, address=f"198.51.100.{n}")
    code, after = _refused(box, store, now + step * rules.requests_per_recipient,
                           address="198.51.100.99")
    assert code == passkey.LIMITED
    freed = rules.request_window_seconds - rules.resend_seconds * rules.requests_per_recipient
    assert freed <= after <= freed + 1
    _allow(box, store, now + timedelta(seconds=rules.request_window_seconds))

    later = now + timedelta(seconds=2 * rules.request_window_seconds)
    for n in range(rules.requests_per_address):
        _allow(box, store, later, typed=f"x{n}@example.invalid")
    assert _refused(box, store, later, typed="y@example.invalid")[0] == passkey.LIMITED
    few = replace(box, cfg=replace(cfg, email=replace(
        rules, requests_global=rules.requests_per_address)))
    assert _refused(few, store, later, typed="y@example.invalid",
                    address="198.51.100.1")[0] == passkey.BUSY


def test_an_accounts_own_budget_only_says_no(mails):
    box, store, cfg, now = mails
    with store.ceremony() as work:
        said = [box.account_allowed(work, OWNER, now)
                for _ in range(cfg.email.requests_per_account + 1)]
    assert said == [True] * cfg.email.requests_per_account + [False]


def test_a_full_outbox_refuses_every_address_and_waiting_mail_does_not_fill_it(mails):
    box, store, cfg, now = mails
    small = replace(box, cfg=replace(cfg, email=replace(cfg.email, max_queued_mail=1)))
    _queue(box, store, now, due_at=now.timestamp() + 600)
    _allow(small, store, now, typed="first@example.invalid")
    _queue(box, store, now)
    for typed in (OWNER_EMAIL, "nobody@example.invalid"):
        assert _refused(small, store, now, typed=typed)[0] == passkey.BUSY


@pytest.mark.parametrize("kind", sorted(mailtext.KINDS))
@pytest.mark.parametrize("language", mailtext.LANGUAGES)
def test_every_mail_is_complete_in_both_languages_and_escapes_what_it_shows(kind, language):
    email = "a&b'c@example.invalid"
    values = {"token": TOKEN, "language": language, "lasts": 3600, "wait": 86400,
              "apps": True,
              "opens_at": datetime(2027, 1, 1, 20, 30, tzinfo=UTC).timestamp()}
    message = mailtext.render(kind, email, values, SITE)
    path = mailtext.KINDS[kind].path.replace("$token", TOKEN)
    assert f"{SITE}{path}" in message.text and f'href="{SITE}{path}"' in message.html
    assert email in message.text and email not in message.html
    assert "a&amp;b&#x27;c@example.invalid" in message.html
    assert f'<html lang="{language}">' in message.html
    assert "$" not in message.subject + message.text + message.html


def test_the_start_of_a_recovery_names_the_moment_in_each_language():
    def said(hour, language):
        at = datetime(2027, 1, 1, hour, 5, tzinfo=UTC).timestamp()
        return mailtext.render(mailtext.RECOVERY_STARTED, OWNER_EMAIL, {
            "token": TOKEN, "opens_at": at, "lasts": 3600, "apps": False,
            "language": language}, SITE).text
    assert "On Friday, January 1 at 8:05 PM UTC, anyone" in said(20, "en")
    assert "On Friday, January 1 at 12:05 PM UTC, anyone" in said(12, "en")
    assert "El viernes 1 de enero a las 12:05 AM UTC, cualquiera" in said(0, "es")


def test_recovery_mails_name_the_configured_wait():
    def said(kind, language):
        return mailtext.render(kind, OWNER_EMAIL, {
            "token": TOKEN, "lasts": 3600, "wait": 172800, "language": language}, SITE).text
    assert "setup 48 hours later" in said(mailtext.RECOVERY_LINK, "en")
    assert "de nuevo 48 horas después" in said(mailtext.RECOVERY_LINK, "es")
    ready = said(mailtext.RECOVERY_READY, "en")
    assert "The wait of 48 hours is over" in ready and "48 hours ago" in ready
    ready = said(mailtext.RECOVERY_READY, "es")
    assert "La espera de 48 horas terminó" in ready and "hace 48 horas" in ready


@pytest.mark.parametrize(("seconds", "english", "spanish"), [
    (3600, "1 hour.", "1 hora."), (7200, "2 hours.", "2 horas."),
    (5400, "90 minutes.", "90 minutos."), (60, "1 minute.", "1 minuto.")])
def test_a_link_mail_says_how_long_its_link_works(mails, seconds, english, spanish):
    box, store, _, now = mails
    mailer = Mailer()
    due = now.timestamp() + 600  # a mail that waits counts from when it is sent
    for language in mailtext.LANGUAGES:
        with store.ceremony() as work:
            box.queue(work, work.account(OWNER), KIND, {"token": TOKEN, "language": language},
                      due + seconds, now, 0, due)
        assert box.send_one(mailer, now=now + timedelta(seconds=600))
    assert f"expires in {english}" in mailer.sent[0][1].text
    assert f"vence en {spanish}" in mailer.sent[1][1].text


@pytest.mark.parametrize(("kind", "values", "lasts"), [
    ("another-kind", {"token": TOKEN, "language": "en"}, 3600), (KIND, {"token": TOKEN}, 3600),
    (KIND, {"token": TOKEN, "language": "fr"}, 3600), (KIND, {"language": "en"}, 3600),
    *((kind, {"token": TOKEN, "language": "en"}, lasts)
      for kind in (KIND, mailtext.PASSWORD_CHANGED) for lasts in (45, 0, -60))])
def test_a_mail_without_a_text_is_not_queued_and_undoes_its_change(mails, kind, values, lasts):
    box, store, _, now = mails
    with pytest.raises(mailtext.Unwritable), store.ceremony() as work:
        work.journal(now, "a_change", OWNER, "ok")
        box.queue(work, work.account(OWNER), kind, values, now.timestamp() + lasts, now)
    assert _rows(store) == [] and "a_change" not in str(store.read().journal_lines())


def test_a_queued_mail_that_lost_its_text_is_dropped_and_holds_nothing_back(mails, monkeypatch):
    box, store, _, now = mails
    _queue(box, store, now)
    _queue(box, store, now + timedelta(seconds=1), kind=mailtext.PASSWORD_CHANGED)
    monkeypatch.delitem(mailtext.KINDS, KIND)
    mailer, later = Mailer(), now + timedelta(seconds=1)
    assert box.send_one(mailer, now=later) and mailer.sent == []
    assert "mail has no text" in str(store.read().journal_lines())
    assert box.send_one(mailer, now=later) and len(mailer.sent) == 1


def test_the_shipped_config_keeps_mail_off_and_refuses_turning_it_on(cfg):
    assert cfg.email.enabled is False
    raw = config.tomllib.loads(config.Path(config.__file__).parents[3].joinpath(
        "config", "auth.toml").read_text("utf-8"))
    for key, value, cause in (
            ("enabled", True, "not activated yet"),
            ("ses_secret_variable", raw["secrets"]["data_key_variable"], "same variable as"),
            ("resend_seconds", raw["email"]["request_window_seconds"] + 1, "resend_seconds")):
        with pytest.raises(config.ConfigError, match=cause):
            config.parse({**raw, "email": {**raw["email"], key: value}}, cfg.root)
