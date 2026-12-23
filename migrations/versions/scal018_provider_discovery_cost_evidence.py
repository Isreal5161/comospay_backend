"""Add provider product discovery and cost evidence history.

Revision ID: scal018_provider_discovery_cost_evidence
Revises: scal017_catalogue_sync_provider_identity

Downgrade drops the discovery, mapping-event, and cost-observation tables and
removes the added catalogue columns. Before doing so it refuses to proceed if
those tables contain records, if customer_quotes contain records,
if customer_products contains a non-legacy catalogue origin,
or if a sync run has a failure code. If the guard is
deliberately changed or bypassed, affected records will be permanently deleted;
this downgrade is not data-reversible. Prefer a forward repair migration when
operationally feasible.
"""

from alembic import op
import sqlalchemy as sa


revision = "scal018_provider_discovery_cost_evidence"
down_revision = "scal017_catalogue_sync_provider_identity"
branch_labels = None
depends_on = None


def _guard_history_before_downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    history_checks = (
        ("provider_product_discoveries", "1 = 1"),
        ("catalogue_mapping_events", "1 = 1"),
        ("provider_product_cost_observations", "1 = 1"),
        ("customer_quotes", "1 = 1"),
        ("customer_products", "catalogue_origin <> 'legacy_unclassified'"),
        ("catalog_sync_runs", "failure_code IS NOT NULL"),
    )
    for table_name, predicate in history_checks:
        if not inspector.has_table(table_name):
            continue
        result = bind.execute(
            sa.text(f"SELECT 1 FROM {table_name} WHERE {predicate} LIMIT 1")
        )
        if result.first() is not None:
            raise RuntimeError(
                "scal018 downgrade refused because it would delete provider "
                f"catalogue or synchronization history in {table_name}; preserve "
                "the records and use a forward repair migration."
            )


def upgrade() -> None:
    op.add_column(
        "catalog_sync_runs",
        sa.Column("failure_code", sa.String(length=50), nullable=True),
    )
    op.add_column(
        "customer_products",
        sa.Column(
            "catalogue_origin",
            sa.String(length=30),
            nullable=False,
            server_default="legacy_unclassified",
        ),
    )

    op.create_table(
        "provider_product_discoveries",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("provider_id", sa.Uuid(), nullable=False),
        sa.Column("product_family_id", sa.Uuid(), nullable=False),
        sa.Column("provider_package_identifier", sa.String(length=255), nullable=False),
        sa.Column("provider_package_name", sa.String(length=255), nullable=False),
        sa.Column("provider_service_identifier", sa.String(length=180), nullable=True),
        sa.Column("provider_network_identifier", sa.String(length=180), nullable=True),
        sa.Column("network_identifier", sa.String(length=120), nullable=True),
        sa.Column("service_mode", sa.String(length=30), nullable=False),
        sa.Column("currency", sa.String(length=10), nullable=True),
        sa.Column("denomination", sa.Numeric(precision=12, scale=4), nullable=True),
        sa.Column("validity_days", sa.Integer(), nullable=True),
        sa.Column("card_country", sa.String(length=100), nullable=True),
        sa.Column("card_format", sa.String(length=50), nullable=True),
        sa.Column("source_metadata", sa.Text(), nullable=False),
        sa.Column("is_available", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("status", sa.String(length=30), server_default="awaiting_review", nullable=False),
        sa.Column("mapped_product_id", sa.Uuid(), nullable=True),
        sa.Column("reviewed_by", sa.Uuid(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('awaiting_review', 'mapped', 'rejected')",
            name="ck_provider_product_discovery_status",
        ),
        sa.ForeignKeyConstraint(["provider_id"], ["providers.id"]),
        sa.ForeignKeyConstraint(["product_family_id"], ["product_families.id"]),
        sa.ForeignKeyConstraint(["mapped_product_id"], ["customer_products.id"]),
        sa.ForeignKeyConstraint(["reviewed_by"], ["admins.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "provider_id",
            "product_family_id",
            "provider_package_identifier",
            name="uq_provider_product_discovery_identity",
        ),
    )
    op.create_index(
        "ix_provider_product_discovery_status_seen",
        "provider_product_discoveries",
        ["status", "last_seen_at"],
    )
    op.create_index(
        "ix_provider_product_discovery_provider_family",
        "provider_product_discoveries",
        ["provider_id", "product_family_id"],
    )

    op.create_table(
        "catalogue_mapping_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("discovery_id", sa.Uuid(), nullable=False),
        sa.Column("action", sa.String(length=20), nullable=False),
        sa.Column("previous_product_id", sa.Uuid(), nullable=True),
        sa.Column("new_product_id", sa.Uuid(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("admin_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "action IN ('mapped', 'remapped', 'rejected', 'reopened')",
            name="ck_catalogue_mapping_event_action",
        ),
        sa.ForeignKeyConstraint(
            ["discovery_id"],
            ["provider_product_discoveries.id"],
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["previous_product_id"],
            ["customer_products.id"],
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["new_product_id"],
            ["customer_products.id"],
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(["admin_id"], ["admins.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_catalogue_mapping_event_discovery_created",
        "catalogue_mapping_events",
        ["discovery_id", "created_at"],
    )

    op.create_table(
        "provider_product_cost_observations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("provider_id", sa.Uuid(), nullable=False),
        sa.Column("provider_variant_id", sa.Uuid(), nullable=True),
        sa.Column("customer_product_id", sa.Uuid(), nullable=False),
        sa.Column("service_category", sa.String(length=50), nullable=False),
        sa.Column("provider_product_identifier", sa.String(length=255), nullable=False),
        sa.Column("network_identifier", sa.String(length=180), nullable=True),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("cost_amount", sa.Numeric(precision=18, scale=4), nullable=True),
        sa.Column("evidence_class", sa.String(length=30), nullable=False),
        sa.Column("source_reference", sa.String(length=500), nullable=True),
        sa.Column("effective_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("effective_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "evidence_class IN ('VERIFIED_ACTUAL', 'VERIFIED_CONTRACTUAL', 'ADMIN_CONFIGURED', 'UNAVAILABLE')",
            name="ck_provider_product_cost_evidence_class",
        ),
        sa.CheckConstraint(
            "(evidence_class = 'UNAVAILABLE' AND cost_amount IS NULL) OR "
            "(evidence_class != 'UNAVAILABLE' AND cost_amount > 0)",
            name="ck_provider_product_cost_amount",
        ),
        sa.CheckConstraint(
            "effective_until IS NULL OR effective_until > effective_from",
            name="ck_provider_product_cost_effective_range",
        ),
        sa.CheckConstraint(
            "length(currency) = 3 AND currency = upper(currency)",
            name="ck_provider_product_cost_currency",
        ),
        sa.ForeignKeyConstraint(["provider_id"], ["providers.id"]),
        sa.ForeignKeyConstraint(["provider_variant_id"], ["provider_product_variants.id"]),
        sa.ForeignKeyConstraint(["customer_product_id"], ["customer_products.id"]),
        sa.ForeignKeyConstraint(["created_by"], ["admins.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_provider_product_cost_product_provider_effective",
        "provider_product_cost_observations",
        ["customer_product_id", "provider_id", "effective_from"],
    )
    op.create_index(
        "ix_provider_product_cost_variant_observed",
        "provider_product_cost_observations",
        ["provider_variant_id", "observed_at"],
    )


def downgrade() -> None:
    _guard_history_before_downgrade()
    op.drop_index(
        "ix_provider_product_cost_variant_observed",
        table_name="provider_product_cost_observations",
    )
    op.drop_index(
        "ix_provider_product_cost_product_provider_effective",
        table_name="provider_product_cost_observations",
    )
    op.drop_table("provider_product_cost_observations")
    op.drop_index(
        "ix_catalogue_mapping_event_discovery_created",
        table_name="catalogue_mapping_events",
    )
    op.drop_table("catalogue_mapping_events")
    op.drop_index(
        "ix_provider_product_discovery_provider_family",
        table_name="provider_product_discoveries",
    )
    op.drop_index(
        "ix_provider_product_discovery_status_seen",
        table_name="provider_product_discoveries",
    )
    op.drop_table("provider_product_discoveries")
    op.drop_column("customer_products", "catalogue_origin")
    op.drop_column("catalog_sync_runs", "failure_code")
