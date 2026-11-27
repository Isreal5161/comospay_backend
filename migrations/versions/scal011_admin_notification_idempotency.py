"""persist idempotency state for admin notification campaigns

Revision ID: scal011_admin_notification_idempotency
Revises: scal010_support_tickets
"""

from alembic import op
import sqlalchemy as sa


revision = "scal011_admin_notification_idempotency"
down_revision = "scal010_support_tickets"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "admin_notification_submissions",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("admin_id", sa.UUID(), nullable=False),
        sa.Column("operation", sa.String(length=64), nullable=False),
        sa.Column("idempotency_key", sa.String(length=36), nullable=False),
        sa.Column("payload_hash", sa.String(length=64), nullable=False),
        sa.Column("campaign_id", sa.UUID(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("response_payload", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["admin_id"],
            ["admins.id"],
            name="fk_admin_notification_submissions_admin_id_admins",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_admin_notification_submissions"),
        sa.UniqueConstraint(
            "admin_id",
            "operation",
            "idempotency_key",
            name="uq_admin_notification_submission_key",
        ),
    )
    op.create_index(
        "ix_admin_notification_submissions_status_created",
        "admin_notification_submissions",
        ["status", "created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_admin_notification_submissions_status_created",
        table_name="admin_notification_submissions",
    )
    op.drop_table("admin_notification_submissions")
