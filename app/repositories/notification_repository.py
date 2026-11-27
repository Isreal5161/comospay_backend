from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import and_, case, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.admin_notification_recipient_claim import AdminNotificationRecipientClaim
from app.models.admin_notification_submission import AdminNotificationSubmission
from app.models.notification import Notification
from app.models.user import User
from app.models.wallet import Wallet


class NotificationRepository:
    """Repository for database access to notification records."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create_notification(self, notification: Notification) -> Notification:
        """Create and persist a new notification record."""
        self.session.add(notification)
        await self.session.flush()
        await self.session.refresh(notification)
        return notification

    async def get_by_id(self, notification_id: UUID) -> Notification | None:
        """Retrieve a notification by primary key."""
        result = await self.session.execute(select(Notification).where(Notification.id == notification_id))
        return result.scalar_one_or_none()

    async def get_user_notifications(
        self,
        *,
        user_id: UUID,
        page: int = 1,
        page_size: int = 20,
        order_by: str = "created_at",
        descending: bool = True,
    ) -> tuple[list[Notification], int]:
        """Retrieve paginated notifications for a user."""
        if page < 1:
            page = 1
        if page_size < 1:
            page_size = 20

        query = select(Notification).where(
            Notification.user_id == user_id,
            Notification.channel == "in_app",
        )
        count_result = await self.session.execute(
            select(func.count(Notification.id)).where(
                Notification.user_id == user_id,
                Notification.channel == "in_app",
            )
        )
        total = int(count_result.scalar_one() or 0)

        order_column = getattr(Notification, order_by, Notification.created_at)
        if descending:
            order_column = order_column.desc()

        result = await self.session.execute(
            query.order_by(order_column).offset((page - 1) * page_size).limit(page_size)
        )
        notifications = list(result.scalars().all())
        return notifications, total

    async def get_broadcast_recipients(
        self,
        *,
        audience: str,
        page: int = 1,
        page_size: int = 100,
    ) -> tuple[list[tuple[UUID, str, str | None]], int]:
        """Return a bounded page of eligible recipients for a supported audience."""
        query = select(User.id, User.email, User.phone)
        eligible = (
            User.is_blocked.is_(False)
            & User.is_suspended.is_(False)
        )

        if audience == "Inactive Users":
            query = query.where(
                eligible,
                or_(
                    User.is_active.is_(False),
                    func.lower(User.status).in_(("inactive", "disabled", "deactivated")),
                ),
            )
        else:
            query = query.where(
                eligible,
                User.is_active.is_(True),
                func.lower(User.status) == "active",
            )
            if audience == "Verified Users":
                query = query.where(User.email_verified.is_(True))
            elif audience == "Unverified Users":
                query = query.where(User.email_verified.is_(False))
            elif audience == "Users with Wallet Balance":
                query = (
                    query.join(Wallet, Wallet.user_id == User.id)
                    .where(
                        Wallet.available_balance > 0,
                        Wallet.is_active.is_(True),
                        Wallet.is_frozen.is_(False),
                        Wallet.is_suspended.is_(False),
                        func.lower(Wallet.status) == "active",
                    )
                    .distinct()
                )
            elif audience != "All Users":
                raise ValueError(f"Unsupported notification audience: {audience}")

        count_result = await self.session.execute(
            select(func.count()).select_from(query.order_by(None).subquery())
        )
        total = int(count_result.scalar_one() or 0)
        result = await self.session.execute(
            query.order_by(User.id).offset((page - 1) * page_size).limit(page_size)
        )
        return [
            (row.id, row.email, row.phone)
            for row in result.all()
        ], total

    async def get_explicit_broadcast_recipients(
        self,
        *,
        user_ids: list[UUID],
    ) -> list[tuple[UUID, str, str | None]]:
        """Resolve explicit IDs to eligible users without exposing their full records."""
        if not user_ids:
            return []
        result = await self.session.execute(
            select(User.id, User.email, User.phone)
            .where(
                User.id.in_(user_ids),
                User.is_active.is_(True),
                func.lower(User.status) == "active",
                User.is_blocked.is_(False),
                User.is_suspended.is_(False),
            )
            .order_by(User.id)
        )
        return [(row.id, row.email, row.phone) for row in result.all()]

    async def list_admin_campaigns(
        self,
        *,
        page: int = 1,
        page_size: int = 50,
    ) -> tuple[list[dict[str, object]], int]:
        """Return aggregated, paginated history for admin-created notification campaigns."""
        campaign_refs = (
            select(Notification.reference)
            .where(
                Notification.category == "admin",
                Notification.reference.like("admin-notification:%"),
            )
            .group_by(Notification.reference)
        )
        count_result = await self.session.execute(
            select(func.count()).select_from(campaign_refs.subquery())
        )
        total = int(count_result.scalar_one() or 0)
        accepted_count = func.sum(
            case(
                (
                    and_(
                        Notification.channel == "email",
                        Notification.status.in_(("accepted", "sent")),
                    ),
                    1,
                ),
                else_=0,
            )
        )
        created_count = func.sum(case((Notification.channel == "in_app", 1), else_=0))
        failed_count = func.sum(case((Notification.status == "failed", 1), else_=0))
        rejected_count = func.sum(case((Notification.status == "rejected", 1), else_=0))
        uncertain_count = func.sum(case((Notification.status == "uncertain", 1), else_=0))
        pending_count = func.sum(case((Notification.status == "pending", 1), else_=0))
        created_at = func.min(Notification.created_at)
        accepted_at = func.max(
            case(
                (
                    and_(
                        Notification.channel == "email",
                        Notification.status.in_(("accepted", "sent")),
                    ),
                    Notification.sent_at,
                ),
                else_=None,
            )
        )

        result = await self.session.execute(
            select(
                Notification.reference,
                func.max(Notification.title).label("title"),
                func.max(Notification.channel).label("channel"),
                func.max(Notification.metadata_payload).label("metadata_payload"),
                created_at.label("created_at"),
                accepted_at.label("accepted_at"),
                func.count(Notification.id).label("recipient_count"),
                accepted_count.label("accepted_count"),
                created_count.label("created_count"),
                failed_count.label("failed_count"),
                rejected_count.label("rejected_count"),
                uncertain_count.label("uncertain_count"),
                pending_count.label("pending_count"),
            )
            .where(
                Notification.category == "admin",
                Notification.reference.like("admin-notification:%"),
            )
            .group_by(Notification.reference)
            .order_by(created_at.desc(), Notification.reference.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        campaigns: list[dict[str, object]] = []
        for row in result.all():
            campaigns.append(
                {
                    "reference": row.reference,
                    "title": row.title,
                    "channel": row.channel,
                    "metadata_payload": row.metadata_payload,
                    "created_at": row.created_at,
                    "accepted_at": row.accepted_at,
                    "recipient_count": int(row.recipient_count or 0),
                    "accepted_count": int(row.accepted_count or 0),
                    "created_count": int(row.created_count or 0),
                    "failed_count": int(row.failed_count or 0),
                    "rejected_count": int(row.rejected_count or 0),
                    "uncertain_count": int(row.uncertain_count or 0),
                    "pending_count": int(row.pending_count or 0),
                }
            )
        return campaigns, total

    async def get_admin_campaign(self, *, reference: str) -> dict[str, object] | None:
        """Return current durable counts for a single admin campaign."""
        accepted_count = func.sum(
            case(
                (
                    and_(
                        Notification.channel == "email",
                        Notification.status.in_(("accepted", "sent")),
                    ),
                    1,
                ),
                else_=0,
            )
        )
        created_count = func.sum(case((Notification.channel == "in_app", 1), else_=0))
        failed_count = func.sum(case((Notification.status == "failed", 1), else_=0))
        rejected_count = func.sum(case((Notification.status == "rejected", 1), else_=0))
        uncertain_count = func.sum(case((Notification.status == "uncertain", 1), else_=0))
        pending_count = func.sum(case((Notification.status == "pending", 1), else_=0))
        result = await self.session.execute(
            select(
                Notification.reference,
                func.max(Notification.title).label("title"),
                func.max(Notification.channel).label("channel"),
                func.max(Notification.metadata_payload).label("metadata_payload"),
                func.min(Notification.created_at).label("created_at"),
                func.max(
                    case(
                        (
                            and_(
                                Notification.channel == "email",
                                Notification.status.in_(("accepted", "sent")),
                            ),
                            Notification.sent_at,
                        ),
                        else_=None,
                    )
                ).label("accepted_at"),
                func.count(Notification.id).label("recipient_count"),
                accepted_count.label("accepted_count"),
                created_count.label("created_count"),
                failed_count.label("failed_count"),
                rejected_count.label("rejected_count"),
                uncertain_count.label("uncertain_count"),
                pending_count.label("pending_count"),
            )
            .where(
                Notification.category == "admin",
                Notification.reference == reference,
            )
            .group_by(Notification.reference)
        )
        row = result.one_or_none()
        if row is None:
            return None
        return {
            "reference": row.reference,
            "title": row.title,
            "channel": row.channel,
            "metadata_payload": row.metadata_payload,
            "created_at": row.created_at,
            "accepted_at": row.accepted_at,
            "recipient_count": int(row.recipient_count or 0),
            "accepted_count": int(row.accepted_count or 0),
            "created_count": int(row.created_count or 0),
            "failed_count": int(row.failed_count or 0),
            "rejected_count": int(row.rejected_count or 0),
            "uncertain_count": int(row.uncertain_count or 0),
            "pending_count": int(row.pending_count or 0),
        }

    async def get_admin_campaign_recipient_outcomes(
        self,
        *,
        reference: str,
        limit: int = 5000,
    ) -> list[dict[str, object]]:
        result = await self.session.execute(
            select(
                Notification.id,
                Notification.user_id,
                Notification.status,
                Notification.sent_at,
                Notification.delivered_at,
                Notification.provider_reference,
            )
            .where(
                Notification.category == "admin",
                Notification.channel == "email",
                Notification.reference == reference,
            )
            .order_by(Notification.created_at, Notification.id)
            .limit(limit)
        )
        return [
            {
                "notification_id": str(row.id),
                "recipient_id": str(row.user_id),
                "status": row.status,
                "accepted_at": row.sent_at if row.status in {"accepted", "sent"} else None,
                "delivered_at": row.delivered_at,
                "provider_reference": row.provider_reference,
            }
            for row in result.all()
        ]

    async def reserve_admin_notification_submission(
        self,
        *,
        admin_id: UUID,
        operation: str,
        idempotency_key: str,
        payload_hash: str,
        campaign_id: UUID,
    ) -> tuple[AdminNotificationSubmission, bool]:
        """Atomically claim a key, returning its existing record on duplicate requests."""
        dialect = self.session.get_bind().dialect.name
        values = {
            "admin_id": admin_id,
            "operation": operation,
            "idempotency_key": idempotency_key,
            "payload_hash": payload_hash,
            "campaign_id": campaign_id,
            "status": "processing",
        }
        if dialect == "postgresql":
            statement = pg_insert(AdminNotificationSubmission).values(**values)
        elif dialect == "sqlite":
            statement = sqlite_insert(AdminNotificationSubmission).values(**values)
        else:
            raise RuntimeError("Durable notification idempotency is not configured for this database.")

        statement = statement.on_conflict_do_nothing(
            index_elements=["admin_id", "operation", "idempotency_key"]
        )
        insert_result = await self.session.execute(statement)
        submission_result = await self.session.execute(
            select(AdminNotificationSubmission).where(
                AdminNotificationSubmission.admin_id == admin_id,
                AdminNotificationSubmission.operation == operation,
                AdminNotificationSubmission.idempotency_key == idempotency_key,
            )
        )
        return submission_result.scalar_one(), insert_result.rowcount == 1

    async def get_admin_notification_submission(
        self,
        *,
        admin_id: UUID,
        operation: str,
        idempotency_key: str,
    ) -> AdminNotificationSubmission | None:
        result = await self.session.execute(
            select(AdminNotificationSubmission).where(
                AdminNotificationSubmission.admin_id == admin_id,
                AdminNotificationSubmission.operation == operation,
                AdminNotificationSubmission.idempotency_key == idempotency_key,
            )
        )
        return result.scalar_one_or_none()

    async def complete_admin_notification_submission(
        self,
        *,
        submission_id: UUID,
        response_payload: str,
    ) -> None:
        result = await self.session.execute(
            update(AdminNotificationSubmission)
            .where(AdminNotificationSubmission.id == submission_id)
            .values(
                status="completed",
                response_payload=response_payload,
                updated_at=datetime.now(timezone.utc),
            )
        )
        if result.rowcount != 1:
            raise LookupError("Notification submission state was not found.")
        await self.session.flush()

    async def reserve_admin_notification_recipient_claims(
        self,
        recipients: list[tuple[UUID, UUID]],
    ) -> bool:
        """Atomically claim each recipient before any Admin email side effect."""
        dialect = self.session.get_bind().dialect.name
        if dialect == "postgresql":
            insert = pg_insert
        elif dialect == "sqlite":
            insert = sqlite_insert
        else:
            raise RuntimeError("Durable notification recipient claims are not configured for this database.")

        ordered = sorted(recipients, key=lambda item: str(item[0]))
        for offset in range(0, len(ordered), 500):
            batch = ordered[offset:offset + 500]
            statement = insert(AdminNotificationRecipientClaim).values(
                [
                    {
                        "recipient_user_id": recipient_user_id,
                        "notification_id": notification_id,
                    }
                    for recipient_user_id, notification_id in batch
                ]
            )
            result = await self.session.execute(
                statement.on_conflict_do_nothing(index_elements=["recipient_user_id"])
            )
            if result.rowcount != len(batch):
                return False
        return True

    async def has_unresolved_admin_email_recipients(
        self,
        recipient_user_ids: list[UUID],
    ) -> bool:
        if not recipient_user_ids:
            return False
        claim_result = await self.session.execute(
            select(AdminNotificationRecipientClaim).where(
                AdminNotificationRecipientClaim.recipient_user_id.in_(recipient_user_ids)
            )
        )
        for claim in claim_result.scalars().all():
            unresolved_for_claim = await self.session.scalar(
                select(Notification.id)
                .where(
                    Notification.user_id == claim.recipient_user_id,
                    Notification.category == "admin",
                    Notification.channel == "email",
                    Notification.reference.like("admin-notification:%"),
                    Notification.status.in_(("pending", "uncertain")),
                )
                .limit(1)
            )
            if unresolved_for_claim is None:
                await self.session.delete(claim)
        await self.session.flush()
        unresolved = await self.session.scalar(
            select(Notification.id)
            .where(
                Notification.user_id.in_(recipient_user_ids),
                Notification.category == "admin",
                Notification.channel == "email",
                Notification.reference.like("admin-notification:%"),
                Notification.status.in_(("pending", "uncertain")),
            )
            .limit(1)
        )
        return unresolved is not None

    async def get_admin_notification_recipient_for_update(
        self,
        *,
        notification_id: UUID,
        reference: str,
    ) -> Notification | None:
        result = await self.session.execute(
            select(Notification)
            .where(
                Notification.id == notification_id,
                Notification.reference == reference,
                Notification.category == "admin",
                Notification.channel == "email",
            )
            .with_for_update()
        )
        return result.scalar_one_or_none()

    async def reconcile_admin_notification_recipient(
        self,
        *,
        notification: Notification,
        outcome: str,
    ) -> None:
        if notification.status not in {"pending", "uncertain"}:
            raise ValueError("Only pending or uncertain email outcomes can be reconciled.")
        notification.status = outcome
        notification.sent_at = datetime.now(timezone.utc) if outcome == "accepted" else None
        await self.session.flush()
        await self._refresh_admin_notification_recipient_claim(
            recipient_user_id=notification.user_id,
        )

    async def update_delivery_status(
        self,
        notification_id: UUID,
        *,
        delivery_status: str,
        provider_reference: str | None = None,
    ) -> str:
        """Persist a delivery state without claiming provider delivery confirmation."""
        notification = await self.session.scalar(
            select(Notification).where(Notification.id == notification_id).with_for_update()
        )
        if notification is None:
            raise LookupError("Notification record was not found.")
        if notification.status not in {"pending", "uncertain"}:
            return notification.status

        notification.status = delivery_status
        notification.sent_at = (
            datetime.now(timezone.utc)
            if delivery_status in {"sent", "accepted"}
            else None
        )
        if provider_reference is not None:
            notification.provider_reference = provider_reference
        await self.session.flush()
        if (
            notification.category == "admin"
            and notification.channel == "email"
            and notification.reference
            and notification.reference.startswith("admin-notification:")
            and delivery_status not in {"pending", "uncertain"}
        ):
            await self._refresh_admin_notification_recipient_claim(
                recipient_user_id=notification.user_id,
            )
        return notification.status

    async def update_delivery_statuses(
        self,
        notification_ids: list[UUID],
        *,
        delivery_status: str,
    ) -> None:
        """Update delivery state for a bounded set of campaign records in one query."""
        if not notification_ids:
            return
        await self.session.execute(
            update(Notification)
            .where(Notification.id.in_(notification_ids))
            .values(
                status=delivery_status,
                sent_at=datetime.now(timezone.utc) if delivery_status in {"sent", "accepted"} else None,
            )
        )
        await self.session.flush()

    async def _refresh_admin_notification_recipient_claim(
        self,
        *,
        recipient_user_id: UUID,
    ) -> None:
        unresolved_notification_id = await self.session.scalar(
            select(Notification.id)
            .where(
                Notification.user_id == recipient_user_id,
                Notification.category == "admin",
                Notification.channel == "email",
                Notification.reference.like("admin-notification:%"),
                Notification.status.in_(("pending", "uncertain")),
            )
            .order_by(Notification.created_at, Notification.id)
            .limit(1)
        )
        claim = await self.session.get(AdminNotificationRecipientClaim, recipient_user_id)
        if unresolved_notification_id is not None:
            if claim is None:
                self.session.add(
                    AdminNotificationRecipientClaim(
                        recipient_user_id=recipient_user_id,
                        notification_id=unresolved_notification_id,
                    )
                )
            else:
                claim.notification_id = unresolved_notification_id
        elif claim is not None:
            await self.session.delete(claim)
        await self.session.flush()

    async def get_unread_notifications(self, *, user_id: UUID) -> list[Notification]:
        """Retrieve unread notifications for a user."""
        result = await self.session.execute(
            select(Notification)
            .where(Notification.user_id == user_id)
            .where(Notification.channel == "in_app")
            .where(Notification.is_read.is_(False))
            .order_by(Notification.created_at.desc())
        )
        return list(result.scalars().all())

    async def mark_as_read(self, notification: Notification) -> Notification:
        """Mark a notification as read."""
        notification.is_read = True
        notification.read_at = datetime.now()
        self.session.add(notification)
        await self.session.flush()
        await self.session.refresh(notification)
        return notification

    async def mark_all_as_read(self, user_id: UUID) -> int:
        """Mark all notifications for a user as read."""
        notifications = await self.get_unread_notifications(user_id=user_id)
        for notification in notifications:
            notification.is_read = True
            notification.read_at = datetime.now()
            self.session.add(notification)
        await self.session.flush()
        return len(notifications)

    async def delete_notification(self, notification_id: UUID) -> None:
        """Delete a notification record by primary key."""
        await self.session.execute(delete(Notification).where(Notification.id == notification_id))
        await self.session.flush()
