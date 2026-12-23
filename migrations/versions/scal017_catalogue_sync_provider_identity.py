"""preserve provider identity in catalogue synchronization history

Revision ID: scal017_catalogue_sync_provider_identity
Revises: scal016_customer_quotes
"""

from alembic import op
import sqlalchemy as sa


revision = "scal017_catalogue_sync_provider_identity"
down_revision = "scal016_customer_quotes"
branch_labels = None
depends_on = None


def _guard_sync_identity_before_downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("catalog_sync_runs"):
        return
    result = bind.execute(
        sa.text(
            "SELECT 1 FROM catalog_sync_runs "
            "WHERE provider_code_snapshot IS NOT NULL "
            "OR provider_name_snapshot IS NOT NULL LIMIT 1"
        )
    )
    if result.first() is not None:
        raise RuntimeError(
            "scal017 downgrade refused because provider identity snapshots contain "
            "records; preserve synchronization history and use a forward repair migration."
        )


def upgrade() -> None:
    op.add_column(
        "catalog_sync_runs",
        sa.Column("provider_code_snapshot", sa.String(length=100), nullable=True),
    )
    op.add_column(
        "catalog_sync_runs",
        sa.Column("provider_name_snapshot", sa.String(length=255), nullable=True),
    )
    op.execute(
        sa.text(
            """
            UPDATE catalog_sync_runs AS sync_run
            SET provider_code_snapshot = provider.code,
                provider_name_snapshot = provider.name
            FROM providers AS provider
            WHERE sync_run.provider_id = provider.id
            """
        )
    )


def downgrade() -> None:
    _guard_sync_identity_before_downgrade()
    op.drop_column("catalog_sync_runs", "provider_name_snapshot")
    op.drop_column("catalog_sync_runs", "provider_code_snapshot")
