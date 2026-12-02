from __future__ import annotations

import asyncio
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config.settings import settings
from app.models import (
    Admin,
    CatalogSyncRun,
    CustomerProduct,
    CustomerSellingPrice,
    ProductFamily,
    Provider,
    ProviderProductVariant,
)
from app.repositories.catalogue_repository import CatalogueRepository
from app.services.catalogue_service import CustomerSellingPriceService


SCHEMA = "cosmozpay_phase1_test"
REQUIRED_TEST_REVISION = "scal015_catalogue_pricing_trigger_revision_fix"
TEST_PROJECT_REF = "dqptbbwbrrtfkjjhqbug"


def extract_scal015_trigger_body() -> str:
    migration = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "versions"
        / "scal015_catalogue_pricing_trigger_revision_fix.py"
    ).read_text(encoding="utf-8")
    match = re.search(
        r"CREATE\s+OR\s+REPLACE\s+FUNCTION\s+enforce_customer_selling_price_guard\s*"
        r"\(\s*\)\s*RETURNS\s+trigger\s+LANGUAGE\s+plpgsql\s+AS\s+\$function\$(.*?)"
        r"\$function\$;",
        migration,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if match is None:
        raise RuntimeError("Could not extract the canonical scal015 trigger body.")
    return match.group(1).strip()


def private_scal015_trigger_body() -> str:
    body = extract_scal015_trigger_body()
    qualified_body, references = re.subn(
        r"(?<![\w.])customer_selling_prices(?![\w])",
        f"{SCHEMA}.customer_selling_prices",
        body,
        flags=re.IGNORECASE,
    )
    if references != 2:
        raise RuntimeError(
            "Canonical scal015 trigger changed its private-table reference shape."
        )
    return qualified_body.strip()


def private_scal015_trigger_sql() -> str:
    return f"""
        CREATE FUNCTION {SCHEMA}.enforce_customer_selling_price_guard()
        RETURNS trigger
        LANGUAGE plpgsql
        SECURITY INVOKER
        SET search_path TO pg_catalog, {SCHEMA}, pg_temp
        AS $function$
        {private_scal015_trigger_body()}
        $function$
    """


def get_test_database_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.skip(
            "TEST_DATABASE_URL is not configured for isolated PostgreSQL verification."
        )
    if not url.startswith("postgresql+asyncpg://"):
        pytest.fail("TEST_DATABASE_URL must use PostgreSQL with asyncpg.")
    parsed = urlsplit(url)
    if parsed.hostname is None or "pooler.supabase.com" not in parsed.hostname:
        pytest.fail("TEST_DATABASE_URL must target the dedicated PostgreSQL test pooler.")
    if TEST_PROJECT_REF not in (parsed.username or "").lower():
        pytest.fail("TEST_DATABASE_URL does not identify the dedicated test project.")
    if os.environ.get("DATABASE_URL", "").strip():
        pytest.fail("DATABASE_URL must not be present during PostgreSQL concurrency tests.")
    try:
        test_target = make_url(url)
        application_target = make_url(settings.database_url)
    except Exception:
        pytest.fail("Configured database target could not be validated.")
    if (
        (test_target.host or "").lower(),
        test_target.port or 5432,
        test_target.database or "",
    ) == (
        (application_target.host or "").lower(),
        application_target.port or 5432,
        application_target.database or "",
    ):
        pytest.fail("TEST_DATABASE_URL must identify a database separate from the application database.")
    if TEST_PROJECT_REF in (
        (application_target.host or "") + " " + (application_target.username or "")
    ).lower():
        pytest.fail("Application database configuration identifies the dedicated test project.")
    return url


@pytest_asyncio.fixture
async def private_catalogue():
    url = get_test_database_url()

    engine = create_async_engine(
        url,
        pool_size=16,
        max_overflow=16,
        pool_pre_ping=True,
        connect_args={"ssl": "require", "timeout": 15},
    )
    created = False
    run_token = uuid4()
    initial_identity = None
    public_before = None

    async def public_counts(connection) -> dict[str, int]:
        names = (
            "customer_selling_prices",
            "customer_products",
            "provider_product_variants",
            "product_families",
            "catalog_sync_runs",
            "admins",
            "providers",
        )
        counts = {}
        for name in names:
            counts[name] = (await connection.exec_driver_sql(
                f"SELECT count(*) FROM public.{name}"
            )).scalar_one()
        return counts

    async def database_identity(connection) -> tuple:
        row = (await connection.execute(text("""
            SELECT current_database(),
                   current_user,
                   inet_server_addr()::text,
                   inet_server_port(),
                   current_setting('server_version_num')::integer,
                   (SELECT version_num FROM public.alembic_version)
        """))).one()
        if row[2] is None or row[3] is None:
            pytest.fail("PostgreSQL did not report a concrete server identity.")
        return tuple(row)

    try:
        async with engine.connect() as connection:
            initial_identity = await database_identity(connection)
            revision = initial_identity[5]
            if revision != REQUIRED_TEST_REVISION:
                pytest.fail(f"Test database revision is {revision!r}, expected {REQUIRED_TEST_REVISION!r}.")

            exists = (await connection.execute(
                text("SELECT to_regnamespace(:schema_name) IS NOT NULL"),
                {"schema_name": SCHEMA},
            )).scalar_one()
            if exists:
                pytest.fail(f"Temporary schema {SCHEMA} already exists.")

            public_before = await public_counts(connection)

            await connection.exec_driver_sql(
                f"CREATE SCHEMA {SCHEMA} AUTHORIZATION CURRENT_USER"
            )
            await connection.exec_driver_sql(
                f"COMMENT ON SCHEMA {SCHEMA} IS 'catalogue-pricing-test-run:{run_token}'"
            )
            await connection.exec_driver_sql(f"""
                CREATE TABLE {SCHEMA}.admins (
                    id uuid PRIMARY KEY,
                    email varchar(255) NOT NULL,
                    username varchar(100),
                    role varchar(50) NOT NULL DEFAULT 'admin',
                    status varchar(50) NOT NULL DEFAULT 'active',
                    is_active boolean NOT NULL DEFAULT true,
                    is_super_admin boolean NOT NULL DEFAULT false,
                    mfa_enabled boolean NOT NULL DEFAULT false,
                    failed_login_attempts integer NOT NULL DEFAULT 0,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    updated_at timestamptz NOT NULL DEFAULT now()
                )
            """)
            await connection.exec_driver_sql(f"""
                CREATE TABLE {SCHEMA}.providers (
                    id uuid PRIMARY KEY,
                    code varchar(100) UNIQUE NOT NULL,
                    name varchar(255) UNIQUE NOT NULL,
                    category varchar(100) NOT NULL,
                    status varchar(50) NOT NULL DEFAULT 'active',
                    is_active boolean NOT NULL DEFAULT true,
                    environment varchar(50) NOT NULL DEFAULT 'production',
                    priority integer NOT NULL DEFAULT 0
                )
            """)
            await connection.exec_driver_sql(f"""
                CREATE TABLE {SCHEMA}.product_families (
                    id uuid PRIMARY KEY,
                    code varchar(50) UNIQUE NOT NULL,
                    name varchar(150) NOT NULL,
                    description text,
                    is_active boolean NOT NULL DEFAULT true,
                    sort_order integer NOT NULL DEFAULT 0 CHECK (sort_order >= 0),
                    created_at timestamptz NOT NULL DEFAULT now(),
                    updated_at timestamptz NOT NULL DEFAULT now()
                )
            """)
            await connection.exec_driver_sql(f"""
                CREATE TABLE {SCHEMA}.customer_products (
                    id uuid PRIMARY KEY,
                    family_id uuid NOT NULL REFERENCES {SCHEMA}.product_families(id),
                    code varchar(100) UNIQUE NOT NULL,
                    name varchar(255) NOT NULL,
                    description text,
                    currency varchar(10),
                    service_mode varchar(30) NOT NULL CHECK (
                        service_mode IN ('fixed_package', 'amount_based', 'rate_based')
                    ),
                    is_active boolean NOT NULL DEFAULT true,
                    sort_order integer NOT NULL DEFAULT 0,
                    network_identifier varchar(120),
                    denomination numeric(12,4),
                    validity_days integer,
                    validity_unit varchar(30),
                    meter_type varchar(50),
                    service_identifier varchar(180),
                    card_country varchar(100),
                    card_format varchar(50),
                    display_metadata text,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    updated_at timestamptz NOT NULL DEFAULT now(),
                    CHECK (
                        currency IS NULL OR
                        (length(currency) = 3 AND currency = upper(currency))
                    ),
                    CHECK (denomination IS NULL OR denomination > 0),
                    CHECK (validity_days IS NULL OR validity_days > 0)
                )
            """)
            await connection.exec_driver_sql(f"""
                CREATE TABLE {SCHEMA}.provider_product_variants (
                    id uuid PRIMARY KEY,
                    product_id uuid NOT NULL REFERENCES {SCHEMA}.customer_products(id),
                    provider_id uuid NOT NULL REFERENCES {SCHEMA}.providers(id),
                    provider_package_identifier varchar(255) NOT NULL,
                    provider_package_name varchar(255),
                    provider_service_identifier varchar(180),
                    provider_network_identifier varchar(180),
                    provider_category_metadata text,
                    is_available boolean NOT NULL DEFAULT true,
                    priority integer NOT NULL DEFAULT 0 CHECK (priority >= 0),
                    last_synced_at timestamptz,
                    sync_status varchar(30) NOT NULL DEFAULT 'never_synced',
                    sync_error text,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    updated_at timestamptz NOT NULL DEFAULT now(),
                    UNIQUE(product_id, provider_id, provider_package_identifier)
                )
            """)
            await connection.exec_driver_sql(f"""
                CREATE TABLE {SCHEMA}.customer_selling_prices (
                    id uuid PRIMARY KEY,
                    product_id uuid NOT NULL REFERENCES {SCHEMA}.customer_products(id),
                    currency varchar(10) NOT NULL,
                    pricing_method varchar(30) NOT NULL,
                    fixed_amount numeric(12,2),
                    fixed_fee numeric(12,2),
                    percentage numeric(7,4),
                    rate numeric(18,8),
                    effective_from timestamptz NOT NULL,
                    effective_until timestamptz,
                    is_active boolean NOT NULL DEFAULT true,
                    revision integer NOT NULL CHECK (revision >= 1),
                    evidence_note text,
                    created_by uuid NOT NULL REFERENCES {SCHEMA}.admins(id),
                    updated_by uuid NOT NULL REFERENCES {SCHEMA}.admins(id),
                    created_at timestamptz NOT NULL DEFAULT now(),
                    updated_at timestamptz NOT NULL DEFAULT now(),
                    UNIQUE(product_id, currency, revision),
                    CHECK (
                        effective_until IS NULL OR effective_until > effective_from
                    ),
                    CHECK (
                        length(currency) = 3 AND currency = upper(currency)
                    ),
                    CHECK (
                        pricing_method IN (
                            'fixed_amount', 'fixed_fee', 'percentage_markup', 'giftcard_rate'
                        )
                    ),
                    CHECK (
                        fixed_amount IS NULL OR fixed_amount >= 0
                    ),
                    CHECK (
                        fixed_fee IS NULL OR fixed_fee >= 0
                    ),
                    CHECK (
                        percentage IS NULL OR
                        (percentage >= 0 AND percentage <= 100)
                    ),
                    CHECK (rate IS NULL OR rate >= 0),
                    CHECK (
                        (pricing_method = 'fixed_amount'
                            AND fixed_amount > 0
                            AND fixed_fee IS NULL
                            AND percentage IS NULL
                            AND rate IS NULL)
                        OR
                        (pricing_method = 'fixed_fee'
                            AND fixed_fee IS NOT NULL
                            AND fixed_amount IS NULL
                            AND percentage IS NULL
                            AND rate IS NULL)
                        OR
                        (pricing_method = 'percentage_markup'
                            AND percentage IS NOT NULL
                            AND fixed_amount IS NULL
                            AND fixed_fee IS NULL
                            AND rate IS NULL)
                        OR
                        (pricing_method = 'giftcard_rate'
                            AND rate IS NOT NULL
                            AND fixed_amount IS NULL
                            AND fixed_fee IS NULL
                            AND percentage IS NULL)
                    )
                )
            """)
            await connection.exec_driver_sql(f"""
                CREATE TABLE {SCHEMA}.catalog_sync_runs (
                    id uuid PRIMARY KEY,
                    provider_id uuid REFERENCES {SCHEMA}.providers(id),
                    product_family_id uuid REFERENCES {SCHEMA}.product_families(id),
                    initiated_by uuid REFERENCES {SCHEMA}.admins(id),
                    trigger_source varchar(50) NOT NULL,
                    started_at timestamptz NOT NULL DEFAULT now(),
                    completed_at timestamptz,
                    status varchar(30) NOT NULL DEFAULT 'running',
                    added_count integer NOT NULL DEFAULT 0,
                    updated_count integer NOT NULL DEFAULT 0,
                    deactivated_count integer NOT NULL DEFAULT 0,
                    error_summary text,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    CHECK (
                        status IN ('running', 'succeeded', 'succeeded_with_errors', 'failed')
                    ),
                    CHECK (added_count >= 0),
                    CHECK (updated_count >= 0),
                    CHECK (deactivated_count >= 0)
                )
            """)
            await connection.exec_driver_sql(f"""
                CREATE INDEX ix_phase1_selling_scope
                ON {SCHEMA}.customer_selling_prices(
                    product_id, currency, is_active, effective_from, effective_until
                )
            """)

            await connection.exec_driver_sql(private_scal015_trigger_sql())
            await connection.exec_driver_sql(f"""
                CREATE TRIGGER trg_customer_selling_prices_guard
                BEFORE INSERT OR UPDATE OF
                    product_id,
                    currency,
                    revision,
                    effective_from,
                    effective_until,
                    is_active
                ON {SCHEMA}.customer_selling_prices
                FOR EACH ROW
                EXECUTE FUNCTION {SCHEMA}.enforce_customer_selling_price_guard()
            """)
            await connection.commit()
            created = True

        translated_engine = engine.execution_options(
            schema_translate_map={None: SCHEMA}
        )
        session_factory = async_sessionmaker(
            translated_engine,
            expire_on_commit=False,
        )

        async with session_factory() as seed_session:
            admin_id = uuid4()
            family_id = uuid4()
            provider_id = uuid4()

            await seed_session.execute(text(
                f"INSERT INTO {SCHEMA}.admins "
                "(id, email, username) "
                "VALUES (:id, :email, :username)"
            ), {
                "id": admin_id,
                "email": "phase1-service@example.test",
                "username": f"phase1-{str(admin_id)[:8]}",
            })
            await seed_session.execute(text(
                f"INSERT INTO {SCHEMA}.providers "
                "(id, code, name, category) "
                "VALUES (:id, :code, :name, 'phase1-test')"
            ), {
                "id": provider_id,
                "code": f"PH1-{str(provider_id)[:8]}",
                "name": f"Phase1 {str(provider_id)[:8]}",
            })
            await seed_session.execute(text(
                f"INSERT INTO {SCHEMA}.product_families "
                "(id, code, name) "
                "VALUES (:id, :code, :name)"
            ), {
                "id": family_id,
                "code": f"PH1-{str(family_id)[:8]}",
                "name": "Phase1 Family",
            })
            await seed_session.commit()

        async def create_product() -> uuid4:
            product_id = uuid4()
            async with session_factory() as session:
                product = CustomerProduct(
                    id=product_id,
                    family_id=family_id,
                    code=f"PH1-P-{str(product_id)[:8]}",
                    name=f"Phase1 Product {str(product_id)[:8]}",
                    currency="NGN",
                    service_mode="fixed_package",
                    is_active=True,
                    sort_order=0,
                )
                session.add(product)
                await session.commit()
            return product_id

        yield {
            "engine": engine,
            "session_factory": session_factory,
            "admin_id": admin_id,
            "family_id": family_id,
            "provider_id": provider_id,
            "public_before": public_before,
            "create_product": create_product,
        }
    finally:
        checked_out = engine.sync_engine.pool.checkedout()
        await engine.dispose()
        if checked_out:
            raise RuntimeError(
                f"Refusing schema cleanup while {checked_out} test sessions remain open."
            )
        if created:
            cleanup_engine = create_async_engine(
                url,
                pool_pre_ping=True,
                connect_args={"ssl": "require", "timeout": 15},
            )
            try:
                async with cleanup_engine.connect() as connection:
                    async with connection.begin():
                        if await database_identity(connection) != initial_identity:
                            raise RuntimeError("Database identity changed before cleanup.")
                        schema_marker = (await connection.execute(text("""
                            SELECT pg_catalog.obj_description(n.oid, 'pg_namespace'),
                                   pg_catalog.pg_get_userbyid(n.nspowner) = current_user
                            FROM pg_catalog.pg_namespace AS n
                            WHERE n.nspname = :schema_name
                        """), {"schema_name": SCHEMA})).one_or_none()
                        exists = schema_marker is not None
                        owned = (
                            exists
                            and schema_marker[0] == f"catalogue-pricing-test-run:{run_token}"
                            and schema_marker[1] is True
                        )
                        if exists and not owned:
                            raise RuntimeError(
                                "Temporary schema ownership marker mismatch; refusing to drop it."
                            )
                    if owned:
                        async with connection.begin():
                            await connection.exec_driver_sql(
                                f"DROP SCHEMA {SCHEMA} CASCADE"
                            )

                    async with connection.begin():
                        exists_after = (await connection.execute(
                            text("SELECT to_regnamespace(:schema_name) IS NOT NULL"),
                            {"schema_name": SCHEMA},
                        )).scalar_one()
                        if exists_after:
                            raise RuntimeError("Temporary schema cleanup was not verified.")
                        if await database_identity(connection) != initial_identity:
                            raise RuntimeError("Database identity changed after cleanup.")
                        public_after = await public_counts(connection)
                        if public_after != public_before:
                            raise RuntimeError("Public catalogue counts changed.")
            finally:
                await cleanup_engine.dispose()


@pytest.mark.asyncio
async def test_real_service_concurrent_revisions(private_catalogue):
    session_factory = private_catalogue["session_factory"]
    admin_id = private_catalogue["admin_id"]
    create_product = private_catalogue["create_product"]
    product_id = await create_product()
    base = datetime.now(timezone.utc).replace(microsecond=0)
    barrier = asyncio.Event()
    ready = 0

    async def create_one(index: int):
        nonlocal ready
        ready += 1
        if ready == 10:
            barrier.set()
        await barrier.wait()

        async with session_factory() as session:
            service = CustomerSellingPriceService(
                session,
                CatalogueRepository(session),
            )
            result = await service.create_price(
                admin_id=admin_id,
                product_id=product_id,
                currency="NGN",
                pricing_method="fixed_amount",
                fixed_amount=650,
                effective_from=base + timedelta(days=index),
                effective_until=base + timedelta(days=index + 1),
                evidence_note="Private PostgreSQL service concurrency test",
            )
            return result.revision

    revisions = await asyncio.wait_for(
        asyncio.gather(*(create_one(index) for index in range(10))),
        timeout=60,
    )

    assert sorted(revisions) == list(range(1, 11))
    assert len(set(revisions)) == 10

    async with session_factory() as session:
        rows = (await session.execute(text(
            f"SELECT revision FROM {SCHEMA}.customer_selling_prices "
            "WHERE product_id = :product_id "
            "ORDER BY revision"
        ), {"product_id": product_id})).scalars().all()
    assert list(rows) == list(range(1, 11))


@pytest.mark.asyncio
async def test_real_service_rejects_overlap_and_adjacent_succeeds(private_catalogue):
    session_factory = private_catalogue["session_factory"]
    admin_id = private_catalogue["admin_id"]
    create_product = private_catalogue["create_product"]
    product_id = await create_product()
    base = datetime.now(timezone.utc).replace(microsecond=0)

    async with session_factory() as session:
        first = await CustomerSellingPriceService(
            session, CatalogueRepository(session)
        ).create_price(
            admin_id=admin_id,
            product_id=product_id,
            currency="NGN",
            pricing_method="fixed_amount",
            fixed_amount=600,
            effective_from=base,
            effective_until=base + timedelta(days=10),
        )

    async with session_factory() as session:
        adjacent = await CustomerSellingPriceService(
            session, CatalogueRepository(session)
        ).create_price(
            admin_id=admin_id,
            product_id=product_id,
            currency="NGN",
            pricing_method="fixed_amount",
            fixed_amount=650,
            effective_from=base + timedelta(days=10),
            effective_until=base + timedelta(days=20),
        )

    assert first.revision == 1
    assert adjacent.revision == 2

    async with session_factory() as session:
        overlap_error = None
        try:
            await CustomerSellingPriceService(
                session, CatalogueRepository(session)
            ).create_price(
                admin_id=admin_id,
                product_id=product_id,
                currency="NGN",
                pricing_method="fixed_amount",
                fixed_amount=700,
                effective_from=base + timedelta(days=5),
                effective_until=base + timedelta(days=15),
            )
        except Exception as exc:
            overlap_error = exc
        assert overlap_error is not None


@pytest.mark.asyncio
async def test_direct_trigger_and_independent_scopes(private_catalogue):
    session_factory = private_catalogue["session_factory"]
    admin_id = private_catalogue["admin_id"]
    create_product = private_catalogue["create_product"]
    product_one = await create_product()
    product_two = await create_product()
    base = datetime.now(timezone.utc).replace(microsecond=0)

    async with session_factory() as session:
        await session.execute(text("""
            INSERT INTO cosmozpay_phase1_test.customer_selling_prices
            (id, product_id, currency, pricing_method, fixed_amount,
             effective_from, effective_until, is_active, revision,
             created_by, updated_by)
            VALUES
            (:id, :product_id, 'NGN', 'fixed_amount', 600,
             :start, :end, true, 1, :admin, :admin)
        """), {
            "id": uuid4(),
            "product_id": product_one,
            "start": base,
            "end": base + timedelta(days=10),
            "admin": admin_id,
        })
        await session.commit()

        with pytest.raises(IntegrityError):
            await session.execute(text("""
                INSERT INTO cosmozpay_phase1_test.customer_selling_prices
                (id, product_id, currency, pricing_method, fixed_amount,
                 effective_from, effective_until, is_active, revision,
                 created_by, updated_by)
                VALUES
                (:id, :product_id, 'NGN', 'fixed_amount', 650,
                 :start, :end, true, 2, :admin, :admin)
            """), {
                "id": uuid4(),
                "product_id": product_one,
                "start": base + timedelta(days=5),
                "end": base + timedelta(days=15),
                "admin": admin_id,
            })
            await session.commit()
        await session.rollback()

    async def insert_scope(product_id):
        async with session_factory() as session:
            await session.execute(text("""
                INSERT INTO cosmozpay_phase1_test.customer_selling_prices
                (id, product_id, currency, pricing_method, fixed_amount,
                 effective_from, effective_until, is_active, revision,
                 created_by, updated_by)
                VALUES
                (:id, :product_id, 'NGN', 'fixed_amount', 650,
                 :start, NULL, true, 1, :admin, :admin)
            """), {
                "id": uuid4(),
                "product_id": product_id,
                "start": base,
                "admin": admin_id,
            })
            await session.commit()

    product_three = await create_product()
    product_four = await create_product()
    await asyncio.wait_for(
        asyncio.gather(insert_scope(product_three), insert_scope(product_four)),
        timeout=30,
    )


@pytest.mark.asyncio
async def test_concurrent_overlapping_service_calls_leave_no_invalid_result(private_catalogue):
    session_factory = private_catalogue["session_factory"]
    admin_id = private_catalogue["admin_id"]
    create_product = private_catalogue["create_product"]
    product_id = await create_product()
    base = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=40)
    barrier = asyncio.Event()
    ready = 0

    async def create_one() -> bool:
        nonlocal ready
        ready += 1
        if ready == 8:
            barrier.set()
        await barrier.wait()
        try:
            async with session_factory() as session:
                await CustomerSellingPriceService(
                    session, CatalogueRepository(session)
                ).create_price(
                    admin_id=admin_id,
                    product_id=product_id,
                    currency="NGN",
                    pricing_method="fixed_amount",
                    fixed_amount=650,
                    effective_from=base,
                    effective_until=base + timedelta(days=10),
                )
            return True
        except (ValueError, IntegrityError):
            return False

    outcomes = await asyncio.wait_for(
        asyncio.gather(*(create_one() for _ in range(8))),
        timeout=60,
    )
    assert sum(outcomes) == 1

    async with session_factory() as session:
        rows = (await session.execute(text(
            f"""
            SELECT revision
            FROM {SCHEMA}.customer_selling_prices
            WHERE product_id = :product_id AND currency = 'NGN'
              AND is_active
            """
        ), {"product_id": product_id})).scalars().all()
    assert rows == [1]


@pytest.mark.asyncio
async def test_future_periods_and_direct_update_overlap_are_rejected(private_catalogue):
    session_factory = private_catalogue["session_factory"]
    admin_id = private_catalogue["admin_id"]
    create_product = private_catalogue["create_product"]
    product_id = await create_product()
    base = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=90)

    async with session_factory() as session:
        future = await CustomerSellingPriceService(
            session, CatalogueRepository(session)
        ).create_price(
            admin_id=admin_id,
            product_id=product_id,
            currency="NGN",
            pricing_method="fixed_amount",
            fixed_amount=700,
            effective_from=base,
            effective_until=base + timedelta(days=10),
        )
    assert future.revision == 1

    async with session_factory() as session:
        other = await CustomerSellingPriceService(
            session, CatalogueRepository(session)
        ).create_price(
            admin_id=admin_id,
            product_id=product_id,
            currency="NGN",
            pricing_method="fixed_amount",
            fixed_amount=750,
            effective_from=base + timedelta(days=10),
            effective_until=base + timedelta(days=20),
        )
    assert other.revision == 2

    async with session_factory() as session:
        with pytest.raises(IntegrityError):
            await session.execute(text(
                f"""
                UPDATE {SCHEMA}.customer_selling_prices
                SET effective_from = :overlap_start
                WHERE id = :price_id
                """
            ), {
                "overlap_start": base + timedelta(days=5),
                "price_id": other.id,
            })
            await session.commit()
        await session.rollback()

    async with session_factory() as session:
        persisted = await session.get(CustomerSellingPrice, other.id)
        assert persisted is not None
        assert persisted.effective_from == base + timedelta(days=10)
        assert persisted.effective_until == base + timedelta(days=20)
        assert persisted.is_active is True
        assert persisted.revision == 2

        row_count = (await session.execute(text(
            f"""
            SELECT count(*)
            FROM {SCHEMA}.customer_selling_prices
            WHERE product_id = :product_id
            """
        ), {"product_id": product_id})).scalar_one()
    assert row_count == 2


@pytest.mark.asyncio
async def test_real_historical_deactivation_and_trigger_rollback(private_catalogue):
    session_factory = private_catalogue["session_factory"]
    admin_id = private_catalogue["admin_id"]
    create_product = private_catalogue["create_product"]
    product_id = await create_product()
    now = datetime.now(timezone.utc).replace(microsecond=0)

    async with session_factory() as session:
        historical = await CustomerSellingPriceService(
            session, CatalogueRepository(session)
        ).create_price(
            admin_id=admin_id,
            product_id=product_id,
            currency="NGN",
            pricing_method="fixed_amount",
            fixed_amount=600,
            effective_from=now - timedelta(days=20),
            effective_until=now - timedelta(days=10),
        )
    async with session_factory() as session:
        newer = await CustomerSellingPriceService(
            session, CatalogueRepository(session)
        ).create_price(
            admin_id=admin_id,
            product_id=product_id,
            currency="NGN",
            pricing_method="fixed_amount",
            fixed_amount=650,
            effective_from=now - timedelta(days=5),
            effective_until=now + timedelta(days=10),
        )
    async with session_factory() as session:
        deactivated = await CustomerSellingPriceService(
            session, CatalogueRepository(session)
        ).deactivate_price(price_id=historical.id, admin_id=admin_id)
    assert deactivated.is_active is False
    assert newer.is_active is True

    async with session_factory() as session:
        persisted_historical = await session.get(CustomerSellingPrice, historical.id)
        persisted_newer = await session.get(CustomerSellingPrice, newer.id)
        overlap_count = (await session.execute(text(
            f"""
            SELECT count(*)
            FROM {SCHEMA}.customer_selling_prices a
            JOIN {SCHEMA}.customer_selling_prices b
              ON a.id < b.id
             AND a.product_id = b.product_id
             AND a.currency = b.currency
             AND a.is_active AND b.is_active
             AND a.effective_from <
                 COALESCE(b.effective_until, 'infinity'::timestamptz)
             AND b.effective_from <
                 COALESCE(a.effective_until, 'infinity'::timestamptz)
            WHERE a.product_id = :product_id
            """
        ), {"product_id": product_id})).scalar_one()
    assert persisted_historical is not None
    assert persisted_historical.is_active is False
    assert persisted_historical.effective_until == now - timedelta(days=10)
    assert persisted_historical.revision == historical.revision
    assert persisted_newer is not None
    assert persisted_newer.is_active is True
    assert persisted_newer.revision == newer.revision
    assert overlap_count == 0

    async with session_factory() as session:
        with pytest.raises(IntegrityError):
            await session.execute(text(
                f"""
                INSERT INTO {SCHEMA}.customer_selling_prices
                (id, product_id, currency, pricing_method, fixed_amount,
                 effective_from, effective_until, is_active, revision,
                 created_by, updated_by)
                VALUES
                (:id, :product_id, 'NGN', 'fixed_amount', 700,
                 :start, :same, false, 99, :admin, :admin)
                """
            ), {
                "id": uuid4(),
                "product_id": product_id,
                "start": now + timedelta(days=30),
                "same": now + timedelta(days=30),
                "admin": admin_id,
            })
            await session.commit()
        await session.rollback()

    async with session_factory() as session:
        count = (await session.execute(text(
            f"""
            SELECT count(*) FROM {SCHEMA}.customer_selling_prices
            WHERE product_id = :product_id AND revision = 99
            """
        ), {"product_id": product_id})).scalar_one()
    assert count == 0


@pytest.mark.asyncio
async def test_independent_currency_and_product_scopes(private_catalogue):
    session_factory = private_catalogue["session_factory"]
    admin_id = private_catalogue["admin_id"]
    create_product = private_catalogue["create_product"]
    product_one = await create_product()
    product_two = await create_product()
    base = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=120)

    async def create_scope(product_id, currency):
        async with session_factory() as session:
            return await CustomerSellingPriceService(
                session, CatalogueRepository(session)
            ).create_price(
                admin_id=admin_id,
                product_id=product_id,
                currency=currency,
                pricing_method="fixed_amount",
                fixed_amount=700,
                effective_from=base,
                effective_until=base + timedelta(days=10),
            )

    ngn, usd, other_product = await asyncio.wait_for(
        asyncio.gather(
            create_scope(product_one, "NGN"),
            create_scope(product_one, "USD"),
            create_scope(product_two, "NGN"),
        ),
        timeout=60,
    )
    assert (ngn.revision, usd.revision, other_product.revision) == (1, 1, 1)


@pytest.mark.asyncio
async def test_concurrent_direct_and_service_write_invariant(private_catalogue):
    session_factory = private_catalogue["session_factory"]
    admin_id = private_catalogue["admin_id"]
    create_product = private_catalogue["create_product"]
    product_id = await create_product()
    base = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=150)

    async def direct_insert() -> bool:
        try:
            async with session_factory() as session:
                await session.execute(text(
                    f"""
                    INSERT INTO {SCHEMA}.customer_selling_prices
                    (id, product_id, currency, pricing_method, fixed_amount,
                     effective_from, effective_until, is_active, revision,
                     created_by, updated_by)
                    VALUES
                    (:id, :product_id, 'NGN', 'fixed_amount', 700,
                     :start, :end, true, 1, :admin, :admin)
                    """
                ), {
                    "id": uuid4(),
                    "product_id": product_id,
                    "start": base,
                    "end": base + timedelta(days=10),
                    "admin": admin_id,
                })
                await session.commit()
            return True
        except IntegrityError:
            return False

    async def service_insert() -> bool:
        try:
            async with session_factory() as session:
                await CustomerSellingPriceService(
                    session, CatalogueRepository(session)
                ).create_price(
                    admin_id=admin_id,
                    product_id=product_id,
                    currency="NGN",
                    pricing_method="fixed_amount",
                    fixed_amount=750,
                    effective_from=base,
                    effective_until=base + timedelta(days=10),
                )
            return True
        except (ValueError, IntegrityError):
            return False

    outcomes = await asyncio.wait_for(
        asyncio.gather(direct_insert(), service_insert()),
        timeout=60,
    )
    assert sum(outcomes) == 1

    async with session_factory() as session:
        rows = (await session.execute(text(
            f"""
            SELECT revision, effective_from, effective_until
            FROM {SCHEMA}.customer_selling_prices
            WHERE product_id = :product_id AND currency = 'NGN'
            ORDER BY revision
            """
        ), {"product_id": product_id})).all()
        overlap_count = (await session.execute(text(
            f"""
            SELECT count(*)
            FROM {SCHEMA}.customer_selling_prices a
            JOIN {SCHEMA}.customer_selling_prices b
              ON a.id < b.id
             AND a.product_id = b.product_id
             AND a.currency = b.currency
             AND a.is_active AND b.is_active
             AND a.effective_from <
                 COALESCE(b.effective_until, 'infinity'::timestamptz)
             AND b.effective_from <
                 COALESCE(a.effective_until, 'infinity'::timestamptz)
            WHERE a.product_id = :product_id
            """
        ), {"product_id": product_id})).scalar_one()
    revisions = [row.revision for row in rows]
    assert len(revisions) == len(set(revisions))
    assert revisions == sorted(revisions)
    if revisions:
        assert revisions == list(range(revisions[0], revisions[-1] + 1))
    assert revisions == [1]
    assert overlap_count == 0
