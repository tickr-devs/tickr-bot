"""The SES sender, offline: a real botocore client under its Stubber."""

from __future__ import annotations

from dataclasses import replace

import botocore.exceptions
import pytest
from botocore.stub import Stubber

from tickr.auth import config, sesmail
from tickr.auth.mail import MailBroken, MailRefused, MailUncertain
from tickr.auth.mailtext import Message

TO = "owner@example.invalid"
MESSAGE = Message("Asunto: contraseña", "text part", "<p>html part</p>")


@pytest.fixture
def rules(cfg):
    return cfg.email


@pytest.fixture
def stubbed(rules):
    client = sesmail.make_client(rules, "AKIDEXAMPLE", "not-a-real-secret")
    with Stubber(client) as stub:
        yield sesmail.SesMailer(rules, client), stub


def _expect(stub, rules, answer=None, error=None, status=400):
    params = {"FromEmailAddress": '"Tickr.bot" <signin@tickr.bot>',
              "Destination": {"ToAddresses": [TO]},
              "Content": {"Simple": {
                  "Subject": {"Data": MESSAGE.subject, "Charset": "UTF-8"},
                  "Body": {"Text": {"Data": MESSAGE.text, "Charset": "UTF-8"},
                           "Html": {"Data": MESSAGE.html, "Charset": "UTF-8"}}}}}
    if error is None:
        stub.add_response("send_email", answer or {"MessageId": "m-1"}, params)
    else:
        stub.add_client_error("send_email", service_error_code=error, service_message="secret "
                              "provider words", http_status_code=status, expected_params=params)


def test_an_accepted_mail_carries_its_subject_and_both_parts(stubbed, rules):
    mailer, stub = stubbed
    _expect(stub, rules)
    mailer.send(TO, MESSAGE)
    stub.assert_no_pending_responses()


@pytest.mark.parametrize(("error", "status", "outcome"), [
    ("MessageRejected", 400, MailRefused),
    ("BadRequestException", 400, MailRefused),
    ("TooManyRequestsException", 429, MailUncertain),
    ("Throttling", 400, MailUncertain),
    ("InternalFailure", 500, MailUncertain),
    ("SomethingNew", 503, MailUncertain),
    ("SendingPausedException", 400, MailBroken),
    ("AccountSuspendedException", 400, MailBroken),
    ("AccessDeniedException", 403, MailBroken),
    ("UnrecognizedClientException", 403, MailBroken),
    ("NotFoundException", 404, MailBroken),
    ("SomethingNew", 400, MailBroken),
])
def test_each_answer_is_sorted_with_a_fixed_cause(stubbed, rules, error, status, outcome):
    mailer, stub = stubbed
    _expect(stub, rules, error=error, status=status)
    with pytest.raises(outcome) as caught:
        mailer.send(TO, MESSAGE)
    assert "provider words" not in str(caught.value) and TO not in str(caught.value)


class _Raising:
    def __init__(self, exc):
        self.exc = exc

    def send_email(self, **_):
        raise self.exc


@pytest.mark.parametrize(("exc", "outcome"), [
    (botocore.exceptions.ReadTimeoutError(endpoint_url="x"), MailUncertain),
    (botocore.exceptions.EndpointConnectionError(endpoint_url="x"), MailUncertain),
    (botocore.exceptions.ConnectionClosedError(endpoint_url="x"), MailUncertain),
    (botocore.exceptions.NoCredentialsError(), MailBroken),
])
def test_a_lost_answer_is_uncertain_and_a_local_fault_is_broken(rules, exc, outcome):
    with pytest.raises(outcome):
        sesmail.SesMailer(rules, _Raising(exc)).send(TO, MESSAGE)


def test_an_answer_without_a_message_id_is_not_taken_as_sent(rules):
    class Empty:
        def send_email(self, **_):
            return {}

    with pytest.raises(MailUncertain):
        sesmail.SesMailer(rules, Empty()).send(TO, MESSAGE)


def test_the_client_reads_nothing_ambient(rules, monkeypatch):
    monkeypatch.setenv("AWS_ENDPOINT_URL", "https://attacker.invalid")
    monkeypatch.setenv("AWS_ENDPOINT_URL_SESV2", "https://attacker.invalid")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "5")
    monkeypatch.setenv("AWS_CA_BUNDLE", "/nonexistent/ca.pem")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/nonexistent/ca.pem")
    monkeypatch.setenv("AWS_USE_FIPS_ENDPOINT", "true")
    monkeypatch.setenv("AWS_USE_DUALSTACK_ENDPOINT", "true")
    client = sesmail.make_client(rules, "AKIDEXAMPLE", "not-a-real-secret")
    assert client.meta.endpoint_url == f"https://email.{rules.ses_region}.amazonaws.com"
    assert client._endpoint.http_session._verify is True  # noqa: SLF001
    assert client.meta.config.proxies == {}
    assert client.meta.config.retries["total_max_attempts"] == 1
    assert client.meta.config.connect_timeout == rules.ses_connect_timeout_seconds
    assert client.meta.config.read_timeout == rules.ses_read_timeout_seconds
    assert client._endpoint.http_session._proxy_config.proxy_url_for(  # noqa: SLF001
        client.meta.endpoint_url) is None


def test_credentials_are_read_by_name_and_a_missing_one_is_named_not_shown(rules):
    names = {rules.ses_key_id_variable: "AKIDEXAMPLE", rules.ses_secret_variable: "s3cr3t"}
    assert sesmail.credentials(rules, names) == ("AKIDEXAMPLE", "s3cr3t")
    with pytest.raises(sesmail.SesCredentialsError, match=rules.ses_secret_variable) as caught:
        sesmail.credentials(rules, {rules.ses_key_id_variable: "AKIDEXAMPLE"})
    assert "AKIDEXAMPLE" not in str(caught.value)


class _Outbox:
    """send_one outcomes: "sent" calls the mailer and returns True, True is a mail dropped
    unsent, False is nothing due, an exception is raised before or by the mailer."""

    def __init__(self, results):
        self.results = list(results)

    def send_one(self, mailer):
        result = self.results.pop(0)
        if result == "sent":
            try:
                mailer.send(TO, MESSAGE)
            except MailUncertain:
                pass  # the real outbox lets the claim lapse and reports a step taken
            return True
        if isinstance(result, Exception):
            raise result
        return result


class _Mailer:
    def __init__(self, outcomes=()):
        self.outcomes = list(outcomes)  # exceptions to raise, then success

    def send(self, *_):
        if self.outcomes:
            raise self.outcomes.pop(0)


def test_the_worker_drains_then_idles_and_waits_while_the_sender_is_broken(rules):
    lines: list[str] = []
    worker = sesmail.Worker(rules, _Outbox(["sent", "sent", False]), _Mailer(), lines.append)
    assert worker.step() == rules.idle_seconds and lines == []
    worker.outbox = _Outbox([MailBroken("sender not usable"), MailBroken("sender not usable")])
    assert worker.step() == rules.broken_wait_seconds
    assert worker.step() == rules.broken_wait_seconds
    assert len(lines) == 1 and "sender not usable" in lines[0]  # reported once, no address
    worker.outbox = _Outbox([RuntimeError(TO)])
    assert worker.step() == rules.broken_wait_seconds and TO not in lines[-1]


def test_only_a_send_that_returned_proves_the_sender_usable_again(rules):
    lines: list[str] = []
    worker = sesmail.Worker(rules, _Outbox([MailBroken("sender not usable")]), _Mailer(),
                            lines.append)
    assert worker.step() == rules.broken_wait_seconds
    worker.outbox = _Outbox([False])  # nothing due
    assert worker.step() == rules.idle_seconds
    worker.outbox = _Outbox([True, True, False])  # mail dropped unsent: SES never asked
    assert worker.step() == rules.idle_seconds
    worker.mailer = _Mailer([MailUncertain("no answer")])
    worker.outbox = _Outbox(["sent", False])  # an uncertain answer proves nothing either
    assert worker.step() == rules.idle_seconds
    assert not any("usable again" in line for line in lines)
    worker.outbox = _Outbox(["sent", False])
    assert worker.step() == rules.idle_seconds and "usable again" in lines[-1]


def test_the_worker_stops_cleanly(rules):
    worker = sesmail.Worker(rules, _Outbox([False] * 1000), None, lambda _: None)
    thread = worker.start()
    worker.stop()
    thread.join(timeout=rules.idle_seconds * 2)
    assert not thread.is_alive()


def test_one_attempt_must_end_inside_its_claim_and_names_are_distinct(cfg):
    raw = config.tomllib.loads(config.Path(config.__file__).parents[3].joinpath(
        "config", "auth.toml").read_text("utf-8"))
    for key, value, cause in (("ses_read_timeout_seconds", raw["email"]["claim_seconds"],
                               "claim_seconds"),
                              ("ses_connect_timeout_seconds", 0, "above 0"),
                              ("idle_seconds", 0, "above 0"),
                              ("sender", "Sign In <signin@tickr.bot>", "sender"),
                              ("sender_name", "a\"b", r"\[email\] sender_name: plain"),
                              ("sender_name", "a<b", r"\[email\] sender_name: plain"),
                              ("sender_name", "a>b", r"\[email\] sender_name: plain"),
                              ("sender_name", "a\\b", r"\[email\] sender_name: plain"),
                              ("sender_name", "T\u00edckr", r"\[email\] sender_name: plain"),
                              ("sender_name", "a\tb", r"\[email\] sender_name: plain"),
                              ("sender_name", "a\r\nBcc: x", r"\[email\] sender_name: plain"),
                              ("sender_name", " Tickr", r"\[email\] sender_name: plain"),
                              ("sender_name", "Tickr ", r"\[email\] sender_name: plain"),
                              ("ses_region", "us_east_1", "ses_region"),
                              ("ses_secret_variable", raw["email"]["ses_key_id_variable"],
                               r"\[email\] ses_secret_variable: same variable as "
                               r"\[email\] ses_key_id_variable"),
                              ("ses_secret_variable", raw["recovery"]["codes_key_variable"],
                               r"\[email\] ses_secret_variable: same variable as \[recovery\]"),
                              ("ses_secret_variable", raw["grant"]["key_variable"],
                               r"\[email\] ses_secret_variable: same variable as \[grant\]"),
                              ("ses_key_id_variable", raw["revoke"]["token_variable"],
                               r"\[email\] ses_key_id_variable: same variable as \[revoke\]")):
        bad = {**raw, "email": {**raw["email"], key: value}}
        with pytest.raises(config.ConfigError, match=cause):
            config.parse(bad, cfg.root)
    bad = {**raw, "revoke": {**raw["revoke"], "token_variable": raw["grant"]["key_variable"]}}
    with pytest.raises(config.ConfigError,
                       match=r"^\[revoke\] token_variable: same variable as \[grant\]"):
        config.parse(bad, cfg.root)
    assert replace(cfg.email).sender == "signin@tickr.bot"
