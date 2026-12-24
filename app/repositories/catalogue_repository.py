from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload

from app.models.catalogue import (
    CatalogSyncRun,
    CustomerQuote,
    CustomerProduct,
    CustomerSellingPrice,
    ProductFamily,
    ProviderProductCostObservation,
    ProviderProductDiscovery,
    ProviderProductVariant,
)
from app.models.provider import Provider
from app.utils.provider_identifiers import normalize_provider_identifier


class CatalogueRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_family_by_code(self, code: str) -> ProductFamily | None:
        result = await self.session.execute(select(ProductFamily).where(ProductFamily.code == code))
        return result.scalar_one_or_none()

    async def get_product_by_code(self, code: str) -> CustomerProduct | None:
        result = await self.session.execute(select(CustomerProduct).where(CustomerProduct.code == code))
        return result.scalar_one_or_none()

    async def get_product(self, product_id: UUID) -> CustomerProduct | None:
        return await self.session.get(CustomerProduct, product_id)

    async def get_family(self, family_id: UUID) -> ProductFamily | None:
        return await self.session.get(ProductFamily, family_id)

    async def list_families(
        self,
        *,
        page: int,
        page_size: int,
        is_active: bool | None = None,
    ) -> tuple[list[ProductFamily], int]:
        statement = select(ProductFamily)
        if is_active is not None:
            statement = statement.where(ProductFamily.is_active.is_(is_active))
        total_result = await self.session.execute(
            select(func.count()).select_from(statement.order_by(None).subquery())
        )
        result = await self.session.execute(
            statement.order_by(ProductFamily.sort_order, ProductFamily.name, ProductFamily.id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        return list(result.scalars().all()), int(total_result.scalar_one() or 0)

    async def count_products_for_family(self, family_id: UUID) -> int:
        result = await self.session.execute(
            select(func.count(CustomerProduct.id)).where(CustomerProduct.family_id == family_id)
        )
        return int(result.scalar_one() or 0)

    async def count_products_by_family(self, family_ids: list[UUID]) -> dict[UUID, int]:
        if not family_ids:
            return {}
        result = await self.session.execute(
            select(CustomerProduct.family_id, func.count(CustomerProduct.id))
            .where(CustomerProduct.family_id.in_(family_ids))
            .group_by(CustomerProduct.family_id)
        )
        return {family_id: int(count) for family_id, count in result.all()}

    async def list_public_families(
        self,
        *,
        page: int,
        page_size: int,
        search: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        statement = (
            select(
                ProductFamily.id,
                ProductFamily.code,
                ProductFamily.name,
                ProductFamily.description,
                func.count(CustomerProduct.id).label("product_count"),
            )
            .outerjoin(
                CustomerProduct,
                and_(
                    CustomerProduct.family_id == ProductFamily.id,
                    CustomerProduct.is_active.is_(True),
                ),
            )
            .where(ProductFamily.is_active.is_(True))
        )
        if search:
            search_term = f"%{search.strip().casefold()}%"
            statement = statement.where(
                or_(
                    func.lower(ProductFamily.code).like(search_term),
                    func.lower(ProductFamily.name).like(search_term),
                )
            )
        grouped = statement.group_by(ProductFamily.id)
        total_result = await self.session.execute(
            select(func.count()).select_from(grouped.order_by(None).subquery())
        )
        result = await self.session.execute(
            grouped.order_by(ProductFamily.sort_order, ProductFamily.name, ProductFamily.id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        rows = [
            {
                "id": row.id,
                "code": row.code,
                "name": row.name,
                "description": row.description,
                "product_count": int(row.product_count),
            }
            for row in result.all()
        ]
        return rows, int(total_result.scalar_one() or 0)

    async def list_public_products(
        self,
        *,
        page: int,
        page_size: int,
        family_code: str | None = None,
        search: str | None = None,
    ) -> tuple[list[CustomerProduct], int]:
        statement = (
            select(CustomerProduct)
            .join(ProductFamily, ProductFamily.id == CustomerProduct.family_id)
            .options(joinedload(CustomerProduct.family))
            .where(CustomerProduct.is_active.is_(True), ProductFamily.is_active.is_(True))
        )
        if family_code:
            statement = statement.where(ProductFamily.code == family_code.strip().casefold())
        if search:
            search_term = f"%{search.strip().casefold()}%"
            statement = statement.where(
                or_(
                    func.lower(CustomerProduct.code).like(search_term),
                    func.lower(CustomerProduct.name).like(search_term),
                )
            )
        total_result = await self.session.execute(
            select(func.count()).select_from(statement.order_by(None).subquery())
        )
        result = await self.session.execute(
            statement.order_by(CustomerProduct.sort_order, CustomerProduct.name, CustomerProduct.id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        return list(result.scalars().unique().all()), int(total_result.scalar_one() or 0)

    async def get_public_product(self, product_id: UUID) -> CustomerProduct | None:
        result = await self.session.execute(
            select(CustomerProduct)
            .join(ProductFamily, ProductFamily.id == CustomerProduct.family_id)
            .options(joinedload(CustomerProduct.family))
            .where(
                CustomerProduct.id == product_id,
                CustomerProduct.is_active.is_(True),
                ProductFamily.is_active.is_(True),
            )
        )
        return result.scalars().unique().one_or_none()

    async def get_public_availability(self, product_ids: list[UUID]) -> dict[UUID, dict[str, int]]:
        if not product_ids:
            return {}
        active_provider = and_(Provider.is_active.is_(True), func.lower(Provider.status) == "active")
        result = await self.session.execute(
            select(
                ProviderProductVariant.product_id,
                func.sum(case((active_provider, 1), else_=0)).label("active_provider_count"),
                func.sum(
                    case(
                        (
                            and_(
                                active_provider,
                                ProviderProductVariant.is_available.is_(True),
                                ProviderProductVariant.sync_status == "succeeded",
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ).label("available_count"),
            )
            .join(Provider, Provider.id == ProviderProductVariant.provider_id)
            .where(ProviderProductVariant.product_id.in_(product_ids))
            .group_by(ProviderProductVariant.product_id)
        )
        return {
            product_id: {
                "active_provider_count": int(active_count or 0),
                "available_count": int(available_count or 0),
            }
            for product_id, active_count, available_count in result.all()
        }

    async def get_quote_by_idempotency_key(
        self,
        *,
        customer_id: UUID,
        idempotency_key: str,
    ) -> CustomerQuote | None:
        result = await self.session.execute(
            select(CustomerQuote).where(
                CustomerQuote.customer_id == customer_id,
                CustomerQuote.idempotency_key == idempotency_key,
            )
        )
        return result.scalar_one_or_none()

    async def lock_customer_quote_scope(
        self,
        *,
        customer_id: UUID,
        idempotency_key: str,
    ) -> None:
        if self.session.get_bind().dialect.name != "postgresql":
            return
        scope = json.dumps([str(customer_id), idempotency_key], separators=(",", ":"))
        await self.session.execute(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtext("customer-quote-idempotency"),
                    func.hashtext(scope),
                )
            )
        )

    async def get_customer_quote(
        self,
        *,
        customer_id: UUID,
        reference: str,
    ) -> CustomerQuote | None:
        result = await self.session.execute(
            select(CustomerQuote).where(
                CustomerQuote.customer_id == customer_id,
                CustomerQuote.reference == reference,
            )
        )
        return result.scalar_one_or_none()

    async def get_customer_quote_for_update(
        self,
        *,
        customer_id: UUID,
        reference: str,
    ) -> CustomerQuote | None:
        result = await self.session.execute(
            select(CustomerQuote)
            .where(
                CustomerQuote.customer_id == customer_id,
                CustomerQuote.reference == reference,
            )
            .with_for_update()
        )
        return result.scalar_one_or_none()

    async def lock_customer_quote_purchase(self, *, reference: str) -> None:
        if self.session.get_bind().dialect.name != "postgresql":
            return
        await self.session.execute(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtext("customer-quote-purchase"),
                    func.hashtext(reference),
                )
            )
        )

    async def consume_customer_quote_atomic(
        self,
        *,
        customer_id: UUID,
        reference: str,
        transaction_reference: str,
        consumed_at: datetime,
    ) -> bool:
        statement = (
            update(CustomerQuote)
            .where(
                CustomerQuote.customer_id == customer_id,
                CustomerQuote.reference == reference,
                CustomerQuote.consumed_at.is_(None),
                CustomerQuote.purchase_transaction_reference.is_(None),
            )
            .values(
                consumed_at=consumed_at,
                purchase_transaction_reference=transaction_reference,
                updated_at=consumed_at,
            )
        )
        result = await self.session.execute(statement)
        await self.session.flush()
        return int(result.rowcount or 0) == 1

    async def add_quote(self, quote: CustomerQuote) -> CustomerQuote:
        self.session.add(quote)
        await self.session.flush()
        return quote

    async def list_products(
        self,
        *,
        page: int,
        page_size: int,
        family_id: UUID | None = None,
        is_active: bool | None = None,
        currency: str | None = None,
        search: str | None = None,
    ) -> tuple[list[CustomerProduct], int]:
        statement = select(CustomerProduct).options(joinedload(CustomerProduct.family))
        if family_id is not None:
            statement = statement.where(CustomerProduct.family_id == family_id)
        if is_active is not None:
            statement = statement.where(CustomerProduct.is_active.is_(is_active))
        if currency is not None:
            statement = statement.where(CustomerProduct.currency == currency.upper())
        if search:
            search_term = f"%{search.strip().casefold()}%"
            statement = statement.where(
                or_(
                    func.lower(CustomerProduct.code).like(search_term),
                    func.lower(CustomerProduct.name).like(search_term),
                )
            )
        total_result = await self.session.execute(
            select(func.count()).select_from(statement.order_by(None).subquery())
        )
        result = await self.session.execute(
            statement.order_by(CustomerProduct.sort_order, CustomerProduct.name, CustomerProduct.id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        return list(result.scalars().unique().all()), int(total_result.scalar_one() or 0)

    async def get_product_detail(self, product_id: UUID) -> CustomerProduct | None:
        result = await self.session.execute(
            select(CustomerProduct)
            .options(
                joinedload(CustomerProduct.family),
                selectinload(CustomerProduct.variants).joinedload(ProviderProductVariant.provider),
                selectinload(CustomerProduct.selling_prices),
            )
            .where(CustomerProduct.id == product_id)
        )
        return result.scalars().unique().one_or_none()

    async def get_variant_by_id(self, variant_id: UUID) -> ProviderProductVariant | None:
        result = await self.session.execute(
            select(ProviderProductVariant)
            .options(
                joinedload(ProviderProductVariant.product).joinedload(CustomerProduct.family),
                joinedload(ProviderProductVariant.provider),
            )
            .where(ProviderProductVariant.id == variant_id)
        )
        return result.scalars().unique().one_or_none()

    async def list_variants(
        self,
        *,
        page: int,
        page_size: int,
        family_id: UUID | None = None,
        product_id: UUID | None = None,
        provider_id: UUID | None = None,
        is_available: bool | None = None,
    ) -> tuple[list[ProviderProductVariant], int]:
        statement = (
            select(ProviderProductVariant)
            .join(CustomerProduct, CustomerProduct.id == ProviderProductVariant.product_id)
            .options(
                joinedload(ProviderProductVariant.product).joinedload(CustomerProduct.family),
                joinedload(ProviderProductVariant.provider),
            )
        )
        if family_id is not None:
            statement = statement.where(CustomerProduct.family_id == family_id)
        if product_id is not None:
            statement = statement.where(ProviderProductVariant.product_id == product_id)
        if provider_id is not None:
            statement = statement.where(ProviderProductVariant.provider_id == provider_id)
        if is_available is not None:
            statement = statement.where(ProviderProductVariant.is_available.is_(is_available))
        total_result = await self.session.execute(
            select(func.count()).select_from(statement.order_by(None).subquery())
        )
        result = await self.session.execute(
            statement.order_by(
                ProviderProductVariant.product_id,
                ProviderProductVariant.priority,
                ProviderProductVariant.provider_package_identifier,
                ProviderProductVariant.id,
            )
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        return list(result.scalars().unique().all()), int(total_result.scalar_one() or 0)

    async def list_prices(
        self,
        *,
        page: int,
        page_size: int,
        product_id: UUID | None = None,
        family_id: UUID | None = None,
        currency: str | None = None,
        effective_status: str | None = None,
    ) -> tuple[list[CustomerSellingPrice], int]:
        now = datetime.now(timezone.utc)
        statement = (
            select(CustomerSellingPrice)
            .join(CustomerProduct, CustomerProduct.id == CustomerSellingPrice.product_id)
            .options(joinedload(CustomerSellingPrice.product).joinedload(CustomerProduct.family))
        )
        if product_id is not None:
            statement = statement.where(CustomerSellingPrice.product_id == product_id)
        if family_id is not None:
            statement = statement.where(CustomerProduct.family_id == family_id)
        if currency is not None:
            statement = statement.where(CustomerSellingPrice.currency == currency.upper())
        if effective_status == "current":
            statement = statement.where(
                CustomerSellingPrice.is_active.is_(True),
                CustomerSellingPrice.effective_from <= now,
                or_(CustomerSellingPrice.effective_until.is_(None), CustomerSellingPrice.effective_until > now),
            )
        elif effective_status == "upcoming":
            statement = statement.where(
                CustomerSellingPrice.is_active.is_(True),
                CustomerSellingPrice.effective_from > now,
            )
        elif effective_status == "expired":
            statement = statement.where(
                CustomerSellingPrice.effective_until.is_not(None),
                CustomerSellingPrice.effective_until <= now,
            )
        elif effective_status == "inactive":
            statement = statement.where(CustomerSellingPrice.is_active.is_(False))
        total_result = await self.session.execute(
            select(func.count()).select_from(statement.order_by(None).subquery())
        )
        result = await self.session.execute(
            statement.order_by(
                CustomerSellingPrice.product_id,
                CustomerSellingPrice.currency,
                CustomerSellingPrice.effective_from.desc(),
                CustomerSellingPrice.revision.desc(),
            )
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        return list(result.scalars().unique().all()), int(total_result.scalar_one() or 0)

    async def get_price(self, price_id: UUID) -> CustomerSellingPrice | None:
        return await self.session.get(CustomerSellingPrice, price_id)

    async def get_price_detail(self, price_id: UUID) -> CustomerSellingPrice | None:
        result = await self.session.execute(
            select(CustomerSellingPrice)
            .options(joinedload(CustomerSellingPrice.product).joinedload(CustomerProduct.family))
            .where(CustomerSellingPrice.id == price_id)
        )
        return result.scalars().unique().one_or_none()

    async def get_effective_price(
        self,
        *,
        product_id: UUID,
        currency: str,
        at: datetime | None = None,
    ) -> CustomerSellingPrice | None:
        effective_at = at or datetime.now(timezone.utc)
        result = await self.session.execute(
            select(CustomerSellingPrice)
            .options(joinedload(CustomerSellingPrice.product).joinedload(CustomerProduct.family))
            .where(
                CustomerSellingPrice.product_id == product_id,
                CustomerSellingPrice.currency == currency.upper(),
                CustomerSellingPrice.is_active.is_(True),
                CustomerSellingPrice.effective_from <= effective_at,
                or_(
                    CustomerSellingPrice.effective_until.is_(None),
                    CustomerSellingPrice.effective_until > effective_at,
                ),
            )
            .order_by(CustomerSellingPrice.effective_from.desc(), CustomerSellingPrice.revision.desc())
            .limit(1)
        )
        return result.scalars().first()

    async def list_sync_runs(
        self,
        *,
        page: int,
        page_size: int,
        provider_id: UUID | None = None,
        family_id: UUID | None = None,
        run_status: str | None = None,
    ) -> tuple[list[CatalogSyncRun], int]:
        statement = select(CatalogSyncRun).options(
            joinedload(CatalogSyncRun.provider),
            joinedload(CatalogSyncRun.product_family),
        )
        if provider_id is not None:
            statement = statement.where(CatalogSyncRun.provider_id == provider_id)
        if family_id is not None:
            statement = statement.where(CatalogSyncRun.product_family_id == family_id)
        if run_status is not None:
            statement = statement.where(CatalogSyncRun.status == run_status)
        total_result = await self.session.execute(
            select(func.count()).select_from(statement.order_by(None).subquery())
        )
        result = await self.session.execute(
            statement.order_by(CatalogSyncRun.started_at.desc(), CatalogSyncRun.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        return list(result.scalars().unique().all()), int(total_result.scalar_one() or 0)

    async def get_sync_run(self, run_id: UUID) -> CatalogSyncRun | None:
        result = await self.session.execute(
            select(CatalogSyncRun)
            .options(
                joinedload(CatalogSyncRun.provider),
                joinedload(CatalogSyncRun.product_family),
                joinedload(CatalogSyncRun.initiator),
            )
            .where(CatalogSyncRun.id == run_id)
        )
        return result.scalars().unique().one_or_none()

    async def lock_catalogue_sync_scope(self, *, provider_id: UUID, family_id: UUID) -> None:
        if self.session.get_bind().dialect.name != "postgresql":
            return
        scope = json.dumps([str(provider_id), str(family_id)], separators=(",", ":"))
        await self.session.execute(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtext("catalogue-sync"),
                    func.hashtext(scope),
                )
            )
        )

    async def get_running_sync(self, *, provider_id: UUID, family_id: UUID) -> CatalogSyncRun | None:
        result = await self.session.execute(
            select(CatalogSyncRun)
            .where(
                CatalogSyncRun.provider_id == provider_id,
                CatalogSyncRun.product_family_id == family_id,
                CatalogSyncRun.status == "running",
            )
            .order_by(CatalogSyncRun.started_at.desc())
            .limit(1)
        )
        return result.scalars().first()

    async def get_variant(
        self,
        *,
        provider_id: UUID,
        provider_package_identifier: str,
    ) -> ProviderProductVariant | None:
        result = await self.session.execute(
            select(ProviderProductVariant).where(
                ProviderProductVariant.provider_id == provider_id,
                ProviderProductVariant.provider_package_identifier == provider_package_identifier,
            )
        )
        variants = result.scalars().all()
        if len(variants) > 1:
            raise ValueError(
                "Provider package identifier is mapped to multiple catalogue variants."
            )
        return variants[0] if variants else None

    async def get_discovery(
        self,
        discovery_id: UUID,
    ) -> ProviderProductDiscovery | None:
        result = await self.session.execute(
            select(ProviderProductDiscovery)
            .options(
                joinedload(ProviderProductDiscovery.provider),
                joinedload(ProviderProductDiscovery.product_family),
                joinedload(ProviderProductDiscovery.mapped_product),
            )
            .where(ProviderProductDiscovery.id == discovery_id)
        )
        return result.scalars().unique().one_or_none()

    async def get_discovery_for_update(
        self,
        discovery_id: UUID,
    ) -> ProviderProductDiscovery | None:
        result = await self.session.execute(
            select(ProviderProductDiscovery)
            .options(
                selectinload(ProviderProductDiscovery.provider),
                selectinload(ProviderProductDiscovery.product_family),
                selectinload(ProviderProductDiscovery.mapped_product),
            )
            .where(ProviderProductDiscovery.id == discovery_id)
            .with_for_update()
        )
        return result.scalars().unique().one_or_none()

    async def get_discovery_by_identity(
        self,
        *,
        provider_id: UUID,
        family_id: UUID,
        provider_package_identifier: str,
    ) -> ProviderProductDiscovery | None:
        result = await self.session.execute(
            select(ProviderProductDiscovery).where(
                ProviderProductDiscovery.provider_id == provider_id,
                ProviderProductDiscovery.product_family_id == family_id,
                ProviderProductDiscovery.provider_package_identifier == provider_package_identifier,
            )
        )
        return result.scalar_one_or_none()

    async def list_discoveries_for_provider_family(
        self,
        *,
        provider_id: UUID,
        family_id: UUID,
    ) -> list[ProviderProductDiscovery]:
        result = await self.session.execute(
            select(ProviderProductDiscovery).where(
                ProviderProductDiscovery.provider_id == provider_id,
                ProviderProductDiscovery.product_family_id == family_id,
            )
        )
        return list(result.scalars().all())

    async def list_discoveries(
        self,
        *,
        page: int,
        page_size: int,
        status: str | None = None,
        provider_id: UUID | None = None,
        family_id: UUID | None = None,
    ) -> tuple[list[ProviderProductDiscovery], int]:
        statement = select(ProviderProductDiscovery).options(
            joinedload(ProviderProductDiscovery.provider),
            joinedload(ProviderProductDiscovery.product_family),
            joinedload(ProviderProductDiscovery.mapped_product),
        )
        if status is not None:
            statement = statement.where(ProviderProductDiscovery.status == status)
        if provider_id is not None:
            statement = statement.where(ProviderProductDiscovery.provider_id == provider_id)
        if family_id is not None:
            statement = statement.where(ProviderProductDiscovery.product_family_id == family_id)
        total_result = await self.session.execute(
            select(func.count()).select_from(statement.order_by(None).subquery())
        )
        result = await self.session.execute(
            statement.order_by(
                ProviderProductDiscovery.last_seen_at.desc(),
                ProviderProductDiscovery.id,
            )
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        return list(result.scalars().unique().all()), int(total_result.scalar_one() or 0)

    async def list_product_cost_observations(
        self,
        *,
        product_id: UUID,
        at: datetime | None = None,
    ) -> list[ProviderProductCostObservation]:
        effective_at = at or datetime.now(timezone.utc)
        result = await self.session.execute(
            select(ProviderProductCostObservation)
            .where(
                ProviderProductCostObservation.customer_product_id == product_id,
                ProviderProductCostObservation.effective_from <= effective_at,
                or_(
                    ProviderProductCostObservation.effective_until.is_(None),
                    ProviderProductCostObservation.effective_until > effective_at,
                ),
                or_(
                    ProviderProductCostObservation.expires_at.is_(None),
                    ProviderProductCostObservation.expires_at > effective_at,
                ),
            )
            .order_by(
                ProviderProductCostObservation.provider_id,
                ProviderProductCostObservation.observed_at.desc(),
                ProviderProductCostObservation.created_at.desc(),
            )
        )
        return list(result.scalars().all())

    async def list_product_cost_history(
        self,
        *,
        product_id: UUID,
        page: int,
        page_size: int,
    ) -> tuple[list[ProviderProductCostObservation], int]:
        statement = select(ProviderProductCostObservation).where(
            ProviderProductCostObservation.customer_product_id == product_id
        )
        total_result = await self.session.execute(
            select(func.count()).select_from(statement.order_by(None).subquery())
        )
        result = await self.session.execute(
            statement.order_by(
                ProviderProductCostObservation.observed_at.desc(),
                ProviderProductCostObservation.id,
            )
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        return list(result.scalars().all()), int(total_result.scalar_one() or 0)

    async def lock_provider_package_scope(
        self,
        *,
        provider_id: UUID,
        provider_package_identifier: str,
    ) -> None:
        if self.session.get_bind().dialect.name != "postgresql":
            return
        scope = json.dumps(
            [str(provider_id), provider_package_identifier],
            separators=(",", ":"),
        )
        await self.session.execute(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtext("provider-product-variant"),
                    func.hashtext(scope),
                )
            )
        )

    async def get_provider_by_code_or_name(self, identifiers: set[str]) -> Provider | None:
        normalized = {
            normalize_provider_identifier(value)
            for value in identifiers
            if value.strip()
        }
        if not normalized:
            return None
        result = await self.session.execute(select(Provider.id, Provider.code, Provider.name))
        matches = [
            provider_id
            for provider_id, code, name in result.all()
            if normalize_provider_identifier(code) in normalized
            or normalize_provider_identifier(name) in normalized
        ]
        if len(matches) > 1:
            raise ValueError("Provider identifier resolves to more than one database provider.")
        return await self.session.get(Provider, matches[0]) if matches else None

    async def list_variants_for_provider_family(
        self,
        *,
        provider_id: UUID,
        family_id: UUID,
    ) -> list[ProviderProductVariant]:
        result = await self.session.execute(
            select(ProviderProductVariant)
            .join(CustomerProduct, CustomerProduct.id == ProviderProductVariant.product_id)
            .where(
                ProviderProductVariant.provider_id == provider_id,
                CustomerProduct.family_id == family_id,
            )
        )
        return list(result.scalars().all())

    async def lock_selling_price_scope(self, *, product_id: UUID, currency: str) -> None:
        if self.session.get_bind().dialect.name != "postgresql":
            return
        scope = json.dumps([str(product_id), currency.upper()], separators=(",", ":"))
        await self.session.execute(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtext("customer-selling-price"),
                    func.hashtext(scope),
                )
            )
        )

    async def get_overlapping_price(
        self,
        *,
        product_id: UUID,
        currency: str,
        effective_from: datetime,
        effective_until: datetime | None,
        exclude_id: UUID | None = None,
    ) -> CustomerSellingPrice | None:
        filters: list[Any] = [
            CustomerSellingPrice.product_id == product_id,
            CustomerSellingPrice.currency == currency,
            CustomerSellingPrice.is_active.is_(True),
            or_(
                CustomerSellingPrice.effective_until.is_(None),
                CustomerSellingPrice.effective_until > effective_from,
            ),
        ]
        if effective_until is not None:
            filters.append(CustomerSellingPrice.effective_from < effective_until)
        if exclude_id is not None:
            filters.append(CustomerSellingPrice.id != exclude_id)
        result = await self.session.execute(
            select(CustomerSellingPrice).where(*filters).with_for_update()
        )
        return result.scalars().first()

    async def get_max_revision(self, *, product_id: UUID, currency: str) -> int:
        result = await self.session.execute(
            select(func.coalesce(func.max(CustomerSellingPrice.revision), 0)).where(
                CustomerSellingPrice.product_id == product_id,
                CustomerSellingPrice.currency == currency,
            )
        )
        return int(result.scalar_one() or 0)

    async def get_active_price(self, *, product_id: UUID, currency: str) -> CustomerSellingPrice | None:
        result = await self.session.execute(
            select(CustomerSellingPrice)
            .where(
                CustomerSellingPrice.product_id == product_id,
                CustomerSellingPrice.currency == currency,
                CustomerSellingPrice.is_active.is_(True),
            )
            .order_by(CustomerSellingPrice.effective_from.desc())
        )
        return result.scalars().first()

    async def add(self, record: Any) -> Any:
        self.session.add(record)
        await self.session.flush()
        await self.session.refresh(record)
        return record

    async def save(self, record: Any) -> Any:
        await self.session.flush()
        await self.session.refresh(record)
        return record
