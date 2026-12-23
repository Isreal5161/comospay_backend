"""Make customer quotes single-use for catalogue-backed purchases.

Revision ID: scal019_quote_purchase_consumption
Revises: scal018_provider_discovery_cost_evidence
"""

from alembic import op
import sqlalchemy as sa


revision = "scal019_quote_purchase_consumption"
down_revision = "scal018_provider_discovery_cost_evidence"
branch_labels = None
depends_on = None


def _guard_consumed_quotes_before_downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("customer_quotes"):
        return
    columns = {column["name"] for column in inspector.get_columns("customer_quotes")}
    consumption_columns = columns & {"consumed_at", "purchase_transaction_reference"}
    if not consumption_columns:
        return
    conditions = [
        f"{column} IS NOT NULL"
        for column in ("consumed_at", "purchase_transaction_reference")
        if column in consumption_columns
    ]
    result = bind.execute(
        sa.text(
            "SELECT 1 FROM customer_quotes WHERE "
            + " OR ".join(conditions)
            + " LIMIT 1"
        )
    )
    if result.first() is not None:
        raise RuntimeError(
            "scal019 downgrade refused because customer quotes have purchase-consumption history; "
            "preserve purchase idempotency records and use a forward repair migration."
        )


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("customer_quotes"):
        return
    columns = {column["name"] for column in inspector.get_columns("customer_quotes")}
    if "consumed_at" not in columns:
        op.add_column(
            "customer_quotes",
            sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        )
    if "purchase_transaction_reference" not in columns:
        op.add_column(
            "customer_quotes",
            sa.Column("purchase_transaction_reference", sa.String(length=100), nullable=True),
        )

    inspector = sa.inspect(bind)
    constraint_names = {
        constraint["name"]
        for constraint in inspector.get_check_constraints("customer_quotes")
    }
    if "ck_customer_quotes_consumption_pair" not in constraint_names:
        op.create_check_constraint(
            "ck_customer_quotes_consumption_pair",
            "customer_quotes",
            "(consumed_at IS NULL AND purchase_transaction_reference IS NULL) OR "
            "(consumed_at IS NOT NULL AND purchase_transaction_reference IS NOT NULL)",
        )

    inspector = sa.inspect(bind)
    unique_names = {
        constraint["name"]
        for constraint in inspector.get_unique_constraints("customer_quotes")
    }
    if "uq_customer_quotes_purchase_transaction" not in unique_names:
        op.create_unique_constraint(
            "uq_customer_quotes_purchase_transaction",
            "customer_quotes",
            ["purchase_transaction_reference"],
        )


def downgrade() -> None:
    _guard_consumed_quotes_before_downgrade()
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("customer_quotes"):
        return

    columns = {column["name"] for column in inspector.get_columns("customer_quotes")}
    unique_constraints = {
        constraint["name"]
        for constraint in inspector.get_unique_constraints("customer_quotes")
    }
    check_constraints = {
        constraint["name"]
        for constraint in inspector.get_check_constraints("customer_quotes")
    }
    if "uq_customer_quotes_purchase_transaction" in unique_constraints:
        op.drop_constraint(
            "uq_customer_quotes_purchase_transaction",
            "customer_quotes",
            type_="unique",
        )
    if "ck_customer_quotes_consumption_pair" in check_constraints:
        op.drop_constraint(
            "ck_customer_quotes_consumption_pair",
            "customer_quotes",
            type_="check",
        )
    if "purchase_transaction_reference" in columns:
        op.drop_column("customer_quotes", "purchase_transaction_reference")
    if "consumed_at" in columns:
        op.drop_column("customer_quotes", "consumed_at")
