from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from starlette.requests import Request
from starlette.responses import Response

from app.config.mail import SMTPEmailProvider, SMTPRecipientRefused, SMTPWorkerCapacityError
from app.config.settings import settings
from app.controllers.admin_controller import AdminController, NotificationBroadcastRequest
from app.database.base import Base
from app.models.admin import Admin
from app.models.admin_notification_recipient_claim import AdminNotificationRecipientClaim
from app.models.admin_notification_submission import AdminNotificationSubmission
from app.models.audit_log import AuditLog
from app.models.notification import Notification
from app.models.user import User
from app.models.wallet import Wallet
from app.repositories.admin_repository import AdminRepository
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.notification_repository import NotificationRepository
from app.services.admin.notifications import NotificationAdministrationService
from app.services.notification.email import EmailNotificationService
from app.services.notification.in_app import InAppNotificationService
from app.services.provider.failover import ProviderFailoverService
from app.services.provider_service import ProviderService
from app.utils.exceptions import AuthorizationException, ValidationException


_TEST_TABLES = [
    Admin.__table__,
    AdminNotificationSubmission.__table__,
    User.__table__,
    Wallet.__table__,
    Notification.__table__,
    AdminNotificationRecipientClaim.__table__,
    AuditLog.__table__,
]


@pytest_asyncio.fixture
async def notification_context():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as connection:
        await connection.run_sync(lambda sync_connection: Base.metadata.create_all(sync_connection, tables=_TEST_TABLES))

    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        admin = Admin(
            email="notification-admin@example.test",
            role="admin",
            status="active",
            is_active=True,
        )
        session.add(admin)
        await session.flush()
        service, repository, notification_service = _make_service(session)
        yield service, repository, session, admin, notification_service
    await engine.dispose()


def _make_service(session):
    repository = NotificationRepository(session)
    in_app_service = InAppNotificationService(repository=repository)
    notification_service = SimpleNamespace(
        create_notification=in_app_service.create_notification,
        send_email=None,
    )
    service = NotificationAdministrationService(
        notification_repository=repository,
        notification_service=notification_service,
        admin_repository=AdminRepository(session),
        audit_repository=AuditLogRepository(session),
        session=session,
    )
    return service, repository, notification_service


def _make_orchestrated_email_service(monkeypatch, *, timeout: float = 1.0):
    provider = SimpleNamespace(id=uuid4(), name="smtp", is_active=True)

    class ProviderRepository:
        async def get_provider_by_id(self, provider_id):
            return provider if provider_id == provider.id else None

        async def get_active_providers(self, **kwargs):
            return [provider]

    class Selector:
        def __init__(self):
            self.provider_repository = ProviderRepository()

        async def select_provider(self, **kwargs):
            return provider

        def _is_eligible(self, candidate, *, environment=None):
            return candidate.is_active

        def _ranking_key(self, candidate):
            return (0,)

    class Health:
        async def is_provider_healthy(self, **kwargs):
            return True

        async def record_failure(self, **kwargs):
            return None

        async def record_success(self, **kwargs):
            return None

    monkeypatch.setattr(settings, "mail_provider", "smtp")
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.test")
    monkeypatch.setattr(settings, "smtp_port", 587)
    monkeypatch.setattr(settings, "smtp_from_email", "noreply@example.test")
    selector = Selector()
    health = Health()
    failover = ProviderFailoverService(
        selector=selector,
        health_service=health,
        max_retries=3,
        provider_timeout_seconds=timeout,
        backoff_base_seconds=0,
        jitter_factor=0,
    )
    provider_service = ProviderService(
        selector=selector,
        health_service=health,
        failover_service=failover,
        provider_repository=selector.provider_repository,
    )
    return EmailNotificationService(provider_service=provider_service)


async def add_user(
    session,
    email: str,
    *,
    verified: bool = True,
    active: bool = True,
    status: str | None = None,
) -> User:
    user = User(
        email=email,
        email_verified=verified,
        is_active=active,
        status=status or ("active" if active else "inactive"),
        is_blocked=False,
        is_suspended=False,
    )
    session.add(user)
    await session.flush()
    return user


def admin_request(admin_id):
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/admin/notifications/broadcast",
            "headers": [],
        }
    )
    request.state.auth_user = SimpleNamespace(
        user_id=admin_id,
        identity_type="admin",
        role="admin",
    )
    return request


@pytest.mark.asyncio
async def test_recipient_audiences_filter_active_verified_and_wallet_users(notification_context):
    _, repository, session, _, _ = notification_context
    verified = await add_user(session, "verified@example.test", verified=True)
    unverified = await add_user(session, "unverified@example.test", verified=False)
    inactive = await add_user(session, "inactive@example.test", active=False)
    blocked = await add_user(session, "blocked@example.test")
    blocked.is_blocked = True
    wallet_user = await add_user(session, "wallet@example.test")
    session.add(
        Wallet(
            user_id=wallet_user.id,
            available_balance=Decimal("20.00"),
            status="active",
            is_active=True,
            is_frozen=False,
            is_suspended=False,
        )
    )
    await session.commit()

    all_users, all_count = await repository.get_broadcast_recipients(audience="All Users")
    verified_users, _ = await repository.get_broadcast_recipients(audience="Verified Users")
    unverified_users, _ = await repository.get_broadcast_recipients(audience="Unverified Users")
    inactive_users, _ = await repository.get_broadcast_recipients(audience="Inactive Users")
    balance_users, _ = await repository.get_broadcast_recipients(audience="Users with Wallet Balance")

    assert all_count == 3
    assert {row[0] for row in all_users} == {verified.id, unverified.id, wallet_user.id}
    assert {row[0] for row in verified_users} == {verified.id, wallet_user.id}
    assert {row[0] for row in unverified_users} == {unverified.id}
    assert {row[0] for row in inactive_users} == {inactive.id}
    assert {row[0] for row in balance_users} == {wallet_user.id}


@pytest.mark.asyncio
async def test_in_app_broadcast_persists_accurate_history_and_isolates_customer_inbox(notification_context):
    service, repository, session, admin, _ = notification_context
    await add_user(session, "first@example.test")
    await add_user(session, "second@example.test")
    await session.commit()
    admin_id = admin.id
    key = uuid4()

    result = await service.broadcast_notification(
        admin_id=admin_id,
        idempotency_key=key,
        title="Service update",
        message="A service update is available.",
        preview="Service update",
        notification_type="Broadcast",
        audience="All Users",
    )

    records = list((await session.execute(select(Notification))).scalars().all())
    assert result["status"] == "Created in-app"
    assert result["recipient_count"] == 2
    assert result["created_count"] == 2
    assert result["accepted_count"] == 0
    assert len({record.reference for record in records}) == 1
    assert all(record.status == "sent" for record in records)
    assert all(record.sent_at is not None and record.delivered_at is None for record in records)

    history = await service.list_notification_history(admin_id=admin_id, page=1, page_size=1)
    assert history["total"] == 1
    assert history["items"][0]["id"] == result["id"]
    assert history["items"][0]["audience"] == "All Users"
    assert history["items"][0]["created_count"] == 2
    assert history["items"][0]["status"] == "Created in-app"

    inbox, inbox_total = await repository.get_user_notifications(user_id=records[0].user_id)
    unread = await repository.get_unread_notifications(user_id=records[0].user_id)
    assert len(inbox) == inbox_total == 1
    assert len(unread) == 1


@pytest.mark.asyncio
async def test_network_audience_and_unavailable_channels_fail_explicitly(notification_context):
    service, _, _, admin, _ = notification_context

    with pytest.raises(ValidationException, match="specific network"):
        await service.broadcast_notification(
            admin_id=admin.id,
            idempotency_key=uuid4(),
            message="Network notice",
            notification_type="Broadcast",
            audience="Users by Network",
        )

    for notification_type, reason in (
        ("Push", "push-device tokens"),
        ("SMS", "SMS provider adapter"),
    ):
        with pytest.raises(ValidationException, match=reason):
            await service.broadcast_notification(
                admin_id=admin.id,
                idempotency_key=uuid4(),
                message="Notice",
                notification_type=notification_type,
                audience="All Users",
            )


@pytest.mark.asyncio
async def test_email_provider_acceptance_is_not_reported_as_delivery(notification_context):
    service, repository, session, admin, notification_service = notification_context
    first = await add_user(session, "first@example.test")
    second = await add_user(session, "second@example.test")
    recipient_ids = {first.id, second.id}
    first_id = first.id
    recipient_id_by_email = {
        "first@example.test": first.id,
        "second@example.test": second.id,
    }
    admin_id = admin.id
    await session.commit()

    pending_timestamps = []

    async def send_email(*, recipients, **kwargs):
        record = await session.scalar(
            select(Notification).where(
                Notification.user_id == recipient_id_by_email[recipients]
            )
        )
        pending_timestamps.append(record.sent_at)
        if recipients == "second@example.test":
            return {"status": "failed"}
        return {"status": "accepted"}

    notification_service.send_email = send_email
    key = uuid4()
    request_payload = {
        "admin_id": admin_id,
        "idempotency_key": key,
        "title": "Account notice",
        "message": "Your account notice.",
        "notification_type": "Email",
        "audience": "All Users",
    }
    result = await service.broadcast_notification(
        **request_payload,
    )

    records = list((await session.execute(select(Notification).order_by(Notification.user_id))).scalars().all())
    assert result["status"] == "Partially accepted"
    assert result["recipient_count"] == 2
    assert result["accepted_count"] == 1
    assert result["sent_count"] == 1
    assert result["failed_count"] == 1
    assert result["rejected_count"] == 0
    assert result["uncertain_count"] == 0
    assert pending_timestamps == [None, None]
    assert {record.user_id for record in records} == recipient_ids
    assert {record.status for record in records} == {"accepted", "failed"}
    accepted_record = next(record for record in records if record.status == "accepted")
    assert accepted_record.sent_at is not None
    assert accepted_record.delivered_at is None
    failed_record = next(record for record in records if record.status == "failed")
    assert failed_record.sent_at is None
    assert failed_record.delivered_at is None
    inbox, inbox_total = await repository.get_user_notifications(user_id=first_id)
    unread = await repository.get_unread_notifications(user_id=first_id)
    assert inbox == []
    assert inbox_total == 0
    assert unread == []
    replay = await service.broadcast_notification(**request_payload)
    assert replay["replayed"] is True
    assert replay["status"] == "Partially accepted"


@pytest.mark.asyncio
async def test_email_transport_timeout_is_uncertain_and_replay_does_not_resend(notification_context):
    service, _, session, admin, notification_service = notification_context
    await add_user(session, "uncertain@example.test")
    admin_id = admin.id
    await session.commit()
    send_count = 0

    async def send_email(**kwargs):
        nonlocal send_count
        send_count += 1
        raise TimeoutError("SMTP response timed out")

    notification_service.send_email = send_email
    payload = {
        "admin_id": admin_id,
        "idempotency_key": uuid4(),
        "title": "Potentially accepted",
        "message": "A message with uncertain status.",
        "notification_type": "Email",
        "audience": "All Users",
    }

    first = await service.broadcast_notification(**payload)
    replay = await service.broadcast_notification(**payload)

    assert first["status"] == "Outcome uncertain"
    assert first["accepted_count"] == 0
    assert first["failed_count"] == 0
    assert first["uncertain_count"] == 1
    assert replay["replayed"] is True
    assert replay["uncertain_count"] == 1
    assert send_count == 1
    record = await session.scalar(select(Notification))
    assert record.status == "uncertain"
    assert record.sent_at is None
    assert record.delivered_at is None


@pytest.mark.asyncio
async def test_admin_email_timeout_keeps_live_worker_isolated_and_recipient_claimed(notification_context, monkeypatch):
    service, _, session, admin, notification_service = notification_context
    user = await add_user(session, "orchestrated-timeout@example.test")
    user_id = user.id
    admin_id = admin.id
    await session.commit()

    email_service = _make_orchestrated_email_service(monkeypatch)
    notification_service.send_email = email_service.send_email
    send_started = threading.Event()
    release_send = threading.Event()
    send_finished = threading.Event()
    active_lock = threading.Lock()
    send_count = 0
    active_sends = 0
    maximum_active_sends = 0

    def blocked_smtp_send(self, *, recipients, message):
        nonlocal send_count, active_sends, maximum_active_sends
        assert threading.current_thread().name.startswith("admin-smtp")
        with active_lock:
            send_count += 1
            active_sends += 1
            maximum_active_sends = max(maximum_active_sends, active_sends)
        send_started.set()
        try:
            release_send.wait(timeout=2)
            raise TimeoutError("SMTP timed out after possible provider acceptance.")
        finally:
            with active_lock:
                active_sends -= 1
            send_finished.set()

    monkeypatch.setattr(SMTPEmailProvider, "_send_message_sync", blocked_smtp_send)
    payload = {
        "admin_id": admin_id,
        "idempotency_key": uuid4(),
        "title": "Timeout-safe campaign",
        "message": "Do not retry while SMTP may still be sending.",
        "notification_type": "Email",
        "audience": "All Users",
    }
    try:
        task = asyncio.create_task(service.broadcast_notification(**payload))
        assert await asyncio.to_thread(send_started.wait, 1)
        result = await task
        assert not send_finished.is_set()
        assert send_count == 1
        assert maximum_active_sends == 1
        assert result["status"] == "Outcome uncertain"
        assert result["uncertain_count"] == 1

        inspected = await service.get_notification_submission_status(
            admin_id=admin_id,
            idempotency_key=payload["idempotency_key"],
        )
        assert inspected["reconciliation_required"] is True
        assert inspected["uncertain_count"] == 1
        assert inspected["recipient_outcomes"][0]["recipient_id"] == str(user_id)
        assert inspected["recipient_outcomes"][0]["status"] == "uncertain"
        assert inspected["recipient_outcomes"][0]["provider_reference"] is None

        with pytest.raises(HTTPException) as conflict:
            await service.broadcast_notification(**{**payload, "idempotency_key": uuid4()})
        assert conflict.value.status_code == 409
        assert send_count == 1

        replay = await service.broadcast_notification(**payload)
        assert replay["uncertain_count"] == 1
        assert send_count == 1
    finally:
        release_send.set()
        await asyncio.to_thread(send_finished.wait, 1)


@pytest.mark.asyncio
async def test_admin_recipient_reconciliation_is_owner_scoped_audited_and_not_delivery(notification_context):
    service, repository, session, admin, notification_service = notification_context
    user = await add_user(session, "reconcile@example.test")
    user_id = user.id
    admin_id = admin.id
    await session.commit()
    send_count = 0

    async def uncertain_send(**kwargs):
        nonlocal send_count
        send_count += 1
        raise TimeoutError("SMTP response timed out after possible acceptance.")

    notification_service.send_email = uncertain_send
    payload = {
        "admin_id": admin_id,
        "idempotency_key": uuid4(),
        "title": "Reconcile provider outcome",
        "message": "Provider result is uncertain.",
        "notification_type": "Email",
        "audience": "All Users",
    }
    initial = await service.broadcast_notification(**payload)
    record = await session.scalar(select(Notification))

    other_admin = Admin(
        email="other-reconcile-admin@example.test",
        role="admin",
        status="active",
        is_active=True,
    )
    session.add(other_admin)
    await session.commit()
    with pytest.raises(HTTPException) as unauthorized:
        await service.reconcile_notification_recipient(
            admin_id=other_admin.id,
            idempotency_key=payload["idempotency_key"],
            notification_id=record.id,
            outcome="accepted",
            evidence_reference="provider-log-123",
        )
    assert unauthorized.value.status_code == 404

    resolved = await service.reconcile_notification_recipient(
        admin_id=admin_id,
        idempotency_key=payload["idempotency_key"],
        notification_id=record.id,
        outcome="accepted",
        evidence_reference="provider-log-123",
    )
    await session.refresh(record)
    assert resolved["recipient_outcomes"][0]["status"] == "accepted"
    assert resolved["recipient_outcomes"][0]["recipient_id"] == str(user_id)
    assert record.sent_at is not None
    assert record.delivered_at is None
    assert await session.get(AdminNotificationRecipientClaim, user_id) is None
    audit = await session.scalar(
        select(AuditLog).where(AuditLog.action == "admin.notification.recipient.reconciled")
    )
    assert audit is not None
    assert audit.resource_id == str(record.id)
    assert "provider-log-123" in audit.metadata_payload
    assert send_count == 1

    replay = await service.broadcast_notification(**payload)
    assert replay["replayed"] is True
    assert initial["accepted_count"] == 0
    assert replay["accepted_count"] == 1
    assert send_count == 1

    next_campaign = await service.broadcast_notification(
        **{
            **payload,
            "idempotency_key": uuid4(),
            "message": "A new intentional campaign after reconciliation.",
        }
    )
    assert next_campaign["uncertain_count"] == 1
    assert send_count == 2


@pytest.mark.asyncio
async def test_marking_pending_uncertain_keeps_recipient_claim_blocking(notification_context):
    service, _, session, admin, notification_service = notification_context
    user = await add_user(session, "pending-uncertain@example.test")
    key = uuid4()
    campaign_id = uuid4()
    submission = AdminNotificationSubmission(
        admin_id=admin.id,
        operation="admin.notification.broadcast",
        idempotency_key=str(key),
        payload_hash="c" * 64,
        campaign_id=campaign_id,
        status="processing",
    )
    record = Notification(
        user_id=user.id,
        notification_type="admin_broadcast",
        category="admin",
        title="Interrupted campaign",
        message="The worker outcome was interrupted.",
        channel="email",
        status="pending",
        reference=f"admin-notification:{campaign_id}",
        metadata_payload='{"admin_notification_type":"Email","audience":"All Users"}',
    )
    session.add_all(
        [
            submission,
            record,
            AdminNotificationRecipientClaim(
                recipient_user_id=user.id,
                notification_id=record.id,
            ),
        ]
    )
    await session.commit()

    with pytest.raises(ValidationException, match="Choose uncertain, accepted"):
        await service.reconcile_notification_recipient(
            admin_id=admin.id,
            idempotency_key=key,
            notification_id=record.id,
            outcome="delivered",
            evidence_reference="incident-456",
        )
    with pytest.raises(HTTPException) as pending_conflict:
        await service.reconcile_notification_recipient(
            admin_id=admin.id,
            idempotency_key=key,
            notification_id=record.id,
            outcome="accepted",
            evidence_reference="provider-log-456",
        )
    assert pending_conflict.value.status_code == 409

    status_result = await service.reconcile_notification_recipient(
        admin_id=admin.id,
        idempotency_key=key,
        notification_id=record.id,
        outcome="uncertain",
        evidence_reference="incident-456",
    )

    assert status_result["uncertain_count"] == 1
    assert status_result["reconciliation_required"] is True
    assert status_result["can_finalize"] is False
    assert status_result["recipient_outcomes"][0]["status"] == "uncertain"
    await session.refresh(record)
    assert record.sent_at is None
    assert record.delivered_at is None
    assert (await session.get(AdminNotificationRecipientClaim, user.id)) is not None
    assert notification_service.send_email is None

    with pytest.raises(HTTPException) as error:
        await service.broadcast_notification(
            admin_id=admin.id,
            idempotency_key=uuid4(),
            message="Must not send to unresolved recipient.",
            notification_type="Email",
            audience="All Users",
        )
    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_admin_smtp_capacity_rejection_does_not_block_regular_email(monkeypatch):
    class NoAdminSlots:
        def acquire(self, *, blocking):
            return False

    monkeypatch.setattr("app.config.mail._ADMIN_SMTP_SLOTS", NoAdminSlots())
    provider = SMTPEmailProvider(
        host="smtp.example.test",
        port=587,
        from_email="noreply@example.test",
    )
    with pytest.raises(RuntimeError) as capacity_error:
        await provider.send_email(
            to="recipient@example.test",
            subject="Admin campaign",
            body="No SMTP operation should start.",
            admin_campaign_execution=True,
        )
    assert isinstance(capacity_error.value.__cause__, SMTPWorkerCapacityError)

    send_started = threading.Event()

    def fake_regular_send(**kwargs):
        send_started.set()

    monkeypatch.setattr(provider, "_send_message_sync", fake_regular_send)
    result = await provider.send_email(
        to="recipient@example.test",
        subject="Transactional email",
        body="The regular SMTP path remains available.",
    )
    assert result["status"] == "sent"
    assert send_started.is_set()


@pytest.mark.asyncio
async def test_admin_email_smtp_refusal_is_rejected_not_uncertain(notification_context, monkeypatch):
    service, _, session, admin, notification_service = notification_context
    await add_user(session, "rejected-recipient@example.test")
    admin_id = admin.id
    await session.commit()

    email_service = _make_orchestrated_email_service(monkeypatch)
    notification_service.send_email = email_service.send_email

    def reject_smtp_send(self, *, recipients, message):
        raise SMTPRecipientRefused("SMTP provider refused recipient.")

    monkeypatch.setattr(SMTPEmailProvider, "_send_message_sync", reject_smtp_send)
    result = await service.broadcast_notification(
        admin_id=admin_id,
        idempotency_key=uuid4(),
        title="Rejected campaign",
        message="This provider refused the recipient.",
        notification_type="Email",
        audience="All Users",
    )

    record = await session.scalar(select(Notification))
    assert result["status"] == "Rejected"
    assert result["accepted_count"] == 0
    assert result["rejected_count"] == 1
    assert result["failed_count"] == 0
    assert result["uncertain_count"] == 0
    assert record.status == "rejected"
    assert record.sent_at is None
    assert record.delivered_at is None


@pytest.mark.asyncio
async def test_submission_inspection_reports_pending_without_resending(notification_context):
    service, _, session, admin, notification_service = notification_context
    user = await add_user(session, "pending-inspection@example.test")
    campaign_id = uuid4()
    key = uuid4()
    session.add(
        AdminNotificationSubmission(
            admin_id=admin.id,
            operation="admin.notification.broadcast",
            idempotency_key=str(key),
            payload_hash="a" * 64,
            campaign_id=campaign_id,
            status="processing",
        )
    )
    session.add(
        Notification(
            user_id=user.id,
            notification_type="admin_broadcast",
            category="admin",
            title="Pending campaign",
            message="Pending submission.",
            channel="email",
            status="pending",
            reference=f"admin-notification:{campaign_id}",
            metadata_payload='{"admin_notification_type":"Email","audience":"All Users"}',
            sent_at=None,
            delivered_at=None,
        )
    )
    await session.commit()

    status_result = await service.get_notification_submission_status(
        admin_id=admin.id,
        idempotency_key=key,
    )

    assert status_result["status"] == "Processing"
    assert status_result["pending_count"] == 1
    assert status_result["accepted_count"] == 0
    assert status_result["rejected_count"] == 0
    assert status_result["uncertain_count"] == 0
    assert status_result["reconciliation_required"] is False
    assert status_result["can_finalize"] is False
    assert status_result["recipient_outcomes"][0]["status"] == "pending"
    assert notification_service.send_email is None


@pytest.mark.asyncio
async def test_submission_inspection_is_scoped_to_authenticated_admin(notification_context):
    service, _, session, admin, _ = notification_context
    other_admin = Admin(
        email="other-inspection-admin@example.test",
        role="admin",
        status="active",
        is_active=True,
    )
    key = uuid4()
    session.add(other_admin)
    session.add(
        AdminNotificationSubmission(
            admin_id=admin.id,
            operation="admin.notification.broadcast",
            idempotency_key=str(key),
            payload_hash="b" * 64,
            campaign_id=uuid4(),
            status="processing",
        )
    )
    await session.commit()

    with pytest.raises(HTTPException) as error:
        await service.get_notification_submission_status(
            admin_id=other_admin.id,
            idempotency_key=key,
        )
    assert error.value.status_code == 404


@pytest.mark.asyncio
async def test_idempotent_replay_returns_original_outcome_and_conflicting_payload_is_rejected(notification_context):
    service, _, session, admin, _ = notification_context
    await add_user(session, "idempotent@example.test")
    admin_id = admin.id
    await session.commit()
    key = uuid4()
    original = {
        "admin_id": admin_id,
        "idempotency_key": key,
        "title": "Original",
        "message": "Same campaign request",
        "notification_type": "In-App",
        "audience": "All Users",
    }

    first = await service.broadcast_notification(**original)
    replay = await service.broadcast_notification(**original)
    assert replay["id"] == first["id"]
    assert replay["replayed"] is True
    assert await session.scalar(select(func.count(Notification.id))) == 1

    with pytest.raises(HTTPException) as error:
        await service.broadcast_notification(**{**original, "title": "Different payload"})
    assert error.value.status_code == 409
    assert await session.scalar(select(func.count(Notification.id))) == 1


@pytest.mark.asyncio
async def test_same_audience_payload_replays_original_membership_after_audience_changes(notification_context):
    service, repository, session, admin, _ = notification_context
    await add_user(session, "initial-audience@example.test")
    admin_id = admin.id
    await session.commit()
    payload = {
        "admin_id": admin_id,
        "idempotency_key": uuid4(),
        "title": "Audience snapshot",
        "message": "Replay the original submission.",
        "notification_type": "In-App",
        "audience": "All Users",
    }

    original = await service.broadcast_notification(**payload)
    await add_user(session, "later-audience@example.test")
    await session.commit()

    replay = await service.broadcast_notification(**payload)

    assert replay["id"] == original["id"]
    assert replay["replayed"] is True
    assert replay["recipient_count"] == 1
    assert await session.scalar(select(func.count(Notification.id))) == 1


@pytest.mark.asyncio
async def test_idempotency_keys_are_scoped_to_the_authenticated_admin(notification_context):
    service, _, session, admin, _ = notification_context
    await add_user(session, "scope@example.test")
    other_admin = Admin(
        email="other-notification-admin@example.test",
        role="admin",
        status="active",
        is_active=True,
    )
    session.add(other_admin)
    await session.commit()

    key = uuid4()
    admin_id = admin.id
    other_admin_id = other_admin.id
    payload = {
        "idempotency_key": key,
        "title": "Same request",
        "message": "Same content",
        "notification_type": "In-App",
        "audience": "All Users",
    }
    first = await service.broadcast_notification(admin_id=admin_id, **payload)
    second = await service.broadcast_notification(admin_id=other_admin_id, **payload)
    assert first["id"] != second["id"]
    assert await session.scalar(select(func.count(AdminNotificationSubmission.id))) == 2


@pytest.mark.asyncio
async def test_history_pagination_is_bounded_and_deterministic(notification_context):
    service, _, session, admin, _ = notification_context
    await add_user(session, "pagination@example.test")
    admin_id = admin.id
    await session.commit()

    first = await service.broadcast_notification(
        admin_id=admin_id,
        idempotency_key=uuid4(),
        message="Same intentional content",
        notification_type="In-App",
        audience="All Users",
    )
    second = await service.broadcast_notification(
        admin_id=admin_id,
        idempotency_key=uuid4(),
        message="Same intentional content",
        notification_type="In-App",
        audience="All Users",
    )

    page_one = await service.list_notification_history(admin_id=admin_id, page=1, page_size=1)
    page_two = await service.list_notification_history(admin_id=admin_id, page=2, page_size=1)
    assert page_one["total"] == 2
    assert len(page_one["items"]) == len(page_two["items"]) == 1
    assert page_one["items"][0]["id"] != page_two["items"][0]["id"]
    assert {page_one["items"][0]["id"], page_two["items"][0]["id"]} == {first["id"], second["id"]}


@pytest.mark.asyncio
async def test_legacy_email_sent_status_is_shown_as_provider_acceptance(notification_context):
    service, _, session, admin, _ = notification_context
    user = await add_user(session, "legacy-email@example.test")
    session.add(
        Notification(
            user_id=user.id,
            notification_type="admin_broadcast",
            category="admin",
            title="Legacy campaign",
            message="Previously accepted by SMTP.",
            channel="email",
            status="sent",
            reference="admin-notification:legacy-campaign",
            metadata_payload='{"admin_notification_type":"Email","audience":"All Users"}',
            sent_at=datetime.now(timezone.utc),
        )
    )
    await session.commit()

    history = await service.list_notification_history(admin_id=admin.id, page=1, page_size=10)

    assert history["items"][0]["status"] == "Accepted by email provider"
    assert history["items"][0]["accepted_count"] == 1
    assert history["items"][0]["uncertain_count"] == 0


@pytest.mark.asyncio
async def test_ineligible_explicit_recipient_is_rejected_without_persisting(notification_context):
    service, _, session, admin, _ = notification_context
    inactive = await add_user(session, "inactive-recipient@example.test", active=False)
    await session.commit()

    with pytest.raises(ValidationException, match="missing or ineligible"):
        await service.broadcast_notification(
            admin_id=admin.id,
            idempotency_key=uuid4(),
            message="Do not send",
            notification_type="In-App",
            recipients=[inactive.id],
        )
    assert await session.scalar(select(func.count(Notification.id))) == 0
    assert await session.scalar(select(func.count(AdminNotificationSubmission.id))) == 0


@pytest.mark.asyncio
async def test_concurrent_duplicate_email_submission_does_not_send_twice(tmp_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'notification-idempotency.sqlite'}",
        connect_args={"timeout": 5},
    )
    async with engine.begin() as connection:
        await connection.run_sync(lambda sync_connection: Base.metadata.create_all(sync_connection, tables=_TEST_TABLES))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    send_started = asyncio.Event()
    release_send = asyncio.Event()
    send_count = 0

    async with factory() as setup_session:
        admin = Admin(
            email="concurrent-admin@example.test",
            role="admin",
            status="active",
            is_active=True,
        )
        setup_session.add(admin)
        await add_user(setup_session, "concurrent@example.test")
        await setup_session.commit()
        admin_id = admin.id

    async def delayed_send(**kwargs):
        nonlocal send_count
        send_count += 1
        send_started.set()
        await release_send.wait()
        return {"status": "accepted"}

    payload = {
        "admin_id": admin_id,
        "idempotency_key": uuid4(),
        "title": "Concurrent campaign",
        "message": "One send only",
        "notification_type": "Email",
        "audience": "All Users",
    }
    try:
        async with factory() as first_session, factory() as second_session:
            first_service, _, first_notifications = _make_service(first_session)
            second_service, _, _ = _make_service(second_session)
            first_notifications.send_email = delayed_send
            first_task = asyncio.create_task(first_service.broadcast_notification(**payload))
            await send_started.wait()
            duplicate = await second_service.broadcast_notification(**payload)
            assert duplicate["status"] == "Processing"
            assert duplicate["replayed"] is True
            release_send.set()
            first_result = await first_task
            assert first_result["status"] == "Accepted by email provider"

        async with factory() as verify_session:
            assert await verify_session.scalar(select(func.count(Notification.id))) == 1
            assert await verify_session.scalar(select(func.count(AdminNotificationSubmission.id))) == 1
            submission = await verify_session.scalar(select(AdminNotificationSubmission))
            assert submission.status == "completed"
        assert send_count == 1

        async with factory() as recovery_session:
            submission = await recovery_session.scalar(select(AdminNotificationSubmission))
            submission_id = submission.id
            submission.status = "processing"
            submission.response_payload = None
            await recovery_session.commit()
            recovery_service, _, _ = _make_service(recovery_session)
            inspected = await recovery_service.get_notification_submission_status(
                admin_id=admin_id,
                idempotency_key=payload["idempotency_key"],
            )
            assert inspected["submission_status"] == "processing"
            assert inspected["can_finalize"] is True
            assert inspected["pending_count"] == 0
            assert inspected["uncertain_count"] == 0
            recovered = await recovery_service.broadcast_notification(**payload)
            assert recovered["replayed"] is True
            assert recovered["status"] == "Accepted by email provider"
            reloaded_submission = await recovery_session.get(AdminNotificationSubmission, submission_id)
            assert reloaded_submission.status == "completed"
        assert send_count == 1
    finally:
        release_send.set()
        await engine.dispose()


@pytest.mark.asyncio
async def test_simultaneous_same_key_reservation_has_one_database_winner(tmp_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'simultaneous-notification-reservation.sqlite'}",
        connect_args={"timeout": 5},
    )
    async with engine.begin() as connection:
        await connection.run_sync(lambda sync_connection: Base.metadata.create_all(sync_connection, tables=_TEST_TABLES))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as setup_session:
        admin = Admin(
            email="simultaneous-reservation-admin@example.test",
            role="admin",
            status="active",
            is_active=True,
        )
        setup_session.add(admin)
        await setup_session.commit()
        admin_id = admin.id

    key = str(uuid4())
    barrier = asyncio.Barrier(2)

    async def reserve(campaign_id):
        async with factory() as session:
            await barrier.wait()
            submission, claimed = await NotificationRepository(session).reserve_admin_notification_submission(
                admin_id=admin_id,
                operation="admin.notification.broadcast",
                idempotency_key=key,
                payload_hash="d" * 64,
                campaign_id=campaign_id,
            )
            await session.commit()
            return submission.id, claimed

    try:
        results = await asyncio.gather(reserve(uuid4()), reserve(uuid4()))
        assert sum(1 for _, claimed in results if claimed) == 1
        assert results[0][0] == results[1][0]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_broadcast_controller_uses_authenticated_admin_not_supplied_id():
    authenticated_admin_id = uuid4()
    supplied_admin_id = uuid4()

    class Service:
        received_admin_id = None

        async def broadcast_notification(self, **payload):
            self.received_admin_id = payload["admin_id"]
            return {"status": "Created in-app"}

    service = Service()
    controller = AdminController(admin_service=service)
    response = await controller.broadcast_notification(
        NotificationBroadcastRequest(
            message="Notice",
            notification_type="Broadcast",
            audience="All Users",
        ),
        admin_id=supplied_admin_id,
        request=admin_request(authenticated_admin_id),
        idempotency_key=uuid4(),
        response=Response(),
    )

    assert service.received_admin_id == authenticated_admin_id
    assert response["data"]["status"] == "Created in-app"


@pytest.mark.asyncio
async def test_inactive_admin_cannot_broadcast(notification_context):
    service, _, session, admin, _ = notification_context
    admin.status = "inactive"
    await session.commit()

    with pytest.raises(AuthorizationException):
        await service.broadcast_notification(
            admin_id=admin.id,
            idempotency_key=uuid4(),
            message="Notice",
            notification_type="Broadcast",
            audience="All Users",
        )
