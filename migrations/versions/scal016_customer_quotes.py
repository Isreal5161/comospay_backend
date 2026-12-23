"""create owner-scoped customer quotes

Revision ID: scal016_customer_quotes
Revises: scal015_catalogue_pricing_trigger_revision_fix
"""

from alembic import op
import sqlalchemy as sa


revision = "scal016_customer_quotes"
down_revision = "scal015_catalogue_pricing_trigger_revision_fix"
branch_labels = None
depends_on = None


def _guard_quotes_before_downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("customer_quotes"):
        return
    result = bind.execute(sa.text("SELECT 1 FROM customer_quotes LIMIT 1"))
    if result.first() is not None:
        raise RuntimeError(
            "scal016 downgrade refused because customer_quotes contains records; "
            "preserve quote history and use a forward repair migration."
        )


def upgrade() -> None:
    op.create_table(
        "customer_quotes",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("reference", sa.String(length=64), nullable=False),
        sa.Column("customer_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("product_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("selling_price_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("product_code", sa.String(length=100), nullable=False),
        sa.Column("product_name", sa.String(length=255), nullable=False),
        sa.Column("family_code", sa.String(length=50), nullable=False),
        sa.Column("family_name", sa.String(length=150), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("amount", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("price_revision", sa.Integer(), nullable=False),
        sa.Column("face_value", sa.Numeric(precision=12, scale=4), nullable=True),
        sa.Column("face_value_currency", sa.String(length=3), nullable=True),
        sa.Column("card_type", sa.String(length=50), nullable=True),
        sa.Column("country", sa.String(length=100), nullable=True),
        sa.Column("status", sa.String(length=20), server_default="active", nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("request_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("length(currency) = 3 AND currency = upper(currency)", name="ck_customer_quotes_currency"),
        sa.CheckConstraint("amount > 0", name="ck_customer_quotes_amount_positive"),
        sa.CheckConstraint("price_revision >= 1", name="ck_customer_quotes_price_revision_positive"),
        sa.CheckConstraint("status IN ('active', 'expired')", name="ck_customer_quotes_status"),
        sa.CheckConstraint("expires_at > created_at", name="ck_customer_quotes_expiry"),
        sa.CheckConstraint("face_value IS NULL OR face_value > 0", name="ck_customer_quotes_face_value_positive"),
        sa.CheckConstraint(
            "face_value_currency IS NULL OR "
            "(length(face_value_currency) = 3 AND face_value_currency = upper(face_value_currency))",
            name="ck_customer_quotes_face_value_currency",
        ),
        sa.ForeignKeyConstraint(["customer_id"], ["users.id"], name="fk_customer_quotes_customer_id_users", ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["product_id"], ["customer_products.id"], name="fk_customer_quotes_product_id_customer_products", ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["selling_price_id"], ["customer_selling_prices.id"], name="fk_customer_quotes_selling_price_id_customer_selling_prices", ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("reference", name="uq_customer_quotes_reference"),
        sa.UniqueConstraint("customer_id", "idempotency_key", name="uq_customer_quotes_customer_idempotency"),
    )
    op.create_index("ix_customer_quotes_id", "customer_quotes", ["id"], unique=False)
    op.create_index("ix_customer_quotes_customer_id", "customer_quotes", ["customer_id"], unique=False)
    op.create_index("ix_customer_quotes_product_id", "customer_quotes", ["product_id"], unique=False)
    op.create_index("ix_customer_quotes_expires_at", "customer_quotes", ["expires_at"], unique=False)
    op.create_index("ix_customer_quotes_customer_created", "customer_quotes", ["customer_id", "created_at"], unique=False)
    op.create_index("ix_customer_quotes_status_expiry", "customer_quotes", ["status", "expires_at"], unique=False)


def downgrade() -> None:
    _guard_quotes_before_downgrade()
    op.drop_index("ix_customer_quotes_status_expiry", table_name="customer_quotes")
    op.drop_index("ix_customer_quotes_customer_created", table_name="customer_quotes")
    op.drop_index("ix_customer_quotes_expires_at", table_name="customer_quotes")
    op.drop_index("ix_customer_quotes_product_id", table_name="customer_quotes")
    op.drop_index("ix_customer_quotes_customer_id", table_name="customer_quotes")
    op.drop_index("ix_customer_quotes_id", table_name="customer_quotes")
    op.drop_table("customer_quotes")
