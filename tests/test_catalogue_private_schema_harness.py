from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError, TimeoutError as SQLAlchemyTimeoutError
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


def test_harness_cli_imports_from_backend_root_without_pythonpath():
    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    environment.pop("DATABASE_URL", None)
    environment.pop("TEST_DATABASE_URL", None)

    result = subprocess.run(
        [
            sys.executable,
            "tests/database/run_catalogue_pricing_private_schema_test.py",
            "--help",
        ],
        cwd=BACKEND_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "--inspect" in result.stdout
    assert "--execute" in result.stdout


def _expected_environment() -> dict[str, str]:
    prefix = harness.EXPECTATION_PREFIX
    return {
        "TEST_DATABASE_URL": (
            "postgresql+asyncpg://postgres.dqptbbwbrrtfkjjhqbug:"
            "secret@aws-0-us-east-1.pooler.supabase.com:6543/postgres"
        ),
        harness.EXECUTION_ACK_ENV: harness.EXECUTION_ACK_VALUE,
        f"{prefix}ALEMBIC_REVISION": harness.EXPECTED_REVISION,
        f"{prefix}DATABASE_HOST": "aws-0-us-east-1.pooler.supabase.com",
        f"{prefix}DATABASE_PORT": "6543",
        f"{prefix}DATABASE_NAME": "postgres",
        f"{prefix}URL_USERNAME": "postgres.dqptbbwbrrtfkjjhqbug",
        f"{prefix}SERVER_ROLE": "postgres",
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


def test_harness_rejects_a_different_test_project(monkeypatch):
    monkeypatch.setattr(
        harness,
        "configured_application_url",
        lambda: make_url(
            "postgresql+asyncpg://app:secret@app.example.test:5432/cosmozpay"
        ),
    )
    env = _expected_environment()
    env["TEST_DATABASE_URL"] = env["TEST_DATABASE_URL"].replace(
        "dqptbbwbrrtfkjjhqbug",
        "different_project",
    )
    with pytest.raises(
        harness.HarnessSafetyError,
        match="dedicated PostgreSQL test project",
    ):
        harness.configured_test_database_url(env)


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


@pytest.mark.asyncio
async def test_cleanup_engine_initialization_failure_is_not_reported_as_verified(monkeypatch):
    class FakeEngine:
        def __init__(self):
            self.sync_engine = SimpleNamespace(
                pool=SimpleNamespace(checkedout=lambda: 0)
            )

        async def dispose(self):
            return None

    fake_engine = FakeEngine()
    engine_creations = 0

    def create_engine(_url):
        nonlocal engine_creations
        engine_creations += 1
        if engine_creations == 1:
            return fake_engine
        raise RuntimeError("cleanup engine setup failed")

    monkeypatch.setattr(harness, "validate_execution_opt_in", lambda: None)
    monkeypatch.setattr(harness, "load_expectation", lambda: object())
    monkeypatch.setattr(
        harness,
        "configured_test_database_url",
        lambda: make_url(
            "postgresql+asyncpg://postgres.dqptbbwbrrtfkjjhqbug:"
            "secret@aws-0-us-east-1.pooler.supabase.com:6543/postgres"
        ),
    )
    monkeypatch.setattr(harness, "_create_dedicated_engine", create_engine)

    async def preflight(*_args):
        return object(), harness.PublicSnapshot((), "", "O", "", harness.EXPECTED_REVISION)

    async def create_private_schema(*_args):
        return None

    async def seed_records(*_args):
        return "admin", "provider", tuple(range(8))

    async def run_matrix(*_args):
        return {f"case-{index}": "passed" for index in range(8)}

    monkeypatch.setattr(harness, "_read_only_preflight", preflight)
    monkeypatch.setattr(harness, "_create_private_schema", create_private_schema)
    monkeypatch.setattr(harness, "_seed_private_records", seed_records)
    monkeypatch.setattr(harness, "_run_matrix", run_matrix)

    with pytest.raises(
        harness.HarnessSafetyError,
        match=r"cleanup engine initialization failed \(RuntimeError\); final cleanup state is not verified",
    ):
        await harness.execute_harness()


@pytest.mark.parametrize(
    ("stage", "error_type"),
    [
        ("connection acquisition", TimeoutError),
        ("connection acquisition", SQLAlchemyTimeoutError),
        ("database identity, version, and revision query", TimeoutError),
    ],
)
@pytest.mark.asyncio
async def test_preflight_timeout_reports_stage_and_redacts_exception_message(
    monkeypatch,
    stage,
    error_type,
):
    class FakeEngine:
        def __init__(self):
            self.sync_engine = SimpleNamespace(
                pool=SimpleNamespace(checkedout=lambda: 0)
            )

        async def dispose(self):
            return None

    fake_engine = FakeEngine()
    monkeypatch.setattr(harness, "validate_execution_opt_in", lambda: None)
    monkeypatch.setattr(harness, "load_expectation", lambda: object())
    monkeypatch.setattr(
        harness,
        "configured_test_database_url",
        lambda: make_url(
            "postgresql+asyncpg://postgres.dqptbbwbrrtfkjjhqbug:"
            "private-password@aws-0-us-east-1.pooler.supabase.com:6543/postgres"
        ),
    )
    monkeypatch.setattr(
        harness,
        "_create_dedicated_engine",
        lambda _url: fake_engine,
    )

    async def preflight(*_args):
        async def fail():
            raise error_type(
                "postgresql://private-user:private-password@private-host/private-db"
            )

        await harness._run_preflight_step(stage, fail)

    monkeypatch.setattr(harness, "_read_only_preflight", preflight)

    with pytest.raises(harness.HarnessSafetyError) as error:
        await harness.execute_harness()

    message = str(error.value)
    assert f"read-only preflight / {stage} failed" in message
    assert (
        f"{error_type.__module__}.{error_type.__qualname__}"
        in message
    )
    assert "no schema writes were attempted" in message
    assert "private-password" not in message
    assert "private-user" not in message
    assert "private-host" not in message


@pytest.mark.asyncio
async def test_read_only_preflight_labels_connection_acquisition_timeout():
    class FakeConnection:
        async def start(self):
            raise TimeoutError(
                "postgresql://private-user:private-password@private-host/private-db"
            )

    class FakeEngine:
        def connect(self):
            return FakeConnection()

    with pytest.raises(harness.HarnessStageError) as error:
        await harness._read_only_preflight(
            FakeEngine(),
            make_url(
                "postgresql+asyncpg://user:password@db.example.test:5432/test"
            ),
            expected=None,
        )

    assert error.value.stage == "connection acquisition"
    assert error.value.failure_type == "builtins.TimeoutError"
    assert "private-password" not in str(error.value)
    assert "private-user" not in str(error.value)
    assert "private-host" not in str(error.value)


def _target_identity(**overrides):
    values = {
        "configured_host": "aws-0-us-east-1.pooler.supabase.com",
        "configured_port": 6543,
        "database": "postgres",
        "server_role": "postgres",
        "server_address": "192.0.2.10",
        "server_port": 5432,
        "server_version": "16.4",
        "server_version_num": 160004,
        "alembic_revision": harness.EXPECTED_REVISION,
    }
    values.update(overrides)
    return harness.TargetIdentity(**values)


def _target_url(**overrides):
    url = make_url(_expected_environment()["TEST_DATABASE_URL"])
    return url.set(**overrides)


def _public_snapshot_connection(
    *,
    function_source="BEGIN RETURN NEW; END",
    trigger_definition=(
        "CREATE TRIGGER trg_customer_selling_prices_guard BEFORE INSERT OR "
        "UPDATE OF product_id, currency, revision, effective_from, "
        "effective_until, is_active ON public.customer_selling_prices "
        "FOR EACH ROW EXECUTE FUNCTION "
        "public.enforce_customer_selling_price_guard()"
    ),
    trigger_enabled="O",
    revision=None,
    missing_function=False,
    missing_trigger=False,
    failing_query=None,
):
    class FakeResult:
        def __init__(self, scalar=None, row=None):
            self.scalar = scalar
            self.row = row

        def scalar_one(self):
            return self.scalar

        def one_or_none(self):
            return self.row

    class FakeConnection:
        async def execute(self, statement):
            sql = str(statement)
            if failing_query and failing_query in sql:
                raise RuntimeError("sensitive underlying database detail")
            if "count(*)" in sql:
                return FakeResult(scalar=0)
            if "p.prosrc" in sql:
                row = None if missing_function else (function_source,)
                return FakeResult(row=row)
            if "pg_get_triggerdef" in sql:
                row = (
                    None
                    if missing_trigger
                    else (trigger_definition, trigger_enabled)
                )
                return FakeResult(row=row)
            if "SELECT version_num" in sql:
                return FakeResult(
                    scalar=revision or harness.EXPECTED_REVISION
                )
            raise AssertionError("Unexpected public snapshot query.")

    return FakeConnection()


def test_public_trigger_definition_accepts_expected_events_and_columns():
    harness._validate_public_trigger_definition(
        'CREATE TRIGGER trg_customer_selling_prices_guard BEFORE INSERT OR '
        'UPDATE OF currency, product_id, effective_until, effective_from, '
        'revision, is_active ON public.customer_selling_prices FOR EACH ROW '
        'EXECUTE FUNCTION public.enforce_customer_selling_price_guard()'
    )


@pytest.mark.parametrize(
    ("definition", "message"),
    [
        (
            "CREATE TRIGGER trg_customer_selling_prices_guard BEFORE INSERT ON "
            "customer_selling_prices FOR EACH ROW EXECUTE FUNCTION "
            "enforce_customer_selling_price_guard()",
            "must cover INSERT and column-specific UPDATE",
        ),
        (
            "CREATE TRIGGER trg_customer_selling_prices_guard BEFORE INSERT OR "
            "UPDATE OF product_id, currency, effective_from, effective_until, "
            "is_active ON customer_selling_prices FOR EACH ROW EXECUTE FUNCTION "
            "enforce_customer_selling_price_guard()",
            "UPDATE columns do not match",
        ),
        (
            "CREATE TRIGGER trg_customer_selling_prices_guard BEFORE INSERT OR "
            "UPDATE OF product_id, currency, revision, effective_from, "
            "effective_until, is_active ON customer_selling_prices FOR EACH ROW "
            "EXECUTE FUNCTION another_function()",
            "unexpected function",
        ),
    ],
)
def test_public_trigger_definition_rejects_incomplete_or_wrong_guard(
    definition,
    message,
):
    with pytest.raises(
        harness.HarnessDiagnosticError,
        match=message,
    ):
        harness._validate_public_trigger_definition(definition)


def test_target_validation_distinguishes_pooler_username_and_server_role():
    env = _expected_environment()
    expected = harness.load_expectation(env)
    url = _target_url()
    identity = _target_identity()

    assert url.username == expected.url_username
    assert url.username != identity.server_role
    harness.validate_target(url, identity, expected)


def test_target_validation_does_not_pin_pooler_backend_address():
    expected = harness.load_expectation(_expected_environment())
    identity = _target_identity(server_address="2001:db8::2/128")

    harness.validate_target(_target_url(), identity, expected)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("server_role", "unexpected_role"),
        ("database", "unexpected_database"),
        ("server_port", 6432),
        ("server_version_num", 170006),
        ("alembic_revision", "unexpected_revision"),
    ],
)
def test_target_validation_rejects_server_identity_mismatches(field, value):
    expected = harness.load_expectation(_expected_environment())
    identity = _target_identity(**{field: value})

    with pytest.raises(harness.HarnessSafetyError, match="identity differs"):
        harness.validate_target(_target_url(), identity, expected)


@pytest.mark.parametrize(
    "overrides",
    [
        {"host": "other.example.test"},
        {"port": 5432},
        {"database": "other_database"},
        {"username": "postgres.other_project"},
    ],
)
def test_target_validation_rejects_configured_url_mismatches(overrides):
    expected = harness.load_expectation(_expected_environment())

    with pytest.raises(harness.HarnessSafetyError, match="URL does not match"):
        harness.validate_target(
            _target_url(**overrides),
            _target_identity(),
            expected,
        )


def test_target_validation_requires_a_concrete_server_address():
    expected = harness.load_expectation(_expected_environment())
    identity = _target_identity(server_address="")

    with pytest.raises(harness.HarnessSafetyError, match="concrete server address"):
        harness.validate_target(_target_url(), identity, expected)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("trigger_enabled", "expected_status", "should_reject"),
    [
        ("O", "O", False),
        (b"O", "O", False),
        ("A", "A", False),
        (b"A", "A", False),
        ("D", "D", True),
        (b"D", "D", True),
        ("R", "R", True),
        (b"R", "R", True),
    ],
)
async def test_public_snapshot_requires_trigger_enabled_for_normal_sessions(
    monkeypatch,
    trigger_enabled,
    expected_status,
    should_reject,
):
    function_source = "BEGIN RETURN NEW; END"

    monkeypatch.setattr(
        harness,
        "_trigger_source_body",
        lambda: function_source,
    )

    connection = _public_snapshot_connection(
        function_source=function_source,
        trigger_enabled=trigger_enabled,
    )
    if should_reject:
        with pytest.raises(
            harness.HarnessSafetyError,
            match="not enabled for ordinary sessions",
        ):
            await harness._public_snapshot(connection)
    else:
        snapshot = await harness._public_snapshot(connection)
        assert snapshot.trigger_enabled == expected_status


@pytest.mark.parametrize(
    ("connection_options", "message"),
    [
        ({"trigger_definition": None}, "definition is empty or unavailable"),
        ({"missing_function": True}, "function .* was not found"),
        ({"missing_trigger": True}, "trigger .* was not found"),
        (
            {"trigger_definition": "not a trigger definition"},
            "not a recognizable row-level trigger",
        ),
        (
            {
                "trigger_definition": (
                    "CREATE TRIGGER wrong_guard BEFORE INSERT OR UPDATE OF "
                    "product_id, currency, revision, effective_from, "
                    "effective_until, is_active ON public.customer_selling_prices "
                    "FOR EACH ROW EXECUTE FUNCTION "
                    "public.enforce_customer_selling_price_guard()"
                )
            },
            "unexpected trigger name",
        ),
        (
            {
                "trigger_definition": (
                    "CREATE TRIGGER trg_customer_selling_prices_guard AFTER "
                    "INSERT OR UPDATE OF product_id, currency, revision, "
                    "effective_from, effective_until, is_active ON "
                    "public.customer_selling_prices FOR EACH ROW EXECUTE "
                    "FUNCTION public.enforce_customer_selling_price_guard()"
                )
            },
            "must run before",
        ),
        (
            {
                "trigger_definition": (
                    "CREATE TRIGGER trg_customer_selling_prices_guard BEFORE "
                    "INSERT OR UPDATE OF product_id, currency, revision, "
                    "effective_from, effective_until, is_active ON "
                    "public.other_table FOR EACH ROW EXECUTE FUNCTION "
                    "public.enforce_customer_selling_price_guard()"
                )
            },
            "unexpected table",
        ),
        (
            {
                "trigger_definition": (
                    "CREATE TRIGGER trg_customer_selling_prices_guard BEFORE "
                    "INSERT OR UPDATE OF product_id, currency, revision, "
                    "effective_from, effective_until, is_active ON "
                    "public.customer_selling_prices FOR EACH ROW EXECUTE "
                    "FUNCTION public.other_guard()"
                )
            },
            "unexpected function",
        ),
        (
            {
                "trigger_definition": (
                    "CREATE TRIGGER trg_customer_selling_prices_guard BEFORE "
                    "INSERT OR UPDATE OF product_id, currency, revision, "
                    "effective_from, effective_until ON "
                    "public.customer_selling_prices FOR EACH ROW EXECUTE "
                    "FUNCTION public.enforce_customer_selling_price_guard()"
                )
            },
            "UPDATE columns do not match",
        ),
        ({"function_source": ""}, "function body is empty or unavailable"),
        ({"function_source": "BEGIN RETURN NULL; END"}, "body differs"),
        ({"revision": "unexpected_revision"}, "Alembic revision changed"),
        ({"failing_query": "count(*)"}, "public.admins row count"),
        ({"failing_query": "p.prosrc"}, "function definition"),
        ({"failing_query": "pg_get_triggerdef"}, "guard trigger"),
        ({"failing_query": "SELECT version_num"}, "public Alembic revision"),
    ],
)
@pytest.mark.asyncio
async def test_public_snapshot_reports_specific_safe_failure(
    monkeypatch,
    connection_options,
    message,
):
    monkeypatch.setattr(
        harness,
        "_trigger_source_body",
        lambda: "BEGIN RETURN NEW; END",
    )

    with pytest.raises(harness.HarnessDiagnosticError, match=message) as error:
        await harness._public_snapshot(
            _public_snapshot_connection(**connection_options)
        )

    assert "sensitive underlying database detail" not in str(error.value)
    if connection_options.get("failing_query"):
        assert error.value.failure_type == "builtins.RuntimeError"
        assert isinstance(error.value.__cause__, RuntimeError)


@pytest.mark.parametrize(
    "table_name",
    [
        "admins",
        "catalog_sync_runs",
        "customer_products",
        "customer_selling_prices",
        "product_families",
        "provider_product_variants",
        "providers",
    ],
)
@pytest.mark.asyncio
async def test_public_snapshot_identifies_failed_public_table_count(
    monkeypatch,
    table_name,
):
    monkeypatch.setattr(
        harness,
        "_trigger_source_body",
        lambda: "BEGIN RETURN NEW; END",
    )
    with pytest.raises(
        harness.HarnessDiagnosticError,
        match=f"public\\.{table_name} row count",
    ):
        await harness._public_snapshot(
            _public_snapshot_connection(
                failing_query=f'public."{table_name}"'
            )
        )


def test_public_snapshot_reports_unavailable_migration_source(monkeypatch):
    monkeypatch.setattr(
        harness,
        "MIGRATION_FILE",
        SimpleNamespace(read_text=lambda **_kwargs: ""),
    )
    with pytest.raises(
        harness.HarnessDiagnosticError,
        match="expected pricing-trigger function from migration scal015",
    ):
        harness._trigger_source_body()


@pytest.mark.asyncio
async def test_preflight_stage_preserves_specific_diagnostic_and_exception_chain(
    monkeypatch,
):
    monkeypatch.setattr(
        harness,
        "_trigger_source_body",
        lambda: "BEGIN RETURN NEW; END",
    )

    with pytest.raises(harness.HarnessStageError) as error:
        await harness._run_preflight_step(
            "public-state snapshot",
            lambda: harness._public_snapshot(
                _public_snapshot_connection(missing_trigger=True)
            ),
        )

    assert "trigger trg_customer_selling_prices_guard was not found" in str(error.value)
    assert isinstance(error.value.__cause__, harness.HarnessDiagnosticError)


@pytest.mark.asyncio
async def test_execute_reports_safe_public_snapshot_diagnostic_and_chains_cause(
    monkeypatch,
):
    class FakeEngine:
        def __init__(self):
            self.sync_engine = SimpleNamespace(
                pool=SimpleNamespace(checkedout=lambda: 0)
            )

        async def dispose(self):
            return None

    monkeypatch.setattr(harness, "validate_execution_opt_in", lambda: None)
    monkeypatch.setattr(harness, "load_expectation", lambda: object())
    monkeypatch.setattr(
        harness,
        "configured_test_database_url",
        lambda: make_url(
            "postgresql+asyncpg://user:secret@pooler.example.test:6543/postgres"
        ),
    )
    monkeypatch.setattr(
        harness,
        "_create_dedicated_engine",
        lambda _url: FakeEngine(),
    )

    async def preflight(*_args):
        async def snapshot():
            return await harness._public_snapshot(
                _public_snapshot_connection(missing_trigger=True)
            )

        await harness._run_preflight_step(
            "public-state snapshot and pricing function/trigger verification",
            snapshot,
        )

    monkeypatch.setattr(harness, "_read_only_preflight", preflight)

    with pytest.raises(harness.HarnessSafetyError) as error:
        await harness.execute_harness()

    assert "public-state snapshot and pricing function/trigger verification failed" in str(
        error.value
    )
    assert "trigger trg_customer_selling_prices_guard was not found" in str(
        error.value
    )
    assert "secret" not in str(error.value)
    stage_error = error.value.__cause__
    assert isinstance(stage_error, harness.HarnessStageError)
    assert isinstance(stage_error.__cause__, harness.HarnessDiagnosticError)


@pytest.mark.asyncio
async def test_adjacent_period_test_retains_first_price_result(monkeypatch):
    calls = []

    async def create_price(session_factory, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(revision=len(calls))

    monkeypatch.setattr(harness, "_service_create", create_price)

    await harness._run_adjacent_period_test(object(), "admin", "product")

    assert len(calls) == 2
    assert calls[0]["end"] == calls[1]["start"]
    assert all(call["product_id"] == "product" for call in calls)


@pytest.mark.asyncio
async def test_direct_overlap_insert_supplies_all_required_raw_columns(monkeypatch):
    executed = []
    created_prices = []

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def execute(self, statement, parameters):
            executed.append((str(statement), parameters))
            raise IntegrityError("synthetic trigger rejection", parameters, RuntimeError())

        async def rollback(self):
            return None

    async def create_price(_session_factory, **kwargs):
        created_prices.append(kwargs)
        return SimpleNamespace(id=uuid4(), revision=len(created_prices))

    monkeypatch.setattr(harness, "_service_create", create_price)

    admin_id = uuid4()
    product_id = uuid4()
    await harness._run_update_and_direct_trigger_test(
        lambda: FakeSession(),
        admin_id,
        product_id,
    )

    insert_sql, parameters = executed[1]
    match = re.search(
        r'INSERT INTO\s+"[^"]+"\.(\w+)\s*\((.*?)\)\s*VALUES\s*\((.*?)\)',
        insert_sql,
        flags=re.IGNORECASE | re.DOTALL,
    )
    assert match is not None
    table = next(
        table
        for table in harness.PRIVATE_TABLES
        if table.name == match.group(1)
    )
    inserted_column_list = [
        column.strip().strip('"')
        for column in match.group(2).split(",")
    ]
    inserted_columns = set(inserted_column_list)
    value_expressions = [
        expression.strip()
        for expression in match.group(3).split(",")
    ]
    assert len(value_expressions) == len(inserted_column_list)
    column_values = dict(zip(inserted_column_list, value_expressions))
    required_columns = {
        column.name
        for column in table.columns
        if not column.nullable and column.server_default is None
    }

    assert required_columns <= inserted_columns
    for column in required_columns:
        value = column_values[column]
        if value.startswith(":"):
            assert parameters[value[1:]] is not None
        else:
            assert value.upper() not in {"NULL", "DEFAULT"}
    assert column_values["currency"] == "'NGN'"
    assert column_values["pricing_method"] == "'fixed_amount'"
    assert column_values["fixed_amount"] == "700"
    assert column_values["revision"] == "3"
    assert parameters["admin"] == admin_id
    assert parameters["product_id"] == product_id
    assert parameters["start"] < parameters["end"]
    assert parameters["start"] < created_prices[0]["end"]
    assert created_prices[0]["start"] < parameters["end"]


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


@pytest.mark.asyncio
async def test_private_seed_supplies_required_raw_sql_columns():
    class FakeSession:
        def __init__(self):
            self.statements = []
            self.records = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def execute(self, statement, parameters):
            self.statements.append((str(statement), parameters))

        def add(self, record):
            self.records.append(record)

        async def commit(self):
            return None

    session = FakeSession()
    product_ids = tuple(uuid4() for _ in range(8))
    admin_id, provider_id, seeded_product_ids = await harness._seed_private_records(
        lambda: session,
        product_ids,
    )

    model_tables = {table.name: table for table in harness.PRIVATE_TABLES}
    seen_tables = set()
    for sql, parameters in session.statements:
        match = re.search(
            r'INSERT INTO\s+"[^"]+"\.(\w+)\s*\((.*?)\)',
            sql,
            flags=re.IGNORECASE | re.DOTALL,
        )
        assert match is not None
        table_name = match.group(1)
        seen_tables.add(table_name)
        inserted_columns = {
            column.strip().strip('"')
            for column in match.group(2).split(",")
        }
        table = model_tables[table_name]
        required_raw_columns = {
            column.name
            for column in table.columns
            if not column.nullable and column.server_default is None
        }
        assert required_raw_columns <= inserted_columns
        assert all(
            parameters[column] is not None
            for column in required_raw_columns
        )

    assert seen_tables == {"admins", "providers", "product_families"}
    assert admin_id is not None
    assert provider_id is not None
    assert seeded_product_ids == product_ids
    assert len(session.records) == len(product_ids)
    assert all(record.family_id is not None for record in session.records)
    assert all(record.service_mode == "fixed_package" for record in session.records)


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
