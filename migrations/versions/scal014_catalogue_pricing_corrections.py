"""add database catalogue pricing corrections

Revision ID: scal014_catalogue_pricing_corrections
Revises: scal013_catalogue_pricing_foundation
"""

from alembic import op
import sqlalchemy as sa


revision = "scal014_catalogue_pricing_corrections"
down_revision = "scal013_catalogue_pricing_foundation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_check_constraint(
        "ck_customer_products_currency_format",
        "customer_products",
        "currency IS NULL OR (length(currency) = 3 AND currency = upper(currency))",
    )
    op.create_check_constraint(
        "ck_customer_selling_prices_currency_format",
        "customer_selling_prices",
        "length(currency) = 3 AND currency = upper(currency)",
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION enforce_customer_selling_price_guard()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $function$
        DECLARE
            scope_key text;
            maximum_revision integer;
        BEGIN
            scope_key := NEW.product_id::text || ':' || NEW.currency;
            PERFORM pg_advisory_xact_lock(
                hashtext('customer-selling-price-trigger'),
                hashtext(scope_key)
            );

            IF NEW.effective_until IS NOT NULL
               AND NEW.effective_until <= NEW.effective_from THEN
                RAISE EXCEPTION 'effective_until must be strictly after effective_from'
                    USING ERRCODE = '23514';
            END IF;

            SELECT COALESCE(MAX(revision), 0)
              INTO maximum_revision
              FROM customer_selling_prices
             WHERE product_id = NEW.product_id
               AND currency = NEW.currency
               AND id IS DISTINCT FROM NEW.id;

            IF NEW.revision <= maximum_revision THEN
                RAISE EXCEPTION 'customer selling-price revisions must be monotonically increasing'
                    USING ERRCODE = '23505';
            END IF;

            IF NEW.is_active THEN
                IF EXISTS (
                    SELECT 1
                    FROM customer_selling_prices existing
                    WHERE existing.product_id = NEW.product_id
                      AND existing.currency = NEW.currency
                      AND existing.is_active
                      AND existing.id IS DISTINCT FROM NEW.id
                      AND NEW.effective_from < COALESCE(existing.effective_until, 'infinity'::timestamptz)
                      AND existing.effective_from < COALESCE(NEW.effective_until, 'infinity'::timestamptz)
                ) THEN
                    RAISE EXCEPTION 'overlapping active customer selling prices are not allowed'
                        USING ERRCODE = '23P01';
                END IF;
            END IF;

            RETURN NEW;
        END;
        $function$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_customer_selling_prices_guard
        BEFORE INSERT OR UPDATE OF
            product_id,
            currency,
            revision,
            effective_from,
            effective_until,
            is_active
        ON customer_selling_prices
        FOR EACH ROW
        EXECUTE FUNCTION enforce_customer_selling_price_guard();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_customer_selling_prices_guard ON customer_selling_prices")
    op.execute("DROP FUNCTION IF EXISTS enforce_customer_selling_price_guard()")
    op.drop_constraint(
        "ck_customer_selling_prices_currency_format",
        "customer_selling_prices",
        type_="check",
    )
    op.drop_constraint(
        "ck_customer_products_currency_format",
        "customer_products",
        type_="check",
    )
