"""The texts of the mail tickr-auth sends, in English and US Spanish, as a plain text and an HTML
part. The HTML (`mail.html`) is the site's mail design (tickr-web `templates/mail/base.html`): light
colours inline for clients that drop `<style>`, dark ones where the client follows the system,
images from the site's un-hashed static copies, which outlive its deploys.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from html import escape
from pathlib import Path
from string import Template
from typing import Any

PASSWORD_RESET = "password-reset"  # mail kinds; values: token, language
PASSWORD_CHANGED = "password-changed"  # values: language
RECOVERY_LINK = "recovery-link"  # values: token, wait (seconds), language
RECOVERY_STARTED = "recovery-started"  # values: token (to cancel), opens_at, apps, language
RECOVERY_READY = "recovery-ready"  # values: token (to set up), wait (seconds), language
RECOVERY_MAILS = (RECOVERY_LINK, RECOVERY_STARTED, RECOVERY_READY)  # end with the recovery
ENGLISH, SPANISH = "en", "es"
LANGUAGES = (ENGLISH, SPANISH)
NOON = 12  # the first hour of PM
HOUR, MINUTE = 3600, 60  # seconds
UNITS = {ENGLISH: {HOUR: ("hour", "hours"), MINUTE: ("minute", "minutes")},
         SPANISH: {HOUR: ("hora", "horas"), MINUTE: ("minuto", "minutos")}}
FONT = "-apple-system,BlinkMacSystemFont,'Segoe UI',Inter,Helvetica,Arial,sans-serif"
PAGE = Template(Path(__file__).with_name("mail.html").read_text("utf-8"))


DAYS = {ENGLISH: ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"),
        SPANISH: ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")}
MONTHS = {ENGLISH: ("January", "February", "March", "April", "May", "June", "July", "August",
                    "September", "October", "November", "December"),
          SPANISH: ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
                    "septiembre", "octubre", "noviembre", "diciembre")}


# Said only to an account whose signed-in apps are told of its recovery (`apps`).
APPS = {ENGLISH: "You can also cancel in any signed-in tickr.bot app, with Face ID or Touch ID. ",
        SPANISH: "También puedes cancelar en cualquier app de tickr.bot con la sesión iniciada, "
                 "con Face ID o Touch ID. "}


class Unwritable(Exception):
    """No mail can be written from this kind and these values."""


@dataclass(frozen=True)
class Message:
    subject: str
    text: str
    html: str


@dataclass(frozen=True)
class _Text:
    """One mail in one language. `$email` is the account's address, `$lasts` how long its link
    works."""
    heading: str  # also the subject
    content: str
    button: str
    note: str
    reason: str


@dataclass(frozen=True)
class _Kind:
    symbol: str  # static/web/mail/<symbol>-<theme>.png on the site
    path: str  # the button's page on the site; the token is in the fragment, which no log sees
    texts: dict[str, _Text]


KINDS = {
    PASSWORD_RESET: _Kind("lock", "/account/reset#$token", {
        ENGLISH: _Text(
            "Reset your tickr.bot password",
            "Open the link, enter the code from your authenticator app, and choose a new "
            "password.",
            "Reset password",
            "This link works once and expires in $lasts.",
            "Someone asked to reset the password of $email. Not you? Ignore this email: without "
            "your authenticator code nothing changes."),
        SPANISH: _Text(
            "Restablece tu contraseña de tickr.bot",
            "Abre el enlace, ingresa el código de tu app de autenticación y elige una "
            "contraseña nueva.",
            "Restablecer contraseña",
            "Este enlace funciona una sola vez y vence en $lasts.",
            "Alguien pidió restablecer la contraseña de $email. ¿No fuiste tú? Ignora este "
            "correo: sin el código de tu app de autenticación no cambia nada.")}),
    PASSWORD_CHANGED: _Kind("lock", "/login", {
        ENGLISH: _Text(
            "Your tickr.bot password was changed",
            "Your other devices are signed out. Your passkeys still work.",
            "Sign in",
            "Not you? Sign in with your passkey and set a new password under Security.",
            "You get this because the password of $email was changed."),
        SPANISH: _Text(
            "Tu contraseña de tickr.bot cambió",
            "Se cerró la sesión en tus otros dispositivos. Tus llaves de acceso siguen "
            "funcionando.",
            "Iniciar sesión",
            "¿No fuiste tú? Inicia sesión con tu llave de acceso y pon una contraseña nueva en "
            "Seguridad.",
            "Recibes esto porque la contraseña de $email cambió.")}),
    RECOVERY_LINK: _Kind("shield", "/account/recover#$token", {
        ENGLISH: _Text(
            "Start recovering your account",
            "Open the link to start. Your account opens for a new setup $wait later. Until "
            "then you can cancel.",
            "Start recovery",
            "This link works once and expires in $lasts.",
            "Someone asked to recover the account of $email. Not you? Ignore this email: nothing "
            "starts without the link."),
        SPANISH: _Text(
            "Empieza a recuperar tu cuenta",
            "Abre el enlace para empezar. Podrás configurar tu cuenta de nuevo $wait después. "
            "Hasta entonces puedes cancelar.",
            "Empezar la recuperación",
            "Este enlace funciona una sola vez y vence en $lasts.",
            "Alguien pidió recuperar la cuenta de $email. ¿No fuiste tú? Ignora este correo: sin "
            "el enlace no empieza nada.")}),
    RECOVERY_STARTED: _Kind("shield", "/account/recover/cancel#$token", {
        ENGLISH: _Text(
            "Your account recovery has started",
            "On $opens, anyone with this email can set up a new passkey and sign every device "
            "out. If that’s you, do nothing.",
            "It wasn’t me: cancel",
            "${apps}Signing in cancels it too, with your passkey or with your password and the "
            "code from your authenticator app.",
            "You get this because recovery was started for $email."),
        SPANISH: _Text(
            "Empezó la recuperación de tu cuenta",
            "El $opens, cualquiera que tenga este correo podrá crear una llave de acceso nueva y "
            "cerrar la sesión en todos los dispositivos. Si eres tú, no hagas nada.",
            "No fui yo: cancelar",
            "${apps}Iniciar sesión también la cancela, con tu llave de acceso o con tu contraseña "
            "y el código de tu app de autenticación.",
            "Recibes esto porque se inició la recuperación de $email.")}),
    RECOVERY_READY: _Kind("key", "/account/recover/setup#$token", {
        ENGLISH: _Text(
            "Set up your account again",
            "The wait of $wait is over. Create a new passkey, password and authenticator. Your "
            "old ones stop working when you create the new passkey.",
            "Set up again",
            "This link works once and expires in $lasts.",
            "You get this because recovery was started for $email $wait ago."),
        SPANISH: _Text(
            "Configura tu cuenta de nuevo",
            "La espera de $wait terminó. Crea una llave de acceso, una contraseña y un "
            "autenticador nuevos. Los anteriores dejan de funcionar cuando creas la "
            "llave de acceso nueva.",
            "Configurar de nuevo",
            "Este enlace funciona una sola vez y vence en $lasts.",
            "Recibes esto porque hace $wait se inició la recuperación de $email.")}),
}


def _moment(at: datetime, language: str) -> str:
    """A time in UTC, since the reader's zone is not known: "Friday, January 1 at 8:30 PM UTC"."""
    day, month = DAYS[language][at.weekday()], MONTHS[language][at.month - 1]
    clock = f"{at.strftime('%I:%M').lstrip('0')} {'AM' if at.hour < NOON else 'PM'} UTC"
    return f"{day}, {month} {at.day} at {clock}" if language == ENGLISH \
        else f"{day} {at.day} de {month} a las {clock}"


def _span(seconds: int, language: str) -> str:
    """A length of time in whole hours, or else in whole minutes, rounded down: "1 hour". One
    under a minute is a ValueError: nobody could use the mail."""
    unit = MINUTE if seconds % HOUR else HOUR
    count = seconds // unit
    if count < 1:
        raise ValueError("lasts under a minute")
    return f"{count} {UNITS[language][unit][count != 1]}"


def render(kind: str, email: str, values: dict[str, Any], origin: str) -> Message:
    """The mail of `kind` to `email`; its button opens a page of the site at `origin`. An unknown
    kind or language, or a value that is missing or no value of its sort, is Unwritable."""
    try:
        return _render(kind, email, values, origin)
    except (KeyError, TypeError, ValueError) as exc:
        raise Unwritable(kind) from exc


def _render(kind: str, email: str, values: dict[str, Any], origin: str) -> Message:
    mail = KINDS[kind]
    language = values["language"]
    text = mail.texts[language]
    known = {**values, "email": email, "lasts": _span(values["lasts"], language)}
    if "opens_at" in values:
        known["opens"] = _moment(datetime.fromtimestamp(values["opens_at"], UTC), language)
    if "apps" in values:
        known["apps"] = APPS[language] if values["apps"] else ""
    if "wait" in values:
        known["wait"] = _span(values["wait"], language)
    said = {name: Template(getattr(text, name)).substitute(known)
            for name in ("heading", "content", "button", "note", "reason")}
    url = origin + Template(mail.path).substitute(known)
    plain = (f"{said['heading']}\n\n{said['content']}\n\n{said['button']}: {url}\n\n"
             f"{said['note']}\n\n{said['reason']}\ntickr.bot\n")
    page = PAGE.substitute({name: escape(value) for name, value in said.items()},
                           language=language, url=escape(url), symbol=mail.symbol,
                           images=f"{origin}/static/web/mail", font=FONT)
    return Message(said["heading"], plain, page)
