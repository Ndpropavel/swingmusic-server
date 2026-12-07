"""
SMTP mailer: configuration from ENV, real SMTP round-trips against a local
test server, error mapping.
"""

import smtplib

import pytest

from swingmusic.lib import mailer
from tests.helpers.smtp_server import SmtpTestServer, free_port


def _env(port, **extra):
    env = {
        "SMTP_HOST": "127.0.0.1",
        "SMTP_PORT": str(port),
        "SMTP_SECURITY": "none",
        "SMTP_FROM": "music@example.com",
    }
    env.update(extra)
    return env


def test_not_configured_without_host():
    assert mailer.SmtpConfig.from_env({}) is None
    assert mailer.SmtpConfig.from_env({"SMTP_HOST": "  "}) is None


def test_send_mail_raises_when_unconfigured(monkeypatch):
    monkeypatch.delenv("SMTP_HOST", raising=False)
    assert mailer.is_configured() is False
    with pytest.raises(mailer.MailerNotConfigured):
        mailer.send_mail("a@b.co", "s", "b")


def test_config_defaults():
    cfg = mailer.SmtpConfig.from_env({"SMTP_HOST": "smtp.x", "SMTP_USER": "u@x.io"})
    assert (cfg.port, cfg.security, cfg.sender) == (587, "starttls", "u@x.io")

    ssl_cfg = mailer.SmtpConfig.from_env({"SMTP_HOST": "smtp.x", "SMTP_FROM": "a@x.io", "SMTP_SECURITY": "SSL"})
    assert (ssl_cfg.port, ssl_cfg.security) == (465, "ssl")


@pytest.mark.parametrize(
    "env",
    [
        {"SMTP_HOST": "h", "SMTP_FROM": "a@b.co", "SMTP_SECURITY": "tls13"},
        {"SMTP_HOST": "h", "SMTP_FROM": "a@b.co", "SMTP_PORT": "abc"},
        {"SMTP_HOST": "h"},  # no sender at all
    ],
)
def test_invalid_config(env):
    with pytest.raises(mailer.MailerNotConfigured):
        mailer.SmtpConfig.from_env(env)


def test_email_validation():
    assert mailer.is_valid_email(" Me@Example.COM ")
    assert mailer.normalize_email(" Me@Example.COM ") == "me@example.com"
    for bad in ("", "me", "me@", "@x.io", "a b@x.io", "a@x", "a" * 250 + "@x.io"):
        assert not mailer.is_valid_email(bad), bad


def test_round_trip_with_auth():
    with SmtpTestServer(credentials=("bot", "pw")) as srv:
        cfg = mailer.SmtpConfig.from_env(_env(srv.port, SMTP_USER="bot", SMTP_PASSWORD="pw"))
        sent = mailer.send_mail(["x@example.com", "Y@Example.com"], "Hello", "Body text", config=cfg)

    assert sent == 2
    [msg] = srv.messages
    assert msg["auth"] == ("bot", "pw")
    assert msg["from"] == "music@example.com"
    assert msg["to"] == ["x@example.com", "y@example.com"]
    assert "Subject: Hello" in msg["data"]
    assert "Body text" in msg["data"]


def test_subject_header_injection_is_flattened():
    with SmtpTestServer() as srv:
        cfg = mailer.SmtpConfig.from_env(_env(srv.port))
        mailer.send_mail("x@example.com", "Hi\r\nBcc: evil@example.com", "b", config=cfg)

    data = srv.messages[0]["data"]
    assert "\nBcc:" not in data
    assert "Subject: Hi Bcc: evil@example.com" in data


def test_partially_refused_recipients_are_counted():
    with SmtpTestServer(reject={"gone@example.com"}) as srv:
        cfg = mailer.SmtpConfig.from_env(_env(srv.port))
        sent = mailer.send_mail(["ok@example.com", "gone@example.com"], "s", "b", config=cfg)
    assert sent == 1


def test_wrong_password_maps_to_mailer_error():
    with SmtpTestServer(credentials=("bot", "pw")) as srv:
        cfg = mailer.SmtpConfig.from_env(_env(srv.port, SMTP_USER="bot", SMTP_PASSWORD="nope"))
        with pytest.raises(mailer.MailerError) as exc:
            mailer.send_mail("x@example.com", "s", "b", config=cfg)
    assert not isinstance(exc.value, mailer.MailerNotConfigured)
    assert srv.messages == []


def test_connection_refused_maps_to_mailer_error():
    cfg = mailer.SmtpConfig.from_env(_env(free_port(), SMTP_TIMEOUT="2"))
    with pytest.raises(mailer.MailerError):
        mailer.send_mail("x@example.com", "s", "b", config=cfg)


def test_invalid_recipient_rejected_before_connecting(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("must not connect")

    monkeypatch.setattr(smtplib, "SMTP", boom)
    cfg = mailer.SmtpConfig.from_env(_env(25))
    with pytest.raises(ValueError):
        mailer.send_mail(["ok@example.com", "not-an-email"], "s", "b", config=cfg)


def test_starttls_and_ssl_paths(monkeypatch):
    calls = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=None, context=None):
            calls.append((type(self).__name__, host, port))

        def starttls(self, context=None):
            calls.append("starttls")

        def login(self, u, p):
            calls.append(("login", u))

        def send_message(self, msg):
            return {}

        def quit(self):
            pass

    class FakeSSL(FakeSMTP):
        pass

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSSL)

    tls = mailer.SmtpConfig.from_env({"SMTP_HOST": "h", "SMTP_USER": "u@h.io", "SMTP_PASSWORD": "p"})
    mailer.send_mail("x@example.com", "s", "b", config=tls)
    assert calls == [("FakeSMTP", "h", 587), "starttls", ("login", "u@h.io")]

    calls.clear()
    ssl_cfg = mailer.SmtpConfig.from_env({"SMTP_HOST": "h", "SMTP_FROM": "a@h.io", "SMTP_SECURITY": "ssl"})
    mailer.send_mail("x@example.com", "s", "b", config=ssl_cfg)
    assert calls == [("FakeSSL", "h", 465)]
