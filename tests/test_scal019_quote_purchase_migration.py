from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest


MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "versions"
    / "scal019_quote_purchase_consumption.py"
)
spec = importlib.util.spec_from_file_location("scal019_quote_purchase_consumption", MIGRATION_PATH)
if spec is None or spec.loader is None:
    raise RuntimeError("Could not load scal019 migration module for offline tests.")
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


class Inspector:
    def __init__(
        self,
        *,
        table_exists: bool,
        columns: set[str] | None = None,
        unique_constraints: set[str] | None = None,
        check_constraints: set[str] | None = None,
    ) -> None:
        self.table_exists = table_exists
        self.columns = columns or set()
        self.unique_constraints = unique_constraints or set()
        self.check_constraints = check_constraints or set()

    def has_table(self, table_name: str) -> bool:
        assert table_name == "customer_quotes"
        return self.table_exists

    def get_columns(self, table_name: str) -> list[dict[str, str]]:
        assert table_name == "customer_quotes"
        return [{"name": column} for column in self.columns]

    def get_unique_constraints(self, table_name: str) -> list[dict[str, str]]:
        assert table_name == "customer_quotes"
        return [{"name": name} for name in self.unique_constraints]

    def get_check_constraints(self, table_name: str) -> list[dict[str, str]]:
        assert table_name == "customer_quotes"
        return [{"name": name} for name in self.check_constraints]


class Bind:
    def __init__(self, *, has_consumption: bool = False) -> None:
        self.has_consumption = has_consumption
        self.queries: list[str] = []

    def execute(self, query: object) -> SimpleNamespace:
        self.queries.append(str(query))
        return SimpleNamespace(first=lambda: (1,) if self.has_consumption else None)


@pytest.fixture
def migration_mocks(monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple[object, ...]] = []
    bind = Bind()
    inspector = Inspector(table_exists=False)
    monkeypatch.setattr(migration.op, "get_bind", lambda: bind)
    monkeypatch.setattr(migration.sa, "inspect", lambda _: inspector)
    monkeypatch.setattr(
        migration.op,
        "drop_constraint",
        lambda *args, **kwargs: calls.append(("drop_constraint", args, kwargs)),
    )
    monkeypatch.setattr(
        migration.op,
        "drop_column",
        lambda *args, **kwargs: calls.append(("drop_column", args, kwargs)),
    )
    return bind, inspector, calls


def test_downgrade_skips_missing_table_and_partial_unrelated_columns(migration_mocks):
    bind, inspector, calls = migration_mocks
    migration.downgrade()
    assert calls == []
    assert bind.queries == []

    inspector.table_exists = True
    inspector.columns = {"id"}
    migration.downgrade()
    assert calls == []
    assert bind.queries == []


def test_downgrade_refuses_to_drop_partial_consumption_data(migration_mocks):
    bind, inspector, calls = migration_mocks
    inspector.table_exists = True
    inspector.columns = {"id", "consumed_at"}
    bind.has_consumption = True

    with pytest.raises(RuntimeError, match="purchase-consumption history"):
        migration.downgrade()

    assert "consumed_at IS NOT NULL" in bind.queries[0]
    assert "purchase_transaction_reference IS NOT NULL" not in bind.queries[0]
    assert calls == []


def test_downgrade_drops_only_existing_constraints_and_columns(migration_mocks):
    bind, inspector, calls = migration_mocks
    inspector.table_exists = True
    inspector.columns = {"id", "consumed_at"}
    inspector.unique_constraints = {"uq_customer_quotes_purchase_transaction"}
    inspector.check_constraints = {"ck_customer_quotes_consumption_pair"}

    migration.downgrade()

    assert [(call[0], call[1][0]) for call in calls] == [
        ("drop_constraint", "uq_customer_quotes_purchase_transaction"),
        ("drop_constraint", "ck_customer_quotes_consumption_pair"),
        ("drop_column", "customer_quotes"),
    ]
    assert calls[-1][1][1] == "consumed_at"
    assert len(bind.queries) == 1
