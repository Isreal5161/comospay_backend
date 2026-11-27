"""prevent overlapping admin email campaigns for unresolved recipients

Revision ID: scal012_admin_notification_recipient_claims
Revises: scal011_admin_notification_idempotency
"""

from alembic import op
import sqlalchemy as sa


revision = "scal012_admin_notification_recipient_claims"
down_revision = "scal011_admin_notification_idempotency"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "notifications",
        sa.Column("provider_reference", sa.String(length=255), nullable=True),
    )
    op.create_table(
        "admin_notification_recipient_claims",
        sa.Column("recipient_user_id", sa.UUID(), nullable=False),
        sa.Column("notification_id", sa.UUID(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["recipient_user_id"],
            ["users.id"],
            name="fk_admin_notification_recipient_claims_user",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["notification_id"],
            ["notifications.id"],
            name="fk_admin_notification_recipient_claims_notification",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint(
            "recipient_user_id",
            name="pk_admin_notification_recipient_claims",
        ),
    )
    op.create_index(
        "ix_admin_notification_recipient_claims_notification",
        "admin_notification_recipient_claims",
        ["notification_id"],
    )
    op.execute(
        sa.text(
            """
            INSERT INTO admin_notification_recipient_claims
                (recipient_user_id, notification_id, created_at)
            SELECT DISTINCT ON (n.user_id)
                n.user_id, n.id, n.created_at
            FROM notifications AS n
            WHERE n.category = 'admin'
              AND n.channel = 'email'
              AND n.reference LIKE 'admin-notification:%'
              AND n.status IN ('pending', 'uncertain')
            ORDER BY n.user_id, n.created_at, n.id
            """
        )
    )


def downgrade() -> None:
    op.drop_index(
        "ix_admin_notification_recipient_claims_notification",
        table_name="admin_notification_recipient_claims",
    )
    op.drop_table("admin_notification_recipient_claims")
    op.drop_column("notifications", "provider_reference")
