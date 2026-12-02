"""add catalogue and customer pricing foundation

Revision ID: scal013_catalogue_pricing_foundation
Revises: scal012_admin_notification_recipient_claims
"""

from alembic import op
import sqlalchemy as sa


revision = "scal013_catalogue_pricing_foundation"
down_revision = "scal012_admin_notification_recipient_claims"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "product_families",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("code", sa.String(length=50), nullable=False),
        sa.Column("name", sa.String(length=150), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("sort_order", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.CheckConstraint("sort_order >= 0", name="ck_product_families_sort_order_non_negative"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("code", name="uq_product_families_code"),
    )
    op.create_index("ix_product_families_is_active", "product_families", ["is_active"], unique=False)
    op.create_index("ix_product_families_code", "product_families", ["code"], unique=False)

    op.create_table(
        "customer_products",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("family_id", sa.UUID(), nullable=False),
        sa.Column("code", sa.String(length=100), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("currency", sa.String(length=10), nullable=True),
        sa.Column("service_mode", sa.String(length=30), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("sort_order", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("network_identifier", sa.String(length=120), nullable=True),
        sa.Column("denomination", sa.Numeric(precision=12, scale=4), nullable=True),
        sa.Column("validity_days", sa.Integer(), nullable=True),
        sa.Column("validity_unit", sa.String(length=30), nullable=True),
        sa.Column("meter_type", sa.String(length=50), nullable=True),
        sa.Column("service_identifier", sa.String(length=180), nullable=True),
        sa.Column("card_country", sa.String(length=100), nullable=True),
        sa.Column("card_format", sa.String(length=50), nullable=True),
        sa.Column("display_metadata", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.CheckConstraint("sort_order >= 0", name="ck_customer_products_sort_order_non_negative"),
        sa.CheckConstraint("denomination IS NULL OR denomination > 0", name="ck_customer_products_denomination_positive"),
        sa.CheckConstraint("validity_days IS NULL OR validity_days > 0", name="ck_customer_products_validity_positive"),
        sa.CheckConstraint("service_mode IN ('fixed_package', 'amount_based', 'rate_based')", name="ck_customer_products_service_mode"),
        sa.ForeignKeyConstraint(["family_id"], ["product_families.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("code", name="uq_customer_products_code"),
    )
    op.create_index("ix_customer_products_family_active", "customer_products", ["family_id", "is_active"], unique=False)
    op.create_index("ix_customer_products_family_network", "customer_products", ["family_id", "network_identifier"], unique=False)
    op.create_index("ix_customer_products_currency_active", "customer_products", ["currency", "is_active"], unique=False)
    op.create_index("ix_customer_products_family_id", "customer_products", ["family_id"], unique=False)
    op.create_index("ix_customer_products_code", "customer_products", ["code"], unique=False)
    op.create_index("ix_customer_products_currency", "customer_products", ["currency"], unique=False)
    op.create_index("ix_customer_products_is_active", "customer_products", ["is_active"], unique=False)

    op.create_table(
        "provider_product_variants",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("product_id", sa.UUID(), nullable=False),
        sa.Column("provider_id", sa.UUID(), nullable=False),
        sa.Column("provider_package_identifier", sa.String(length=255), nullable=False),
        sa.Column("provider_package_name", sa.String(length=255), nullable=True),
        sa.Column("provider_service_identifier", sa.String(length=180), nullable=True),
        sa.Column("provider_network_identifier", sa.String(length=180), nullable=True),
        sa.Column("provider_category_metadata", sa.Text(), nullable=True),
        sa.Column("is_available", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("priority", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sync_status", sa.String(length=30), server_default=sa.text("'never_synced'"), nullable=False),
        sa.Column("sync_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.CheckConstraint("priority >= 0", name="ck_provider_product_variant_priority_non_negative"),
        sa.CheckConstraint("sync_status IN ('never_synced', 'pending', 'succeeded', 'failed', 'unavailable')", name="ck_provider_product_variant_sync_status"),
        sa.ForeignKeyConstraint(["product_id"], ["customer_products.id"]),
        sa.ForeignKeyConstraint(["provider_id"], ["providers.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("product_id", "provider_id", "provider_package_identifier", name="uq_provider_product_variant_mapping"),
    )
    op.create_index("ix_provider_product_variant_provider_available", "provider_product_variants", ["provider_id", "is_available"], unique=False)
    op.create_index("ix_provider_product_variant_product_priority", "provider_product_variants", ["product_id", "priority"], unique=False)
    op.create_index("ix_provider_product_variants_product_id", "provider_product_variants", ["product_id"], unique=False)
    op.create_index("ix_provider_product_variants_provider_id", "provider_product_variants", ["provider_id"], unique=False)
    op.create_index("ix_provider_product_variants_is_available", "provider_product_variants", ["is_available"], unique=False)

    op.create_table(
        "customer_selling_prices",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("product_id", sa.UUID(), nullable=False),
        sa.Column("currency", sa.String(length=10), nullable=False),
        sa.Column("pricing_method", sa.String(length=30), nullable=False),
        sa.Column("fixed_amount", sa.Numeric(precision=12, scale=2), nullable=True),
        sa.Column("fixed_fee", sa.Numeric(precision=12, scale=2), nullable=True),
        sa.Column("percentage", sa.Numeric(precision=7, scale=4), nullable=True),
        sa.Column("rate", sa.Numeric(precision=18, scale=8), nullable=True),
        sa.Column("effective_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("effective_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("revision", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("evidence_note", sa.Text(), nullable=True),
        sa.Column("created_by", sa.UUID(), nullable=False),
        sa.Column("updated_by", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.CheckConstraint("effective_until IS NULL OR effective_until > effective_from", name="ck_customer_selling_price_effective_range"),
        sa.CheckConstraint("pricing_method IN ('fixed_amount', 'fixed_fee', 'percentage_markup', 'giftcard_rate')", name="ck_customer_selling_price_method"),
        sa.CheckConstraint("fixed_amount IS NULL OR fixed_amount >= 0", name="ck_customer_selling_price_fixed_amount_non_negative"),
        sa.CheckConstraint("fixed_fee IS NULL OR fixed_fee >= 0", name="ck_customer_selling_price_fixed_fee_non_negative"),
        sa.CheckConstraint("percentage IS NULL OR (percentage >= 0 AND percentage <= 100)", name="ck_customer_selling_price_percentage_range"),
        sa.CheckConstraint("rate IS NULL OR rate >= 0", name="ck_customer_selling_price_rate_non_negative"),
        sa.CheckConstraint("revision >= 1", name="ck_customer_selling_price_revision_positive"),
        sa.CheckConstraint(
            "(pricing_method = 'fixed_amount' AND fixed_amount > 0 AND fixed_fee IS NULL AND percentage IS NULL AND rate IS NULL)"
            " OR (pricing_method = 'fixed_fee' AND fixed_fee IS NOT NULL AND fixed_amount IS NULL AND percentage IS NULL AND rate IS NULL)"
            " OR (pricing_method = 'percentage_markup' AND percentage IS NOT NULL AND percentage >= 0 AND fixed_amount IS NULL AND fixed_fee IS NULL AND rate IS NULL)"
            " OR (pricing_method = 'giftcard_rate' AND rate IS NOT NULL AND rate > 0 AND fixed_amount IS NULL AND fixed_fee IS NULL AND percentage IS NULL)",
            name="ck_customer_selling_price_method_values",
        ),
        sa.ForeignKeyConstraint(["product_id"], ["customer_products.id"]),
        sa.ForeignKeyConstraint(["created_by"], ["admins.id"]),
        sa.ForeignKeyConstraint(["updated_by"], ["admins.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("product_id", "currency", "revision", name="uq_customer_selling_price_revision"),
    )
    op.create_index("ix_customer_selling_price_product_currency_active", "customer_selling_prices", ["product_id", "currency", "is_active"], unique=False)
    op.create_index("ix_customer_selling_price_effective", "customer_selling_prices", ["product_id", "currency", "effective_from", "effective_until"], unique=False)
    op.create_index("ix_customer_selling_prices_product_id", "customer_selling_prices", ["product_id"], unique=False)
    op.create_index("ix_customer_selling_prices_currency", "customer_selling_prices", ["currency"], unique=False)
    op.create_index("ix_customer_selling_prices_is_active", "customer_selling_prices", ["is_active"], unique=False)
    op.create_index("ix_customer_selling_prices_effective_from", "customer_selling_prices", ["effective_from"], unique=False)

    op.create_table(
        "catalog_sync_runs",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("provider_id", sa.UUID(), nullable=True),
        sa.Column("product_family_id", sa.UUID(), nullable=True),
        sa.Column("trigger_source", sa.String(length=50), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(length=30), server_default=sa.text("'running'"), nullable=False),
        sa.Column("added_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("updated_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("deactivated_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("error_summary", sa.Text(), nullable=True),
        sa.Column("initiated_by", sa.UUID(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.CheckConstraint("status IN ('running', 'succeeded', 'succeeded_with_errors', 'failed')", name="ck_catalog_sync_runs_status"),
        sa.CheckConstraint("added_count >= 0", name="ck_catalog_sync_runs_added_count_non_negative"),
        sa.CheckConstraint("updated_count >= 0", name="ck_catalog_sync_runs_updated_count_non_negative"),
        sa.CheckConstraint("deactivated_count >= 0", name="ck_catalog_sync_runs_deactivated_count_non_negative"),
        sa.ForeignKeyConstraint(["provider_id"], ["providers.id"]),
        sa.ForeignKeyConstraint(["product_family_id"], ["product_families.id"]),
        sa.ForeignKeyConstraint(["initiated_by"], ["admins.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_catalog_sync_runs_provider_status", "catalog_sync_runs", ["provider_id", "status"], unique=False)
    op.create_index("ix_catalog_sync_runs_family_started", "catalog_sync_runs", ["product_family_id", "started_at"], unique=False)
    op.create_index("ix_catalog_sync_runs_provider_id", "catalog_sync_runs", ["provider_id"], unique=False)
    op.create_index("ix_catalog_sync_runs_product_family_id", "catalog_sync_runs", ["product_family_id"], unique=False)


def downgrade() -> None:
    op.drop_table("catalog_sync_runs")
    op.drop_table("customer_selling_prices")
    op.drop_table("provider_product_variants")
    op.drop_table("customer_products")
    op.drop_table("product_families")
