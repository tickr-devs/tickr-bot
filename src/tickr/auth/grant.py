"""The bot grant tickr-auth signs after a strong sign-in: the same 60-second RS256 JWT the bot's
POST /session already checks (tickr.api.signin), so the trading API keeps every check it has
(owner account, app, single-use jti, lifetime) and never sees a factor.

The signing key comes from one environment variable (`[grant] key_variable`) as base64 of a
PKCS#8 DER RSA key. It is read once at start, never logged or printed; only its public half
leaves this module (`public_pem`, for the bot's pinned `remote_signin_key_file`).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import secrets
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from tickr.auth import keygrant
from tickr.auth.config import BrokerConfig, GrantConfig, LiveConfig, PlacesConfig, SiteConfig

ALGORITHM = "RS256"
TOKEN_USE = "access"  # the claim the bot's signin.check expects
JTI_BYTES = 16  # 128 random bits per grant id
VERSION_CLAIM = "sv"  # the account's security version; the bot's signin.VERSION_CLAIM
NEW_KEY_EXPONENT = 65537  # the usual RSA public exponent (F4)
# A Live proof is its own token type, never a grant (RFC 8725 section 3.11): its header `typ`,
# `token_use` and `purpose` differ from a grant's, and its audience is `[live] proof_audience`.
LIVE_TYPE = "tickr-live-proof+jwt"  # the bot's signin.LIVE_TYPE
LIVE_USE = "live-proof"  # the bot's signin.LIVE_USE
LIVE_PURPOSE = "live-on"  # the one action a Live proof confirms
BINDING_CLAIM = "binding"  # the bot's binding being confirmed: a Live-on intent or a places showing
# A places proof is a type of its own too (the bot's signin.PLACES_*): one showing of the device
# list's addresses, for the binding the bot gave that browser session; `[places] proof_audience`.
PLACES_TYPE = "tickr-places-proof+jwt"
PLACES_USE = "places-proof"
PLACES_PURPOSE = "device-places"
# A site grant opens the tickr.bot web app's own session (never the bot's): a type of its own,
# with the account's email, which the web app looks its account up by; `[site] grant_audience`.
SITE_TYPE = "tickr-site-grant+jwt"
SITE_USE = "site-session"
# A member receipt tells the web app of one change the owner's passkey made to a person's account,
# so the web app does its own part (its account, the mail) for that change only; its audience and
# lifetime are a site grant's, its type is not.
MEMBER_RECEIPT_TYPE = "tickr-member-receipt+jwt"
MEMBER_RECEIPT_USE = "member-change"
# An account read lets the web app's Security page ask this service what the account signs in with
# (tickr.auth.ownfactors), and nothing else: its audience is this service itself, its type its own.
ACCOUNT_READ_TYPE = "tickr-account-read+jwt"
ACCOUNT_READ_USE = "account-read"


class GrantKeyError(Exception):
    """The signing key variable is missing or holds no RSA private key of the minimum size;
    the text names the variable, never its value."""


@dataclass(frozen=True)
class Signer:
    key: rsa.RSAPrivateKey
    kid: str
    rules: GrantConfig

    def grant(self, account_id: str, client: str, now: datetime,
              security_version: int) -> tuple[str, int]:
        """A signed grant for `account_id` and app `client` at the account's security version
        (claim `sv`, which the bot binds the sign-in to), and its lifetime in seconds."""
        issued = int(now.timestamp())
        claims = {
            "iss": self.rules.issuer, "aud": self.rules.audience_of(client), "sub": account_id,
            "client_id": client, "scope": self.rules.scope, "token_use": TOKEN_USE,
            "iat": issued, "exp": issued + self.rules.lifetime_seconds,
            "jti": secrets.token_urlsafe(JTI_BYTES), VERSION_CLAIM: security_version,
        }
        return self._signed("JWT", claims), self.rules.lifetime_seconds

    def live_proof(self, live: LiveConfig, account_id: str, client: str, binding: str,
                   now: datetime, security_version: int) -> tuple[str, int]:
        """A signed Live proof: the owner `account_id`, at `security_version`, confirmed with a
        fresh user-verified passkey the bot's Live-on intent `binding`, on the site `client`."""
        issued = int(now.timestamp())
        claims = {
            "iss": self.rules.issuer, "aud": live.proof_audience, "sub": account_id,
            "client_id": client, "token_use": LIVE_USE, "purpose": LIVE_PURPOSE,
            BINDING_CLAIM: binding, "iat": issued, "exp": issued + live.proof_lifetime_seconds,
            "jti": secrets.token_urlsafe(JTI_BYTES), VERSION_CLAIM: security_version,
        }
        return self._signed(LIVE_TYPE, claims), live.proof_lifetime_seconds

    def places_proof(self, places: PlacesConfig, account_id: str, client: str, binding: str,
                     now: datetime, security_version: int) -> tuple[str, int]:
        """A signed places proof: the owner `account_id`, at `security_version`, confirmed with a
        fresh user-verified passkey one showing of the device addresses the bot bound to
        `binding`, on the site `client`."""
        issued = int(now.timestamp())
        claims = {
            "iss": self.rules.issuer, "aud": places.proof_audience, "sub": account_id,
            "client_id": client, "token_use": PLACES_USE, "purpose": PLACES_PURPOSE,
            BINDING_CLAIM: binding, "iat": issued, "exp": issued + places.proof_lifetime_seconds,
            "jti": secrets.token_urlsafe(JTI_BYTES), VERSION_CLAIM: security_version,
        }
        return self._signed(PLACES_TYPE, claims), places.proof_lifetime_seconds

    def site_grant(self, site: SiteConfig, account_id: str, email: str, client: str,
                   now: datetime, security_version: int, bot: str | None) -> tuple[str, int]:
        """A signed site grant: the account `account_id` with `email` signed in on the site
        `client` at `security_version`; the web app opens its session for that email once.
        `bot`: the origin of the account's own bot (None without one), which the web app's pages
        may then connect to."""
        issued = int(now.timestamp())
        claims = {
            "iss": self.rules.issuer, "aud": site.grant_audience, "sub": account_id,
            "email": email, "bot": bot, "client_id": client, "token_use": SITE_USE,
            "iat": issued, "exp": issued + site.grant_lifetime_seconds,
            "jti": secrets.token_urlsafe(JTI_BYTES), VERSION_CLAIM: security_version,
        }
        return self._signed(SITE_TYPE, claims), site.grant_lifetime_seconds

    def account_read(self, site: SiteConfig, account_id: str, now: datetime,
                     security_version: int) -> tuple[str, int]:
        """A signed account read for `account_id`, good until its security version moves."""
        issued = int(now.timestamp())
        claims = {
            "iss": self.rules.issuer, "aud": self.rules.issuer, "sub": account_id,
            "token_use": ACCOUNT_READ_USE, "iat": issued,
            "exp": issued + site.account_read_seconds, VERSION_CLAIM: security_version,
        }
        return self._signed(ACCOUNT_READ_TYPE, claims), site.account_read_seconds

    def read_account(self, token: object, now: datetime) -> tuple[str, int] | None:
        """(account id, security version) of an account read signed here and not yet expired;
        None for anything else, every other token of this key included."""
        try:
            signing_input, _, signature = token.rpartition(".")
            self.key.public_key().verify(_unb64(signature), signing_input.encode("ascii"),
                                         padding.PKCS1v15(), hashes.SHA256())
            header, claims = (json.loads(_unb64(part)) for part in signing_input.split("."))
        except (AttributeError, ValueError, InvalidSignature):
            return None
        if header["typ"] != ACCOUNT_READ_TYPE or claims["token_use"] != ACCOUNT_READ_USE \
                or claims["aud"] != self.rules.issuer or now.timestamp() >= claims["exp"]:
            return None
        return claims["sub"], claims[VERSION_CLAIM]

    def member_receipt(self, site: SiteConfig, change: str, account_id: str, email: str,
                       by: str, invite: str | None, now: datetime) -> str:
        """A signed receipt: the owner with the email `by` made `change` ("invite",
        "invite-again" or "remove") to the account `account_id` with `email`. An invite's token
        is named by its hash, so the web app mails that one and the receipt gives it to nobody."""
        issued = int(now.timestamp())
        claims = {
            "iss": self.rules.issuer, "aud": site.grant_audience, "sub": account_id,
            "email": email, "by": by, "change": change, "token_use": MEMBER_RECEIPT_USE,
            "iat": issued, "exp": issued + site.grant_lifetime_seconds,
            "jti": secrets.token_urlsafe(JTI_BYTES),
        }
        if invite is not None:
            claims["invite_sha256"] = hashlib.sha256(invite.encode("ascii")).hexdigest()
        return self._signed(MEMBER_RECEIPT_TYPE, claims)

    def broker_grant(self, broker: BrokerConfig, account_id: str, request: dict[str, Any],
                     now: datetime) -> tuple[str, int]:
        """A signed broker grant: the owner `account_id` confirmed `request` with a fresh
        user-verified passkey. A read changes nothing and lives longer than a change."""
        issued = int(now.timestamp())
        lifetime = broker.read_lifetime_seconds if request["action"] == keygrant.READ \
            else broker.grant_lifetime_seconds
        claims = {
            **request, "iss": self.rules.issuer, "aud": broker.grant_audience,
            "sub": account_id, "scope": keygrant.SCOPE, "iat": issued, "exp": issued + lifetime,
            "jti": secrets.token_urlsafe(JTI_BYTES),
        }
        return self._signed(keygrant.TYPE, claims), lifetime

    def _signed(self, typ: str, claims: dict) -> str:
        header = {"alg": ALGORITHM, "typ": typ, "kid": self.kid}
        signing_input = f"{_b64(_json(header))}.{_b64(_json(claims))}".encode("ascii")
        signature = self.key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
        return f"{signing_input.decode('ascii')}.{_b64(signature)}"


def from_environment(rules: GrantConfig) -> Signer:
    value = os.environ.get(rules.key_variable)
    if not value:
        raise GrantKeyError(f"{rules.key_variable} is not set")
    try:
        der = base64.b64decode(value.strip(), validate=True)
        key = serialization.load_der_private_key(der, password=None)
    except (ValueError, TypeError, binascii.Error) as exc:
        raise GrantKeyError(f"{rules.key_variable} holds no PKCS#8 DER key "
                        f"({type(exc).__name__})") from exc
    return signer(key, rules)


def signer(key: object, rules: GrantConfig) -> Signer:
    if not isinstance(key, rsa.RSAPrivateKey) or key.key_size < rules.min_key_bits:
        raise GrantKeyError(f"{rules.key_variable}: not an RSA key of at least "
                        f"{rules.min_key_bits} bits")
    return Signer(key, thumbprint(key.public_key()), rules)


def new_key_der(bits: int) -> bytes:
    key = rsa.generate_private_key(public_exponent=NEW_KEY_EXPONENT, key_size=bits)
    return key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def public_pem(signer_: Signer) -> bytes:
    return signer_.key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)


def thumbprint(public: rsa.RSAPublicKey) -> str:
    """RFC 7638 JWK thumbprint (SHA-256), the grant's `kid`."""
    numbers = public.public_numbers()
    jwk = json.dumps({"e": _b64(_int(numbers.e)), "kty": "RSA", "n": _b64(_int(numbers.n))},
                     separators=(",", ":"), sort_keys=True)
    return _b64(hashlib.sha256(jwk.encode("ascii")).digest())


def _int(value: int) -> bytes:
    return value.to_bytes((value.bit_length() + 7) // 8, "big")


def _json(value: dict) -> bytes:
    return json.dumps(value, separators=(",", ":"), sort_keys=True).encode("utf-8")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


b64 = _b64  # base64url without padding, for the server's canonical-form checks
