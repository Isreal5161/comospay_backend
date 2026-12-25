"""Track provider connection verification history.

Revision ID: scal021_provider_connection_checks
Revises: scal020_verified_provider_cost_evidence
"""

from alembic import op
import sqlalchemy as sa


revision = "scal021_provider_connection_checks"
down_revision = "scal020_verified_provider_cost_evidence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "providers",
        sa.Column("last_successful_check_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "providers",
        sa.Column("last_failed_check_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("providers", "last_failed_check_at")
    op.drop_column("providers", "last_successful_check_at")
