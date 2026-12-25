from __future__ import annotations

import asyncio
import smtplib
import threading
from unittest.mock import MagicMock, patch

import pytest

from app.config.mail import (
    SMTPConnectionCheckError,
    SMTPEmailProvider,
    SMTPWorkerCapacityError,
    shutdown_admin_smtp_executor,
    send_email_via_smtp,
)


@pytest.mark.asyncio
async def test_smtp_health_check_uses_noop_and_never_sends_email() -> None:
    provider = SMTPEmailProvider(
        host="smtp.example.com",
        port=587,
        username="mailer",
        password="secret",
        from_email="noreply@example.com",
    )
    smtp_client = MagicMock()
    smtp_client.noop.return_value = (250, b"OK")

    with patch("app.config.mail.smtplib.SMTP") as smtp_factory:
        smtp_factory.return_value.__enter__.return_value = smtp_client
        result = await provider.health_check()

    assert result == {"status": "healthy", "check_type": "smtp_noop"}
    smtp_client.starttls.assert_called_once_with()
    smtp_client.login.assert_called_once_with("mailer", "secret")
    smtp_client.noop.assert_called_once_with()
    smtp_client.sendmail.assert_not_called()


@pytest.mark.asyncio
async def test_smtp_health_check_does_not_expose_rejected_credentials() -> None:
    provider = SMTPEmailProvider(
        host="smtp.example.com",
        port=587,
        username="mailer",
        password="private-password",
        from_email="noreply@example.com",
    )
    smtp_client = MagicMock()
    smtp_client.login.side_effect = smtplib.SMTPAuthenticationError(535, b"rejected")

    with patch("app.config.mail.smtplib.SMTP") as smtp_factory:
        smtp_factory.return_value.__enter__.return_value = smtp_client
        with pytest.raises(SMTPConnectionCheckError) as error:
            await provider.health_check()

    assert str(error.value) == "SMTP authentication was rejected."
    assert "private-password" not in str(error.value)


@pytest.mark.asyncio
async def test_smtp_provider_builds_message_and_sends_via_smtp() -> None:
    provider = SMTPEmailProvider(
        host="smtp.example.com",
        port=587,
        username="mailer",
        password="secret",
        from_email="noreply@example.com",
    )

    smtp_client = MagicMock()
    smtp_client.sendmail.return_value = {}

    with patch("app.config.mail.smtplib.SMTP") as smtp_factory:
        smtp_factory.return_value.__enter__.return_value = smtp_client
        result = await provider.send_email(
            to=["user@example.com"],
            subject="Welcome",
            body="Hello world",
            html_body="<p>Hello world</p>",
        )

    assert result["status"] == "sent"
    assert result["provider"] == "smtp"
    assert result["recipients"] == ["user@example.com"]
    smtp_client.sendmail.assert_called_once()


@pytest.mark.asyncio
async def test_smtp_provider_refusal_is_not_reported_as_success() -> None:
    provider = SMTPEmailProvider(
        host="smtp.example.com",
        port=587,
        from_email="noreply@example.com",
    )
    smtp_client = MagicMock()
    smtp_client.sendmail.return_value = {"user@example.com": (550, b"mailbox unavailable")}

    with patch("app.config.mail.smtplib.SMTP") as smtp_factory:
        smtp_factory.return_value.__enter__.return_value = smtp_client
        with pytest.raises(RuntimeError, match="refused one or more recipients"):
            await provider.send_email(
                to=["user@example.com"],
                subject="Notice",
                body="A notice.",
            )


def test_send_email_via_smtp_requires_configuration() -> None:
    provider = SMTPEmailProvider(host="", port=587)
    with pytest.raises(ValueError):
        provider.validate_config()

    with pytest.raises(ValueError):
        send_email_via_smtp(to=["user@example.com"], subject="Hi", body="Hello", host="", port=587)


@pytest.mark.asyncio
async def test_admin_worker_slot_is_held_until_thread_completes(monkeypatch: pytest.MonkeyPatch) -> None:
        import app.config.mail as mail

        slots = threading.BoundedSemaphore(1)
        monkeypatch.setattr(mail, "_ADMIN_SMTP_SLOTS", slots)
        provider = SMTPEmailProvider(
            host="smtp.example.com",
            port=587,
            from_email="noreply@example.com",
        )
        send_started = threading.Event()
        release_send = threading.Event()
        call_count = 0

        def controlled_send(*, recipients, message):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                send_started.set()
                release_send.wait(timeout=5)

        monkeypatch.setattr(provider, "_send_message_sync", controlled_send)

        first = asyncio.create_task(
            provider.send_email(
                to="recipient@example.com",
                subject="Admin",
                body="First",
                admin_campaign_execution=True,
            )
        )
        assert await asyncio.to_thread(send_started.wait, 5)

        with pytest.raises(RuntimeError) as capacity_error:
            await provider.send_email(
                to="recipient@example.com",
                subject="Admin",
                body="Capacity check",
                admin_campaign_execution=True,
            )
        assert isinstance(capacity_error.value.__cause__, SMTPWorkerCapacityError)

        release_send.set()
        await asyncio.wait_for(first, timeout=5)
        await asyncio.sleep(0)

        second = await provider.send_email(
            to="recipient@example.com",
            subject="Admin",
            body="Second",
            admin_campaign_execution=True,
        )
        assert second["status"] == "sent"
        assert call_count == 2


def test_admin_executor_shutdown_stops_accepting_new_work(monkeypatch: pytest.MonkeyPatch) -> None:
        import app.config.mail as mail

        class ControlledExecutor:
            def __init__(self):
                self.wait = None
                self.cancel_futures = None

            def shutdown(self, *, wait, cancel_futures):
                self.wait = wait
                self.cancel_futures = cancel_futures

        executor = ControlledExecutor()
        monkeypatch.setattr(mail, "_ADMIN_SMTP_EXECUTOR", executor)
        shutdown_admin_smtp_executor()
        assert executor.wait is False
        assert executor.cancel_futures is False
