from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.database.base import Base
from app.models import (
    Admin,
    Provider,
    ProviderAcquisitionCost,
    ProviderCostEvidence,
    ProviderCostSnapshot,
    Transaction,
    User,
    Wallet,
)
from app.models.audit_log import AuditLog
from app.repositories.provider_acquisition_cost_repository import ProviderAcquisitionCostRepository
from app.services.provider_acquisition_cost_service import (
    ProviderAcquisitionCostAdministrationService,
    ProviderCostSnapshotService,
)


class FakeProviderCostRepository:
    def __init__(self, *, configuration=None, existing=None) -> None:
        self.provider = SimpleNamespace(
            id=uuid4(),
            name="AidaPay",
            code="aidapay",
            category="airtime",
        )
        self.configuration = configuration
        self.existing = existing
        self.created = []
        self.lookup = None

    @staticmethod
    def service_details(transaction):
        return ProviderAcquisitionCostRepository.service_details(transaction)

    async def get_transaction_snapshot(self, transaction_id):
        return self.existing

    async def list_providers(self):
        return [self.provider]

    async def find_matching_configuration(self, **kwargs):
        self.lookup = kwargs
        return self.configuration

    async def find_verified_cost_evidence(self, **kwargs):
        return None

    async def create_snapshot(self, snapshot):
        self.created.append(snapshot)
        return snapshot


def transaction(*, status: str = "succeeded", provider_name: str | None = "aidapay"):
    return SimpleNamespace(
        id=uuid4(),
        status=status,
        transaction_type="airtime_purchase",
        category="airtime",
        metadata_payload=json.dumps({"network": "MTN"}),
        provider_name=provider_name,
        provider_reference="provider-ref-001",
        provider_transaction_id="provider-tx-001",
        currency="NGN",
        amount=Decimal("100.00"),
        created_at=datetime.now(timezone.utc) - timedelta(days=1),
    )


@pytest.mark.parametrize(
    ("service_variant", "expected_service_type"),
    [("awoof", "awoof_data"), ("data", "data")],
)
def test_data_service_details_classify_only_explicit_awoof_variant(
    service_variant: str,
    expected_service_type: str,
) -> None:
    current = SimpleNamespace(
        transaction_type="data_purchase",
        metadata_payload=json.dumps(
            {
                "service_variant": service_variant,
                "network": "MTN",
                "bundle_code": "MTN-1GB",
            }
        ),
    )

    assert ProviderAcquisitionCostRepository.service_details(current) == (
        expected_service_type,
        "MTN",
        "MTN-1GB",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cost_method", "cost_value", "selling_amount", "expected_cost", "expected_margin"),
    [
        ("fixed_amount", "70.00", "100.00", "70.00", "30.00"),
        ("fixed_amount", "120.00", "100.00", "120.00", "-20.00"),
        ("percentage_of_selling_amount", "10.00", "100.00", "10.00", "90.00"),
    ],
)
async def test_successful_transaction_snapshots_admin_configured_cost(
    cost_method: str,
    cost_value: str,
    selling_amount: str,
    expected_cost: str,
    expected_margin: str,
) -> None:
    repository = FakeProviderCostRepository(
        configuration=SimpleNamespace(
            id=uuid4(),
            cost_method=cost_method,
            cost_value=Decimal(cost_value),
        )
    )
    current = transaction()
    current.amount = Decimal(selling_amount)

    snapshot = await ProviderCostSnapshotService(repository).capture_successful_transaction(current)

    assert snapshot is repository.created[0]
    assert snapshot.provider_id == repository.provider.id
    assert snapshot.provider_identifier == "aidapay"
    assert snapshot.provider_reference == "provider-ref-001"
    assert snapshot.service_type == "airtime"
    assert snapshot.network_identifier == "MTN"
    assert snapshot.selling_amount == Decimal(selling_amount)
    assert snapshot.cost_amount == Decimal(expected_cost)
    assert snapshot.gross_margin == Decimal(expected_margin)
    assert snapshot.currency == "NGN"
    assert snapshot.source_class == "ADMIN_CONFIGURED"
    assert snapshot.configuration_id == repository.configuration.id


@pytest.mark.asyncio
async def test_successful_transaction_without_matching_cost_is_unavailable_not_estimated() -> None:
    repository = FakeProviderCostRepository()

    snapshot = await ProviderCostSnapshotService(repository).capture_successful_transaction(transaction())

    assert snapshot is repository.created[0]
    assert snapshot.source_class == "UNAVAILABLE"
    assert snapshot.cost_amount is None
    assert snapshot.gross_margin is None
    assert snapshot.configuration_id is None
    assert snapshot.reason


@pytest.mark.asyncio
async def test_pending_transaction_does_not_create_cost_snapshot() -> None:
    repository = FakeProviderCostRepository(
        configuration=SimpleNamespace(
            id=uuid4(),
            cost_method="fixed_amount",
            cost_value=Decimal("70.00"),
        )
    )

    snapshot = await ProviderCostSnapshotService(repository).capture_successful_transaction(
        transaction(status="pending")
    )

    assert snapshot is None
    assert repository.created == []
    assert repository.lookup is None


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_name", [None, "unresolved-failover-provider"])
async def test_missing_or_unresolved_final_provider_is_recorded_as_unavailable(provider_name: str | None) -> None:
    repository = FakeProviderCostRepository(
        configuration=SimpleNamespace(
            id=uuid4(),
            cost_method="fixed_amount",
            cost_value=Decimal("70.00"),
        )
    )

    snapshot = await ProviderCostSnapshotService(repository).capture_successful_transaction(
        transaction(provider_name=provider_name)
    )

    assert snapshot is repository.created[0]
    assert snapshot.provider_id is None
    assert snapshot.source_class == "UNAVAILABLE"
    assert snapshot.cost_amount is None
    assert repository.lookup is None


@pytest.mark.asyncio
async def test_reprocessing_returns_existing_snapshot_without_repricing() -> None:
    original = SimpleNamespace(
        cost_amount=Decimal("70.00"),
        gross_margin=Decimal("30.00"),
        source_class="ADMIN_CONFIGURED",
    )
    repository = FakeProviderCostRepository(
        existing=original,
        configuration=SimpleNamespace(
            id=uuid4(),
            cost_method="fixed_amount",
            cost_value=Decimal("20.00"),
        ),
    )

    snapshot = await ProviderCostSnapshotService(repository).capture_successful_transaction(transaction())

    assert snapshot is original
    assert snapshot.cost_amount == Decimal("70.00")
    assert repository.created == []
    assert repository.lookup is None


@pytest_asyncio.fixture
async def cost_database():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield session_factory
    finally:
        await engine.dispose()


async def _create_delayed_reconciliation_case(
    session,
    *,
    transaction_time: datetime,
    configurations: list[tuple[Decimal, datetime, datetime | None, bool]],
) -> tuple[Transaction, Provider, list[ProviderAcquisitionCost]]:
    admin = Admin(email="historical-cost-admin@example.test", role="admin", status="active")
    user = User(email="historical-cost-user@example.test", status="active")
    session.add_all([admin, user])
    await session.flush()
    wallet = Wallet(user_id=user.id, currency="NGN")
    provider = Provider(
        name="AidaPay",
        code="aidapay",
        category="airtime",
        status="active",
        is_active=True,
    )
    session.add_all([wallet, provider])
    await session.flush()

    transaction_record = Transaction(
        reference=f"HISTORICAL-COST-{uuid4()}",
        user_id=user.id,
        wallet_id=wallet.id,
        transaction_type="airtime_purchase",
        category="airtime",
        amount=Decimal("100.00"),
        currency="NGN",
        charges=Decimal("0.00"),
        total_amount=Decimal("100.00"),
        status="completed",
        provider_name="AidaPay",
        metadata_payload=json.dumps({"network": "MTN"}),
        created_at=transaction_time,
    )
    session.add(transaction_record)

    rules = [
        ProviderAcquisitionCost(
            provider_id=provider.id,
            service_type="airtime",
            network_identifier="MTN",
            product_identifier=None,
            currency="NGN",
            cost_method="fixed_amount",
            cost_value=cost_value,
            is_active=is_active,
            effective_from=effective_from,
            effective_until=effective_until,
            evidence_note="Test admin configuration; not provider debit evidence.",
            created_by=admin.id,
            updated_by=admin.id,
            created_at=effective_from,
            updated_at=effective_from,
        )
        for cost_value, effective_from, effective_until, is_active in configurations
    ]
    session.add_all(rules)
    await session.flush()
    return transaction_record, provider, rules


@pytest.mark.asyncio
async def test_delayed_reconciliation_uses_historical_effective_cost_and_preserves_snapshot(
    cost_database,
    monkeypatch,
) -> None:
    monday = datetime(2026, 1, 5, 12, tzinfo=timezone.utc)
    tuesday = datetime(2026, 1, 6, 12, tzinfo=timezone.utc)
    wednesday = datetime(2026, 1, 7, 12, tzinfo=timezone.utc)

    class FrozenDateTime(datetime):
        current = tuesday

        @classmethod
        def now(cls, tz=None):
            return cls.current if tz else cls.current.replace(tzinfo=None)

    monkeypatch.setattr("app.services.provider_acquisition_cost_service.datetime", FrozenDateTime)
    async with cost_database() as session:
        transaction_record, _, rules = await _create_delayed_reconciliation_case(
            session,
            transaction_time=monday,
            configurations=[
                (Decimal("90.00"), datetime(2026, 1, 1, tzinfo=timezone.utc), None, True),
            ],
        )
        await session.commit()
        administration_service = ProviderAcquisitionCostAdministrationService(
            session,
            ProviderAcquisitionCostRepository(session),
        )
        FrozenDateTime.current = tuesday
        revised = await administration_service.update_configuration(
            rules[0].id,
            admin_id=rules[0].updated_by,
            payload={"effective_from": tuesday, "cost_value": Decimal("95.00")},
        )
        revised_rule = await session.get(ProviderAcquisitionCost, UUID(revised["id"]))
        assert revised_rule is not None
        assert rules[0].effective_until.replace(tzinfo=timezone.utc) == tuesday
        assert rules[0].is_active is False

        service = ProviderCostSnapshotService(ProviderAcquisitionCostRepository(session))

        FrozenDateTime.current = wednesday
        snapshot = await service.capture_successful_transaction(transaction_record)

        assert snapshot is not None
        assert snapshot.configuration_id == rules[0].id
        assert snapshot.cost_amount == Decimal("90.00")
        assert snapshot.source_class == "ADMIN_CONFIGURED"
        assert snapshot.cost_snapshot_at == wednesday

        later_rule = ProviderAcquisitionCost(
            provider_id=revised_rule.provider_id,
            service_type="airtime",
            network_identifier="MTN",
            product_identifier=None,
            currency="NGN",
            cost_method="fixed_amount",
            cost_value=Decimal("100.00"),
            is_active=True,
            effective_from=datetime(2026, 1, 8, tzinfo=timezone.utc),
            effective_until=None,
            evidence_note="Subsequent rule change for regression coverage.",
            created_by=revised_rule.created_by,
            updated_by=revised_rule.updated_by,
        )
        session.add(later_rule)
        await session.flush()

        repeated = await service.capture_successful_transaction(transaction_record)

        assert repeated.id == snapshot.id
        assert repeated.configuration_id == rules[0].id
        assert repeated.cost_amount == Decimal("90.00")
        assert repeated.cost_snapshot_at == snapshot.cost_snapshot_at


@pytest.mark.asyncio
async def test_delayed_reconciliation_without_historical_rule_is_unavailable_not_repriced(
    cost_database,
    monkeypatch,
) -> None:
    monday = datetime(2026, 1, 5, 12, tzinfo=timezone.utc)
    tuesday = datetime(2026, 1, 6, 12, tzinfo=timezone.utc)
    wednesday = datetime(2026, 1, 7, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(
        "app.services.provider_acquisition_cost_service.datetime",
        type(
            "FrozenDateTime",
            (datetime,),
            {"now": classmethod(lambda cls, tz=None: wednesday)},
        ),
    )
    async with cost_database() as session:
        transaction_record, _, _ = await _create_delayed_reconciliation_case(
            session,
            transaction_time=monday,
            configurations=[
                (Decimal("95.00"), monday - timedelta(days=2), None, True)
            ],
        )
        current_rule = await session.scalar(select(ProviderAcquisitionCost))
        assert current_rule is not None
        current_rule.created_at = tuesday
        await session.flush()
        service = ProviderCostSnapshotService(ProviderAcquisitionCostRepository(session))
        snapshot = await service.capture_successful_transaction(transaction_record)

        assert snapshot is not None
        assert snapshot.source_class == "UNAVAILABLE"
        assert snapshot.cost_amount is None
        assert snapshot.gross_margin is None
        assert snapshot.configuration_id is None
        assert "No historically recorded admin-configured acquisition cost was available at transaction initiation" in snapshot.reason
        assert snapshot.cost_snapshot_at == wednesday


@pytest.mark.asyncio
async def test_database_snapshot_is_persisted_once_and_remains_unchanged_after_rule_edit(cost_database) -> None:
    async with cost_database() as session:
        admin = Admin(email="cost-admin@example.test", role="admin", status="active")
        user = User(email="cost-user@example.test", status="active")
        session.add_all([admin, user])
        await session.flush()
        wallet = Wallet(user_id=user.id, currency="NGN")
        provider = Provider(
            name="AidaPay",
            code="aidapay",
            category="airtime",
            status="active",
            is_active=True,
        )
        session.add_all([wallet, provider])
        await session.flush()
        transaction_created_at = datetime.now(timezone.utc)
        transaction_record = Transaction(
            reference="COST-SNAPSHOT-001",
            user_id=user.id,
            wallet_id=wallet.id,
            transaction_type="airtime_purchase",
            category="airtime",
            amount=Decimal("100.00"),
            currency="NGN",
            charges=Decimal("7.00"),
            total_amount=Decimal("107.00"),
            status="completed",
            provider_name="AidaPay",
            provider_reference="provider-ref-001",
            provider_transaction_id="provider-tx-001",
            metadata_payload=json.dumps({"network": "MTN"}),
            created_at=transaction_created_at,
        )
        session.add(transaction_record)
        configuration = ProviderAcquisitionCost(
            provider_id=provider.id,
            service_type="airtime",
            network_identifier="MTN",
            product_identifier=None,
            currency="NGN",
            cost_method="fixed_amount",
            cost_value=Decimal("70.00"),
            is_active=True,
            effective_from=datetime.now(timezone.utc) - timedelta(days=1),
            effective_until=None,
            evidence_note="Test admin configuration; not provider debit evidence.",
            created_by=admin.id,
            updated_by=admin.id,
            created_at=transaction_created_at - timedelta(days=2),
            updated_at=transaction_created_at - timedelta(days=2),
        )
        session.add(configuration)
        await session.flush()

        service = ProviderCostSnapshotService(ProviderAcquisitionCostRepository(session))
        first = await service.capture_successful_transaction(transaction_record)
        configuration.cost_value = Decimal("90.00")
        await session.flush()
        second = await service.capture_successful_transaction(transaction_record)

        persisted = await session.scalar(
            select(func.count(ProviderCostSnapshot.id)).where(
                ProviderCostSnapshot.transaction_id == transaction_record.id
            )
        )
        await session.refresh(wallet)
        await session.refresh(transaction_record)

        assert first is not None
        assert first.source_class == "ADMIN_CONFIGURED"
        assert first.cost_amount == Decimal("70.00")
        assert second.id == first.id
        assert second.cost_amount == Decimal("70.00")
        assert persisted == 1
        assert transaction_record.amount == Decimal("100.00")
        assert transaction_record.charges == Decimal("7.00")
        assert transaction_record.total_amount == Decimal("107.00")
        assert wallet.available_balance == Decimal("0.00")
        assert wallet.ledger_balance == Decimal("0.00")

        awaiting = await ProviderAcquisitionCostAdministrationService(
            session,
            ProviderAcquisitionCostRepository(session),
        ).list_awaiting()
        assert awaiting["total"] == 1
        assert awaiting["items"][0]["source_class"] == "ADMIN_CONFIGURED"
        assert "not verified" in awaiting["items"][0]["reason"]


@pytest.mark.asyncio
async def test_cost_configuration_lifecycle_persists_transactional_audit_records(cost_database) -> None:
    async with cost_database() as session:
        admin = Admin(email="cost-audit-admin@example.test", role="admin", status="active")
        provider = Provider(
            name="AidaPay",
            code="aidapay",
            category="airtime",
            status="active",
            is_active=True,
        )
        session.add_all([admin, provider])
        await session.flush()
        await session.commit()
        service = ProviderAcquisitionCostAdministrationService(
            session,
            ProviderAcquisitionCostRepository(session),
        )
        now = datetime.now(timezone.utc)
        payload = {
            "provider_id": provider.id,
            "service_type": "airtime",
            "network_identifier": "MTN",
            "product_identifier": None,
            "currency": "NGN",
            "cost_method": "fixed_amount",
            "cost_value": Decimal("70.00"),
            "effective_from": now - timedelta(days=2),
            "effective_until": None,
            "evidence_note": "Admin estimate for test coverage.",
        }

        created = await service.create_configuration(
            admin_id=admin.id,
            payload=payload,
            request_id="cost-create",
        )
        revised = await service.update_configuration(
            UUID(created["id"]),
            admin_id=admin.id,
            payload={
                "effective_from": now - timedelta(days=1),
                "cost_value": Decimal("75.00"),
            },
            request_id="cost-revise",
        )
        deactivated = await service.deactivate_configuration(
            UUID(revised["id"]),
            admin_id=admin.id,
            request_id="cost-deactivate",
        )

        logs = list((await session.scalars(select(AuditLog).order_by(AuditLog.action))).all())
        assert [log.action for log in logs] == [
            "admin.provider_cost.configuration.created",
            "admin.provider_cost.configuration.deactivated",
            "admin.provider_cost.configuration.revised",
        ]
        assert all(log.actor_id == str(admin.id) for log in logs)
        assert all(log.resource_type == "provider_acquisition_cost" for log in logs)
        assert all(log.request_id for log in logs)
        assert json.loads(logs[0].new_value)["cost_value"] == "70.0000"
        assert json.loads(logs[1].old_value)["is_active"] is True
        assert json.loads(logs[1].new_value)["is_active"] is False
        assert json.loads(logs[2].old_value)["cost_value"] == "70.0000"
        assert json.loads(logs[2].new_value)["cost_value"] == "75.0000"
        assert deactivated["is_active"] is False


@pytest.mark.asyncio
async def test_failed_cost_configuration_mutation_leaves_no_audit_record(cost_database) -> None:
    async with cost_database() as session:
        admin = Admin(email="cost-audit-failure-admin@example.test", role="admin", status="active")
        provider = Provider(
            name="AidaPay",
            code="aidapay",
            category="airtime",
            status="active",
            is_active=True,
        )
        session.add_all([admin, provider])
        await session.flush()
        await session.commit()
        service = ProviderAcquisitionCostAdministrationService(
            session,
            ProviderAcquisitionCostRepository(session),
        )
        payload = {
            "provider_id": provider.id,
            "service_type": "airtime",
            "network_identifier": "MTN",
            "product_identifier": None,
            "currency": "NGN",
            "cost_method": "fixed_amount",
            "cost_value": Decimal("70.00"),
            "effective_from": datetime.now(timezone.utc) - timedelta(days=1),
            "effective_until": None,
            "evidence_note": "Admin estimate for test coverage.",
        }
        await service.create_configuration(admin_id=admin.id, payload=payload)

        with pytest.raises(ValueError, match="overlaps"):
            await service.create_configuration(admin_id=admin.id, payload=payload)

        assert await session.scalar(select(func.count()).select_from(AuditLog)) == 1
        assert await session.scalar(select(func.count()).select_from(ProviderAcquisitionCost)) == 1


@pytest.mark.asyncio
async def test_cost_configuration_rolls_back_when_audit_persistence_fails(cost_database, monkeypatch) -> None:
    async with cost_database() as session:
        admin = Admin(email="cost-audit-rollback-admin@example.test", role="admin", status="active")
        provider = Provider(
            name="AidaPay",
            code="aidapay",
            category="airtime",
            status="active",
            is_active=True,
        )
        session.add_all([admin, provider])
        await session.commit()
        service = ProviderAcquisitionCostAdministrationService(
            session,
            ProviderAcquisitionCostRepository(session),
        )

        async def fail_audit_write(_audit_log):
            raise RuntimeError("audit persistence failed")

        monkeypatch.setattr(service.audit_repository, "create_audit_log", fail_audit_write)
        with pytest.raises(RuntimeError, match="audit persistence failed"):
            await service.create_configuration(
                admin_id=admin.id,
                payload={
                    "provider_id": provider.id,
                    "service_type": "airtime",
                    "network_identifier": "MTN",
                    "product_identifier": None,
                    "currency": "NGN",
                    "cost_method": "fixed_amount",
                    "cost_value": Decimal("70.00"),
                    "effective_from": datetime.now(timezone.utc) - timedelta(days=1),
                    "effective_until": None,
                    "evidence_note": "Admin estimate for rollback coverage.",
                },
            )

        assert await session.scalar(select(func.count()).select_from(ProviderAcquisitionCost)) == 0
        assert await session.scalar(select(func.count()).select_from(AuditLog)) == 0


@pytest.mark.asyncio
async def test_verified_actual_evidence_requires_independent_review(cost_database) -> None:
    async with cost_database() as session:
        submitter = Admin(email="evidence-submit@example.test", role="admin", status="active")
        reviewer = Admin(email="evidence-review@example.test", role="admin", status="active")
        user = User(email="evidence-user@example.test", status="active")
        wallet = Wallet(user_id=user.id, currency="NGN")
        provider = Provider(
            name="AidaPay",
            code="aidapay",
            category="airtime",
            status="active",
            is_active=True,
        )
        session.add_all([submitter, reviewer, user, provider])
        await session.flush()
        wallet.user_id = user.id
        session.add(wallet)
        await session.flush()
        now = datetime.now(timezone.utc)
        transaction_record = Transaction(
            reference="ACTUAL-COST-001",
            user_id=user.id,
            wallet_id=wallet.id,
            transaction_type="airtime_purchase",
            category="airtime",
            amount=Decimal("100.00"),
            currency="NGN",
            charges=Decimal("0.00"),
            total_amount=Decimal("100.00"),
            status="completed",
            provider_name="AidaPay",
            provider_reference="AIDAPAY-001",
            provider_transaction_id="AIDAPAY-TX-001",
            metadata_payload=json.dumps({"network": "MTN"}),
            created_at=now - timedelta(minutes=5),
        )
        session.add(transaction_record)
        await session.flush()
        await session.commit()
        submitter_id = submitter.id
        reviewer_id = reviewer.id
        service = ProviderAcquisitionCostAdministrationService(
            session,
            ProviderAcquisitionCostRepository(session),
        )
        submitted = await service.create_actual_evidence(
            admin_id=submitter_id,
            payload={
                "transaction_reference": transaction_record.reference,
                "cost_value": Decimal("70.00"),
                "currency": "NGN",
                "evidence_source": "Provider settlement report",
                "evidence_reference": "SETTLEMENT-001",
                "effective_from": now - timedelta(hours=1),
                "effective_until": now + timedelta(hours=1),
                "evidence_note": "Independent source-backed actual cost.",
            },
        )

        evidence_id = UUID(submitted["id"])
        with pytest.raises(ValueError, match="different administrator"):
            await service.review_evidence(
                evidence_id,
                admin_id=submitter_id,
                decision="verify",
                review_note="Cannot self-review.",
            )

        reviewed = await service.review_evidence(
            evidence_id,
            admin_id=reviewer_id,
            decision="verify",
            review_note="Settlement report independently verified.",
        )
        assert reviewed["status"] == "verified"
        evidence = await session.get(ProviderCostEvidence, evidence_id)
        snapshot = await ProviderCostSnapshotService(
            ProviderAcquisitionCostRepository(session)
        ).capture_successful_transaction(transaction_record)
        assert evidence is not None
        assert evidence.evidence_class == "VERIFIED_ACTUAL"
        assert evidence.status == "verified"
        found_evidence = await ProviderAcquisitionCostRepository(
            session
        ).get_actual_cost_evidence(transaction_record.id)
        assert found_evidence is not None
        assert snapshot is not None
        assert snapshot.source_class == "VERIFIED_ACTUAL"
        assert snapshot.cost_amount == Decimal("70.00")
        assert snapshot.gross_margin == Decimal("30.00")
        assert snapshot.evidence_reference == "SETTLEMENT-001"
