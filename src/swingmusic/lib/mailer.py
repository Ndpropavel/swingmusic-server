"""
Outgoing e-mail over SMTP.

The SMTP server is configured only through environment variables, so no
credentials end up in the settings file or the database:

``SMTP_HOST``       host name of the SMTP server (required; unset = mail disabled)
``SMTP_PORT``       port, default 587 (465 when ``SMTP_SECURITY=ssl``)
``SMTP_USER``       login (optional; no AUTH when empty)
``SMTP_PASSWORD``   password for ``SMTP_USER``
``SMTP_FROM``       sender address, default ``SMTP_USER``
``SMTP_SECURITY``   ``starttls`` (default), ``ssl`` or ``none``
``SMTP_TIMEOUT``    socket timeout in seconds, default 15
"""

from __future__ import annotations

import os
import re
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MAX_EMAIL_LENGTH = 254
SECURITY_MODES = ("starttls", "ssl", "none")


class MailerError(Exception):
    """Sending failed (connection, auth or rejected recipients)."""


class MailerNotConfigured(MailerError):
    """``SMTP_HOST`` is not set."""


def normalize_email(value: str | None) -> str:
    return (value or "").strip().lower()


def is_valid_email(value: str | None) -> bool:
    value = normalize_email(value)
    return 0 < len(value) <= MAX_EMAIL_LENGTH and bool(EMAIL_RE.match(value))


@dataclass(frozen=True)
class SmtpConfig:
    host: str
    port: int
    user: str
    password: str
    sender: str
    security: str
    timeout: float

    @classmethod
    def from_env(cls, environ=None) -> "SmtpConfig | None":
        env = os.environ if environ is None else environ
        host = (env.get("SMTP_HOST") or "").strip()
        if not host:
            return None

        security = (env.get("SMTP_SECURITY") or "starttls").strip().lower()
        if security not in SECURITY_MODES:
            raise MailerNotConfigured(
                f"SMTP_SECURITY must be one of {', '.join(SECURITY_MODES)}"
            )

        default_port = 465 if security == "ssl" else 587
        try:
            port = int(env.get("SMTP_PORT") or default_port)
            timeout = float(env.get("SMTP_TIMEOUT") or 15)
        except ValueError as e:
            raise MailerNotConfigured(f"Invalid SMTP_PORT/SMTP_TIMEOUT: {e}") from e

        user = (env.get("SMTP_USER") or "").strip()
        sender = (env.get("SMTP_FROM") or user).strip()
        if not sender:
            raise MailerNotConfigured("SMTP_FROM (or SMTP_USER) must be set")

        return cls(
            host=host,
            port=port,
            user=user,
            password=env.get("SMTP_PASSWORD") or "",
            sender=sender,
            security=security,
            timeout=timeout,
        )


def get_config() -> SmtpConfig | None:
    return SmtpConfig.from_env()


def is_configured() -> bool:
    try:
        return get_config() is not None
    except MailerNotConfigured:
        return False


def _clean_header(value: str) -> str:
    # header injection guard: a subject must be a single line
    return " ".join((value or "").splitlines()).strip()


def build_message(
    config: SmtpConfig, to: list[str], subject: str, body: str
) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = formataddr(("Swing Music", config.sender))
    msg["To"] = ", ".join(to)
    msg["Subject"] = _clean_header(subject)
    msg["Message-ID"] = make_msgid(domain=config.sender.rpartition("@")[2] or None)
    msg.set_content(body or "")
    return msg


def _connect(config: SmtpConfig) -> smtplib.SMTP:
    if config.security == "ssl":
        return smtplib.SMTP_SSL(
            config.host,
            config.port,
            timeout=config.timeout,
            context=ssl.create_default_context(),
        )

    conn = smtplib.SMTP(config.host, config.port, timeout=config.timeout)
    if config.security == "starttls":
        conn.starttls(context=ssl.create_default_context())
    return conn


def send_mail(
    to: list[str] | str, subject: str, body: str, config: SmtpConfig | None = None
) -> int:
    """
    Sends one plain-text message to every address in ``to``.

    :return: number of accepted recipients.
    :raises MailerNotConfigured: SMTP is not configured.
    :raises MailerError: anything that went wrong while talking to the server.
    :raises ValueError: an invalid recipient address.
    """
    config = config or get_config()
    if config is None:
        raise MailerNotConfigured("SMTP_HOST is not set")

    recipients = [to] if isinstance(to, str) else list(to)
    recipients = [normalize_email(r) for r in recipients]
    if not recipients:
        raise ValueError("No recipients")
    for address in recipients:
        if not is_valid_email(address):
            raise ValueError(f"Invalid e-mail address: {address!r}")

    msg = build_message(config, recipients, subject, body)

    try:
        conn = _connect(config)
        try:
            if config.user:
                conn.login(config.user, config.password)
            refused = conn.send_message(msg) or {}
        finally:
            try:
                conn.quit()
            except (smtplib.SMTPException, OSError):
                pass
    except (smtplib.SMTPException, OSError) as e:
        raise MailerError(f"{type(e).__name__}: {e}") from e

    return len(recipients) - len(refused)
