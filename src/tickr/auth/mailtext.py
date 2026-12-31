"""The texts of the mail tickr-auth sends, in English and US Spanish, as a plain text and an HTML
part. The HTML (`mail.html`) is the site's mail design (tickr-web `templates/mail/base.html`): light
colours inline for clients that drop `<style>`, dark ones where the client follows the system,
images from the site's un-hashed static copies, which outlive its deploys.
"""

from __future__ import annotations

from dataclasses import dataclass
from html import escape
from pathlib import Path
from string import Template
from typing import Any

PASSWORD_RESET = "password-reset"  # mail kinds; values: token, language
PASSWORD_CHANGED = "password-changed"  # values: language
ENGLISH, SPANISH = "en", "es"
LANGUAGES = (ENGLISH, SPANISH)
FONT = "-apple-system,BlinkMacSystemFont,'Segoe UI',Inter,Helvetica,Arial,sans-serif"
PAGE = Template(Path(__file__).with_name("mail.html").read_text("utf-8"))


@dataclass(frozen=True)
class Message:
    subject: str
    text: str
    html: str


@dataclass(frozen=True)
class _Text:
    """One mail in one language. `$email` is the account's address."""
    heading: str  # also the subject
    content: str
    button: str
    note: str
    reason: str


@dataclass(frozen=True)
class _Kind:
    symbol: str  # static/web/mail/<symbol>-<theme>.png on the site
    path: str  # the button's page on the site; $token is in the fragment, which no server or log sees
    texts: dict[str, _Text]


KINDS = {
    PASSWORD_RESET: _Kind("lock", "/account/reset#$token", {
        ENGLISH: _Text(
            "Reset your tickr.bot password",
            "Open the link, enter the code from your authenticator app, and choose a new "
            "password.",
            "Reset password",
            "This link works once and expires in 1 hour.",
            "Someone asked to reset the password of $email. Not you? Ignore this email: without "
            "your authenticator code nothing changes."),
        SPANISH: _Text(
            "Restablece tu contraseña de tickr.bot",
            "Abre el enlace, ingresa el código de tu app de autenticación y elige una "
            "contraseña nueva.",
            "Restablecer contraseña",
            "Este enlace funciona una sola vez y vence en 1 hora.",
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
}


def render(kind: str, email: str, values: dict[str, Any], origin: str) -> Message:
    """The mail of `kind` to `email`; its button opens a page of the site at `origin`."""
    mail = KINDS[kind]
    text = mail.texts[values["language"]]
    known = {**values, "email": email}
    said = {name: Template(getattr(text, name)).substitute(known)
            for name in ("heading", "content", "button", "note", "reason")}
    url = origin + Template(mail.path).substitute(known)
    plain = (f"{said['heading']}\n\n{said['content']}\n\n{said['button']}: {url}\n\n"
             f"{said['note']}\n\n{said['reason']}\ntickr.bot\n")
    page = PAGE.substitute({name: escape(value) for name, value in said.items()},
                           language=values["language"], url=escape(url), symbol=mail.symbol,
                           images=f"{origin}/static/web/mail", font=FONT)
    return Message(said["heading"], plain, page)
