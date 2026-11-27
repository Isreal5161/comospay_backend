from __future__ import annotations

import asyncio
import os
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.admin import Admin
from app.models.admin_notification_recipient_claim import AdminNotificationRecipientClaim
from app.models.notification import Notification
from app.models.user import User


TEST_PROJECT_REF = "dqptbbwbrrtfkjjhqbug"


def get_test_database_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not url.startswith("postgresql+asyncpg://"):
        pytest.skip("TEST_DATABASE_URL is not configured for PostgreSQL verification.")
    parsed = urlsplit(url)
    if parsed.hostname is None or "pooler.supabase.com" not in parsed.hostname:
        pytest.fail("TEST_DATABASE_URL must target the dedicated PostgreSQL test pooler.")
    if TEST_PROJECT_REF not in (parsed.username or ""):
        pytest.fail("TEST_DATABASE_URL does not identify the dedicated test project.")
    if os.environ.get("DATABASE_URL", "").strip():
        pytest.fail("DATABASE_URL must not be present during PostgreSQL concurrency tests.")
    return url


@pytest.mark.asyncio
async def test_concurrent_recipient_claim_accepts_only_one_campaign():
    url = get_test_database_url()
    engine = create_async_engine(url, pool_pre_ping=True, connect_args={"ssl": "require", "timeout": 15})
    factory = async_sessionmaker(engine, expire_on_commit=False)
    barrier = asyncio.Barrier(2)

    async with factory() as setup:
        suffix = uuid4().hex
        admin = Admin(
            email=f"claim-admin-{suffix}@example.test",
            role="admin",
            status="active",
            is_active=True,
        )
        recipient = User(
            email=f"claim-recipient-{suffix}@example.test",
            status="active",
            is_active=True,
            email_verified=True,
        )
        setup.add_all([admin, recipient])
        await setup.flush()

        notifications = [
            Notification(
                user_id=recipient.id,
                notification_type="admin_broadcast",
                category="admin",
                channel="email",
                status="uncertain",
                message=f"Campaign {index}",
                reference=f"admin-notification:{uuid4()}",
            )
            for index in range(2)
        ]
        setup.add_all(notifications)
        await setup.flush()
        recipient_id = recipient.id
        notification_ids = [notification.id for notification in notifications]
        await setup.commit()

    async def claim(notification_id):
        async with factory() as session:
            await barrier.wait()
            result = await session.execute(
                pg_insert(AdminNotificationRecipientClaim)
                .values(
                    recipient_user_id=recipient_id,
                    notification_id=notification_id,
                )
                .on_conflict_do_nothing(index_elements=["recipient_user_id"])
            )
            await session.commit()
            return result.rowcount

    try:
        rowcounts = await asyncio.gather(*(claim(notification_id) for notification_id in notification_ids))
        async with factory() as verify:
            claims = (await verify.execute(select(AdminNotificationRecipientClaim))).scalars().all()
            assert len(claims) == 1
            assert sum(rowcounts) == 1
            assert claims[0].recipient_user_id == recipient_id
            assert claims[0].notification_id in notification_ids
    finally:
        await engine.dispose()
