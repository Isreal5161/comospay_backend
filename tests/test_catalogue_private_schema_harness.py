from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable


BACKEND_ROOT = Path(__file__).resolve().parents[1]
HARNESS_PATH = (
    BACKEND_ROOT
    / "tests"
    / "database"
    / "run_catalogue_pricing_private_schema_test.py"
)
spec = importlib.util.spec_from_file_location(
    "catalogue_pricing_private_schema_harness",
    HARNESS_PATH,
)
assert spec is not None and spec.loader is not None
harness = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = harness
spec.loader.exec_module(harness)


def _expected_environment() -> dict[str, str]:
    prefix = harness.EXPECTATION_PREFIX
    return {
        "TEST_DATABASE_URL": (
            "postgresql+asyncpg://postgres.dqptbbwbrrtfkjjhqbug:"
            "secret@aws-0-us-east-1.pooler.supabase.com:6543/postgres"
        ),
        harness.EXECUTION_ACK_ENV: harness.EXECUTION_ACK_VALUE,
        f"{prefix}ALEMBIC_REVISION": harness.EXPECTED_REVISION,
        f"{prefix}DATABASE_HOST": "db.example.test",
        f"{prefix}DATABASE_PORT": "5432",
        f"{prefix}DATABASE_NAME": "cosmozpay_test",
        f"{prefix}DATABASE_USER": "cosmozpay_test_role",
        f"{prefix}SERVER_ADDRESS": "192.0.2.10",
        f"{prefix}SERVER_PORT": "5432",
        f"{prefix}SERVER_VERSION_NUM": "160004",
    }


def test_application_url_is_normalized_to_asyncpg_without_exposing_credentials():
    url = harness.build_async_url(
        "postgresql+psycopg://user:never-print-this@db.example.test:5432/cosmozpay_test"
    )
    assert url.drivername == "postgresql+asyncpg"
    assert url.host == "db.example.test"
    assert url.database == "cosmozpay_test"
    assert url.password == "never-print-this"


def test_non_postgresql_url_is_rejected():
    with pytest.raises(harness.HarnessSafetyError, match="requires PostgreSQL"):
        harness.build_async_url("sqlite+aiosqlite:///unused.db")


def test_harness_requires_explicit_isolated_test_database_url(monkeypatch):
    monkeypatch.setattr(
        harness,
        "configured_application_url",
        lambda: make_url(
            "postgresql+asyncpg://app:secret@app.example.test:5432/cosmozpay"
        ),
    )
    with pytest.raises(harness.HarnessSafetyError, match="TEST_DATABASE_URL is required"):
        harness.configured_test_database_url({})


def test_harness_accepts_only_the_configured_test_project(monkeypatch):
    monkeypatch.setattr(
        harness,
        "configured_application_url",
        lambda: make_url(
            "postgresql+asyncpg://app:secret@app.example.test:5432/cosmozpay"
        ),
    )
    env = _expected_environment()
    url = harness.configured_test_database_url(env)
    assert url.drivername == "postgresql+asyncpg"
    assert url.database == "postgres"


def test_harness_rejects_application_database_target(monkeypatch):
    test_url = make_url(_expected_environment()["TEST_DATABASE_URL"])
    monkeypatch.setattr(
        harness,
        "configured_application_url",
        lambda: make_url(
            f"postgresql+asyncpg://app:secret@{test_url.host}:{test_url.port}/"
            f"{test_url.database}"
        ),
    )
    with pytest.raises(harness.HarnessSafetyError, match="separate from the application"):
        harness.configured_test_database_url(_expected_environment())


def test_harness_never_uses_database_url_fallback(monkeypatch):
    monkeypatch.setattr(
        harness,
        "configured_application_url",
        lambda: make_url(
            "postgresql+asyncpg://app:secret@app.example.test:5432/cosmozpay"
        ),
    )
    env = _expected_environment()
    env["DATABASE_URL"] = "postgresql+asyncpg://app:secret@prod.example.test:5432/cosmozpay"
    with pytest.raises(harness.HarnessSafetyError, match="DATABASE_URL must not be present"):
        harness.configured_test_database_url(env)


def test_execution_requires_acknowledgment_and_exact_target_settings():
    env = _expected_environment()
    harness.validate_execution_opt_in(env)

    env.pop(harness.EXECUTION_ACK_ENV)
    with pytest.raises(harness.HarnessSafetyError, match="Execution requires"):
        harness.validate_execution_opt_in(env)


def test_target_validation_rejects_any_identity_mismatch():
    env = _expected_environment()
    expected = harness.load_expectation(env)
    url = make_url(
        "postgresql+asyncpg://cosmozpay_test_role:secret@db.example.test:5432/cosmozpay_test"
    )
    identity = harness.TargetIdentity(
        configured_host="db.example.test",
        configured_port=5432,
        database="cosmozpay_test",
        configured_user="cosmozpay_test_role",
        server_address="192.0.2.10",
        server_port=5432,
        server_version="16.4",
        server_version_num=160004,
        alembic_revision=harness.EXPECTED_REVISION,
    )
    harness.validate_target(url, identity, expected)

    wrong_database_identity = harness.TargetIdentity(
        **{
            **identity.__dict__,
            "database": "unexpected_database",
        }
    )
    with pytest.raises(harness.HarnessSafetyError, match="identity differs"):
        harness.validate_target(url, wrong_database_identity, expected)


def test_private_trigger_derives_migration_logic_with_isolation_only():
    sql = harness.private_trigger_function_sql()
    assert "SECURITY INVOKER" in sql
    assert "SET search_path TO pg_catalog, " + f'"{harness.SCHEMA}"' + ", pg_temp" in sql
    assert sql.count(f'"{harness.SCHEMA}".customer_selling_prices') == 2
    assert "hashtext('customer-selling-price-trigger')" in sql
    assert "effective_until must be strictly after effective_from" in sql
    assert "overlapping active customer selling prices are not allowed" in sql
    assert "FROM public.customer_selling_prices" not in sql


def test_actual_models_have_only_private_catalogue_foreign_key_dependencies():
    table_names = {table.name for table in harness.PRIVATE_TABLES}
    for table in harness.PRIVATE_TABLES:
        for foreign_key in table.foreign_keys:
            assert foreign_key.column.table.name in table_names


def test_schema_translation_keeps_orm_ddl_and_foreign_keys_private():
    translated_options = {
        "schema_translate_map": {None: harness.SCHEMA}
    }
    compiled_tables = [
        str(
            CreateTable(table).compile(
                dialect=postgresql.dialect(),
                schema_translate_map=translated_options["schema_translate_map"],
            )
        )
        for table in harness.PRIVATE_TABLES
    ]
    assert all("CREATE TABLE __[SCHEMA__none]." in sql for sql in compiled_tables)
    assert all(
        "REFERENCES __[SCHEMA__none]." in sql
        for sql in compiled_tables
        if "REFERENCES " in sql
    )

    engine = create_engine("sqlite:///:memory:")
    translated_engine = engine.execution_options(
        schema_translate_map={None: harness.SCHEMA}
    )
    assert translated_engine._execution_options["schema_translate_map"] == {
        None: harness.SCHEMA
    }
    engine.dispose()


def test_postgres_fixture_derives_trigger_exactly_from_scal015():
    fixture_path = (
        BACKEND_ROOT
        / "tests"
        / "test_catalogue_pricing_postgres_concurrency.py"
    )
    fixture_source = fixture_path.read_text(encoding="utf-8")
    migration_source = (
        BACKEND_ROOT
        / "migrations"
        / "versions"
        / "scal015_catalogue_pricing_trigger_revision_fix.py"
    ).read_text(encoding="utf-8")

    match = re.search(
        r"CREATE\s+OR\s+REPLACE\s+FUNCTION\s+enforce_customer_selling_price_guard\s*"
        r"\(\s*\)\s*RETURNS\s+trigger\s+LANGUAGE\s+plpgsql\s+AS\s+\$function\$(.*?)"
        r"\$function\$;",
        migration_source,
        flags=re.IGNORECASE | re.DOTALL,
    )
    assert match is not None
    canonical_body = re.sub(r"\s+", " ", match.group(1)).strip()
    normalized_canonical = re.sub(
        r"(?<![\w.])customer_selling_prices(?![\w])",
        "cosmozpay_phase1_test.customer_selling_prices",
        canonical_body,
        flags=re.IGNORECASE,
    )

    fixture_spec = importlib.util.spec_from_file_location(
        "catalogue_pricing_postgres_concurrency",
        fixture_path,
    )
    assert fixture_spec is not None and fixture_spec.loader is not None
    fixture_module = importlib.util.module_from_spec(fixture_spec)
    sys.modules[fixture_spec.name] = fixture_module
    fixture_spec.loader.exec_module(fixture_module)
    private_body = re.sub(
        r"\s+",
        " ",
        fixture_module.private_scal015_trigger_body(),
    ).strip()

    assert private_body == normalized_canonical
    assert "def extract_scal015_trigger_body()" in fixture_source
    assert "def private_scal015_trigger_sql()" in fixture_source
    assert "SECURITY INVOKER" in fixture_module.private_scal015_trigger_sql()
    assert "SET search_path TO pg_catalog, {SCHEMA}, pg_temp" in fixture_source


def test_existing_postgres_fixture_still_requires_test_database_url():
    fixture_source = (
        BACKEND_ROOT
        / "tests"
        / "test_catalogue_pricing_postgres_concurrency.py"
    ).read_text(encoding="utf-8")
    assert 'os.environ.get("TEST_DATABASE_URL", "")' in fixture_source
    assert 'os.environ.get("DATABASE_URL", "")' in fixture_source
    assert "dotenv_values" not in fixture_source
    assert "schema_translate_map={None: SCHEMA}" in fixture_source
    assert 'execution_options={"schema_translate_map":' not in fixture_source
    assert "catalogue-pricing-test-run:" in fixture_source
    assert "DROP SCHEMA IF EXISTS" not in fixture_source
    assert "SET search_path TO pg_catalog, {SCHEMA}, pg_temp" in fixture_source
    assert "INSERT INTO admins " not in fixture_source
    assert "INSERT INTO providers " not in fixture_source
    assert "INSERT INTO product_families " not in fixture_source
    assert "INSERT INTO customer_selling_prices" not in fixture_source
    assert "UPDATE customer_selling_prices" not in fixture_source
    assert "private_scal015_trigger_sql()" in fixture_source
    assert "extract_scal015_trigger_body()" in fixture_source
    assert "CREATE FUNCTION {SCHEMA}.enforce_customer_selling_price_guard()" not in (
        fixture_source
        .split("private_scal015_trigger_sql()", 1)[0]
    )
    assert fixture_source.index("await engine.dispose()") < fixture_source.index(
        'f"DROP SCHEMA {SCHEMA} CASCADE"'
    )
