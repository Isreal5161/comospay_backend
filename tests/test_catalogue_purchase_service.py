from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.database.base import Base
from app.models import (
    Admin,
    CustomerProduct,
    CustomerQuote,
    CustomerSellingPrice,
    ProductFamily,
    Provider,
    ProviderProductVariant,
    User,
)
from app.repositories.catalogue_repository import CatalogueRepository
from app.services.catalogue_purchase_service import (
    CataloguePurchaseError,
    CataloguePurchaseService,
)


@pytest_asyncio.fixture
async def purchase_db():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    yield factory
    await engine.dispose()


async def _seed_quote(
    factory,
    *,
    family_code: str = "airtime",
    service_mode: str = "amount_based",
    include_variant: bool = True,
    available: bool = True,
    expires_in: timedelta = timedelta(minutes=30),
) -> tuple:
    async with factory() as session:
        now = datetime.now(timezone.utc)
        quote_created_at = now - timedelta(hours=2) if expires_in <= timedelta(0) else now
        quote_expires_at = (
            now - timedelta(hours=1)
            if expires_in <= timedelta(0)
            else now + expires_in
        )
        customer = User(email=f"buyer-{uuid4().hex}@example.test", status="active", is_active=True)
        admin = Admin(
            email=f"admin-{uuid4().hex}@example.test",
            username=f"admin-{uuid4().hex}",
            role="admin",
            status="active",
            is_active=True,
        )
        family = ProductFamily(code=family_code, name=family_code.title(), is_active=True)
        provider = Provider(
            code=f"provider-{uuid4().hex[:12]}",
            name=f"Provider {uuid4().hex[:12]}",
            category=family_code,
            status="active",
            is_active=True,
        )
        product = CustomerProduct(
            family=family,
            code=f"product-{uuid4().hex[:12]}",
            name="Configured product",
            service_mode=service_mode,
            is_active=True,
        )
        session.add_all([customer, admin, provider, family, product])
        await session.flush()
        price = CustomerSellingPrice(
            product_id=product.id,
            currency="NGN",
            pricing_method="fixed_amount",
            fixed_amount=Decimal("650.00"),
            effective_from=now - timedelta(minutes=5),
            is_active=True,
            revision=1,
            created_by=admin.id,
            updated_by=admin.id,
        )
        session.add(price)
        await session.flush()
        service_identifier = f"service-{uuid4().hex[:8]}"
        provider_package_identifier = f"product-{uuid4().hex[:8]}"
        if family_code in {"data", "tv"}:
            provider_package_identifier = f"{service_identifier}:{provider_package_identifier}"
        variant = None
        if include_variant:
            variant = ProviderProductVariant(
                product_id=product.id,
                provider_id=provider.id,
                provider_package_identifier=provider_package_identifier,
                provider_service_identifier=service_identifier,
                provider_network_identifier="provider-network",
                priority=0,
                is_available=available,
                sync_status="succeeded",
            )
            session.add(variant)
        quote = CustomerQuote(
            reference=f"QTE_{uuid4().hex}",
            customer_id=customer.id,
            product_id=product.id,
            selling_price_id=price.id,
            product_code=product.code,
            product_name=product.name,
            family_code=family.code,
            family_name=family.name,
            currency="NGN",
            amount=Decimal("650.00"),
            price_revision=1,
            status="active",
            idempotency_key=uuid4().hex,
            request_fingerprint=uuid4().hex,
            created_at=quote_created_at,
            expires_at=quote_expires_at,
            updated_at=now,
        )
        session.add(quote)
        await session.commit()
        return customer.id, product.id, price.id, provider.id, variant.id if variant else None, quote.reference


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("family_code", "transaction_type", "service_mode"),
    (
        ("airtime", "airtime_purchase", "amount_based"),
        ("data", "data_purchase", "fixed_package"),
        ("electricity", "electricity_purchase", "amount_based"),
        ("tv", "tv_purchase", "fixed_package"),
    ),
)
async def test_consumes_owned_quote_and_resolves_authoritative_provider_mapping(
    purchase_db,
    family_code,
    transaction_type,
    service_mode,
):
    customer_id, product_id, _, provider_id, variant_id, reference = await _seed_quote(
        purchase_db,
        family_code=family_code,
        service_mode=service_mode,
    )
    transaction_reference = f"TXN_{uuid4().hex}"

    async with purchase_db() as session:
        selection = await CataloguePurchaseService(
            CatalogueRepository(session)
        ).consume_quote(
            customer_id=customer_id,
            quote_reference=reference,
            transaction_reference=transaction_reference,
            transaction_type=transaction_type,
        )
        assert selection.product.id == product_id
        assert selection.provider.id == provider_id
        assert selection.variant.id == variant_id
        assert selection.amount == Decimal("650.00")
        assert selection.currency == "NGN"
        assert selection.provider_package_code
        await session.commit()

    async with purchase_db() as session:
        quote = (
            await session.execute(
                select(CustomerQuote).where(CustomerQuote.reference == reference)
            )
        ).scalar_one()
        assert quote.purchase_transaction_reference == transaction_reference
        assert quote.consumed_at is not None
        with pytest.raises(CataloguePurchaseError, match="already been used"):
            await CataloguePurchaseService(
                CatalogueRepository(session)
            ).consume_quote(
                customer_id=customer_id,
                quote_reference=reference,
                transaction_reference=f"TXN_{uuid4().hex}",
                transaction_type=transaction_type,
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "message"),
    (
        ("wrong_owner", "not found for this customer"),
        ("expired", "expired"),
        ("stale_price", "price is stale"),
        ("disabled_product", "disabled or unavailable"),
        ("missing_mapping", "no available provider mapping"),
        ("wrong_service", "does not match this purchase service"),
    ),
)
async def test_invalid_quote_selection_fails_without_consuming_quote(
    purchase_db,
    case,
    message,
):
    customer_id, product_id, price_id, _, _, reference = await _seed_quote(
        purchase_db,
        expires_in=timedelta(minutes=-1) if case == "expired" else timedelta(minutes=30),
        include_variant=case != "missing_mapping",
        available=case != "missing_mapping",
    )
    async with purchase_db() as session:
        if case == "stale_price":
            price = await session.get(CustomerSellingPrice, price_id)
            price.revision = 2
        elif case == "disabled_product":
            product = await session.get(CustomerProduct, product_id)
            product.is_active = False
        await session.commit()

    supplied_customer = uuid4() if case == "wrong_owner" else customer_id
    transaction_type = "data_purchase" if case == "wrong_service" else "airtime_purchase"
    async with purchase_db() as session:
        with pytest.raises(CataloguePurchaseError, match=message):
            await CataloguePurchaseService(
                CatalogueRepository(session)
            ).consume_quote(
                customer_id=supplied_customer,
                quote_reference=reference,
                transaction_reference=f"TXN_{uuid4().hex}",
                transaction_type=transaction_type,
            )

    async with purchase_db() as session:
        quote = (
            await session.execute(
                select(CustomerQuote).where(CustomerQuote.reference == reference)
            )
        ).scalar_one()
        assert quote.consumed_at is None
        assert quote.purchase_transaction_reference is None


@pytest.mark.asyncio
async def test_concurrent_consumption_allows_exactly_one_transaction(purchase_db):
    customer_id, _, _, _, _, reference = await _seed_quote(purchase_db)

    async def consume(transaction_reference: str):
        async with purchase_db() as session:
            try:
                selection = await CataloguePurchaseService(
                    CatalogueRepository(session)
                ).consume_quote(
                    customer_id=customer_id,
                    quote_reference=reference,
                    transaction_reference=transaction_reference,
                    transaction_type="airtime_purchase",
                )
                await session.commit()
                return selection
            except CataloguePurchaseError:
                await session.rollback()
                raise

    results = await asyncio.gather(
        consume(f"TXN_{uuid4().hex}"),
        consume(f"TXN_{uuid4().hex}"),
        return_exceptions=True,
    )

    successes = [result for result in results if not isinstance(result, Exception)]
    failures = [result for result in results if isinstance(result, Exception)]
    assert len(successes) == 1
    assert len(failures) == 1

    async with purchase_db() as session:
        quote = (
            await session.execute(
                select(CustomerQuote).where(CustomerQuote.reference == reference)
            )
        ).scalar_one()
        assert quote.consumed_at is not None
        assert quote.purchase_transaction_reference is not None
