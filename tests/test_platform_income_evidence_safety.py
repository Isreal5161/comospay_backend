from __future__ import annotations

import importlib.util
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from app.models.platform_income import PlatformIncome
from app.models.platform_income_reversal import PlatformIncomeReversal
from app.repositories.platform_income_repository import PlatformIncomeRepository
from app.services.admin.finance import FinanceService


ROOT = Path(__file__).resolve().parents[1]
MIGRATION_PATH = (
    ROOT
    / "migrations"
    / "versions"
    / "scal020_verified_provider_cost_evidence.py"
)


class _MigrationOperations:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[object, ...], dict[str, object]]] = []

    def __getattr__(self, name: str):
        def record(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            return args[0] if name == "f" else None

        return record


def _load_migration():
    spec = importlib.util.spec_from_file_location("scal020_migration_test", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


def test_scal020_defaults_historical_income_to_unavailable_and_allows_four_classes(monkeypatch):
    migration = _load_migration()
    operations = _MigrationOperations()
    monkeypatch.setattr(migration, "op", operations)

    migration.upgrade()

    income_column = next(
        args[1]
        for name, args, _ in operations.calls
        if name == "add_column"
        and args[0] == "platform_income"
        and args[1].name == "cost_evidence_class"
    )
    assert income_column.server_default.arg == "UNAVAILABLE"
    assert str(PlatformIncome.__table__.c.cost_evidence_class.server_default.arg) == "UNAVAILABLE"

    constraint = next(
        args[2]
        for name, args, _ in operations.calls
        if name == "create_check_constraint"
        and args[1] == "platform_income"
    )
    for evidence_class in (
        "VERIFIED_ACTUAL",
        "VERIFIED_CONTRACTUAL",
        "ADMIN_CONFIGURED",
        "UNAVAILABLE",
    ):
        assert evidence_class in constraint


class _Result:
    def __init__(self, value=None, rows=None):
        self.value = value
        self.rows = rows or []

    def scalar_one_or_none(self):
        return self.value

    def all(self):
        return self.rows


class _RecognitionSession:
    def __init__(self, transaction):
        self.transaction = transaction
        self.added = []
        self.calls = 0

    async def execute(self, _statement):
        self.calls += 1
        return _Result(self.transaction if self.calls == 1 else None)

    def add(self, value):
        self.added.append(value)

    async def flush(self):
        return None


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence_class", ["VERIFIED_ACTUAL", "VERIFIED_CONTRACTUAL"])
async def test_verified_cost_classification_is_preserved_when_income_is_recorded(evidence_class):
    transaction = SimpleNamespace(
        id=UUID("11111111-1111-4111-8111-111111111111"),
        status="completed",
        currency="NGN",
        transaction_type="airtime_purchase",
        provider_name="Provider",
        provider_reference="provider-ref",
        provider_transaction_id=None,
        amount=Decimal("50.00"),
    )
    session = _RecognitionSession(transaction)

    record = await PlatformIncomeRepository(session).record_verified_service_margin(
        transaction_id=transaction.id,
        provider_cost=Decimal("40.00"),
        provider_cost_currency="NGN",
        provider_cost_reference="cost-evidence-ref",
        service_category="airtime",
        cost_evidence_class=evidence_class,
    )

    assert record.cost_evidence_class == evidence_class


class _IncomeRepository:
    def __init__(self, records):
        self.records = records

    async def get_for_transaction(self, _transaction_id):
        return self.records

    async def get_reversals_for_income(self, _income_id):
        return []


class _TransactionRepository:
    def __init__(self, transaction):
        self.transaction = transaction

    async def get_finance_transaction(self, _transaction_id):
        return self.transaction, []


def _income(evidence_class: str, amount: str, reversal: str = "0.00") -> PlatformIncome:
    return PlatformIncome(
        id=UUID("22222222-2222-4222-8222-222222222222"),
        transaction_id=UUID("33333333-3333-4333-8333-333333333333"),
        source_type="provider_cost",
        source_reference="cost-ref",
        income_category="airtime",
        provider_identifier="Provider",
        provider_reference="provider-ref",
        selling_amount=Decimal("50.00"),
        provider_cost=Decimal("40.00"),
        gross_margin=Decimal("10.00"),
        currency="NGN",
        amount=Decimal(amount),
        status="recognized",
        cost_evidence_class=evidence_class,
        reversal_amount=Decimal(reversal),
    )


@pytest.mark.asyncio
async def test_unavailable_cost_is_not_reported_as_verified_revenue():
    transaction = SimpleNamespace(
        id=UUID("33333333-3333-4333-8333-333333333333"),
        reference="CPAY-HIST-001",
        category="airtime",
        transaction_type="airtime_purchase",
        amount=Decimal("50.00"),
        currency="NGN",
        charges=Decimal("0.00"),
        total_amount=Decimal("50.00"),
        status="completed",
        provider_name="Provider",
        provider_reference="provider-ref",
        created_at=None,
        updated_at=None,
    )
    actual = _income("VERIFIED_ACTUAL", "10.00", "2.00")
    contractual = _income("VERIFIED_CONTRACTUAL", "5.00", "1.00")
    admin_estimate = _income("ADMIN_CONFIGURED", "100.00")
    unavailable = _income("UNAVAILABLE", "200.00", "50.00")
    repository = _IncomeRepository(
        [actual, contractual, admin_estimate, unavailable]
    )
    service = FinanceService(
        transaction_repository=_TransactionRepository(transaction),
        platform_income_repository=repository,
    )

    details = await service.get_finance_transaction(transaction_id=transaction.id)

    assert details["platform_revenue"] == {
        "available": True,
        "amount": "12.00",
        "gross_amount": "15.00",
        "reversal_amount": "3.00",
        "net_amount": "12.00",
        "currency": "NGN",
    }
    evidence = {
        item["cost_evidence_class"]: item
        for item in details["service_margin_evidence"]
    }
    assert evidence["ADMIN_CONFIGURED"]["cost_source"] == "admin_configured_estimate"
    assert evidence["UNAVAILABLE"]["cost_source"] == "unavailable"
    assert evidence["UNAVAILABLE"]["recognized_amount"] == "200.00"
    assert evidence["UNAVAILABLE"]["net_amount"] == "150.00"


class _AggregateSession:
    def __init__(self):
        self.statements = []

    async def execute(self, statement):
        self.statements.append(statement)
        if len(self.statements) == 1:
            return _Result(
                rows=[
                    (
                        "NGN",
                        Decimal("15.00"),
                        Decimal("3.00"),
                        Decimal("100.00"),
                        Decimal("80.00"),
                        Decimal("20.00"),
                        2,
                    )
                ]
            )
        return _Result(rows=[])


@pytest.mark.asyncio
async def test_revenue_aggregates_remain_net_of_reversals_and_require_verified_cost():
    session = _AggregateSession()
    totals = await PlatformIncomeRepository(session).get_totals_by_currency()

    assert totals["NGN"] == {
        "gross_amount": Decimal("15.00"),
        "reversal_amount": Decimal("3.00"),
        "net_amount": Decimal("12.00"),
        "selling_amount": Decimal("100.00"),
        "provider_cost": Decimal("80.00"),
        "gross_service_margin": Decimal("20.00"),
        "loss_amount": Decimal("0.00"),
        "recognized_count": 2,
    }
    query = str(session.statements[0].compile(compile_kwargs={"literal_binds": True}))
    assert "cost_evidence_class IN ('VERIFIED_ACTUAL', 'VERIFIED_CONTRACTUAL')" in query
    assert "UNAVAILABLE" not in query
    assert "ADMIN_CONFIGURED" not in query


class _ReversalSession:
    def __init__(self, income):
        self.income = income
        self.event = None
        self.execute_count = 0

    async def execute(self, _statement):
        self.execute_count += 1
        return _Result(self.income if self.execute_count % 2 else self.event)

    def add_all(self, values):
        self.event = next(
            value for value in values if isinstance(value, PlatformIncomeReversal)
        )

    async def flush(self):
        return None


@pytest.mark.asyncio
async def test_income_reversal_remains_idempotent_for_verified_records():
    income = _income("VERIFIED_ACTUAL", "10.00")
    session = _ReversalSession(income)
    repository = PlatformIncomeRepository(session)

    first = await repository.record_reversal(
        platform_income_id=income.id,
        amount=Decimal("4.00"),
        currency="NGN",
        event_reference="refund-001",
        source_reference="refund-source-001",
    )
    duplicate = await repository.record_reversal(
        platform_income_id=income.id,
        amount=Decimal("4.00"),
        currency="NGN",
        event_reference="refund-001",
        source_reference="refund-source-001",
    )

    assert first is duplicate
    assert income.reversal_amount == Decimal("4.00")
    assert income.reversal_reference == "refund-001"
