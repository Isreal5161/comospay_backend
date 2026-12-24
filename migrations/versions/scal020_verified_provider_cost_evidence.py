"""add independently reviewed actual and contractual provider-cost evidence

Revision ID: scal020_verified_provider_cost_evidence
Revises: scal019_quote_purchase_consumption
"""

from alembic import op
import sqlalchemy as sa


revision = "scal020_verified_provider_cost_evidence"
down_revision = "scal019_quote_purchase_consumption"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "provider_cost_evidence",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("evidence_class", sa.String(length=40), nullable=False),
        sa.Column("provider_id", sa.UUID(), nullable=False),
        sa.Column("transaction_id", sa.UUID(), nullable=True),
        sa.Column("service_type", sa.String(length=50), nullable=False),
        sa.Column("network_identifier", sa.String(length=120), nullable=True),
        sa.Column("product_identifier", sa.String(length=180), nullable=True),
        sa.Column("currency", sa.String(length=10), nullable=False),
        sa.Column("cost_method", sa.String(length=50), nullable=False),
        sa.Column("cost_value", sa.Numeric(precision=12, scale=4), nullable=False),
        sa.Column("evidence_source", sa.String(length=120), nullable=False),
        sa.Column("evidence_reference", sa.String(length=255), nullable=False),
        sa.Column("evidence_note", sa.Text(), nullable=False),
        sa.Column("effective_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("effective_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(length=30), server_default="pending_review", nullable=False),
        sa.Column("submitted_by", sa.UUID(), nullable=False),
        sa.Column("reviewed_by", sa.UUID(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("review_note", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "evidence_class IN ('VERIFIED_ACTUAL', 'VERIFIED_CONTRACTUAL')",
            name=op.f("ck_provider_cost_evidence_ck_provider_cost_evidence_class"),
        ),
        sa.CheckConstraint(
            "status IN ('pending_review', 'verified', 'rejected')",
            name=op.f("ck_provider_cost_evidence_ck_provider_cost_evidence_status"),
        ),
        sa.CheckConstraint(
            "cost_value > 0",
            name=op.f("ck_provider_cost_evidence_ck_provider_cost_evidence_value_positive"),
        ),
        sa.CheckConstraint(
            "cost_method IN ('fixed_amount', 'percentage_of_selling_amount')",
            name=op.f("ck_provider_cost_evidence_ck_provider_cost_evidence_method"),
        ),
        sa.CheckConstraint(
            "effective_until IS NULL OR effective_until > effective_from",
            name=op.f("ck_provider_cost_evidence_ck_provider_cost_evidence_effective_range"),
        ),
        sa.CheckConstraint(
            "(evidence_class = 'VERIFIED_ACTUAL' AND transaction_id IS NOT NULL AND cost_method = 'fixed_amount') "
            "OR (evidence_class = 'VERIFIED_CONTRACTUAL' AND transaction_id IS NULL)",
            name=op.f("ck_provider_cost_evidence_ck_provider_cost_evidence_scope"),
        ),
        sa.ForeignKeyConstraint(["provider_id"], ["providers.id"]),
        sa.ForeignKeyConstraint(["transaction_id"], ["transactions.id"]),
        sa.ForeignKeyConstraint(["submitted_by"], ["admins.id"]),
        sa.ForeignKeyConstraint(["reviewed_by"], ["admins.id"]),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_provider_cost_evidence")),
        sa.UniqueConstraint(
            "transaction_id",
            "evidence_class",
            name="uq_provider_cost_evidence_actual_transaction",
        ),
    )
    op.create_index("ix_provider_cost_evidence_id", "provider_cost_evidence", ["id"], unique=False)
    op.create_index(
        "ix_provider_cost_evidence_evidence_class",
        "provider_cost_evidence",
        ["evidence_class"],
        unique=False,
    )
    op.create_index(
        "ix_provider_cost_evidence_provider_id",
        "provider_cost_evidence",
        ["provider_id"],
        unique=False,
    )
    op.create_index(
        "ix_provider_cost_evidence_transaction_id",
        "provider_cost_evidence",
        ["transaction_id"],
        unique=False,
    )
    op.create_index(
        "ix_provider_cost_evidence_service_type",
        "provider_cost_evidence",
        ["service_type"],
        unique=False,
    )
    op.create_index(
        "ix_provider_cost_evidence_currency",
        "provider_cost_evidence",
        ["currency"],
        unique=False,
    )
    op.create_index(
        "ix_provider_cost_evidence_status",
        "provider_cost_evidence",
        ["status"],
        unique=False,
    )
    op.create_index(
        "ix_provider_cost_evidence_selection",
        "provider_cost_evidence",
        ["provider_id", "service_type", "currency", "status", "effective_from"],
        unique=False,
    )
    op.add_column(
        "provider_cost_snapshots",
        sa.Column("evidence_id", sa.UUID(), nullable=True),
    )
    op.add_column(
        "provider_cost_snapshots",
        sa.Column("evidence_source", sa.String(length=120), nullable=True),
    )
    op.add_column(
        "provider_cost_snapshots",
        sa.Column("evidence_reference", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "provider_cost_snapshots",
        sa.Column("evidence_effective_from", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "provider_cost_snapshots",
        sa.Column("evidence_effective_until", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_provider_cost_snapshots_evidence_id_provider_cost_evidence",
        "provider_cost_snapshots",
        "provider_cost_evidence",
        ["evidence_id"],
        ["id"],
    )
    op.create_index(
        "ix_provider_cost_snapshots_evidence_id",
        "provider_cost_snapshots",
        ["evidence_id"],
        unique=False,
    )
    op.add_column(
        "platform_income",
        sa.Column(
            "cost_evidence_class",
            sa.String(length=40),
            server_default="UNAVAILABLE",
            nullable=False,
        ),
    )
    op.create_check_constraint(
        op.f("ck_platform_income_ck_platform_income_cost_evidence_class"),
        "platform_income",
        "cost_evidence_class IN ('VERIFIED_ACTUAL', 'VERIFIED_CONTRACTUAL', 'ADMIN_CONFIGURED', 'UNAVAILABLE')",
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("ck_platform_income_ck_platform_income_cost_evidence_class"),
        "platform_income",
        type_="check",
    )
    op.drop_column("platform_income", "cost_evidence_class")
    op.drop_index("ix_provider_cost_snapshots_evidence_id", table_name="provider_cost_snapshots")
    op.drop_constraint(
        "fk_provider_cost_snapshots_evidence_id_provider_cost_evidence",
        "provider_cost_snapshots",
        type_="foreignkey",
    )
    op.drop_column("provider_cost_snapshots", "evidence_effective_until")
    op.drop_column("provider_cost_snapshots", "evidence_effective_from")
    op.drop_column("provider_cost_snapshots", "evidence_reference")
    op.drop_column("provider_cost_snapshots", "evidence_source")
    op.drop_column("provider_cost_snapshots", "evidence_id")
    op.drop_index("ix_provider_cost_evidence_selection", table_name="provider_cost_evidence")
    op.drop_index("ix_provider_cost_evidence_status", table_name="provider_cost_evidence")
    op.drop_index("ix_provider_cost_evidence_currency", table_name="provider_cost_evidence")
    op.drop_index("ix_provider_cost_evidence_service_type", table_name="provider_cost_evidence")
    op.drop_index("ix_provider_cost_evidence_transaction_id", table_name="provider_cost_evidence")
    op.drop_index("ix_provider_cost_evidence_provider_id", table_name="provider_cost_evidence")
    op.drop_index("ix_provider_cost_evidence_evidence_class", table_name="provider_cost_evidence")
    op.drop_index("ix_provider_cost_evidence_id", table_name="provider_cost_evidence")
    op.drop_table("provider_cost_evidence")
