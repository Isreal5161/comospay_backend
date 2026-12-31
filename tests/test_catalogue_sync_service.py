from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from pydantic import ValidationError
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.database.base import Base
from app.integrations.airtime.exceptions import NoProviderAvailableError
from app.models import (
    Admin,
    AuditLog,
    CatalogueMappingEvent,
    CatalogSyncRun,
    CustomerProduct,
    CustomerSellingPrice,
    ProductFamily,
    Provider,
    ProviderAcquisitionCost,
    ProviderCostSnapshot,
    ProviderProductCostObservation,
    ProviderProductDiscovery,
    ProviderProductVariant,
)
from app.repositories.catalogue_repository import CatalogueRepository
from app.repositories.audit_log_repository import AuditLogRepository
from app.schemas.catalogue_admin_schema import (
    CatalogueDiscoveryMappingRequest,
    CatalogueDiscoveryRejectRequest,
    ProductCreate,
    ProviderProductCostObservationCreate,
)
from app.services.admin.catalogue import CatalogueAdministrationService
from app.services.catalogue_service import CustomerSellingPriceService
from app.services.catalogue_sync_service import CatalogueSyncService


def test_admin_cost_entry_cannot_claim_verified_provider_evidence() -> None:
    with pytest.raises(ValidationError):
        ProviderProductCostObservationCreate(
            variant_id=uuid4(),
            amount=Decimal("1000.00"),
            currency="NGN",
            evidence_class="VERIFIED_ACTUAL",
            source_reference="Admin-entered cost",
            effective_from=datetime.now(timezone.utc),
        )


@pytest_asyncio.fixture
async def session():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _configure_sqlite_transactions(connection, _record) -> None:
        connection.isolation_level = None

    @event.listens_for(engine.sync_engine, "begin")
    def _begin_sqlite_transaction(connection) -> None:
        connection.exec_driver_sql("BEGIN")

    async with engine.begin() as connection:
        await connection.run_sync(
            lambda sync_connection: Base.metadata.create_all(
                sync_connection,
                tables=[
                    Admin.__table__,
                    AuditLog.__table__,
                    Provider.__table__,
                    ProductFamily.__table__,
                    CustomerProduct.__table__,
                    CustomerSellingPrice.__table__,
                    ProviderProductVariant.__table__,
                    CatalogSyncRun.__table__,
                    ProviderProductDiscovery.__table__,
                    CatalogueMappingEvent.__table__,
                    ProviderProductCostObservation.__table__,
                    ProviderAcquisitionCost.__table__,
                    ProviderCostSnapshot.__table__,
                ],
            )
        )
    factory = async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    async with factory() as current:
        yield current
    await engine.dispose()


class FakeProviderManager:
    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses
        self.calls: list[dict[str, Any]] = []

    async def execute(self, operation: str, *, preferred_provider: str | None = None, **kwargs: Any):
        self.calls.append(
            {
                "operation": operation,
                "preferred_provider": preferred_provider,
                **kwargs,
            }
        )
        response = self.responses.get(operation)
        if isinstance(response, Exception):
            raise response
        if callable(response):
            response = response(**kwargs)
        return {"provider": preferred_provider or "aidapay", "data": response}


class FakeSogoProvider:
    async def get_supported_cards(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "Example Gift Card",
                "slug": "example-gift-card",
                "countries": ["US"],
                "card_types": ["ecode"],
                "sub_types": None,
                "min_amount": 10,
                "max_amount": 500,
            }
        ]

    async def get_exchange_rate(self, *, card_type: str) -> dict[str, Any]:
        assert card_type == "example-gift-card"
        return {
            "slug": card_type,
            "name": "Example Gift Card",
            "currency": "NGN",
            "rates": {"USD": {"ecode": {"NGN": 1200}}},
        }


class InvalidRateSogoProvider(FakeSogoProvider):
    async def get_exchange_rate(self, *, card_type: str) -> dict[str, Any]:
        return {
            "slug": card_type,
            "name": "Example Gift Card",
            "currency": "NGN",
            "rates": {"USD": {"ecode": {"NGN": "not-a-rate"}}},
        }


class MultiTypeSogoProvider(FakeSogoProvider):
    async def get_supported_cards(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "Example Gift Card",
                "slug": "example-gift-card",
                "countries": ["US"],
                "card_types": ["ecode", "physical"],
                "sub_types": None,
            }
        ]

    async def get_exchange_rate(self, *, card_type: str) -> dict[str, Any]:
        return {
            "slug": card_type,
            "name": "Example Gift Card",
            "currency": "NGN",
            "rates": {
                "USD": {
                    "ecode": {"NGN": 1200},
                    "physical": {"NGN": 1100},
                }
            },
        }


class FailingReconciliationRepository(CatalogueRepository):
    def __init__(self, session) -> None:
        super().__init__(session)
        self.fail_once = True

    async def list_variants_for_provider_family(self, **kwargs):
        if self.fail_once:
            self.fail_once = False
            raise RuntimeError("reconciliation query failed")
        return await super().list_variants_for_provider_family(**kwargs)


async def add_provider(session, code: str, name: str) -> Provider:
    provider = Provider(code=code, name=name, category="VTU", is_active=True)
    session.add(provider)
    await session.commit()
    return provider


def build_admin_catalogue_service(session, provider_manager) -> CatalogueAdministrationService:
    repository = CatalogueRepository(session)
    audit_repository = AuditLogRepository(session)
    return CatalogueAdministrationService(
        session=session,
        repository=repository,
        audit_repository=audit_repository,
        selling_price_service=CustomerSellingPriceService(
            session,
            repository,
            audit_repository=audit_repository,
        ),
        sync_service=CatalogueSyncService(
            session,
            repository=repository,
            provider_manager=provider_manager,
        ),
    )


@pytest.mark.parametrize(
    ("code", "name", "requested_identifier"),
    [
        ("aidapay", "AidaPay", "aidapay"),
        ("vtugate", "VTUGate", "vtugate"),
        ("sogo", "Sogo", "sogo"),
        ("Aida Pay", "Aida Pay", "aidapay"),
        ("vtu_gate", "VTU Gate", "VTUGate"),
        ("clubkonnect", "ClubKonnect", "clubconnect"),
    ],
)
@pytest.mark.asyncio
async def test_provider_lookup_normalizes_codes_names_and_legacy_aliases(
    session,
    code: str,
    name: str,
    requested_identifier: str,
) -> None:
    provider = Provider(code=code, name=name, category="VTU", is_active=True)
    session.add(provider)
    await session.commit()

    resolved = await CatalogueRepository(session).get_provider_by_code_or_name({requested_identifier})

    assert resolved is not None
    assert resolved.id == provider.id


@pytest.mark.asyncio
async def test_missing_provider_configuration_keeps_identity_and_retry_succeeds(session) -> None:
    manager = FakeProviderManager({
        "fetch_supported_networks": {
            "success": True,
            "data": [{"provider_name": "MTN", "provider_code": "mtn-airtime"}],
        },
    })
    service = CatalogueSyncService(session, provider_manager=manager)

    failed = await service.sync_provider_catalogue("AidaPay", family_code="airtime")

    assert failed.status == "failed"
    assert failed.provider_id is None
    assert failed.provider_code_snapshot == "aidapay"
    assert failed.provider_name_snapshot == "AidaPay"
    assert failed.failure_code == "provider_not_configured"
    assert failed.error_summary == "configured provider record was not found"
    assert manager.calls == []

    provider = await add_provider(session, "aida_pay", "Aida Pay")
    retried = await service.sync_provider_catalogue("AidaPay", family_code="airtime")

    assert retried.status == "succeeded", retried.error_summary
    assert retried.provider_id == provider.id
    assert manager.calls == [
        {"operation": "fetch_supported_networks", "preferred_provider": "aidapay"},
    ]


@pytest.mark.asyncio
async def test_canonical_provider_lookup_sets_persistent_sync_run_id_before_discovery(session) -> None:
    provider = await add_provider(session, "vtugate", "VTUGate")
    manager = FakeProviderManager(
        {
            "fetch_services": {
                "success": True,
                "data": [{"provider_name": "MTN", "provider_code": "mtn-airtime"}],
            },
        }
    )

    run = await CatalogueSyncService(session, provider_manager=manager).sync_provider_catalogue(
        "vtugate",
        family_code="airtime",
    )

    assert run.provider_id == provider.id
    assert run.status == "succeeded"
    assert manager.calls == [
        {"operation": "fetch_services", "preferred_provider": "vtugate", "service_type": "airtime"},
    ]


@pytest.mark.asyncio
async def test_runtime_configuration_missing_blocks_default_adapter_without_provider_call(
    session,
    monkeypatch,
) -> None:
    await add_provider(session, "aidapay", "AidaPay")
    monkeypatch.setattr(
        "app.services.catalogue_sync_service.runtime_configuration_status",
        lambda _provider, **_kwargs: {
            "runtime_configuration_ready": False,
            "missing_configuration": ["AIDAPAY_API_KEY", "AIDAPAY_BASE_URL"],
            "configuration_notes": [],
        },
    )

    run = await CatalogueSyncService(session).sync_provider_catalogue(
        "aidapay",
        family_code="airtime",
    )

    assert run.status == "failed"
    assert run.failure_code == "runtime_configuration_missing"
    assert "AIDAPAY_API_KEY, AIDAPAY_BASE_URL" in run.error_summary
    assert await session.scalar(select(func.count()).select_from(ProviderProductDiscovery)) == 0


@pytest.mark.asyncio
async def test_provider_error_summary_does_not_expose_credentials(session) -> None:
    secret_marker = "provider-secret-must-not-leak"
    await add_provider(session, "aidapay", "AidaPay")
    manager = FakeProviderManager({
        "fetch_supported_networks": NoProviderAvailableError(f"api_key={secret_marker}"),
    })

    run = await CatalogueSyncService(session, provider_manager=manager).sync_provider_catalogue(
        "aidapay",
        family_code="airtime",
    )

    assert run.status == "failed"
    assert "No enabled provider instance" in run.error_summary
    assert secret_marker not in run.error_summary


@pytest.mark.asyncio
async def test_data_catalogue_sync_is_idempotent_and_preserves_admin_prices(session) -> None:
    await add_provider(session, "aidapay", "AidaPay")
    admin = Admin(email="sync-admin@example.test", username="sync-admin", role="admin", is_active=True)
    session.add(admin)
    await session.commit()
    manager = FakeProviderManager(
        {
            "fetch_data_networks": {
                "success": True,
                "data": [{"provider_name": "MTN", "provider_code": "mtn-data"}],
            },
            "fetch_data_plans": {
                "success": True,
                "data": [
                    {
                        "package_name": "MTN 1GB 30 days",
                        "package_api_code": "mtn-1gb",
                        "price": "1200.00",
                        "currency": "NGN",
                        "validity_days": 30,
                    }
                ],
            },
        }
    )
    service = CatalogueSyncService(session, provider_manager=manager)

    first = await service.sync_provider_catalogue("AidaPay", family_code="data")
    discovered = await session.scalar(select(ProviderProductDiscovery))
    assert discovered is not None
    assert await session.scalar(select(func.count()).select_from(CustomerProduct)) == 0
    await session.commit()
    admin_service = build_admin_catalogue_service(session, manager)
    mapped = await admin_service.map_discovery(
        discovered.id,
        admin_id=admin.id,
        payload=CatalogueDiscoveryMappingRequest(
            new_product=ProductCreate(
                family_id=discovered.product_family_id,
                code="mtn-1gb-curated",
                name="MTN 1GB 30 days",
                currency="NGN",
                service_mode="fixed_package",
                network_identifier="MTN",
                denomination=Decimal("1200"),
                validity_days=30,
            )
        ),
        request_id="sync-map-test",
    )
    product = await session.scalar(
        select(CustomerProduct).where(CustomerProduct.code == "mtn-1gb-curated")
    )
    assert product is not None
    await session.commit()
    price_service = CustomerSellingPriceService(session, CatalogueRepository(session))
    price = await price_service.create_price(
        admin_id=admin.id,
        product_id=product.id,
        currency="NGN",
        pricing_method="fixed_amount",
        fixed_amount=Decimal("1500.00"),
        effective_from=datetime.now(timezone.utc),
    )
    await session.commit()

    second = await service.sync_provider_catalogue("aidapay", family_code="data")
    await session.refresh(price)
    variant = await session.scalar(select(ProviderProductVariant))
    metadata = json.loads(variant.provider_category_metadata)
    await session.commit()

    before_cost = await admin_service.provider_product_comparison(product.id)
    assert before_cost["providers"][0]["provider_catalogue_value"] == "1200.00"
    assert before_cost["providers"][0]["cost"] is None
    assert before_cost["providers"][0]["margin"]["classification"] == "UNAVAILABLE"
    await session.commit()

    observation = await admin_service.create_provider_product_cost_observation(
        product.id,
        admin_id=admin.id,
        payload=ProviderProductCostObservationCreate(
            variant_id=variant.id,
            amount=Decimal("1000.00"),
            currency="NGN",
            source_reference="Admin-entered supplier quote",
            effective_from=datetime.now(timezone.utc),
        ),
        request_id="sync-cost-test",
    )
    comparison = await admin_service.provider_product_comparison(product.id)
    compared_provider = comparison["providers"][0]

    assert first.status == "succeeded", first.error_summary
    assert first.added_count == 1
    assert second.status == "succeeded"
    assert second.added_count == 0
    assert second.updated_count == 1
    assert price.fixed_amount == Decimal("1500.00")
    assert metadata["provider_reported_catalogue_price"] == "1200.00"
    assert metadata["price_classification"] == "provider_reported_catalogue_value_not_acquisition_cost"
    assert metadata["not_provider_acquisition_cost"] is True
    assert observation["evidence_class"] == "ADMIN_CONFIGURED"
    assert observation["created_by"] == str(admin.id)
    assert observation["source_reference"] == "Admin-entered supplier quote"
    assert observation["observed_at"] is not None
    assert observation["created_at"] is not None
    assert compared_provider["provider_catalogue_value"] == "1200.00"
    assert compared_provider["catalogue_value_is_not_acquisition_cost"] is True
    assert Decimal(compared_provider["cost"]["amount"]) == Decimal("1000.00")
    assert compared_provider["margin"]["classification"] == "ESTIMATED"
    assert Decimal(compared_provider["margin"]["amount"]) == Decimal("500.00")
    assert await session.scalar(select(func.count()).select_from(ProviderAcquisitionCost)) == 0
    assert await session.scalar(select(func.count()).select_from(ProviderCostSnapshot)) == 0
    assert await session.scalar(select(func.count()).select_from(CustomerSellingPrice)) == 1


@pytest.mark.asyncio
async def test_rejected_discovery_stays_unavailable_after_successful_refresh(session) -> None:
    await add_provider(session, "aidapay", "AidaPay")
    admin = Admin(email="review-admin@example.test", username="review-admin", role="admin", is_active=True)
    session.add(admin)
    await session.commit()
    manager = FakeProviderManager(
        {
            "fetch_data_networks": {
                "success": True,
                "data": [{"provider_name": "MTN", "provider_code": "mtn-data"}],
            },
            "fetch_data_plans": {
                "success": True,
                "data": [{
                    "package_name": "Unwanted plan",
                    "package_api_code": "mtn-unwanted",
                    "price": "1200.00",
                    "currency": "NGN",
                }, {
                    "package_name": "Approved plan",
                    "package_api_code": "mtn-approved",
                    "price": "1500.00",
                    "currency": "NGN",
                }],
            },
        }
    )
    sync_service = CatalogueSyncService(session, provider_manager=manager)
    run = await sync_service.sync_provider_catalogue(
        "aidapay",
        family_code="data",
    )
    discoveries = list((await session.scalars(select(ProviderProductDiscovery))).all())
    assert run.status == "succeeded"
    rejected_discovery = next(
        item for item in discoveries
        if item.provider_package_identifier.endswith("mtn-unwanted")
    )
    mapped_discovery = next(
        item for item in discoveries
        if item.provider_package_identifier.endswith("mtn-approved")
    )
    rejected_discovery_id = rejected_discovery.id
    mapped_discovery_id = mapped_discovery.id
    rejected_package_identifier = rejected_discovery.provider_package_identifier
    mapped_package_identifier = mapped_discovery.provider_package_identifier
    admin_id = admin.id
    await session.commit()

    admin_service = build_admin_catalogue_service(session, manager)
    await admin_service.map_discovery(
        mapped_discovery.id,
        admin_id=admin_id,
        payload=CatalogueDiscoveryMappingRequest(
            new_product=ProductCreate(
                family_id=mapped_discovery.product_family_id,
                code="approved-provider-package",
                name="Approved plan",
                currency="NGN",
                service_mode="fixed_package",
                network_identifier="MTN",
            )
        ),
        request_id="map-unrelated-discovery-test",
    )
    await session.commit()
    rejected = await admin_service.reject_discovery(
        rejected_discovery.id,
        admin_id=admin_id,
        payload=CatalogueDiscoveryRejectRequest(reason="Provider package is not approved."),
        request_id="reject-discovery-test",
    )
    await session.commit()

    assert rejected["status"] == "rejected"
    assert rejected["is_available"] is False
    assert await session.scalar(select(func.count()).select_from(CatalogueMappingEvent).where(
        CatalogueMappingEvent.discovery_id == rejected_discovery.id,
        CatalogueMappingEvent.action == "rejected",
    )) == 1
    await session.commit()

    refreshed_run = await sync_service.sync_provider_catalogue("aidapay", family_code="data")
    refreshed_discoveries = list((await session.scalars(select(ProviderProductDiscovery))).all())
    refreshed_rejected = next(
        item for item in refreshed_discoveries
        if item.provider_package_identifier.endswith("mtn-unwanted")
    )
    refreshed_mapped = next(
        item for item in refreshed_discoveries
        if item.provider_package_identifier.endswith("mtn-approved")
    )
    mapped_variant = await session.scalar(
        select(ProviderProductVariant).where(
            ProviderProductVariant.provider_package_identifier == mapped_package_identifier
        )
    )
    rejected_variant = await session.scalar(
        select(ProviderProductVariant).where(
            ProviderProductVariant.provider_package_identifier == rejected_package_identifier
        )
    )

    assert refreshed_run.status == "succeeded"
    assert refreshed_rejected.id == rejected_discovery_id
    assert refreshed_rejected.status == "rejected"
    assert refreshed_rejected.is_available is False
    assert refreshed_mapped.id == mapped_discovery_id
    assert refreshed_mapped.status == "mapped"
    assert refreshed_mapped.is_available is True
    assert mapped_variant is not None and mapped_variant.is_available is True
    assert rejected_variant is None
    assert await session.scalar(select(func.count()).select_from(CustomerProduct)) == 1
    assert await session.scalar(select(func.count()).select_from(ProviderProductVariant)) == 1
    product_id = await session.scalar(select(CustomerProduct.id))
    refreshed_rejected_id = refreshed_rejected.id
    await session.commit()
    with pytest.raises(ValueError, match="Rejected provider discoveries cannot be mapped"):
        await admin_service.map_discovery(
            refreshed_rejected_id,
            admin_id=admin_id,
            payload=CatalogueDiscoveryMappingRequest(
                product_id=product_id
            ),
            request_id="rejected-discovery-remap-test",
        )


@pytest.mark.asyncio
async def test_provider_recovery_does_not_reactivate_unavailable_mapped_variant(session) -> None:
    provider = await add_provider(session, "aidapay", "AidaPay")
    admin = Admin(email="availability-admin@example.test", username="availability-admin", role="admin", is_active=True)
    session.add(admin)
    await session.commit()
    admin_id = admin.id
    manager = FakeProviderManager(
        {
            "fetch_data_networks": {
                "success": True,
                "data": [{"provider_name": "MTN", "provider_code": "mtn-data"}],
            },
            "fetch_data_plans": {
                "success": True,
                "data": [{
                    "package_name": "MTN 1GB",
                    "package_api_code": "mtn-1gb",
                    "price": "1200.00",
                    "currency": "NGN",
                    "is_available": True,
                }],
            },
        }
    )
    sync_service = CatalogueSyncService(session, provider_manager=manager)
    await sync_service.sync_provider_catalogue("aidapay", family_code="data")
    discovery = await session.scalar(select(ProviderProductDiscovery))
    assert discovery is not None
    await session.commit()

    admin_service = build_admin_catalogue_service(session, manager)
    await admin_service.map_discovery(
        discovery.id,
        admin_id=admin.id,
        payload=CatalogueDiscoveryMappingRequest(
            new_product=ProductCreate(
                family_id=discovery.product_family_id,
                code="mtn-1gb-availability",
                name="MTN 1GB",
                currency="NGN",
                service_mode="fixed_package",
                network_identifier="MTN",
            )
        ),
        request_id="map-availability-test",
    )
    variant = await session.scalar(
        select(ProviderProductVariant).where(
            ProviderProductVariant.provider_id == provider.id
        )
    )
    assert variant is not None and variant.is_available is True
    variant_id = variant.id
    product_id = variant.product_id
    await session.commit()

    manager.responses["fetch_data_plans"] = {
        "success": True,
        "data": [{
            "package_name": "MTN 1GB",
            "package_api_code": "mtn-1gb",
            "price": "1200.00",
            "currency": "NGN",
            "is_available": False,
        }],
    }
    unavailable_run = await sync_service.sync_provider_catalogue("aidapay", family_code="data")
    await session.refresh(discovery)
    await session.refresh(variant)
    assert unavailable_run.status == "succeeded"
    assert discovery.is_available is False
    assert variant.is_available is False
    await session.commit()
    with pytest.raises(ValueError, match="successful sync confirms availability"):
        await admin_service.update_variant_availability(
            variant_id,
            admin_id=admin_id,
            is_available=True,
            request_id="enable-unavailable-variant-test",
        )
    await session.commit()

    manager.responses["fetch_data_plans"]["data"][0]["is_available"] = True
    recovered_run = await sync_service.sync_provider_catalogue("aidapay", family_code="data")
    await session.refresh(discovery)
    await session.refresh(variant)

    assert recovered_run.status == "succeeded"
    assert discovery.is_available is True
    assert variant.is_available is False
    assert variant.sync_status == "succeeded"
    await session.commit()

    enabled_variant = await admin_service.update_variant_availability(
        variant_id,
        admin_id=admin_id,
        is_available=True,
        request_id="enable-recovered-variant-test",
    )
    assert enabled_variant["is_available"] is True
    assert enabled_variant["sync_status"] == "succeeded"
    availability = await CatalogueRepository(session).get_public_availability([product_id])
    assert availability[product_id]["available_count"] == 1


@pytest.mark.asyncio
async def test_failed_data_refresh_preserves_previously_available_discovery(session) -> None:
    await add_provider(session, "aidapay", "AidaPay")
    manager = FakeProviderManager(
        {
            "fetch_data_networks": {
                "success": True,
                "data": [{"provider_name": "MTN", "provider_code": "mtn-data"}],
            },
            "fetch_data_plans": {
                "success": True,
                "data": [{"package_name": "1GB", "package_api_code": "mtn-1gb", "price": "1000", "currency": "NGN"}],
            },
        }
    )
    service = CatalogueSyncService(session, provider_manager=manager)
    first = await service.sync_provider_catalogue("aidapay", family_code="data")
    assert first.status == "succeeded", first.error_summary

    manager.responses["fetch_data_plans"] = NoProviderAvailableError("upstream unavailable")
    failed = await service.sync_provider_catalogue("aidapay", family_code="data")
    discovery = await session.scalar(select(ProviderProductDiscovery))

    assert failed.status == "failed"
    assert failed.deactivated_count == 0
    assert discovery.is_available is True
    assert discovery.status == "awaiting_review"
    assert await session.scalar(select(func.count()).select_from(ProviderProductVariant)) == 0


@pytest.mark.asyncio
async def test_catalogue_price_without_currency_is_persisted_as_unverified(session) -> None:
    await add_provider(session, "aidapay", "AidaPay")
    manager = FakeProviderManager(
        {
            "fetch_data_networks": {
                "success": True,
                "data": [{"provider_name": "MTN", "provider_code": "mtn-data"}],
            },
            "fetch_data_plans": {
                "success": True,
                "data": [
                    {
                        "package_name": "MTN 1GB",
                        "package_api_code": "mtn-1gb",
                        "price": "1200",
                    }
                ],
            },
        }
    )

    run = await CatalogueSyncService(session, provider_manager=manager).sync_provider_catalogue(
        "aidapay",
        family_code="data",
    )
    discovery = await session.scalar(select(ProviderProductDiscovery))
    metadata = json.loads(discovery.source_metadata)

    assert run.status == "succeeded"
    assert discovery.currency == "NGN"
    assert metadata["provider_reported_currency"] == "NGN"
    assert metadata["price_validation"] == "valid_format_unverified_semantics"
    assert run.deactivated_count == 0
    assert await session.scalar(select(func.count()).select_from(CustomerProduct)) == 0


@pytest.mark.asyncio
async def test_complete_scoped_data_sync_only_marks_missing_network_discoveries_unavailable(session) -> None:
    await add_provider(session, "aidapay", "AidaPay")

    mtn_plan_syncs = 0

    def plans_for_network(network: str) -> dict[str, Any]:
        nonlocal mtn_plan_syncs
        if network.casefold() in {"mtn", "mtn-data"}:
            mtn_plan_syncs += 1
            package_code = "mtn-1gb" if mtn_plan_syncs == 1 else "mtn-2gb"
            package_name = "MTN 1GB" if mtn_plan_syncs == 1 else "MTN 2GB"
            return {
                "success": True,
                "data": [
                    {
                        "package_name": package_name,
                        "package_api_code": package_code,
                        "price": "1800",
                        "currency": "NGN",
                    }
                ],
            }
        return {
            "success": True,
            "data": [
                {
                    "package_name": "Airtel 1GB",
                    "package_api_code": "airtel-1gb",
                    "price": "900",
                    "currency": "NGN",
                }
            ],
        }

    manager = FakeProviderManager(
        {
            "fetch_data_networks": {
                "success": True,
                "data": [
                    {"provider_name": "MTN", "provider_code": "mtn-data"},
                    {"provider_name": "Airtel", "provider_code": "airtel-data"},
                ],
            },
            "fetch_data_plans": plans_for_network,
        }
    )
    service = CatalogueSyncService(session, provider_manager=manager)
    initial = await service.sync_provider_catalogue("aidapay", family_code="data")
    assert initial.status == "succeeded", initial.error_summary

    scoped = await service.sync_provider_catalogue(
        "aidapay",
        family_code="data",
        network="MTN",
    )
    discoveries = (await session.scalars(select(ProviderProductDiscovery))).all()
    old_mtn = next(item for item in discoveries if item.provider_package_identifier.endswith("mtn-1gb"))
    new_mtn = next(item for item in discoveries if item.provider_package_identifier.endswith("mtn-2gb"))
    airtel = next(item for item in discoveries if item.provider_package_identifier.endswith("airtel-1gb"))

    assert scoped.status == "succeeded", scoped.error_summary
    assert scoped.deactivated_count == 1
    assert old_mtn.is_available is False
    assert new_mtn.is_available is True
    assert airtel.is_available is True
    assert manager.calls[-2:] == [
        {"operation": "fetch_data_networks", "preferred_provider": "aidapay"},
        {"operation": "fetch_data_plans", "preferred_provider": "aidapay", "network": "MTN"},
    ]


@pytest.mark.asyncio
async def test_changed_provider_product_name_does_not_auto_map_or_duplicate(session) -> None:
    await add_provider(session, "aidapay", "AidaPay")
    manager = FakeProviderManager(
        {
            "fetch_data_networks": {
                "success": True,
                "data": [{"provider_name": "MTN", "provider_code": "mtn-data"}],
            },
            "fetch_data_plans": {
                "success": True,
                "data": [
                    {
                        "package_name": "MTN 1GB",
                        "package_api_code": "mtn-stable-package-id",
                        "price": "1200",
                        "currency": "NGN",
                    }
                ],
            },
        }
    )
    service = CatalogueSyncService(session, provider_manager=manager)
    first = await service.sync_provider_catalogue("aidapay", family_code="data")
    original_discovery = await session.scalar(select(ProviderProductDiscovery))
    await session.commit()

    manager.responses["fetch_data_plans"] = {
        "success": True,
        "data": [
            {
                "package_name": "MTN 2GB",
                "package_api_code": "mtn-stable-package-id",
                "price": "1800",
                "currency": "NGN",
            }
        ],
    }
    second = await service.sync_provider_catalogue("aidapay", family_code="data")
    variants = (await session.scalars(select(ProviderProductVariant))).all()
    discoveries = (await session.scalars(select(ProviderProductDiscovery))).all()

    assert first.status == "succeeded", first.error_summary
    assert second.status == "succeeded", second.error_summary
    assert second.added_count == 0
    assert second.updated_count == 1
    assert len(variants) == 0
    assert len(discoveries) == 1
    assert discoveries[0].id == original_discovery.id
    assert discoveries[0].status == "awaiting_review"
    assert discoveries[0].provider_package_name == "MTN 2GB"
    assert await session.scalar(select(func.count()).select_from(CustomerProduct)) == 0


@pytest.mark.asyncio
async def test_duplicate_existing_provider_package_mappings_fail_safely(session) -> None:
    provider = await add_provider(session, "aidapay", "AidaPay")
    family = ProductFamily(code="data", name="Data", is_active=True)
    session.add(family)
    await session.flush()
    products = [
        CustomerProduct(
            family_id=family.id,
            code=f"duplicate-test-{index}",
            name=f"MTN {index}GB",
            service_mode="fixed_package",
            is_active=True,
        )
        for index in (1, 2)
    ]
    session.add_all(products)
    await session.flush()
    session.add_all(
        [
            ProviderProductVariant(
                product_id=product.id,
                provider_id=provider.id,
                provider_package_identifier="mtn-data:duplicate-package",
                is_available=True,
            )
            for product in products
        ]
    )
    await session.commit()
    manager = FakeProviderManager(
        {
            "fetch_data_networks": {
                "success": True,
                "data": [{"provider_name": "MTN", "provider_code": "mtn-data"}],
            },
            "fetch_data_plans": {
                "success": True,
                "data": [
                    {
                        "package_name": "MTN 2GB",
                        "package_api_code": "duplicate-package",
                        "price": "1800",
                        "currency": "NGN",
                    }
                ],
            },
        }
    )

    run = await CatalogueSyncService(session, provider_manager=manager).sync_provider_catalogue(
        "aidapay",
        family_code="data",
    )
    variants = (await session.scalars(select(ProviderProductVariant))).all()

    assert run.status == "failed"
    assert "persist catalogue item: ValueError" in run.error_summary
    assert len(variants) == 2
    assert all(variant.is_available for variant in variants)


@pytest.mark.asyncio
async def test_persistence_failure_rolls_back_items_and_marks_run_failed(session) -> None:
    await add_provider(session, "aidapay", "AidaPay")
    manager = FakeProviderManager(
        {
            "fetch_data_networks": {
                "success": True,
                "data": [{"provider_name": "MTN", "provider_code": "mtn-data"}],
            },
            "fetch_data_plans": {
                "success": True,
                "data": [
                    {
                        "package_name": "MTN 1GB",
                        "package_api_code": "mtn-1gb",
                        "price": "1200",
                        "currency": "NGN",
                    }
                ],
            },
        }
    )
    repository = FailingReconciliationRepository(session)

    with pytest.raises(RuntimeError, match="reconciliation query failed"):
        await CatalogueSyncService(
            session,
            repository=repository,
            provider_manager=manager,
        ).sync_provider_catalogue("aidapay", family_code="data")

    run = await session.scalar(select(CatalogSyncRun))
    assert run.status == "failed"
    assert run.failure_code == "persistence_failure"
    assert run.error_summary == "persistence: RuntimeError"
    assert await session.scalar(select(func.count()).select_from(CustomerProduct)) == 0
    assert await session.scalar(select(func.count()).select_from(ProviderProductVariant)) == 0


@pytest.mark.asyncio
async def test_aidapay_airtime_and_electricity_catalogues_are_normalized(session) -> None:
    await add_provider(session, "aidapay", "AidaPay")
    manager = FakeProviderManager(
        {
            "fetch_supported_networks": {
                "success": True,
                "data": [{"provider_name": "MTN", "provider_code": "mtn-airtime"}],
            },
            "fetch_electricity_providers": {
                "success": True,
                "data": [{"provider_name": "IKEDC", "provider_code": "ikedc-meter"}],
            },
        }
    )
    service = CatalogueSyncService(session, provider_manager=manager)

    airtime_run = await service.sync_provider_catalogue("aidapay", family_code="airtime")
    electricity_run = await service.sync_provider_catalogue("aidapay", family_code="electricity")

    assert airtime_run.status == "succeeded", airtime_run.error_summary
    assert electricity_run.status == "succeeded", electricity_run.error_summary
    assert await session.scalar(select(func.count()).select_from(ProviderProductDiscovery)) == 2
    assert await session.scalar(select(func.count()).select_from(ProviderProductVariant)) == 0
    assert manager.calls == [
        {"operation": "fetch_supported_networks", "preferred_provider": "aidapay"},
        {"operation": "fetch_electricity_providers", "preferred_provider": "aidapay"},
    ]


@pytest.mark.asyncio
async def test_aidapay_package_price_survives_discovery_storage(session) -> None:
    await add_provider(session, "aidapay", "AidaPay")
    manager = FakeProviderManager(
        {
            "fetch_data_networks": {
                "success": True,
                "data": [{"provider_name": "Glo", "provider_code": "glo-data"}],
            },
            "fetch_data_plans": {
                "success": True,
                "data": [
                    {
                        "package_name": "Glo 475GB",
                        "package_api_code": "glo-475gb",
                        "amount": "12000",
                        "currency": "NGN",
                    }
                ],
            },
        }
    )

    run = await CatalogueSyncService(session, provider_manager=manager).sync_provider_catalogue(
        "aidapay",
        family_code="data",
    )

    discovery = (
        await session.execute(
            select(ProviderProductDiscovery).where(
                ProviderProductDiscovery.provider_package_identifier.contains("glo-475gb")
            )
        )
    ).scalar_one()
    metadata = json.loads(discovery.source_metadata)

    assert run.status == "succeeded", run.error_summary
    assert metadata["provider_reported_catalogue_price"] == "12000"
    assert metadata["provider_reported_catalogue_price_original"] == "12000"
    assert metadata["provider_reported_currency"] == "NGN"
    assert metadata["price_classification"] == "provider_reported_catalogue_value_not_acquisition_cost"


@pytest.mark.asyncio
async def test_vtugate_nested_data_plan_price_fields_are_normalized(session) -> None:
    await add_provider(session, "vtugate", "VTUGate")

    def services(service_type: str) -> dict[str, Any]:
        return {
            "status": True,
            "data": [{"service_id": 201, "network_name": "Glo"}],
        }

    manager = FakeProviderManager(
        {
            "fetch_services": services,
            "fetch_data_plans": {
                "status": True,
                "data": {
                    "dataplans": [
                        {
                            "plan_code": "glo-475gb",
                            "plan_name": "Glo 475GB",
                            "price": "9500",
                            "currency_code": "NGN",
                        }
                    ]
                },
            },
        }
    )

    run = await CatalogueSyncService(session, provider_manager=manager).sync_provider_catalogue(
        "vtugate",
        family_code="data",
    )
    discovery = (await session.scalars(select(ProviderProductDiscovery))).one()
    metadata = json.loads(discovery.source_metadata)

    assert run.status == "succeeded", run.error_summary
    assert metadata["provider_reported_catalogue_price"] == "9500"
    assert metadata["provider_reported_catalogue_price_original"] == "9500"
    assert metadata["provider_reported_currency"] == "NGN"


@pytest.mark.asyncio
async def test_vtugate_tv_and_education_catalogues_are_normalized(session) -> None:
    await add_provider(session, "vtugate", "VTUGate")
    manager = FakeProviderManager(
        {
            "fetch_services": lambda service_type: {
                "status": True,
                "data": (
                    [{"service_id": 401, "tv_name": "DSTV"}]
                    if service_type == "tv"
                    else [{"service_id": 501, "name": "WAEC"}]
                ),
            },
            "fetch_cable_tv_plans": {
                "status": True,
                "data": {
                    "cable_plans": [
                        {"code": "yanga", "name": "Yanga", "price": 2950, "face_value": 2950, "service_id": 401}
                    ]
                },
            },
            "get_education_price": {
                "status": True,
                "data": {"provider_status": True, "type": "waec", "price": 3500, "face_value": 3500},
            },
        }
    )
    service = CatalogueSyncService(session, provider_manager=manager)

    tv_run = await service.sync_provider_catalogue("vtugate", family_code="tv")
    education_run = await service.sync_provider_catalogue("vtugate", family_code="education")
    discoveries = (await session.scalars(select(ProviderProductDiscovery))).all()

    assert tv_run.status == "succeeded", tv_run.error_summary
    assert education_run.status == "succeeded", education_run.error_summary
    assert len(discoveries) == 2
    metadata_by_package = {
        discovery.provider_package_identifier: json.loads(discovery.source_metadata)
        for discovery in discoveries
    }
    tv_metadata = next(
        metadata
        for identifier, metadata in metadata_by_package.items()
        if "yanga" in identifier
    )
    education_metadata = next(
        metadata
        for identifier, metadata in metadata_by_package.items()
        if "waec" in identifier.lower()
    )
    assert tv_metadata["provider_reported_catalogue_price"] == "2950"
    assert tv_metadata["provider_reported_currency"] == "NGN"
    assert education_metadata["provider_reported_catalogue_price"] == "3500"
    assert education_metadata["provider_reported_currency"] == "NGN"


@pytest.mark.asyncio
async def test_vtugate_airtime_data_and_electricity_catalogues_are_normalized(session) -> None:
    await add_provider(session, "vtugate", "VTUGate")

    def services(service_type: str) -> dict[str, Any]:
        if service_type == "airtime":
            return {"status": True, "data": [{"service_id": 136, "network_name": "MTN"}]}
        return {"status": True, "data": [{"service_id": 201, "network_name": "MTN"}]}

    manager = FakeProviderManager(
        {
            "fetch_services": services,
            "fetch_data_plans": {
                "status": True,
                "data": [
                    {
                        "plan_code": "mtn-1gb",
                        "plan_name": "MTN 1GB",
                        "amount": "350",
                        "currency": "NGN",
                    }
                ],
            },
            "fetch_electricity_providers": {
                "status": True,
                "data": [{"service_id": 301, "network_name": "IBEDC"}],
            },
        }
    )
    service = CatalogueSyncService(session, provider_manager=manager)

    airtime_run = await service.sync_provider_catalogue("vtugate", family_code="airtime")
    data_run = await service.sync_provider_catalogue("vtugate", family_code="data")
    electricity_run = await service.sync_provider_catalogue("vtugate", family_code="electricity")

    assert [run.status for run in (airtime_run, data_run, electricity_run)] == [
        "succeeded",
        "succeeded",
        "succeeded",
    ]
    assert await session.scalar(select(func.count()).select_from(ProviderProductDiscovery)) == 3
    assert await session.scalar(select(func.count()).select_from(ProviderProductVariant)) == 0
    assert manager.calls == [
        {"operation": "fetch_services", "preferred_provider": "vtugate", "service_type": "airtime"},
        {"operation": "fetch_services", "preferred_provider": "vtugate", "service_type": "data"},
        {"operation": "fetch_data_plans", "preferred_provider": "vtugate", "network": "201"},
        {"operation": "fetch_electricity_providers", "preferred_provider": "vtugate"},
    ]


@pytest.mark.asyncio
async def test_clubconnect_catalogue_sync_is_deferred_until_response_contract_is_verified(session) -> None:
    await add_provider(session, "clubconnect", "ClubKonnect")
    manager = FakeProviderManager({})
    service = CatalogueSyncService(session, provider_manager=manager)

    run = await service.sync_provider_catalogue(
        "ClubKonnect",
        family_code="data",
        network="MTN",
    )

    assert run.status == "failed"
    assert "response contract is not verified" in run.error_summary
    assert manager.calls == []


@pytest.mark.asyncio
async def test_tv_catalogue_pins_bouquet_lookup_to_listing_provider(session) -> None:
    await add_provider(session, "aidapay", "AidaPay")
    manager = FakeProviderManager(
        {
            "fetch_cable_tv_providers": {
                "success": True,
                "data": [{"provider_name": "DSTV", "provider_code": "dstv"}],
            },
            "fetch_cable_tv_bouquets": {
                "success": True,
                "data": [
                    {
                        "package_name": "Premium",
                        "package_api_code": "dstv-premium",
                        "price": "25000",
                        "currency": "NGN",
                    }
                ],
            },
        }
    )

    run = await CatalogueSyncService(session, provider_manager=manager).sync_provider_catalogue(
        "aidapay",
        family_code="tv",
    )

    assert run.status == "succeeded", run.error_summary
    assert [call["preferred_provider"] for call in manager.calls] == ["aidapay", "aidapay"]
    assert manager.calls[1]["provider_code"] == "dstv"


@pytest.mark.asyncio
async def test_sogo_sell_rates_are_stored_as_gift_card_metadata_not_provider_cost(session) -> None:
    await add_provider(session, "sogo", "Sogo")
    admin = Admin(email="gift-card-mapper@example.test", username="gift-card-mapper", role="admin", is_active=True)
    session.add(admin)
    await session.commit()
    service = CatalogueSyncService(session, sogo_provider=FakeSogoProvider())

    run = await service.sync_provider_catalogue("sogo", family_code="gift_cards")
    discovery = await session.scalar(select(ProviderProductDiscovery))
    metadata = json.loads(discovery.source_metadata)
    assert discovery is not None
    run_status = run.status
    discovery_id = discovery.id
    discovery_family_id = discovery.product_family_id
    admin_id = admin.id
    await session.commit()

    admin_service = build_admin_catalogue_service(session, None)
    discovery_page = await admin_service.list_discoveries(
        page=1,
        page_size=20,
        status="awaiting_review",
        provider_id=None,
        family_id=None,
    )
    serialized_discovery = discovery_page["items"][0]
    await session.commit()
    incomplete_product = CustomerProduct(
        family_id=discovery_family_id,
        code="gift-card-missing-metadata",
        name="Gift card missing metadata",
        service_mode="rate_based",
        is_active=True,
    )
    session.add(incomplete_product)
    await session.commit()
    incomplete_product_id = incomplete_product.id
    with pytest.raises(ValueError, match="card country must match"):
        await admin_service.map_discovery(
            discovery_id,
            admin_id=admin_id,
            payload=CatalogueDiscoveryMappingRequest(product_id=incomplete_product_id),
            request_id="sogo-gift-card-missing-metadata-test",
        )
    mapped = await admin_service.map_discovery(
        discovery_id,
        admin_id=admin_id,
        payload=CatalogueDiscoveryMappingRequest(
            new_product=ProductCreate(
                family_id=discovery_family_id,
                code="example-gift-card-us-ecode",
                name="Example Gift Card ecode",
                service_mode="rate_based",
            )
        ),
        request_id="sogo-gift-card-map-test",
    )
    product = await session.scalar(
        select(CustomerProduct).where(CustomerProduct.code == "example-gift-card-us-ecode")
    )

    assert run_status == "succeeded"
    assert serialized_discovery["card_country"] == "US"
    assert serialized_discovery["card_format"] == "ecode"
    assert mapped["card_country"] == "US"
    assert mapped["card_format"] == "ecode"
    assert product is not None
    assert product.card_country == "US"
    assert product.card_format == "ecode"
    assert metadata["catalogue_source"] == "sogo_giftcard_sell_rate"
    assert metadata["provider_reported_sell_rates"]["USD"]["ecode"]["NGN"] == 1200
    assert metadata["not_provider_acquisition_cost"] is True
    assert await session.scalar(select(func.count()).select_from(ProviderAcquisitionCost)) == 0
    assert await session.scalar(select(func.count()).select_from(ProviderCostSnapshot)) == 0


@pytest.mark.asyncio
async def test_sogo_sell_rates_are_scoped_to_each_card_type(session) -> None:
    await add_provider(session, "sogo", "Sogo")

    run = await CatalogueSyncService(
        session,
        sogo_provider=MultiTypeSogoProvider(),
    ).sync_provider_catalogue("sogo", family_code="gift_cards")
    discoveries = (await session.scalars(select(ProviderProductDiscovery))).all()
    by_type = {
        json.loads(item.source_metadata)["card_type"]: json.loads(
            item.source_metadata
        )
        for item in discoveries
    }

    assert run.status == "succeeded", run.error_summary
    assert by_type["ecode"]["provider_reported_sell_rates"] == {
        "USD": {"ecode": {"NGN": 1200}}
    }
    assert by_type["physical"]["provider_reported_sell_rates"] == {
        "USD": {"physical": {"NGN": 1100}}
    }
    assert by_type["ecode"]["rate_country_scope"] == "unspecified_by_provider_response"


@pytest.mark.asyncio
async def test_sogo_invalid_rate_data_fails_without_persisting_a_gift_card(session) -> None:
    await add_provider(session, "sogo", "Sogo")
    service = CatalogueSyncService(session, sogo_provider=InvalidRateSogoProvider())

    run = await service.sync_provider_catalogue("sogo", family_code="gift_cards")

    assert run.status == "failed"
    assert "rate value is invalid" in run.error_summary
    assert await session.scalar(select(func.count()).select_from(CustomerProduct)) == 0
    assert await session.scalar(select(func.count()).select_from(ProviderProductVariant)) == 0


@pytest.mark.asyncio
async def test_vtung_is_excluded_from_catalogue_sync_even_if_registered(session) -> None:
    manager = FakeProviderManager({})
    service = CatalogueSyncService(session, provider_manager=manager)

    with pytest.raises(ValueError, match="not enabled"):
        await service.sync_provider_catalogue("VTU.ng", family_code="data")

    assert manager.calls == []
    assert await session.scalar(select(func.count()).select_from(CatalogSyncRun)) == 0


@pytest.mark.asyncio
async def test_unknown_provider_code_fails_without_creating_a_sync_run(session) -> None:
    manager = FakeProviderManager({})
    service = CatalogueSyncService(session, provider_manager=manager)

    with pytest.raises(ValueError, match="not enabled"):
        await service.sync_provider_catalogue("unknown-provider", family_code="airtime")

    assert manager.calls == []
    assert await session.scalar(select(func.count()).select_from(CatalogSyncRun)) == 0
