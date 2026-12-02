"""The emailed sign-in code's sender: Amazon SES (API v2) through the pinned botocore, and the one
worker that drains the outbox (emailcode.Outbox).

Credentials come only from the two `[email] ses_*_variable` environment variables (a principal
that may send from `[email] sender` and nothing else), passed to the client explicitly: no
profile, config file, instance metadata, ambient proxy or endpoint override is consulted, and a
redirect is never followed (the SES endpoint does not redirect). Each claim makes exactly one
SDK attempt (`total_max_attempts = 1`) with bounded connect and read timeouts that fit inside
`[email] claim_seconds`; retries are the outbox's own, of the same sealed mail with the same
code and expiry.

An answer is sorted into one of three outcomes (emailcode): MailRefused for a definite refusal
of this mail, MailUncertain for throttling, a server error, a timeout or a lost answer (the
outbox retries, so a copy may arrive twice), and MailBroken when no mail can be sent now
(account paused, credentials or signature refused, sender not allowed): the mail stays queued
without spending an attempt and the worker waits `[email] broken_wait_seconds`. Nothing logged
holds an address, a code, a body or the provider's own error text: only fixed causes.

Nothing here runs while `[email] enabled` is false; built only when it is true.
"""

from __future__ import annotations

import os
import sys
import threading
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

import botocore.config
import botocore.exceptions
import botocore.session

from tickr.auth.config import EmailConfig
from tickr.auth.emailcode import MailBroken, MailRefused, MailUncertain, Outbox

SERVICE = "sesv2"
SUBJECT = "Your tickr.bot sign-in code"
BODY = ("Your tickr.bot sign-in code is {code}.\n\n"
        "It works once and expires at {expires} UTC. You will also need the code from your "
        "authenticator app to finish signing in.\n\n"
        "If you did not ask for this code, ignore this mail; nobody can sign in with it alone.\n")
EXPIRY_FORMAT = "%Y-%m-%d %H:%M"

# SES API v2 error codes, by what they mean for the outbox.
REFUSED = frozenset({"MessageRejected", "BadRequestException"})
UNCERTAIN = frozenset({"TooManyRequestsException", "LimitExceededException", "Throttling",
                       "ThrottlingException", "InternalFailure", "ServiceUnavailable"})
SERVER_ERROR = 500  # an HTTP status at or above it is the provider's own failure


class SesCredentialsError(Exception):
    """A credential variable is missing or empty; the text names the variable, never a value."""


def credentials(rules: EmailConfig, environ: Mapping[str, str] = os.environ) -> tuple[str, str]:
    """The SES key id and secret, read by name only."""
    found = []
    for name in (rules.ses_key_id_variable, rules.ses_secret_variable):
        value = environ.get(name, "")
        if not value:
            raise SesCredentialsError(f"{name} is not set")
        found.append(value)
    return found[0], found[1]


def make_client(rules: EmailConfig, key_id: str, secret: str) -> Any:
    """An SESv2 client that reads nothing ambient: explicit credentials and region, no proxies,
    no configured endpoint, one attempt, bounded timeouts."""
    session = botocore.session.Session()
    for variable in ("config_file", "credentials_file"):
        session.set_config_variable(variable, os.devnull)
    config = botocore.config.Config(
        region_name=rules.ses_region,
        connect_timeout=rules.ses_connect_timeout_seconds,
        read_timeout=rules.ses_read_timeout_seconds,
        retries={"total_max_attempts": 1, "mode": "standard"},
        proxies={},
        ignore_configured_endpoint_urls=True,
        tcp_keepalive=False,
        use_fips_endpoint=False,
        use_dualstack_endpoint=False,
    )
    # verify=True pins the bundled trust store: AWS_CA_BUNDLE / REQUESTS_CA_BUNDLE are read
    # only when verify is left unset.
    return session.create_client(SERVICE, region_name=rules.ses_region, verify=True,
                                 aws_access_key_id=key_id, aws_secret_access_key=secret,
                                 config=config)


class SesMailer:
    """emailcode.Mailer over an SESv2 client (a botocore client, or its Stubber in tests)."""

    def __init__(self, rules: EmailConfig, client: Any) -> None:
        self.rules = rules
        self.client = client

    def send(self, recipient: str, code: str, expires_at: float, ceremony: str) -> None:
        expires = datetime.fromtimestamp(expires_at, UTC).strftime(EXPIRY_FORMAT)
        try:
            answer = self.client.send_email(
                FromEmailAddress=self.rules.sender,
                Destination={"ToAddresses": [recipient]},
                Content={"Simple": {
                    "Subject": {"Data": SUBJECT},
                    "Body": {"Text": {"Data": BODY.format(code=code, expires=expires)}},
                }},
            )
        except botocore.exceptions.ClientError as exc:
            raise _sorted(exc) from None
        except (botocore.exceptions.ConnectionError, botocore.exceptions.HTTPClientError,
                botocore.exceptions.ReadTimeoutError):
            raise MailUncertain("no answer") from None
        except botocore.exceptions.BotoCoreError:
            raise MailBroken("sender not usable") from None
        if not isinstance(answer, dict) or not answer.get("MessageId"):
            raise MailUncertain("no message id")


def _sorted(exc: botocore.exceptions.ClientError) -> Exception:
    """The outcome of a provider answer, with a fixed cause (never its text)."""
    error = exc.response.get("Error", {})
    status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
    code = error.get("Code", "")
    if code in REFUSED:
        return MailRefused("refused by the provider")
    if code in UNCERTAIN or (isinstance(status, int) and status >= SERVER_ERROR):
        return MailUncertain("provider busy or failing")
    return MailBroken("sender not usable")  # paused, credentials, sender, or unknown


class _Watched:
    """The worker's mailer, noting whether any send in this step returned without raising."""

    def __init__(self, mailer: Any) -> None:
        self.mailer = mailer
        self.sent = False

    def send(self, recipient: str, code: str, expires_at: float, ceremony: str) -> None:
        self.mailer.send(recipient, code, expires_at, ceremony)
        self.sent = True


class Worker:
    """One thread that sends due mail until stopped; idle and broken waits from `[email]`."""

    def __init__(self, rules: EmailConfig, outbox: Outbox, mailer: Any,
                 log: Callable[[str], None] = sys.stderr.write) -> None:
        self.rules = rules
        self.outbox = outbox
        self.mailer = mailer
        self._log = log
        self._stop = threading.Event()
        self._broken = False

    def step(self) -> float:
        """Send what is due; the seconds to wait before the next step."""
        mailer = _Watched(self.mailer)
        try:
            while self.outbox.send_one(mailer):
                if mailer.sent:
                    self._recovered()
                if self._stop.is_set():
                    return 0
        except MailBroken as exc:
            if not self._broken:
                self._log(f"auth mail: sender not usable ({exc}); mail kept queued\n")
            self._broken = True
            return self.rules.broken_wait_seconds
        except Exception as exc:  # noqa: BLE001 - the worker survives; the type only is logged
            self._log(f"auth mail: send failed ({type(exc).__name__})\n")
            return self.rules.broken_wait_seconds
        return self.rules.idle_seconds

    def _recovered(self) -> None:
        """The mailer's send returned without raising: only that proves the sender works again
        (a mail dropped unsent or an uncertain answer proves nothing)."""
        if self._broken:
            self._log("auth mail: sender usable again\n")
            self._broken = False

    def run(self) -> None:
        while not self._stop.is_set():
            self._stop.wait(self.step())

    def stop(self) -> None:
        self._stop.set()

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self.run, name="auth-mail", daemon=True)
        thread.start()
        return thread
