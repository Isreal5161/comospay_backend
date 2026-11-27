from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, Index
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class AdminNotificationRecipientClaim(Base):
    """Prevents concurrent Admin email campaigns from targeting unresolved recipients."""

    __tablename__ = "admin_notification_recipient_claims"

    __table_args__ = (
        Index(
            "ix_admin_notification_recipient_claims_notification",
            "notification_id",
        ),
    )

    recipient_user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    notification_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("notifications.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
