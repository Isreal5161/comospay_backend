from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.database.base import Base
from app.integrations.airtime.exceptions import NoProviderAvailableError
from app.models import (
    Admin,
    CatalogSyncRun,
    CustomerProduct,
    CustomerSellingPrice,
    ProductFamily,
    Provider,
    ProviderAcquisitionCost,
    ProviderCostSnapshot,
    ProviderProductVariant,
)
from app.repositories.catalogue_repository import CatalogueRepository
from app.services.catalogue_service import CustomerSellingPriceService
from app.services.catalogue_sync_service import CatalogueSyncService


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
                    Provider.__table__,
                    ProductFamily.__table__,
                    CustomerProduct.__table__,
                    CustomerSellingPrice.__table__,
                    ProviderProductVariant.__table__,
                    CatalogSyncRun.__table__,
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


@pytest.mark.parametrize(
    ("code", "name", "requested_identifier"),
    [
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
    product = await session.scalar(select(CustomerProduct).where(CustomerProduct.family_id == first.product_family_id))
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

    assert first.status == "succeeded", first.error_summary
    assert first.added_count == 1
    assert second.status == "succeeded"
    assert second.added_count == 0
    assert second.updated_count == 1
    assert price.fixed_amount == Decimal("1500.00")
    assert metadata["provider_reported_catalogue_price"] == "1200.00"
    assert metadata["price_classification"] == "provider_reported_catalogue_value_not_acquisition_cost"
    assert metadata["not_provider_acquisition_cost"] is True
    assert await session.scalar(select(func.count()).select_from(ProviderAcquisitionCost)) == 0
    assert await session.scalar(select(func.count()).select_from(ProviderCostSnapshot)) == 0
    assert await session.scalar(select(func.count()).select_from(CustomerSellingPrice)) == 1


@pytest.mark.asyncio
async def test_failed_data_refresh_preserves_previously_available_variant(session) -> None:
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
    variant = await session.scalar(select(ProviderProductVariant))

    assert failed.status == "failed"
    assert failed.deactivated_count == 0
    assert variant.is_available is True
    assert variant.sync_status == "succeeded"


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
    product = await session.scalar(select(CustomerProduct))
    variant = await session.scalar(select(ProviderProductVariant))
    metadata = json.loads(variant.provider_category_metadata)

    assert run.status == "succeeded_with_errors"
    assert product.currency is None
    assert metadata["price_validation"] == "currency_unverified"
    assert run.deactivated_count == 0


@pytest.mark.asyncio
async def test_complete_scoped_data_sync_only_marks_missing_network_variants_unavailable(session) -> None:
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
    variants = (await session.scalars(select(ProviderProductVariant))).all()
    old_mtn = next(variant for variant in variants if variant.provider_package_identifier.endswith("mtn-1gb"))
    new_mtn = next(variant for variant in variants if variant.provider_package_identifier.endswith("mtn-2gb"))
    airtel = next(variant for variant in variants if variant.provider_package_identifier.endswith("airtel-1gb"))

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
async def test_changed_provider_package_identity_reuses_existing_variant_mapping(session) -> None:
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
    original_variant = await session.scalar(select(ProviderProductVariant))
    original_product_id = original_variant.product_id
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
    mapped_product = await session.get(CustomerProduct, variants[0].product_id)

    assert first.status == "succeeded", first.error_summary
    assert second.status == "succeeded", second.error_summary
    assert second.added_count == 0
    assert second.updated_count == 1
    assert len(variants) == 1
    assert variants[0].provider_package_identifier.endswith("mtn-stable-package-id")
    assert variants[0].product_id != original_product_id
    assert mapped_product.name == "MTN 2GB"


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
    assert await session.scalar(select(func.count()).select_from(ProviderProductVariant)) == 2
    assert manager.calls == [
        {"operation": "fetch_supported_networks", "preferred_provider": "aidapay"},
        {"operation": "fetch_electricity_providers", "preferred_provider": "aidapay"},
    ]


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
    assert await session.scalar(select(func.count()).select_from(ProviderProductVariant)) == 3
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
    service = CatalogueSyncService(session, sogo_provider=FakeSogoProvider())

    run = await service.sync_provider_catalogue("sogo", family_code="gift_cards")
    variant = await session.scalar(select(ProviderProductVariant))
    metadata = json.loads(variant.provider_category_metadata)

    assert run.status == "succeeded", run.error_summary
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
    variants = (await session.scalars(select(ProviderProductVariant))).all()
    by_type = {
        json.loads(variant.provider_category_metadata)["card_type"]: json.loads(
            variant.provider_category_metadata
        )
        for variant in variants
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
