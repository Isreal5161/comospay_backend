from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.database.base import Base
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


@pytest_asyncio.fixture
async def session():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    async with factory() as current:
        yield current
    await engine.dispose()


async def create_scope(session):
    admin = Admin(email="catalogue-admin@example.test", username="catalogue-admin", role="admin", is_active=True)
    provider = Provider(code="testprovider", name="Test Provider", category="data", is_active=True)
    family = ProductFamily(code="data", name="Data", is_active=True)
    session.add_all([admin, provider, family])
    await session.flush()
    product = CustomerProduct(
        family_id=family.id,
        code="mtndata-1gb",
        name="MTN 1GB",
        currency="NGN",
        service_mode="fixed_package",
        is_active=True,
        network_identifier="MTN",
        denomination=Decimal("1024"),
        validity_days=30,
        validity_unit="days",
    )
    session.add(product)
    await session.flush()
    await session.commit()
    return admin, provider, family, product


@pytest.mark.asyncio
async def test_model_registry_contains_catalogue_models(session) -> None:
    assert {"product_families", "customer_products", "provider_product_variants", "customer_selling_prices", "catalog_sync_runs"} <= set(
        Base.metadata.tables
    )


@pytest.mark.asyncio
async def test_product_family_code_is_unique(session) -> None:
    session.add(ProductFamily(code="data", name="Data"))
    await session.flush()
    session.add(ProductFamily(code="data", name="Duplicate Data"))
    with pytest.raises(IntegrityError):
        await session.flush()


@pytest.mark.asyncio
async def test_customer_product_code_is_unique(session) -> None:
    _, _, family, product = await create_scope(session)
    duplicate = CustomerProduct(
        family_id=family.id,
        code=product.code,
        name="Duplicate MTN 1GB",
        currency="NGN",
        service_mode="fixed_package",
    )
    session.add(duplicate)
    with pytest.raises(IntegrityError):
        await session.flush()


@pytest.mark.asyncio
async def test_database_currency_checks_reject_invalid_values(session) -> None:
    _, _, family, _ = await create_scope(session)
    session.add(
        CustomerProduct(
            family_id=family.id,
            code="invalid-currency",
            name="Invalid Currency",
            currency="ngn",
            service_mode="amount_based",
        )
    )
    with pytest.raises(IntegrityError):
        await session.flush()


@pytest.mark.asyncio
async def test_customer_product_and_variant_provider_relationships(session) -> None:
    _, provider, _, product = await create_scope(session)
    variant = ProviderProductVariant(
        product_id=product.id,
        provider_id=provider.id,
        provider_package_identifier="REL-1",
    )
    session.add(variant)
    await session.flush()
    assert variant.provider is provider
    assert variant.product is product
    await session.refresh(provider, attribute_names=["catalogue_variants"])
    await session.refresh(product, attribute_names=["variants"])
    assert variant in provider.catalogue_variants
    assert variant in product.variants


@pytest.mark.asyncio
async def test_product_variant_mapping_is_unique(session) -> None:
    _, provider, _, product = await create_scope(session)
    variant = ProviderProductVariant(
        product_id=product.id,
        provider_id=provider.id,
        provider_package_identifier="MTN-1GB",
        provider_package_name="MTN 1GB",
    )
    session.add(variant)
    await session.flush()
    session.add(
        ProviderProductVariant(
            product_id=product.id,
            provider_id=provider.id,
            provider_package_identifier="MTN-1GB",
        )
    )
    with pytest.raises(IntegrityError):
        await session.flush()


@pytest.mark.asyncio
async def test_fixed_selling_price_accepts_positive_decimal(session) -> None:
    admin, _, _, product = await create_scope(session)
    now = datetime.now(timezone.utc)
    service = CustomerSellingPriceService(session, CatalogueRepository(session))
    price = await service.create_price(
        admin_id=admin.id,
        product_id=product.id,
        currency="NGN",
        pricing_method="fixed_amount",
        fixed_amount=Decimal("650.00"),
        effective_from=now,
        evidence_note="Approved catalogue price",
    )
    assert price.fixed_amount == Decimal("650.00")
    assert price.revision == 1
    assert price.is_active is True


@pytest.mark.asyncio
async def test_negative_or_invalid_fixed_selling_price_is_rejected(session) -> None:
    admin, _, _, product = await create_scope(session)
    admin_id = admin.id
    product_id = product.id
    service = CustomerSellingPriceService(session, CatalogueRepository(session))
    with pytest.raises(ValueError):
        await service.create_price(
            admin_id=admin_id,
            product_id=product_id,
            currency="NGN",
            pricing_method="fixed_amount",
            fixed_amount=Decimal("-1.00"),
            effective_from=datetime.now(timezone.utc),
        )


@pytest.mark.asyncio
async def test_invalid_currency_and_percentage_are_rejected(session) -> None:
    admin, _, _, product = await create_scope(session)
    admin_id = admin.id
    product_id = product.id
    service = CustomerSellingPriceService(session, CatalogueRepository(session))
    with pytest.raises(ValueError):
        await service.create_price(
            admin_id=admin_id,
            product_id=product_id,
            currency="NG",
            pricing_method="fixed_fee",
            fixed_fee=Decimal("10.00"),
            effective_from=datetime.now(timezone.utc),
        )
    with pytest.raises(ValueError):
        await service.create_price(
            admin_id=admin_id,
            product_id=product_id,
            currency="NGN",
            pricing_method="percentage_markup",
            percentage=Decimal("101"),
            effective_from=datetime.now(timezone.utc),
        )


@pytest.mark.asyncio
async def test_historical_price_is_preserved_on_new_version(session) -> None:
    admin, _, _, product = await create_scope(session)
    admin_id = admin.id
    product_id = product.id
    service = CustomerSellingPriceService(session, CatalogueRepository(session))
    first_from = datetime.now(timezone.utc) - timedelta(days=2)
    first = await service.create_price(
        admin_id=admin_id,
        product_id=product_id,
        currency="NGN",
        pricing_method="fixed_amount",
        fixed_amount=Decimal("600.00"),
        effective_from=first_from,
    )
    second_from = datetime.now(timezone.utc) - timedelta(days=1)
    second = await service.create_price(
        admin_id=admin_id,
        product_id=product_id,
        currency="NGN",
        pricing_method="fixed_amount",
        fixed_amount=Decimal("650.00"),
        effective_from=second_from,
    )
    await session.refresh(first)
    assert first.is_active is False
    effective_until = first.effective_until
    if effective_until is not None and effective_until.tzinfo is None:
        effective_until = effective_until.replace(tzinfo=timezone.utc)
    assert effective_until == second_from
    assert second.revision == 2
    assert second.fixed_amount == Decimal("650.00")


@pytest.mark.asyncio
async def test_overlapping_future_price_is_rejected(session) -> None:
    admin, _, _, product = await create_scope(session)
    service = CustomerSellingPriceService(session, CatalogueRepository(session))
    now = datetime.now(timezone.utc)
    await service.create_price(
        admin_id=admin.id,
        product_id=product.id,
        currency="NGN",
        pricing_method="fixed_amount",
        fixed_amount=Decimal("600.00"),
        effective_from=now,
        effective_until=now + timedelta(days=30),
    )
    with pytest.raises(ValueError):
        await service.create_price(
            admin_id=admin.id,
            product_id=product.id,
            currency="NGN",
            pricing_method="fixed_amount",
            fixed_amount=Decimal("650.00"),
            effective_from=now + timedelta(days=10),
            effective_until=now + timedelta(days=20),
        )


@pytest.mark.asyncio
async def test_adjacent_and_future_price_periods_are_accepted(session) -> None:
    admin, _, _, product = await create_scope(session)
    service = CustomerSellingPriceService(session, CatalogueRepository(session))
    now = datetime.now(timezone.utc)
    first = await service.create_price(
        admin_id=admin.id,
        product_id=product.id,
        currency="NGN",
        pricing_method="fixed_amount",
        fixed_amount=Decimal("600.00"),
        effective_from=now,
        effective_until=now + timedelta(days=30),
    )
    boundary = now + timedelta(days=30)
    future = await service.create_price(
        admin_id=admin.id,
        product_id=product.id,
        currency="NGN",
        pricing_method="fixed_amount",
        fixed_amount=Decimal("650.00"),
        effective_from=boundary,
        effective_until=boundary + timedelta(days=30),
    )
    assert first.revision == 1
    assert future.revision == 2
    effective_until = first.effective_until
    if effective_until is not None and effective_until.tzinfo is None:
        effective_until = effective_until.replace(tzinfo=timezone.utc)
    assert effective_until == boundary


@pytest.mark.asyncio
async def test_revision_increases_after_deactivation(session) -> None:
    admin, _, _, product = await create_scope(session)
    service = CustomerSellingPriceService(session, CatalogueRepository(session))
    now = datetime.now(timezone.utc)
    first = await service.create_price(
        admin_id=admin.id,
        product_id=product.id,
        currency="NGN",
        pricing_method="fixed_amount",
        fixed_amount=Decimal("600.00"),
        effective_from=now - timedelta(days=1),
    )
    await service.deactivate_price(price_id=first.id, admin_id=admin.id)
    second = await service.create_price(
        admin_id=admin.id,
        product_id=product.id,
        currency="NGN",
        pricing_method="fixed_amount",
        fixed_amount=Decimal("650.00"),
        effective_from=now,
    )
    assert first.revision == 1
    assert second.revision == 2


@pytest.mark.asyncio
async def test_naive_and_aware_deactivation_datetimes_are_normalized(session) -> None:
    admin, _, _, product = await create_scope(session)
    service = CustomerSellingPriceService(session, CatalogueRepository(session))
    aware_from = datetime.now(timezone.utc) - timedelta(hours=1)
    price = await service.create_price(
        admin_id=admin.id,
        product_id=product.id,
        currency="NGN",
        pricing_method="fixed_amount",
        fixed_amount=Decimal("600.00"),
        effective_from=aware_from,
    )
    effective_from = price.effective_from
    if effective_from.tzinfo is None:
        effective_from = effective_from.replace(tzinfo=timezone.utc)
    assert effective_from == aware_from
    deactivated = await service.deactivate_price(price_id=price.id, admin_id=admin.id)
    assert deactivated.is_active is False


@pytest.mark.asyncio
async def test_catalog_sync_run_status_and_relationship(session) -> None:
    admin, provider, family, _ = await create_scope(session)
    run = CatalogSyncRun(
        provider_id=provider.id,
        product_family_id=family.id,
        trigger_source="manual",
        status="running",
        initiated_by=admin.id,
    )
    session.add(run)
    await session.flush()
    run.status = "failed"
    run.error_summary = "Sanitized provider synchronization failure."
    await session.flush()
    stored = await session.scalar(select(CatalogSyncRun).where(CatalogSyncRun.id == run.id))
    assert stored is not None
    assert stored.status == "failed"
    assert stored.provider is provider
    assert stored.initiator is admin
