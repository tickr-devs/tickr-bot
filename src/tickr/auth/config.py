"""config/auth.toml, read into frozen sections. Every key is required and typed: a missing,
extra or mistyped key is a ConfigError naming it (refuse, never guess)."""

from __future__ import annotations

import ipaddress
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Any, get_type_hints
from urllib.parse import urlsplit

from tickr.auth.mailtext import MINUTE

# The service's routes under `[server] path_prefix`, all POST (protocol constants; the server's
# dispatch table must name exactly these).
ROUTES = ("/passkey/challenge", "/passkey/sign-in", "/password/sign-in", "/totp/sign-in",
          "/password/set", "/totp/enroll", "/totp/enroll/confirm", "/passkey/register/start",
          "/passkey/register/finish", "/passkey/remove", "/account/factors", "/live/proof",
          "/broker/grant", "/places/proof",
          "/recovery/register/start", "/recovery/register/finish",
          "/recovery/codes", "/recovery/request", "/invite/create", "/invite/register/start",
          "/invite/register/finish", "/setup/password", "/setup/totp/enroll",
          "/invite/again", "/member/remove", "/member/removal", "/password/reset/request",
          "/password/reset/code",
          "/password/reset/finish", "/password/reset/sign-in", "/recovery/link",
          "/recovery/start", "/recovery/status", "/recovery/cancel", "/recovery/setup/start",
          "/recovery/setup/finish", "/methods", "/bot/events")
# The purposes POST /passkey/challenge takes: a sign-in, or a proof for exactly one change.
CHALLENGE_PURPOSES = ("sign-in", "password-set", "totp-enroll", "passkey-register",
                      "passkey-remove", "live-on", "recovery-codes", "broker-key", "device-places",
                      "member-invite", "member-invite-again", "member-remove")


class ConfigError(ValueError):
    """config/auth.toml is not one this service runs with; the text names the key."""


@dataclass(frozen=True)
class ServerConfig:
    listen_host: str
    listen_port: int
    hosts: tuple[str, ...]
    trusted_proxy: str
    path_prefix: str
    max_body_bytes: int
    max_concurrent_requests: int
    request_timeout_seconds: int
    site_origin: str
    cors_max_age_seconds: int
    site_routes: tuple[str, ...]  # the only routes a request with the site's Origin may call
    site_purposes: tuple[str, ...]  # the only challenge purposes it may ask for


@dataclass(frozen=True)
class StoreConfig:
    store_dir: str
    database_file: str
    busy_timeout_seconds: int
    journal_days: int


@dataclass(frozen=True)
class PasskeyConfig:
    enabled: bool
    rp_id: str
    origin: str
    challenge_bytes: int
    challenge_seconds: int
    max_waiting_challenges: int
    max_waiting_per_address: int


@dataclass(frozen=True)
class SecretsConfig:
    data_key_variable: str


@dataclass(frozen=True)
class PasswordConfig:
    enabled: bool
    time_cost: int
    memory_kib: int
    parallelism: int
    min_length: int
    max_length: int
    max_concurrent_hashes: int
    breach_check_url: str
    breach_timeout_seconds: int
    breach_max_bytes: int


@dataclass(frozen=True)
class TotpConfig:
    enabled: bool
    digits: int
    step_seconds: int
    skew_steps: int
    secret_bytes: int
    issuer_label: str


@dataclass(frozen=True)
class PendingConfig:
    seconds: int
    max_attempts: int
    max_waiting: int
    max_per_account: int
    setup_seconds: int


@dataclass(frozen=True)
class GrantConfig:
    issuer: str
    audience: str
    scope: str
    clients: tuple[str, ...]
    web_enabled: bool
    web_clients: tuple[str, ...]
    web_audience: str
    lifetime_seconds: int
    key_variable: str
    min_key_bits: int

    def signing_clients(self) -> tuple[str, ...]:
        """Clients a sign-in may be started for: the apps, plus the site while web is on."""
        return self.clients + (self.web_clients if self.web_enabled else ())

    def audience_of(self, client: str) -> str:
        """The grant audience of `client`: the site's grants are redeemed only at the bot's
        web session route, the apps' only at POST /session."""
        return self.web_audience if client in self.web_clients else self.audience


@dataclass(frozen=True)
class BotConfig:
    origin: str
    accounts: tuple[str, ...]
    owner: str  # the one of `accounts` that may confirm Live, a broker key or a places showing
    events_token_sha256: str  # POSTED = its events are posted to [revoke] url


@dataclass(frozen=True)
class LiveConfig:
    enabled: bool
    proof_audience: str
    proof_lifetime_seconds: int


@dataclass(frozen=True)
class PlacesConfig:
    enabled: bool
    proof_audience: str
    proof_lifetime_seconds: int


@dataclass(frozen=True)
class SiteConfig:
    enabled: bool
    grant_audience: str
    grant_lifetime_seconds: int
    account_read_seconds: int


@dataclass(frozen=True)
class BrokerConfig:
    enabled: bool
    grant_audience: str
    grant_lifetime_seconds: int
    read_lifetime_seconds: int


@dataclass(frozen=True)
class RevokeConfig:
    enabled: bool
    url: str
    token_variable: str
    timeout_seconds: int
    retry_seconds: int
    max_retry_seconds: int
    events_per_answer: int


@dataclass(frozen=True)
class EmailConfig:
    enabled: bool
    request_window_seconds: int
    resend_seconds: int
    requests_per_account: int
    requests_per_recipient: int
    requests_per_address: int
    requests_global: int
    max_queued_mail: int
    claim_seconds: int
    max_sends: int
    notice_seconds: int
    sender: str
    sender_name: str
    ses_region: str
    ses_connect_timeout_seconds: int
    ses_read_timeout_seconds: int
    ses_key_id_variable: str
    ses_secret_variable: str
    idle_seconds: int
    broken_wait_seconds: int


@dataclass(frozen=True)
class RecoveryConfig:
    enabled: bool
    approval_seconds: int
    handle_bytes: int
    codes_count: int
    code_bytes: int
    codes_key_variable: str


@dataclass(frozen=True)
class InviteConfig:
    enabled: bool
    invite_seconds: int


@dataclass(frozen=True)
class ResetConfig:
    enabled: bool
    link_seconds: int
    max_wrong_codes: int
    password_seconds: int


@dataclass(frozen=True)
class SelfRecoveryConfig:
    enabled: bool
    start_link_seconds: int
    wait_seconds: int
    setup_link_seconds: int
    notice_url: str


@dataclass(frozen=True)
class LimitsConfig:
    failures_per_address: int
    failures_per_account: int
    challenges_per_address: int
    window_seconds: int
    max_tracked: int
    ipv6_prefix_length: int


@dataclass(frozen=True)
class SyncConfig:
    enabled: bool
    socket_dir: str
    socket_file: str
    reader_uid: int
    reader_gid: int
    answer_timeout_seconds: int
    backlog: int
    enrollment_enabled: bool
    enroll_socket_file: str
    deployment: str
    recipient: str
    max_request_bytes: int


@dataclass(frozen=True)
class AuthConfig:
    server: ServerConfig
    store: StoreConfig
    passkey: PasskeyConfig
    secrets: SecretsConfig
    password: PasswordConfig
    totp: TotpConfig
    pending: PendingConfig
    grant: GrantConfig
    limits: LimitsConfig
    revoke: RevokeConfig
    live: LiveConfig
    broker: BrokerConfig
    places: PlacesConfig
    site: SiteConfig
    email: EmailConfig
    recovery: RecoveryConfig
    invite: InviteConfig
    reset: ResetConfig
    self_recovery: SelfRecoveryConfig
    sync: SyncConfig
    bots: Mapping[str, BotConfig]  # each user's bot by its server's name
    root: Path  # the repo root: relative paths in [store] are under it

    @property
    def posted_accounts(self) -> frozenset[str]:
        """The accounts whose revoke events this service posts to `[revoke] url`."""
        return frozenset(a for b in self.bots.values() if b.events_token_sha256 == POSTED
                         for a in b.accounts)

    @property
    def bot_accounts(self) -> frozenset[str]:
        """Every account with a bot."""
        return frozenset(a for b in self.bots.values() for a in b.accounts)

    def bot_owned_by(self, account_id: str) -> BotConfig | None:
        """The bot that trades for the account."""
        return next((b for b in self.bots.values() if b.owner == account_id), None)

    def owns_bot(self, account_id: str) -> bool:
        return self.bot_owned_by(account_id) is not None

    def for_account(self, account_id: str) -> tuple[AuthConfig, str] | None:
        """The settings `at` the account's own bot, and that bot's origin; None when the account
        has no bot."""
        origin = next((b.origin for b in self.bots.values() if account_id in b.accounts), None)
        return None if origin is None else (self.at(origin), origin)

    def at(self, origin: str) -> AuthConfig:
        """These settings with every audience a bot checks at the bot of `origin`. The audiences
        in the file are those of the bot at [grant] audience; another bot's differ only in the
        origin they begin with, so nothing signed for one bot is accepted by another."""
        def own(audience: str) -> str:
            return origin + audience.removeprefix(self.grant.audience)

        return replace(
            self,
            grant=replace(self.grant, audience=origin, web_audience=own(self.grant.web_audience)),
            live=replace(self.live, proof_audience=own(self.live.proof_audience)),
            broker=replace(self.broker, grant_audience=own(self.broker.grant_audience)),
            places=replace(self.places, proof_audience=own(self.places.proof_audience)),
        )

    @property
    def setup_enabled(self) -> bool:
        """Whether an account can be in setup and finish it (tickr.auth.accountsetup)."""
        return self.invite.enabled or self.self_recovery.enabled

    @property
    def data_dir(self) -> Path:
        folder = Path(self.store.store_dir)
        return folder if folder.is_absolute() else self.root / folder

    @property
    def database_path(self) -> Path:
        return self.data_dir / self.store.database_file


MIN_CHALLENGE_BYTES = 16  # WebAuthn L3 section 13.4.3: at least 16 random bytes
MAX_CHALLENGE_BYTES = 255  # a pending registration stores the challenge length in one byte
MIN_HANDLE_BYTES = 16  # a WebAuthn user handle: random, at least 16 bytes (L3 section 14.6.1)
MAX_HANDLE_BYTES = 64  # and at most 64 bytes (L3 section 5.4.3, user.id)
MIN_CODE_BYTES = 16  # a recovery code carries at least 128 random bits
SENDER_NAME = re.compile(r"(?! )[ -~]+(?<! )")  # goes quoted into a From header (fullmatch)
SENDER_NAME_BARRED = frozenset('"<>\\')  # these could end the quoted name
SENDER = re.compile(r"[a-z0-9.-]+@[a-z0-9.-]+\.[a-z]+")  # one plain lower-case address (fullmatch)
SUN_PATH_MAX = 107  # bytes of a Unix socket path (sockaddr_un.sun_path, 108 with its NUL)
DEPLOYMENT = re.compile(r"[0-9a-f]{32}")  # a deployment id: 16 random bytes as hex (fullmatch)
NO_DEPLOYMENT = "none"  # [sync] deployment while no deployment id is installed
RECIPIENT = re.compile(r"[a-z]{1,32}")  # a recipient name (fullmatch)
ORIGIN = re.compile(r"https://[a-z0-9.-]+")  # a bot's public address (fullmatch)
POSTED = "none"  # [bots.<name>] events_token_sha256 of the bot [revoke] url reaches
DIGEST = re.compile(r"[0-9a-f]{64}")  # a SHA-256 in hex (fullmatch)
SERVER = re.compile(r"[a-z][a-z0-9-]*")  # a server's name, as in config/servers (fullmatch)
REGION = re.compile(r"[a-z]{2}(-[a-z]+)+-[0-9]")  # an AWS region name, e.g. us-east-1 (fullmatch)


def load(path: Path | str, root: Path | str | None = None) -> AuthConfig:
    path = Path(path)
    try:
        raw = tomllib.loads(path.read_text("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"{path.name}: unreadable ({type(exc).__name__})") from exc
    return parse(raw, Path(root) if root is not None else path.resolve().parent.parent)


def parse(raw: dict[str, Any], root: Path) -> AuthConfig:
    sections = {"server": ServerConfig, "store": StoreConfig, "passkey": PasskeyConfig,
                "secrets": SecretsConfig, "password": PasswordConfig, "totp": TotpConfig,
                "pending": PendingConfig, "grant": GrantConfig, "limits": LimitsConfig,
                "revoke": RevokeConfig, "live": LiveConfig, "broker": BrokerConfig,
                "places": PlacesConfig, "site": SiteConfig, "email": EmailConfig,
                "recovery": RecoveryConfig, "invite": InviteConfig,
                "reset": ResetConfig, "self_recovery": SelfRecoveryConfig, "sync": SyncConfig}
    extra = sorted(set(raw) - set(sections) - {"bots"})
    if extra:
        raise ConfigError(f"unknown section [{extra[0]}]")
    built = {name: _section(name, raw.get(name), cls) for name, cls in sections.items()}
    bots = raw.get("bots")
    if not isinstance(bots, dict) or not bots:
        raise ConfigError("missing section [bots]")
    built["bots"] = {name: _section(f"bots.{name}", table, BotConfig)
                     for name, table in bots.items()}
    cfg = AuthConfig(root=root, **built)
    _check(cfg)
    return cfg


def _section(name: str, table: Any, cls: type) -> Any:
    if not isinstance(table, dict):
        raise ConfigError(f"missing section [{name}]")
    hints = get_type_hints(cls)
    names = {f.name for f in fields(cls)}
    extra = sorted(set(table) - names)
    if extra:
        raise ConfigError(f"[{name}] {extra[0]}: unknown key")
    values = {}
    for key in sorted(names):
        if key not in table:
            raise ConfigError(f"[{name}] {key}: missing")
        values[key] = _typed(f"[{name}] {key}", table[key], hints[key])
    return cls(**values)


def _typed(where: str, value: Any, target: Any) -> Any:
    if target is bool:
        if not isinstance(value, bool):
            raise ConfigError(f"{where}: expected true or false")
        return value
    if target is int:
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise ConfigError(f"{where}: expected a whole number above 0")
        return value
    if target is str:
        if not isinstance(value, str) or not value:
            raise ConfigError(f"{where}: expected a non-empty string")
        return value
    if not isinstance(value, list) or not value \
            or not all(isinstance(v, str) and v for v in value):
        raise ConfigError(f"{where}: expected a non-empty list of strings")
    return tuple(value)


def _loopback_url(url: str) -> bool:
    host = urlsplit(url)
    try:
        loopback = ipaddress.ip_address(host.hostname or "").is_loopback
    except ValueError:
        loopback = False
    return host.scheme == "http" and loopback and host.port is not None


def _check_bots(cfg: AuthConfig) -> None:
    for name, bot in cfg.bots.items():
        if not SERVER.fullmatch(name):
            raise ConfigError("[bots]: a server's name is lowercase letters, digits and dashes")
        if not ORIGIN.fullmatch(bot.origin):
            raise ConfigError(f"[bots.{name}] origin: an https origin, no port and no path")
        if bot.owner not in bot.accounts:
            raise ConfigError(f"[bots.{name}] owner: must be one of its accounts")
        # [revoke] url reaches one bot, on this server; any other fetches its events itself.
        digest = bot.events_token_sha256
        if (digest == POSTED) != (bot.origin == cfg.grant.audience) \
                or (digest != POSTED and not DIGEST.fullmatch(digest)):
            raise ConfigError(f"[bots.{name}] events_token_sha256: \"{POSTED}\" for the bot at "
                              "[grant] audience, 64 lowercase hex digits for any other")
    digests = [b.events_token_sha256 for b in cfg.bots.values() if b.events_token_sha256 != POSTED]
    if len(set(digests)) != len(digests):
        raise ConfigError("[bots]: two bots have one events_token_sha256")
    origins = [bot.origin for bot in cfg.bots.values()]
    if len(set(origins)) != len(origins):
        raise ConfigError("[bots]: two bots have one origin")
    accounts = [account for bot in cfg.bots.values() for account in bot.accounts]
    if len(set(accounts)) != len(accounts):
        raise ConfigError("[bots]: an account is listed twice")
    if cfg.grant.audience not in origins:
        raise ConfigError("[grant] audience: must be the origin of one of [bots]")
    for where, audience in (("[grant] web_audience", cfg.grant.web_audience),
                            ("[live] proof_audience", cfg.live.proof_audience),
                            ("[broker] grant_audience", cfg.broker.grant_audience),
                            ("[places] proof_audience", cfg.places.proof_audience)):
        if not audience.startswith(cfg.grant.audience + "/"):
            raise ConfigError(f"{where}: must be a path under [grant] audience")


def _check(cfg: AuthConfig) -> None:
    try:
        loopback = ipaddress.ip_address(cfg.server.listen_host).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        raise ConfigError("[server] listen_host: must be a loopback address")
    if not MIN_CHALLENGE_BYTES <= cfg.passkey.challenge_bytes <= MAX_CHALLENGE_BYTES:
        raise ConfigError(f"[passkey] challenge_bytes: {MIN_CHALLENGE_BYTES} to "
                          f"{MAX_CHALLENGE_BYTES}")
    if not cfg.server.site_origin.startswith("https://") or cfg.server.site_origin.count("/") != 2:
        raise ConfigError("[server] site_origin: an https origin, no path")
    for key, values, known in (("site_routes", cfg.server.site_routes, ROUTES),
                               ("site_purposes", cfg.server.site_purposes, CHALLENGE_PURPOSES)):
        if len(set(values)) != len(values) or not set(values) <= set(known):
            raise ConfigError(f"[server] {key}: each of {', '.join(known)} at most once")
    if set(cfg.grant.clients) & set(cfg.grant.web_clients):
        raise ConfigError("[grant] web_clients: must not name an app client")
    if cfg.grant.web_audience == cfg.grant.audience:
        raise ConfigError("[grant] web_audience: must differ from audience")
    if cfg.live.proof_audience in (cfg.grant.audience, cfg.grant.web_audience):
        raise ConfigError("[live] proof_audience: must differ from both grant audiences")
    if cfg.live.enabled and not cfg.grant.web_enabled:
        raise ConfigError("[live] enabled: a Live proof is for the site, which needs web_enabled")
    if cfg.live.proof_lifetime_seconds > cfg.grant.lifetime_seconds:
        raise ConfigError("[live] proof_lifetime_seconds: at most [grant] lifetime_seconds")
    if cfg.broker.grant_audience in (cfg.grant.audience, cfg.grant.web_audience,
                                     cfg.live.proof_audience):
        raise ConfigError("[broker] grant_audience: must differ from every other audience")
    if cfg.broker.enabled and not cfg.grant.web_enabled:
        raise ConfigError("[broker] enabled: a broker grant is for the site, which needs "
                          "web_enabled")
    if cfg.broker.grant_lifetime_seconds > cfg.grant.lifetime_seconds:
        raise ConfigError("[broker] grant_lifetime_seconds: at most [grant] lifetime_seconds")
    if cfg.places.proof_audience in (cfg.grant.audience, cfg.grant.web_audience,
                                     cfg.live.proof_audience, cfg.broker.grant_audience):
        raise ConfigError("[places] proof_audience: must differ from every other audience")
    if cfg.places.enabled and not cfg.grant.web_enabled:
        raise ConfigError("[places] enabled: a places proof is for the site, which needs "
                          "web_enabled")
    if cfg.places.proof_lifetime_seconds > cfg.grant.lifetime_seconds:
        raise ConfigError("[places] proof_lifetime_seconds: at most [grant] lifetime_seconds")
    if cfg.site.grant_audience in (cfg.grant.audience, cfg.grant.web_audience,
                                   cfg.live.proof_audience, cfg.broker.grant_audience,
                                   cfg.places.proof_audience):
        raise ConfigError("[site] grant_audience: must differ from every other audience")
    if cfg.site.enabled and not cfg.grant.web_enabled:
        raise ConfigError("[site] enabled: a site grant comes with the site's sign-in, which "
                          "needs web_enabled")
    if cfg.site.grant_lifetime_seconds > cfg.grant.lifetime_seconds:
        raise ConfigError("[site] grant_lifetime_seconds: at most [grant] lifetime_seconds")
    _check_bots(cfg)
    if cfg.passkey.origin != f"https://{cfg.passkey.rp_id}":
        raise ConfigError("[passkey] origin: must be https://<rp_id>")
    if cfg.password.min_length > cfg.password.max_length:
        raise ConfigError("[password] min_length: above max_length")
    if not cfg.password.breach_check_url.startswith("https://"):
        raise ConfigError("[password] breach_check_url: must be https")
    for key, url in (("[revoke] url", cfg.revoke.url),
                     ("[self_recovery] notice_url", cfg.self_recovery.notice_url)):
        if not _loopback_url(url):
            raise ConfigError(f"{key}: http to a loopback address with its port")
    if (cfg.passkey.enabled or cfg.password.enabled) and not cfg.revoke.enabled:
        # A grant is never signed while a revoke waits; without the sender none is delivered.
        raise ConfigError("[revoke] enabled: sign-in needs revoke delivery on")
    if cfg.revoke.events_per_answer < 1:
        raise ConfigError("[revoke] events_per_answer: at least 1")
    if cfg.revoke.retry_seconds > cfg.revoke.max_retry_seconds:
        raise ConfigError("[revoke] retry_seconds: above max_retry_seconds")
    if cfg.email.resend_seconds > cfg.email.request_window_seconds:
        # The wait is read from the request log, which is kept for one window.
        raise ConfigError("[email] resend_seconds: at most request_window_seconds")
    for where, seconds in (("[email] notice_seconds", cfg.email.notice_seconds),
                           ("[reset] link_seconds", cfg.reset.link_seconds),
                           ("[self_recovery] start_link_seconds",
                            cfg.self_recovery.start_link_seconds),
                           ("[self_recovery] wait_seconds", cfg.self_recovery.wait_seconds),
                           ("[self_recovery] setup_link_seconds",
                            cfg.self_recovery.setup_link_seconds)):
        if seconds < MINUTE:  # no mail can be written for less (mailtext)
            raise ConfigError(f"{where}: at least {MINUTE}")
    if cfg.email.ses_connect_timeout_seconds + cfg.email.ses_read_timeout_seconds \
            >= cfg.email.claim_seconds:
        # One attempt must end inside its claim, or a second sender could take the same mail.
        raise ConfigError("[email] ses_read_timeout_seconds: connect plus read below "
                          "claim_seconds")
    if not SENDER.fullmatch(cfg.email.sender):
        raise ConfigError("[email] sender: one plain address")
    if not SENDER_NAME.fullmatch(cfg.email.sender_name) \
            or SENDER_NAME_BARRED & set(cfg.email.sender_name):
        raise ConfigError("[email] sender_name: plain ASCII words without quotes or brackets")
    if not REGION.fullmatch(cfg.email.ses_region):
        raise ConfigError("[email] ses_region: an AWS region name")
    if not MIN_HANDLE_BYTES <= cfg.recovery.handle_bytes <= MAX_HANDLE_BYTES:
        raise ConfigError(f"[recovery] handle_bytes: {MIN_HANDLE_BYTES} to {MAX_HANDLE_BYTES}")
    if cfg.recovery.code_bytes < MIN_CODE_BYTES:
        raise ConfigError(f"[recovery] code_bytes: at least {MIN_CODE_BYTES}")
    seen: dict[str, str] = {}
    for key, name in (("[secrets] data_key_variable", cfg.secrets.data_key_variable),
                      ("[recovery] codes_key_variable", cfg.recovery.codes_key_variable),
                      ("[grant] key_variable", cfg.grant.key_variable),
                      ("[revoke] token_variable", cfg.revoke.token_variable),
                      ("[email] ses_key_id_variable", cfg.email.ses_key_id_variable),
                      ("[email] ses_secret_variable", cfg.email.ses_secret_variable)):
        if name in seen:
            raise ConfigError(f"{key}: same variable as {seen[name]}")
        seen[name] = key
    if cfg.recovery.enabled:
        # The secret's handoff from the operator to the verified owner is not built yet.
        raise ConfigError("[recovery] enabled: the approval handoff is not available yet")
    if cfg.invite.enabled and not (cfg.passkey.enabled and cfg.password.enabled
                                   and cfg.totp.enabled and cfg.grant.web_enabled):
        # An invited account gets no grant until it has all three factors, set up on the site.
        raise ConfigError("[invite] enabled: needs [passkey], [password] and [totp] enabled and "
                          "[grant] web_enabled")
    if cfg.reset.enabled and not (cfg.email.enabled and cfg.password.enabled
                                  and cfg.totp.enabled and cfg.grant.web_enabled):
        raise ConfigError("[reset] enabled: needs [email], [password] and [totp] enabled and "
                          "[grant] web_enabled")
    if cfg.self_recovery.enabled and not (
            cfg.email.enabled and cfg.passkey.enabled and cfg.password.enabled
            and cfg.totp.enabled and cfg.grant.web_enabled):
        # It ends in a new setup of all three factors on the site.
        raise ConfigError("[self_recovery] enabled: needs [email], [passkey], [password] and "
                          "[totp] enabled and [grant] web_enabled")
    if not cfg.sync.socket_dir.startswith("/") or cfg.sync.socket_dir.endswith("/"):
        raise ConfigError("[sync] socket_dir: an absolute folder, no trailing /")
    if "/" in cfg.sync.socket_file or cfg.sync.socket_file in (".", ".."):
        raise ConfigError("[sync] socket_file: a plain file name")
    if len(f"{cfg.sync.socket_dir}/{cfg.sync.socket_file}".encode()) > SUN_PATH_MAX:
        raise ConfigError(f"[sync] socket_file: the socket path is over {SUN_PATH_MAX} bytes")
    if "/" in cfg.sync.enroll_socket_file or cfg.sync.enroll_socket_file in (
            ".", "..", cfg.sync.socket_file):
        raise ConfigError("[sync] enroll_socket_file: a plain file name, not socket_file")
    if len(f"{cfg.sync.socket_dir}/{cfg.sync.enroll_socket_file}".encode()) > SUN_PATH_MAX:
        raise ConfigError(f"[sync] enroll_socket_file: the socket path is over {SUN_PATH_MAX} "
                          "bytes")
    if cfg.sync.deployment != NO_DEPLOYMENT and not DEPLOYMENT.fullmatch(cfg.sync.deployment):
        raise ConfigError(f'[sync] deployment: "{NO_DEPLOYMENT}" or 32 lowercase hex digits')
    if not RECIPIENT.fullmatch(cfg.sync.recipient):
        raise ConfigError("[sync] recipient: lowercase letters, 1 to 32")
    if cfg.sync.enrollment_enabled and cfg.sync.deployment == NO_DEPLOYMENT:
        raise ConfigError("[sync] enrollment_enabled needs a deployment id")
    if not cfg.server.path_prefix.startswith("/") or cfg.server.path_prefix.endswith("/"):
        raise ConfigError("[server] path_prefix: starts with / and does not end with /")
