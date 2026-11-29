"""Time-based one-time codes (RFC 6238 over RFC 4226, HMAC-SHA1, as authenticator apps use).

A code is accepted for the steps within `[totp] skew_steps` of now, only for a step later than
the last one accepted for that account (stored, raised in the same transaction as the sign-in),
so one code never works twice, also not within its own 30 seconds.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import struct
from urllib.parse import quote, urlencode

from tickr.auth.config import TotpConfig

DYNAMIC_OFFSET_MASK = 0x0F  # RFC 4226 section 5.3
CODE_MASK = 0x7FFFFFFF
DECIMAL = 10


def code(secret: bytes, step: int, digits: int) -> str:
    mac = hmac.new(secret, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = mac[-1] & DYNAMIC_OFFSET_MASK
    value = struct.unpack(">I", mac[offset:offset + 4])[0] & CODE_MASK
    return str(value % DECIMAL ** digits).zfill(digits)


def matching_step(secret: bytes, given: str, now: float, last_step: int,
                  rules: TotpConfig) -> int | None:
    """The step `given` is the code of, among now +- skew and after `last_step`, or None. Every
    candidate is compared (constant time each), so timing does not show which matched."""
    if not (isinstance(given, str) and len(given) == rules.digits and given.isascii()
            and given.isdigit()):
        return None
    current = int(now // rules.step_seconds)
    found = None
    for step in range(current - rules.skew_steps, current + rules.skew_steps + 1):
        if hmac.compare_digest(code(secret, step, rules.digits), given) and step > last_step:
            found = step
    return found


def uri(secret: bytes, account_email: str, rules: TotpConfig) -> str:
    """The otpauth:// URI an authenticator app reads (Key Uri Format)."""
    label = quote(f"{rules.issuer_label}:{account_email}")
    query = urlencode({"secret": base32(secret), "issuer": rules.issuer_label,
                       "digits": rules.digits, "period": rules.step_seconds})
    return f"otpauth://totp/{label}?{query}"


def base32(secret: bytes) -> str:
    return base64.b32encode(secret).decode("ascii").rstrip("=")
