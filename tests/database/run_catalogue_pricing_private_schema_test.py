from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Awaitable, Callable
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

BACKEND_ROOT = Path(__file__).resolve().parents[2]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.database.base import Base
from app.models.admin import Admin
from app.models.catalogue import (
    CatalogSyncRun,
    CustomerProduct,
    CustomerSellingPrice,
    ProductFamily,
    ProviderProductVariant,
)
from app.models.provider import Provider
from app.repositories.catalogue_repository import CatalogueRepository
from app.services.catalogue_service import CustomerSellingPriceService


SCHEMA = "cosmozpay_phase1_test"
EXPECTED_REVISION = "scal019_quote_purchase_consumption"
TEST_PROJECT_REF = "dqptbbwbrrtfkjjhqbug"
EXECUTION_ACK_ENV = "COSMOZPAY_PHASE1_PRIVATE_SCHEMA_EXECUTE"
EXECUTION_ACK_VALUE = "I_APPROVE_TEMP_SCHEMA_CREATE_AND_DROP"
EXPECTATION_PREFIX = "COSMOZPAY_PHASE1_EXPECTED_"
MIGRATION_FILE = (
    BACKEND_ROOT
    / "migrations"
    / "versions"
    / "scal015_catalogue_pricing_trigger_revision_fix.py"
)

PRIVATE_TABLES = (
    Admin.__table__,
    Provider.__table__,
    ProductFamily.__table__,
    CustomerProduct.__table__,
    ProviderProductVariant.__table__,
    CustomerSellingPrice.__table__,
    CatalogSyncRun.__table__,
)


class HarnessSafetyError(RuntimeError):
    pass


class HarnessDiagnosticError(HarnessSafetyError):
    def __init__(
        self,
        diagnostic: str,
        failure_type: str | None = None,
    ) -> None:
        self.diagnostic = diagnostic
        self.failure_type = failure_type or (
            f"{type(self).__module__}.{type(self).__qualname__}"
        )
        super().__init__(diagnostic)


class HarnessStageError(HarnessSafetyError):
    def __init__(self, stage: str, error: Exception):
        self.stage = stage
        if isinstance(error, HarnessDiagnosticError):
            self.failure_type = error.failure_type
            self.diagnostic = error.diagnostic
        else:
            self.failure_type = f"{type(error).__module__}.{type(error).__qualname__}"
            self.diagnostic = None
        detail = f" {self.diagnostic}" if self.diagnostic else ""
        super().__init__(f"{stage} failed ({self.failure_type}).{detail}")


async def _run_preflight_step(
    stage: str,
    operation: Callable[[], Awaitable[Any]],
) -> Any:
    try:
        return await operation()
    except Exception as exc:
        raise HarnessStageError(stage, exc) from exc


@dataclass(frozen=True)
class TargetIdentity:
    configured_host: str
    configured_port: int
    database: str
    server_role: str
    server_address: str
    server_port: int
    server_version: str
    server_version_num: int
    alembic_revision: str


@dataclass(frozen=True)
class TargetExpectation:
    configured_host: str
    configured_port: int
    database: str
    url_username: str
    server_role: str
    server_port: int
    server_version_num: int
    alembic_revision: str


@dataclass(frozen=True)
class PublicSnapshot:
    table_counts: tuple[tuple[str, int], ...]
    trigger_definition: str
    trigger_enabled: str
    function_source: str
    alembic_revision: str


def build_async_url(raw_url: str) -> URL:
    try:
        url = make_url(raw_url)
    except Exception as exc:
        raise HarnessSafetyError("Database URL is invalid.") from exc

    if url.drivername not in {
        "postgresql",
        "postgresql+psycopg",
        "postgresql+asyncpg",
    }:
        raise HarnessSafetyError("The private-schema harness requires PostgreSQL.")
    if not url.host or not url.database or not url.username:
        raise HarnessSafetyError(
            "The database URL must identify a host, database, and role."
        )
    return url.set(drivername="postgresql+asyncpg")


def configured_application_url() -> URL:
    from app.config.settings import settings

    return build_async_url(settings.database_url)


def configured_test_database_url(
    environment: dict[str, str] | None = None,
) -> URL:
    env = os.environ if environment is None else environment
    raw_url = env.get("TEST_DATABASE_URL", "").strip()
    if not raw_url:
        raise HarnessSafetyError(
            "TEST_DATABASE_URL is required; the application DATABASE_URL is never used."
        )
    if env.get("DATABASE_URL", "").strip():
        raise HarnessSafetyError(
            "DATABASE_URL must not be present during isolated PostgreSQL verification."
        )

    url = build_async_url(raw_url)
    if "pooler.supabase.com" not in (url.host or "").lower():
        raise HarnessSafetyError(
            "TEST_DATABASE_URL must target the dedicated PostgreSQL test pooler."
        )
    if TEST_PROJECT_REF not in (url.username or "").lower():
        raise HarnessSafetyError(
            "TEST_DATABASE_URL does not identify the dedicated PostgreSQL test project."
        )

    application_url = configured_application_url()
    if (
        (url.host or "").lower(),
        url.port or 5432,
        url.database or "",
    ) == (
        (application_url.host or "").lower(),
        application_url.port or 5432,
        application_url.database or "",
    ):
        raise HarnessSafetyError(
            "TEST_DATABASE_URL must identify a database separate from the application database."
        )
    if TEST_PROJECT_REF in (
        (application_url.host or "") + " " + (application_url.username or "")
    ).lower():
        raise HarnessSafetyError(
            "The application database configuration identifies the dedicated test project."
        )
    return url


def load_expectation(environment: dict[str, str] | None = None) -> TargetExpectation:
    env = os.environ if environment is None else environment
    expected_revision = env.get(f"{EXPECTATION_PREFIX}ALEMBIC_REVISION", "").strip()
    if expected_revision != EXPECTED_REVISION:
        raise HarnessSafetyError(
            f"{EXPECTATION_PREFIX}ALEMBIC_REVISION must equal {EXPECTED_REVISION}."
        )

    required = (
        "DATABASE_HOST",
        "DATABASE_PORT",
        "DATABASE_NAME",
        "URL_USERNAME",
        "SERVER_ROLE",
        "SERVER_PORT",
        "SERVER_VERSION_NUM",
    )
    missing = [key for key in required if not env.get(f"{EXPECTATION_PREFIX}{key}", "").strip()]
    if missing:
        raise HarnessSafetyError(
            "Missing required expected-target settings: "
            + ", ".join(f"{EXPECTATION_PREFIX}{key}" for key in missing)
        )

    try:
        return TargetExpectation(
            configured_host=env[f"{EXPECTATION_PREFIX}DATABASE_HOST"].strip().lower(),
            configured_port=int(env[f"{EXPECTATION_PREFIX}DATABASE_PORT"]),
            database=env[f"{EXPECTATION_PREFIX}DATABASE_NAME"].strip(),
            url_username=env[f"{EXPECTATION_PREFIX}URL_USERNAME"].strip(),
            server_role=env[f"{EXPECTATION_PREFIX}SERVER_ROLE"].strip(),
            server_port=int(env[f"{EXPECTATION_PREFIX}SERVER_PORT"]),
            server_version_num=int(env[f"{EXPECTATION_PREFIX}SERVER_VERSION_NUM"]),
            alembic_revision=expected_revision,
        )
    except ValueError as exc:
        raise HarnessSafetyError("Expected target port/version values must be integers.") from exc


def validate_execution_opt_in(environment: dict[str, str] | None = None) -> None:
    env = os.environ if environment is None else environment
    if env.get(EXECUTION_ACK_ENV) != EXECUTION_ACK_VALUE:
        raise HarnessSafetyError(
            f"Execution requires {EXECUTION_ACK_ENV}={EXECUTION_ACK_VALUE}."
        )
    load_expectation(env)


def validate_target(
    url: URL,
    identity: TargetIdentity,
    expected: TargetExpectation,
) -> None:
    actual_url_target = (
        (url.host or "").lower(),
        url.port or 5432,
        url.database or "",
        url.username or "",
    )
    expected_url_target = (
        expected.configured_host,
        expected.configured_port,
        expected.database,
        expected.url_username,
    )
    if actual_url_target != expected_url_target:
        raise HarnessSafetyError(
            "Configured TEST_DATABASE_URL does not match the approved target."
        )

    if not identity.server_address or identity.server_port <= 0:
        raise HarnessSafetyError(
            "Connected PostgreSQL did not report a concrete server address and port."
        )

    actual_server_target = (
        identity.database,
        identity.server_role,
        identity.server_port,
        identity.server_version_num,
        identity.alembic_revision,
    )
    expected_server_target = (
        expected.database,
        expected.server_role,
        expected.server_port,
        expected.server_version_num,
        expected.alembic_revision,
    )
    if actual_server_target != expected_server_target:
        raise HarnessSafetyError("Connected PostgreSQL identity differs from the approved target.")


def _quote_schema() -> str:
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", SCHEMA):
        raise HarnessSafetyError("Private schema name is not a valid fixed identifier.")
    return f'"{SCHEMA}"'


def private_trigger_function_sql() -> str:
    source_body = _trigger_source_body()
    qualified_body, references = re.subn(
        r"(?<![\w.])customer_selling_prices(?![\w])",
        f"{_quote_schema()}.customer_selling_prices",
        source_body,
        flags=re.IGNORECASE,
    )
    if references != 2:
        raise HarnessSafetyError(
            "Unexpected scal015 trigger source; expected exactly two catalogue table references."
        )

    return f"""
        CREATE FUNCTION {_quote_schema()}.enforce_customer_selling_price_guard()
        RETURNS trigger
        LANGUAGE plpgsql
        SECURITY INVOKER
        SET search_path TO pg_catalog, {_quote_schema()}, pg_temp
        AS $function$
        {qualified_body}
        $function$
    """


def _trigger_source_body() -> str:
    migration_sql = MIGRATION_FILE.read_text(encoding="utf-8")
    match = re.search(
        r"CREATE\s+OR\s+REPLACE\s+FUNCTION\s+enforce_customer_selling_price_guard\s*"
        r"\(\s*\)\s*RETURNS\s+trigger\s+LANGUAGE\s+plpgsql\s+AS\s+\$function\$(.*?)"
        r"\$function\$;",
        migration_sql,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if match is None:
        raise HarnessDiagnosticError(
            "Could not extract the expected pricing-trigger function from migration scal015."
        )
    return match.group(1).strip()


def _normalize_sql(source: str) -> str:
    return re.sub(r"\s+", " ", source).strip().rstrip(";")


def _validate_public_trigger_definition(definition: str) -> None:
    if not isinstance(definition, str) or not definition.strip():
        raise HarnessDiagnosticError(
            "Public pricing trigger definition is empty or unavailable."
        )
    normalized = _normalize_sql(definition).replace('"', "").lower()
    match = re.fullmatch(
        r"create trigger (?P<name>\S+) "
        r"(?P<timing>before|after|instead of) "
        r"(?P<events>.+?) "
        r"on (?P<table>\S+) "
        r"for each row execute function (?P<function>[\w.]+)\(\)",
        normalized,
    )
    if match is None:
        raise HarnessDiagnosticError(
            "Public pricing trigger definition is not a recognizable row-level trigger."
        )

    if match.group("name") != "trg_customer_selling_prices_guard":
        raise HarnessDiagnosticError(
            "Public pricing trigger has an unexpected trigger name."
        )
    if match.group("timing") != "before":
        raise HarnessDiagnosticError(
            "Public pricing trigger must run before row changes."
        )
    if match.group("table") not in {
        "customer_selling_prices",
        "public.customer_selling_prices",
    }:
        raise HarnessDiagnosticError(
            "Public pricing trigger is attached to an unexpected table."
        )
    if match.group("function") not in {
        "enforce_customer_selling_price_guard",
        "public.enforce_customer_selling_price_guard",
    }:
        raise HarnessDiagnosticError(
            "Public pricing trigger calls an unexpected function."
        )

    events = re.fullmatch(
        r"insert or update of (?P<columns>.+)",
        match.group("events"),
    )
    if events is None:
        raise HarnessDiagnosticError(
            "Public pricing trigger must cover INSERT and column-specific UPDATE events."
        )
    expected_columns = {
        "product_id",
        "currency",
        "revision",
        "effective_from",
        "effective_until",
        "is_active",
    }
    actual_columns = {
        column.strip() for column in events.group("columns").split(",")
    }
    if actual_columns != expected_columns:
        raise HarnessDiagnosticError(
            "Public pricing trigger UPDATE columns do not match the expected pricing guard."
        )


async def _run_public_snapshot_query(label: str, operation: Callable[[], Awaitable[Any]]) -> Any:
    try:
        return await operation()
    except Exception as exc:
        failure_type = f"{type(exc).__module__}.{type(exc).__qualname__}"
        raise HarnessDiagnosticError(
            f"Unable to read {label} during the public-state snapshot.",
            failure_type=failure_type,
        ) from exc


async def _read_target_identity(connection, url: URL) -> TargetIdentity:
    row = (
        await connection.execute(
            text(
                """
                SELECT current_database(),
                       current_user,
                       inet_server_addr()::text,
                       inet_server_port(),
                       current_setting('server_version'),
                       current_setting('server_version_num')::integer,
                       (SELECT version_num FROM public.alembic_version)
                """
            )
        )
    ).one()
    if row[2] is None or row[3] is None:
        raise HarnessSafetyError("PostgreSQL did not report a concrete server address and port.")
    if row[6] != EXPECTED_REVISION:
        raise HarnessSafetyError("Connected database is not at the required Alembic revision.")
    return TargetIdentity(
        configured_host=(url.host or "").lower(),
        configured_port=url.port or 5432,
        database=row[0],
        server_role=row[1],
        server_address=row[2],
        server_port=row[3],
        server_version=row[4],
        server_version_num=row[5],
        alembic_revision=row[6],
    )


async def _public_snapshot(connection) -> PublicSnapshot:
    table_names = (
        "admins",
        "catalog_sync_runs",
        "customer_products",
        "customer_selling_prices",
        "product_families",
        "provider_product_variants",
        "providers",
    )
    counts: list[tuple[str, int]] = []
    for table_name in table_names:
        async def read_table_count():
            return (
                await connection.execute(
                    text(f'SELECT count(*) FROM public."{table_name}"')
                )
            ).scalar_one()

        count = await _run_public_snapshot_query(
            f"public.{table_name} row count",
            read_table_count,
        )
        counts.append((table_name, int(count)))

    async def read_function():
        return (
            await connection.execute(
                text(
                    """
                    SELECT p.prosrc
                    FROM pg_catalog.pg_proc AS p
                    JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace
                    WHERE n.nspname = 'public'
                      AND p.proname = 'enforce_customer_selling_price_guard'
                      AND p.pronargs = 0
                    """
                )
            )
        ).one_or_none()

    function_row = await _run_public_snapshot_query(
        "public pricing-trigger function definition",
        read_function,
    )
    if function_row is None:
        raise HarnessDiagnosticError(
            "Public pricing-trigger function enforce_customer_selling_price_guard() was not found."
        )
    if not isinstance(function_row[0], str) or not function_row[0].strip():
        raise HarnessDiagnosticError(
            "Public pricing-trigger function body is empty or unavailable."
        )

    async def read_trigger():
        return (
            await connection.execute(
                text(
                    """
                    SELECT pg_catalog.pg_get_triggerdef(t.oid, true),
                           t.tgenabled
                    FROM pg_catalog.pg_trigger AS t
                    JOIN pg_catalog.pg_class AS c ON c.oid = t.tgrelid
                    JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public'
                      AND c.relname = 'customer_selling_prices'
                      AND t.tgname = 'trg_customer_selling_prices_guard'
                      AND NOT t.tgisinternal
                    """
                )
            )
        ).one_or_none()

    trigger_row = await _run_public_snapshot_query(
        "public customer_selling_prices guard trigger",
        read_trigger,
    )
    if trigger_row is None:
        raise HarnessDiagnosticError(
            "Public trigger trg_customer_selling_prices_guard was not found on customer_selling_prices."
        )
    trigger_enabled = trigger_row[1]
    if isinstance(trigger_enabled, bytes):
        try:
            trigger_enabled = trigger_enabled.decode("ascii")
        except UnicodeDecodeError as exc:
            raise HarnessDiagnosticError(
                "Public pricing trigger has an invalid enabled status."
            ) from exc
    if isinstance(trigger_enabled, str):
        trigger_enabled = trigger_enabled.strip().upper()
    else:
        trigger_enabled = ""
    if trigger_enabled not in {"O", "A"}:
        raise HarnessDiagnosticError(
            "Public pricing trigger is not enabled for ordinary sessions."
        )
    _validate_public_trigger_definition(trigger_row[0])

    try:
        expected_function = _normalize_sql(_trigger_source_body())
    except HarnessDiagnosticError:
        raise
    except Exception as exc:
        failure_type = f"{type(exc).__module__}.{type(exc).__qualname__}"
        raise HarnessDiagnosticError(
            "Unable to load the expected pricing-trigger function from migration scal015.",
            failure_type=failure_type,
        ) from exc
    if _normalize_sql(function_row[0]) != expected_function:
        raise HarnessDiagnosticError(
            "Deployed public pricing-trigger function body differs from migration scal015."
        )

    async def read_revision():
        return (
            await connection.execute(
                text("SELECT version_num FROM public.alembic_version")
            )
        ).scalar_one()

    revision = await _run_public_snapshot_query(
        "public Alembic revision",
        read_revision,
    )
    if revision != EXPECTED_REVISION:
        raise HarnessDiagnosticError(
            "Alembic revision changed or differs from the required revision during the public-state snapshot."
        )
    return PublicSnapshot(
        table_counts=tuple(counts),
        trigger_definition=trigger_row[0],
        trigger_enabled=trigger_enabled,
        function_source=function_row[0],
        alembic_revision=revision,
    )


async def _read_only_preflight(
    engine: AsyncEngine,
    url: URL,
    expected: TargetExpectation | None,
) -> tuple[TargetIdentity, PublicSnapshot]:
    async def acquire_connection():
        connection = engine.connect()
        await connection.start()
        return connection

    connection = await _run_preflight_step(
        "connection acquisition",
        acquire_connection,
    )
    try:
        async with connection.begin():
            await _run_preflight_step(
                "read-only transaction setup",
                lambda: connection.exec_driver_sql("SET TRANSACTION READ ONLY"),
            )
            identity = await _run_preflight_step(
                "database identity, version, and revision query",
                lambda: _read_target_identity(connection, url),
            )
            if expected is not None:
                async def validate_identity():
                    validate_target(url, identity, expected)

                await _run_preflight_step(
                    "target identity validation",
                    validate_identity,
                )
            snapshot = await _run_preflight_step(
                "public-state snapshot and pricing function/trigger verification",
                lambda: _public_snapshot(connection),
            )

            async def check_private_schema_absent():
                result = await connection.execute(
                    text("SELECT to_regnamespace(:schema_name) IS NOT NULL"),
                    {"schema_name": SCHEMA},
                )
                return result.scalar_one()

            schema_exists = await _run_preflight_step(
                "private-schema absence check",
                check_private_schema_absent,
            )
            if schema_exists:
                raise HarnessStageError(
                    "private-schema absence check",
                    HarnessSafetyError(
                        f"Refusing to use pre-existing schema {SCHEMA}; it will not be dropped."
                    ),
                )
            return identity, snapshot
    finally:
        await connection.close()


def _print_identity(identity: TargetIdentity) -> None:
    print(f"Configured test PostgreSQL host: {identity.configured_host}")
    print(f"Configured port: {identity.configured_port}")
    print(f"Database: {identity.database}")
    print(f"Role: {identity.server_role}")
    print(f"Server address: {identity.server_address}")
    print(f"Server port: {identity.server_port}")
    print(f"Server version: {identity.server_version}")
    print(f"Alembic revision: {identity.alembic_revision}")
    print("Connection string and credentials: not displayed")


def _create_dedicated_engine(url: URL) -> AsyncEngine:
    return create_async_engine(
        url,
        pool_size=16,
        max_overflow=0,
        pool_pre_ping=True,
        pool_timeout=20,
        pool_recycle=900,
        echo=False,
        connect_args={"timeout": 15},
    )


async def inspect_target() -> None:
    url = configured_test_database_url()
    engine = _create_dedicated_engine(url)
    try:
        identity, _ = await _read_only_preflight(engine, url, expected=None)
        _print_identity(identity)
        print(f"Private schema {SCHEMA}: absent")
        print("Inspection mode: read-only; no schema or row writes performed")
    finally:
        await engine.dispose()


async def _create_private_schema(
    engine: AsyncEngine,
    url: URL,
    expected: TargetExpectation,
    initial_snapshot: PublicSnapshot,
    run_token: UUID,
) -> None:
    schema = _quote_schema()
    async with engine.connect() as connection:
        async with connection.begin():
            await connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            identity = await _read_target_identity(connection, url)
            validate_target(url, identity, expected)
            current_snapshot = await _public_snapshot(connection)
            if current_snapshot != initial_snapshot:
                raise HarnessSafetyError(
                    "Test database baseline changed between inspection and schema creation."
                )
            schema_exists = (
                await connection.execute(
                    text("SELECT to_regnamespace(:schema_name) IS NOT NULL"),
                    {"schema_name": SCHEMA},
                )
            ).scalar_one()
            if schema_exists:
                raise HarnessSafetyError(
                    f"Refusing to use pre-existing schema {SCHEMA}; it will not be dropped."
                )
        async with connection.begin():
            await connection.exec_driver_sql(
                f"CREATE SCHEMA {schema} AUTHORIZATION CURRENT_USER"
            )
            await connection.exec_driver_sql(
                f"COMMENT ON SCHEMA {schema} IS 'cosmozpay-phase1-private-run:{run_token}'"
            )
            await connection.exec_driver_sql(
                f"REVOKE ALL ON SCHEMA {schema} FROM PUBLIC"
            )
            translated_connection = await connection.execution_options(
                schema_translate_map={None: SCHEMA}
            )
            await translated_connection.run_sync(
                lambda sync_connection: Base.metadata.create_all(
                    sync_connection,
                    tables=PRIVATE_TABLES,
                )
            )
            await connection.exec_driver_sql(private_trigger_function_sql())
            await connection.exec_driver_sql(
                f"""
                CREATE TRIGGER trg_customer_selling_prices_guard
                BEFORE INSERT OR UPDATE OF
                    product_id, currency, revision,
                    effective_from, effective_until, is_active
                ON {schema}.customer_selling_prices
                FOR EACH ROW
                EXECUTE FUNCTION {schema}.enforce_customer_selling_price_guard()
                """
            )


async def _seed_private_records(
    session_factory,
    product_ids: tuple[UUID, ...],
) -> tuple[UUID, UUID, tuple[UUID, ...]]:
    schema = _quote_schema()
    admin_id, provider_id, family_id = uuid4(), uuid4(), uuid4()
    created_at = datetime.now(timezone.utc)

    async with session_factory() as session:
        await session.execute(
            text(
                f"""
                INSERT INTO {schema}.admins (
                    id, email, username, role, status, is_active, is_super_admin,
                    mfa_enabled, failed_login_attempts, created_at, updated_at
                )
                VALUES (
                    :id, :email, :username, :role, :status, :is_active,
                    :is_super_admin, :mfa_enabled, :failed_login_attempts,
                    :created_at, :updated_at
                )
                """
            ),
            {
                "id": admin_id,
                "email": f"phase1-{admin_id.hex}@example.test",
                "username": f"phase1-{admin_id.hex[:16]}",
                "role": "admin",
                "status": "active",
                "is_active": True,
                "is_super_admin": False,
                "mfa_enabled": False,
                "failed_login_attempts": 0,
                "created_at": created_at,
                "updated_at": created_at,
            },
        )
        await session.execute(
            text(
                f"""
                INSERT INTO {schema}.providers (
                    id, code, name, category, status, is_active, environment,
                    priority, created_at, updated_at
                )
                VALUES (
                    :id, :code, :name, :category, :status, :is_active,
                    :environment, :priority, :created_at, :updated_at
                )
                """
            ),
            {
                "id": provider_id,
                "code": f"PH1-{provider_id.hex[:16]}",
                "name": f"Phase1 {provider_id.hex[:16]}",
                "category": "phase1-test",
                "status": "active",
                "is_active": True,
                "environment": "test",
                "priority": 0,
                "created_at": created_at,
                "updated_at": created_at,
            },
        )
        await session.execute(
            text(
                f"""
                INSERT INTO {schema}.product_families (
                    id, code, name, is_active, sort_order, created_at, updated_at
                )
                VALUES (
                    :id, :code, :name, :is_active, :sort_order, :created_at,
                    :updated_at
                )
                """
            ),
            {
                "id": family_id,
                "code": f"PH1-{family_id.hex[:16]}",
                "name": "Phase 1 private test family",
                "is_active": True,
                "sort_order": 0,
                "created_at": created_at,
                "updated_at": created_at,
            },
        )
        for product_id in product_ids:
            product = CustomerProduct(
                id=product_id,
                family_id=family_id,
                code=f"PH1-P-{product_id.hex[:16]}",
                name=f"Phase 1 private product {product_id.hex[:8]}",
                currency="NGN",
                service_mode="fixed_package",
                is_active=True,
                sort_order=0,
            )
            session.add(product)
        await session.commit()
    return admin_id, provider_id, product_ids


def _service(session, *, repository: CatalogueRepository | None = None):
    actual_repository = repository or CatalogueRepository(session)
    return CustomerSellingPriceService(session, actual_repository)


async def _service_create(
    session_factory,
    *,
    admin_id: UUID,
    product_id: UUID,
    currency: str,
    start: datetime,
    end: datetime | None,
    amount: Decimal = Decimal("650.00"),
    repository: CatalogueRepository | None = None,
) -> CustomerSellingPrice:
    async with session_factory() as session:
        return await _service(session, repository=repository).create_price(
            admin_id=admin_id,
            product_id=product_id,
            currency=currency,
            pricing_method="fixed_amount",
            fixed_amount=amount,
            effective_from=start,
            effective_until=end,
            evidence_note="Synthetic private-schema PostgreSQL test",
        )


async def _run_service_revision_test(session_factory, admin_id, product_id) -> list[int]:
    base = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=2)
    ready = 0
    ready_lock = asyncio.Lock()
    start_event = asyncio.Event()

    async def create_revision(index: int) -> int:
        nonlocal ready
        async with ready_lock:
            ready += 1
            if ready == 10:
                start_event.set()
        await start_event.wait()
        result = await _service_create(
            session_factory,
            admin_id=admin_id,
            product_id=product_id,
            currency="NGN",
            start=base + timedelta(days=index),
            end=base + timedelta(days=index + 1),
        )
        return result.revision

    tasks = [asyncio.create_task(create_revision(index)) for index in range(10)]
    try:
        revisions = await asyncio.wait_for(asyncio.gather(*tasks), timeout=60)
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    if sorted(revisions) != list(range(1, 11)):
        raise HarnessSafetyError("Ten concurrent service calls did not produce revisions 1 through 10.")
    return revisions


async def _run_overlapping_service_test(session_factory, admin_id, product_id) -> None:
    base = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=30)
    ready = 0
    ready_lock = asyncio.Lock()
    start_event = asyncio.Event()

    async def create_overlapping() -> bool:
        nonlocal ready
        async with ready_lock:
            ready += 1
            if ready == 8:
                start_event.set()
        await start_event.wait()
        try:
            await _service_create(
                session_factory,
                admin_id=admin_id,
                product_id=product_id,
                currency="NGN",
                start=base,
                end=base + timedelta(days=5),
            )
            return True
        except ValueError:
            return False

    tasks = [asyncio.create_task(create_overlapping()) for _ in range(8)]
    try:
        outcomes = await asyncio.wait_for(asyncio.gather(*tasks), timeout=60)
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    if sum(outcomes) != 1:
        raise HarnessSafetyError("Concurrent overlapping service calls did not accept exactly one price.")


async def _run_adjacent_period_test(session_factory, admin_id, product_id) -> None:
    start = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=60)
    first = await _service_create(
        session_factory,
        admin_id=admin_id,
        product_id=product_id,
        currency="NGN",
        start=start,
        end=start + timedelta(days=5),
    )
    second = await _service_create(
        session_factory,
        admin_id=admin_id,
        product_id=product_id,
        currency="NGN",
        start=start + timedelta(days=5),
        end=start + timedelta(days=10),
    )
    if (first.revision, second.revision) != (1, 2):
        raise HarnessSafetyError("Adjacent service periods did not both commit as sequential revisions.")


async def _run_update_and_direct_trigger_test(
    session_factory,
    admin_id: UUID,
    product_id: UUID,
) -> None:
    schema = _quote_schema()
    start = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=90)
    created_at = datetime.now(timezone.utc)
    first = await _service_create(
        session_factory,
        admin_id=admin_id,
        product_id=product_id,
        currency="NGN",
        start=start,
        end=start + timedelta(days=10),
    )
    second = await _service_create(
        session_factory,
        admin_id=admin_id,
        product_id=product_id,
        currency="NGN",
        start=start + timedelta(days=10),
        end=start + timedelta(days=20),
    )

    async with session_factory() as session:
        with expect_integrity_error():
            await session.execute(
                text(
                    f"""
                    UPDATE {schema}.customer_selling_prices
                    SET effective_from = :overlap_start
                    WHERE id = :price_id
                    """
                ),
                {
                    "overlap_start": start + timedelta(days=5),
                    "price_id": second.id,
                },
            )
            await session.commit()
        await session.rollback()

    async with session_factory() as session:
        with expect_integrity_error():
            await session.execute(
                text(
                    f"""
                    INSERT INTO {schema}.customer_selling_prices
                    (id, product_id, currency, pricing_method, fixed_amount,
                     effective_from, effective_until, is_active, revision,
                     created_by, updated_by, created_at, updated_at)
                    VALUES
                    (:id, :product_id, 'NGN', 'fixed_amount', 700,
                     :start, :end, true, 3, :admin, :admin,
                     :created_at, :updated_at)
                    """
                ),
                {
                    "id": uuid4(),
                    "product_id": product_id,
                    "start": start + timedelta(days=4),
                    "end": start + timedelta(days=12),
                    "admin": admin_id,
                    "created_at": created_at,
                    "updated_at": created_at,
                },
            )
            await session.commit()
        await session.rollback()


@contextmanager
def expect_integrity_error():
    try:
        yield
    except IntegrityError:
        return
    raise HarnessSafetyError("Private trigger did not reject the invalid write.")


async def _run_independent_scope_test(
    session_factory,
    admin_id: UUID,
    product_id: UUID,
) -> None:
    start = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=120)
    async with session_factory() as held_session:
        async with held_session.begin():
            await CatalogueRepository(held_session).lock_selling_price_scope(
                product_id=product_id,
                currency="NGN",
            )
            other_scope = await asyncio.wait_for(
                _service_create(
                    session_factory,
                    admin_id=admin_id,
                    product_id=product_id,
                    currency="USD",
                    start=start,
                    end=start + timedelta(days=2),
                ),
                timeout=10,
            )
            if other_scope.currency != "USD":
                raise HarnessSafetyError("Independent currency scope did not complete.")


async def _run_historical_deactivation_test(
    session_factory,
    admin_id: UUID,
    product_id: UUID,
) -> None:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    historical = await _service_create(
        session_factory,
        admin_id=admin_id,
        product_id=product_id,
        currency="NGN",
        start=now - timedelta(days=20),
        end=now - timedelta(days=10),
    )
    newer = await _service_create(
        session_factory,
        admin_id=admin_id,
        product_id=product_id,
        currency="NGN",
        start=now - timedelta(days=5),
        end=now + timedelta(days=10),
    )
    async with session_factory() as session:
        deactivated = await _service(session).deactivate_price(
            price_id=historical.id,
            admin_id=admin_id,
        )
    if deactivated.is_active or not newer.is_active:
        raise HarnessSafetyError("Historical deactivation changed or blocked the newer valid revision.")


async def _run_transaction_rollback_test(
    session_factory,
    admin_id: UUID,
    product_id: UUID,
) -> None:
    start = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=180)
    original = await _service_create(
        session_factory,
        admin_id=admin_id,
        product_id=product_id,
        currency="NGN",
        start=start,
        end=None,
    )

    class InvalidRevisionRepository(CatalogueRepository):
        async def add(self, record: Any) -> Any:
            record.revision = 0
            return await super().add(record)

    async with session_factory() as session:
        try:
            await _service(session, repository=InvalidRevisionRepository(session)).create_price(
                admin_id=admin_id,
                product_id=product_id,
                currency="NGN",
                pricing_method="fixed_amount",
                fixed_amount=Decimal("700.00"),
                effective_from=start + timedelta(days=10),
                effective_until=None,
            )
        except IntegrityError:
            await session.rollback()
        else:
            raise HarnessSafetyError("Expected database constraint failure did not occur.")

    async with session_factory() as session:
        stored = await session.get(CustomerSellingPrice, original.id)
        if stored is None or stored.effective_until is not None or not stored.is_active:
            raise HarnessSafetyError("Failed service transaction left the previous price modified.")
        count = (
            await session.execute(
                text(
                    f"""
                    SELECT count(*) FROM {_quote_schema()}.customer_selling_prices
                    WHERE product_id = :product_id
                    """
                ),
                {"product_id": product_id},
            )
        ).scalar_one()
        if count != 1:
            raise HarnessSafetyError("Failed service transaction left a partial price record.")


async def _run_matrix(engine: AsyncEngine, admin_id: UUID, product_ids: tuple[UUID, ...]) -> dict[str, str]:
    translated_engine = engine.execution_options(
        schema_translate_map={None: SCHEMA}
    )
    session_factory = async_sessionmaker(
        translated_engine,
        expire_on_commit=False,
        autoflush=False,
    )
    results: dict[str, str] = {}
    revisions = await _run_service_revision_test(session_factory, admin_id, product_ids[0])
    results["concurrent revisions"] = (
        "passed: 10 independent sessions returned revisions "
        + ", ".join(str(revision) for revision in sorted(revisions))
    )
    await _run_overlapping_service_test(session_factory, admin_id, product_ids[1])
    results["concurrent overlapping service calls"] = "passed: exactly one of 8 calls committed"
    await _run_adjacent_period_test(session_factory, admin_id, product_ids[2])
    results["adjacent periods"] = "passed: both adjacent half-open periods committed"
    await _run_update_and_direct_trigger_test(session_factory, admin_id, product_ids[3])
    results["overlapping update"] = "passed: private trigger rejected the overlapping update"
    results["direct trigger enforcement"] = "passed: private trigger rejected direct overlapping insert"
    await _run_independent_scope_test(session_factory, admin_id, product_ids[4])
    results["independent scope"] = "passed: USD service call completed while NGN lock was held"
    await _run_historical_deactivation_test(session_factory, admin_id, product_ids[5])
    results["historical deactivation"] = "passed: old revision deactivated with newer valid price"
    await _run_transaction_rollback_test(session_factory, admin_id, product_ids[6])
    results["transaction rollback"] = "passed: forced constraint failure left no partial state"
    return results


async def _verify_private_absent(connection) -> None:
    row = (
        await connection.execute(
            text(
                """
                SELECT to_regnamespace(:schema_name) IS NULL,
                       (SELECT count(*) FROM pg_catalog.pg_class
                        WHERE relnamespace = to_regnamespace(:schema_name)),
                       (SELECT count(*) FROM pg_catalog.pg_proc
                        WHERE pronamespace = to_regnamespace(:schema_name))
                """
            ),
            {"schema_name": SCHEMA},
        )
    ).one()
    if row[0] is not True or row[1] != 0 or row[2] != 0:
        raise HarnessSafetyError("Private schema or child objects remain after cleanup.")


async def _private_schema_owned_by_run(connection, run_token: UUID) -> bool:
    row = (
        await connection.execute(
            text(
                """
                SELECT pg_catalog.obj_description(n.oid, 'pg_namespace'),
                       pg_catalog.pg_get_userbyid(n.nspowner) = current_user
                FROM pg_catalog.pg_namespace AS n
                WHERE n.nspname = :schema_name
                """
            ),
            {"schema_name": SCHEMA},
        )
    ).one_or_none()
    return (
        row is not None
        and row[0] == f"cosmozpay-phase1-private-run:{run_token}"
        and row[1] is True
    )


async def execute_harness() -> dict[str, str]:
    validate_execution_opt_in()
    expected = load_expectation()
    url = configured_test_database_url()
    engine = _create_dedicated_engine(url)
    snapshot: PublicSnapshot | None = None
    identity: TargetIdentity | None = None
    test_error: tuple[str, BaseException] | None = None
    cleanup_error: tuple[str, BaseException] | None = None
    results: dict[str, str] = {}
    test_ids = tuple(uuid4() for _ in range(8))
    run_token = uuid4()
    execution_stage = "read-only preflight"
    cleanup_stage = "connection disposal"
    schema_creation_attempted = False
    schema_created = False

    try:
        identity, snapshot = await _read_only_preflight(engine, url, expected)
        execution_stage = "private-schema creation"
        schema_creation_attempted = True
        await _create_private_schema(
            engine,
            url,
            expected,
            snapshot,
            run_token,
        )
        schema_created = True
        translated_engine = engine.execution_options(
            schema_translate_map={None: SCHEMA}
        )
        seed_factory = async_sessionmaker(
            translated_engine,
            expire_on_commit=False,
            autoflush=False,
        )
        execution_stage = "record seeding"
        admin_id, _provider_id, seeded_ids = await _seed_private_records(
            seed_factory,
            test_ids,
        )
        execution_stage = "concurrency matrix"
        results = await _run_matrix(engine, admin_id, seeded_ids)
    except HarnessStageError as exc:
        test_error = (
            f"{execution_stage} / {exc.stage}",
            exc,
        )
    except BaseException as exc:
        test_error = (
            execution_stage,
            exc,
        )
    finally:
        checked_out = engine.sync_engine.pool.checkedout()
        try:
            await engine.dispose()
        except BaseException as exc:
            cleanup_error = ("connection disposal", exc)
        if checked_out:
            cleanup_error = (
                "connection disposal",
                HarnessSafetyError(
                    f"Refusing schema cleanup while {checked_out} database connections remain checked out."
                ),
            )
        elif snapshot is not None:
            cleanup_engine: AsyncEngine | None = None
            try:
                cleanup_stage = "cleanup engine initialization"
                cleanup_engine = _create_dedicated_engine(url)
                cleanup_stage = "cleanup identity verification"
                async with cleanup_engine.connect() as connection:
                    async with connection.begin():
                        await connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                        cleanup_identity = await _read_target_identity(connection, url)
                        validate_target(url, cleanup_identity, expected)
                        owned = await _private_schema_owned_by_run(connection, run_token)
                        exists = (
                            await connection.execute(
                                text("SELECT to_regnamespace(:schema_name) IS NOT NULL"),
                                {"schema_name": SCHEMA},
                            )
                        ).scalar_one()
                    if owned:
                        cleanup_stage = "private-schema drop"
                        async with connection.begin():
                            await connection.exec_driver_sql(
                                f"DROP SCHEMA {_quote_schema()} CASCADE"
                            )
                    elif exists:
                        raise HarnessSafetyError(
                            "Schema exists but is not marked as created by this harness run; refusing to drop."
                        )

                    cleanup_stage = "final cleanup verification"
                    async with connection.begin():
                        await connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                        await _verify_private_absent(connection)
                        final_identity = await _read_target_identity(connection, url)
                        validate_target(url, final_identity, expected)
                        final_snapshot = await _public_snapshot(connection)
                        if final_snapshot != snapshot:
                            raise HarnessSafetyError(
                                "Test database public catalogue state, trigger/function, or revision changed."
                            )
            except BaseException as exc:
                if cleanup_error is None:
                    cleanup_error = (cleanup_stage, exc)
            finally:
                if cleanup_engine is not None:
                    try:
                        cleanup_stage = "cleanup connection disposal"
                        await cleanup_engine.dispose()
                    except BaseException as exc:
                        if cleanup_error is None:
                            cleanup_error = ("cleanup connection disposal", exc)

    if cleanup_error is not None:
        failed_stage, exc = cleanup_error
        raise HarnessSafetyError(
            f"{failed_stage} failed ({type(exc).__name__}); final cleanup state is not verified."
        ) from exc
    if test_error is not None:
        failed_stage, error = test_error
        failure_type = (
            error.failure_type
            if isinstance(error, HarnessStageError)
            else f"{type(error).__module__}.{type(error).__qualname__}"
        )
        diagnostic = (
            f" {error.diagnostic}"
            if isinstance(error, HarnessStageError) and error.diagnostic
            else ""
        )
        if snapshot is None:
            cleanup_status = "read-only preflight did not complete; no schema writes were attempted"
        elif schema_creation_attempted and not schema_created:
            cleanup_status = "schema creation failed; cleanup and final-state verification passed"
        elif schema_created:
            cleanup_status = "test failed after schema creation; cleanup and final-state verification passed"
        else:
            cleanup_status = "no schema creation was attempted; absence and final-state verification passed"
        raise HarnessSafetyError(
            f"{failed_stage} failed ({failure_type}).{diagnostic} {cleanup_status}."
        ) from error
    if identity is None or snapshot is None or len(results) != 8:
        raise HarnessSafetyError("Harness did not complete every required verification case.")
    _print_identity(identity)
    print("Preflight: passed")
    print("Private-schema creation: passed")
    print("Concurrency matrix: passed (8 cases)")
    for case, outcome in results.items():
        print(f"{case}: {outcome}")
    print("Cleanup and final verification: passed; private schema absent and public state unchanged")
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Read-only inspection or explicitly approved private-schema Phase 1 "
            "PostgreSQL verification against the dedicated TEST_DATABASE_URL. "
            "No mode is selected by default."
        )
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--inspect", action="store_true", help="connect read-only; never writes")
    mode.add_argument("--execute", action="store_true", help="create/test/drop the private schema")
    arguments = parser.parse_args(argv)

    try:
        if arguments.inspect:
            asyncio.run(inspect_target())
        else:
            asyncio.run(execute_harness())
    except HarnessSafetyError as exc:
        print(f"Safety check failed: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(
            f"Harness failed ({type(exc).__name__}); credentials and connection string are suppressed.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
