"""Outgoing mail: the message the club sends, and what happens when it fails."""
import logging
import uuid
from email.message import EmailMessage

import pytest

from app.api.v1.auth import email as mail
from app.core.config import settings


@pytest.fixture
def club_mail(monkeypatch):
    for key, value in {
        "MAIL_FROM": "noreply@allstarinlineskate.com",
        "MAIL_FROM_NAME": "ALLSTAR Inline Skate",
        "MAIL_REPLY_TO": "info@allstarinlineskate.com",
        "FRONTEND_URL": "https://dev.allstarinlineskate.com",
        "SMTP_HOST": "smtp.larksuite.com",
        "SMTP_PORT": 465,
        "SMTP_USER": "noreply@allstarinlineskate.com",
        "SMTP_PASSWORD": "secret",
        "SMTP_SSL": True,
        "SMTP_STARTTLS": False,
    }.items():
        monkeypatch.setattr(settings, key, value)


@pytest.fixture
def outbox(monkeypatch):
    sent: list[tuple[EmailMessage, dict]] = []

    async def fake_send(msg, **kwargs):
        sent.append((msg, kwargs))

    monkeypatch.setattr(mail.aiosmtplib, "send", fake_send)
    return sent


def _parts(msg: EmailMessage) -> tuple[str, str]:
    text = msg.get_body(("plain",)).get_content()
    html = msg.get_body(("html",)).get_content()
    return text, html


async def test_the_invitation_comes_from_noreply_and_replies_go_to_info(club_mail, outbox):
    await mail.send_invitation_email("ortu@example.com", "tok123")
    (msg, kwargs), = outbox

    assert msg["From"] == "ALLSTAR Inline Skate <noreply@allstarinlineskate.com>"
    assert msg["Reply-To"] == "info@allstarinlineskate.com"
    assert msg["To"] == "ortu@example.com"
    assert msg["Message-ID"].endswith("@allstarinlineskate.com>")
    assert msg["Subject"] == "Undangan ke aplikasi Klub ALLSTAR Inline Skate"

    text, html = _parts(msg)
    link = "https://dev.allstarinlineskate.com/accept-invitation?token=tok123"
    assert link in text and f'href="{link}"' in html
    assert "7 hari" in text and "Buat password" in html
    assert "invited" not in text.lower()  # the English template is gone
    assert "info@allstarinlineskate.com" in text and "info@allstarinlineskate.com" in html


async def test_it_logs_in_to_lark_over_ssl(club_mail, outbox):
    await mail.send_reset_email("ortu@example.com", "tok")
    (_, kwargs), = outbox
    assert kwargs == {
        "hostname": "smtp.larksuite.com", "port": 465,
        "username": "noreply@allstarinlineskate.com", "password": "secret",
        "use_tls": True, "start_tls": False, "timeout": 20,
    }


async def test_a_local_mail_catcher_needs_no_login(monkeypatch, outbox):
    monkeypatch.setattr(settings, "SMTP_USER", "")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "")
    monkeypatch.setattr(settings, "MAIL_REPLY_TO", "")
    await mail.send_verification_email("a@example.com", "tok")
    (msg, kwargs), = outbox
    assert kwargs["username"] is None and kwargs["password"] is None
    assert msg["Reply-To"] is None


async def test_html_escapes_what_it_shows(club_mail):
    msg = mail.build_message("a@example.com", "S", "<b>T</b>", ["a < b"], "Go", 'https://x/?a=1&b="2"', "n")
    _, html = _parts(msg)
    assert "&lt;b&gt;T&lt;/b&gt;" in html and "a &lt; b" in html
    assert 'href="https://x/?a=1&amp;b=&quot;2&quot;"' in html


async def test_reset_and_verification_wording(club_mail, outbox):
    await mail.send_reset_email("a@example.com", "r1")
    await mail.send_verification_email("a@example.com", "v1")
    reset, verify = (_parts(m)[0] for m, _ in outbox)
    assert "reset-password?token=r1" in reset and "1 jam" in reset
    assert "verify-email?token=v1" in verify and "24 jam" in verify


async def test_a_mail_failure_is_logged_and_the_answer_unchanged(async_client, create_test_user, monkeypatch, caplog):
    """Forgot-password answers the same whether or not the mail went out
    (no account probing), but the failure must reach the log."""
    email = f"lupa-{uuid.uuid4().hex[:6]}@example.com"
    await create_test_user(email=email)

    async def down(*_args, **_kwargs):
        raise ConnectionRefusedError("smtp down")

    monkeypatch.setattr(mail.aiosmtplib, "send", down)
    with caplog.at_level(logging.WARNING, logger="app.api.v1.auth.router"):
        res = await async_client.post("/api/v1/auth/forgot-password", json={"email": email})
    assert res.status_code == 200
    assert any("password reset email" in r.getMessage() and r.exc_info for r in caplog.records)


def test_ssl_and_starttls_together_are_refused_at_start_up():
    import pytest
    from pydantic import ValidationError

    from app.core.config import Settings

    with pytest.raises(ValidationError, match="exclusive"):
        Settings(SMTP_SSL=True, SMTP_STARTTLS=True)
    assert Settings(SMTP_SSL=True).SMTP_SSL is True
