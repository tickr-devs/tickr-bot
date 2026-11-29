"""Passwords: Argon2id hashes (argon2-cffi, `[password]` parameters), the breached-password check
when one is set, and a bounded number of hashes at once.

Checking a password always costs one Argon2id verification, also for an unknown address or an
account without a password (a fixed dummy hash), so the answer and its timing do not show
whether the address has an account. A password alone never yields a grant: the caller asks for
a second step (tickr.auth.flows).

The breach check sends only the first five hex characters of the password's SHA-1 (Have I Been
Pwned range API, k-anonymity) and matches the suffix here. If the service cannot be reached the
password is accepted and the failure journaled by the caller, since a password alone opens
nothing.
"""

from __future__ import annotations

import hashlib
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from tickr.auth.config import PasswordConfig

PREFIX_CHARS = 5  # the SHA-1 prefix the range API takes
DUMMY = "tickr-auth timing dummy"  # hashed once at start, verified for unknown accounts


class HashBusy(Exception):
    """No hashing slot came free in time."""


class BreachUnknown(Exception):
    """The breach service did not answer; `.cause` names how (type only)."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


@dataclass
class Passwords:
    rules: PasswordConfig
    wait_seconds: int
    hasher: PasswordHasher = field(init=False)
    slots: threading.BoundedSemaphore = field(init=False)
    dummy: str = field(init=False)

    def __post_init__(self) -> None:
        self.hasher = PasswordHasher(time_cost=self.rules.time_cost,
                                     memory_cost=self.rules.memory_kib,
                                     parallelism=self.rules.parallelism)
        self.slots = threading.BoundedSemaphore(self.rules.max_concurrent_hashes)
        self.dummy = self.hasher.hash(DUMMY)

    def hash(self, password: str) -> str:
        with self._slot():
            return self.hasher.hash(password)

    def verify(self, stored: str | None, password: str) -> bool:
        """True when `password` matches `stored`; one full verification either way."""
        if not isinstance(password, str) or len(password) > self.rules.max_length:
            password = ""
        with self._slot():
            try:
                return self.hasher.verify(stored or self.dummy, password) and stored is not None
            except (VerifyMismatchError, VerificationError, InvalidHashError):
                return False

    def acceptable(self, password: object) -> str | None:
        """Why a new password is refused (a code), or None."""
        if not isinstance(password, str):
            return "password_invalid"
        if not self.rules.min_length <= len(password) <= self.rules.max_length:
            return "password_length"
        return None

    def breached(self, password: str) -> bool:
        """True when the password appears in the breach corpus; BreachUnknown when the service
        does not answer in time."""
        sha1 = hashlib.sha1(password.encode("utf-8")).hexdigest().upper()
        prefix, suffix = sha1[:PREFIX_CHARS], sha1[PREFIX_CHARS:]
        request = urllib.request.Request(self.rules.breach_check_url + prefix,
                                         headers={"Add-Padding": "true",
                                                  "User-Agent": "tickr-auth"})
        try:
            with _NO_REDIRECTS.open(request, timeout=self.rules.breach_timeout_seconds) as r:
                body = r.read(self.rules.breach_max_bytes + 1)
        except (OSError, ValueError) as exc:
            raise BreachUnknown(type(exc).__name__) from None
        if len(body) > self.rules.breach_max_bytes:
            raise BreachUnknown("ResponseTooLarge")
        body = body.decode("ascii", "replace")
        for line in body.splitlines():
            found, _, count = line.strip().partition(":")
            if found == suffix and count.strip() not in ("", "0"):
                return True
        return False

    def _slot(self) -> _Slot:
        return _Slot(self.slots, self.wait_seconds)


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """A redirect is an error: the check talks to the configured https URL only."""

    def redirect_request(self, *args: object, **kwargs: object) -> None:
        raise urllib.error.URLError("redirect refused")


_NO_REDIRECTS = urllib.request.build_opener(_RefuseRedirects)


class _Slot:
    def __init__(self, slots: threading.BoundedSemaphore, wait: int) -> None:
        self.slots, self.wait = slots, wait

    def __enter__(self) -> None:
        if not self.slots.acquire(timeout=self.wait):
            raise HashBusy("no hashing slot")

    def __exit__(self, *exc: object) -> None:
        self.slots.release()
