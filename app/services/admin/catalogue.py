from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit_log import AuditLog
from app.models.catalogue import (
    CatalogSyncRun,
    CustomerProduct,
    CustomerSellingPrice,
    ProductFamily,
    ProviderProductVariant,
)
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.catalogue_repository import CatalogueRepository
from app.schemas.catalogue_admin_schema import (
    CatalogueSyncRequest,
    ProductCreate,
    ProductFamilyCreate,
    ProductFamilyUpdate,
    ProductUpdate,
    SellingPriceCreate,
    SellingPriceRevision,
)
from app.services.catalogue_service import CustomerSellingPriceService
from app.services.catalogue_sync_service import CatalogueSyncService


_METADATA_SECRET_MARKERS = (
    "secret",
    "token",
    "password",
    "credential",
    "apikey",
    "authorization",
    "authheader",
)


class CatalogueAdministrationService:
    """Admin catalogue operations composed over the existing catalogue services."""

    def __init__(
        self,
        session: AsyncSession,
        repository: CatalogueRepository,
        audit_repository: AuditLogRepository,
        selling_price_service: CustomerSellingPriceService,
        sync_service: CatalogueSyncService,
    ) -> None:
        self.session = session
        self.repository = repository
        self.audit_repository = audit_repository
        self.selling_price_service = selling_price_service
        self.sync_service = sync_service

    async def list_families(
        self,
        *,
        page: int,
        page_size: int,
        is_active: bool | None,
    ) -> dict[str, Any]:
        families, total = await self.repository.list_families(
            page=page,
            page_size=page_size,
            is_active=is_active,
        )
        product_counts = await self.repository.count_products_by_family([item.id for item in families])
        return self._page(
            [
                await self._family_data(item, product_count=product_counts.get(item.id, 0))
                for item in families
            ],
            page,
            page_size,
            total,
        )

    async def get_family(self, family_id: UUID) -> dict[str, Any]:
        family = await self.repository.get_family(family_id)
        if family is None:
            raise ValueError("Product family was not found.")
        return await self._family_data(family)

    async def create_family(
        self,
        *,
        admin_id: UUID,
        payload: ProductFamilyCreate,
        request_id: str | None,
    ) -> dict[str, Any]:
        async with self.session.begin():
            code = payload.code.strip().lower()
            if await self.repository.get_family_by_code(code) is not None:
                raise ValueError("A product family with this code already exists.")
            family = ProductFamily(
                code=code,
                name=payload.name.strip(),
                description=payload.description.strip() if payload.description else None,
                sort_order=payload.sort_order,
                is_active=True,
            )
            await self.repository.add(family)
            await self._audit(
                admin_id=admin_id,
                request_id=request_id,
                action="admin.catalogue.family.created",
                resource_type="product_family",
                resource_id=family.id,
                description="Product family created.",
                new_value=self._family_audit_data(family),
            )
        return await self._family_data(family)

    async def update_family(
        self,
        family_id: UUID,
        *,
        admin_id: UUID,
        payload: ProductFamilyUpdate,
        request_id: str | None,
    ) -> dict[str, Any]:
        changes = payload.model_dump(exclude_unset=True)
        if not changes:
            raise ValueError("At least one product-family field must be provided.")
        async with self.session.begin():
            family = await self.repository.get_family(family_id)
            if family is None:
                raise ValueError("Product family was not found.")
            previous = self._family_audit_data(family)
            for field, value in changes.items():
                if field == "name":
                    value = value.strip()
                elif field == "description":
                    value = value.strip() if value else None
                setattr(family, field, value)
            await self.repository.save(family)
            await self._audit(
                admin_id=admin_id,
                request_id=request_id,
                action="admin.catalogue.family.updated",
                resource_type="product_family",
                resource_id=family.id,
                description="Product family updated.",
                old_value=previous,
                new_value=self._family_audit_data(family),
            )
        return await self._family_data(family)

    async def list_products(
        self,
        *,
        page: int,
        page_size: int,
        family_id: UUID | None,
        is_active: bool | None,
        currency: str | None,
        search: str | None,
    ) -> dict[str, Any]:
        products, total = await self.repository.list_products(
            page=page,
            page_size=page_size,
            family_id=family_id,
            is_active=is_active,
            currency=currency,
            search=search,
        )
        return self._page([self._product_data(item) for item in products], page, page_size, total)

    async def get_product(self, product_id: UUID) -> dict[str, Any]:
        product = await self.repository.get_product_detail(product_id)
        if product is None:
            raise ValueError("Customer product was not found.")
        return self._product_data(product)

    async def create_product(
        self,
        *,
        admin_id: UUID,
        payload: ProductCreate,
        request_id: str | None,
    ) -> dict[str, Any]:
        values = payload.model_dump()
        async with self.session.begin():
            family = await self.repository.get_family(values["family_id"])
            if family is None:
                raise ValueError("Product family was not found.")
            if not family.is_active:
                raise ValueError("Products cannot be created in an inactive family.")
            code = values["code"].strip()
            if await self.repository.get_product_by_code(code) is not None:
                raise ValueError("A customer product with this code already exists.")
            values["code"] = code
            values["name"] = values["name"].strip()
            values["description"] = values["description"].strip() if values["description"] else None
            values["network_identifier"] = self._optional_text(values["network_identifier"])
            values["validity_unit"] = self._optional_text(values["validity_unit"])
            values["meter_type"] = self._optional_text(values["meter_type"])
            values["service_identifier"] = self._optional_text(values["service_identifier"])
            values["card_country"] = self._optional_text(values["card_country"])
            values["card_format"] = self._optional_text(values["card_format"])
            product = CustomerProduct(**values, family=family)
            await self.repository.add(product)
            await self._audit(
                admin_id=admin_id,
                request_id=request_id,
                action="admin.catalogue.product.created",
                resource_type="customer_product",
                resource_id=product.id,
                description="Customer product created.",
                new_value=self._product_audit_data(product),
            )
        return self._product_data(product)

    async def update_product(
        self,
        product_id: UUID,
        *,
        admin_id: UUID,
        payload: ProductUpdate,
        request_id: str | None,
    ) -> dict[str, Any]:
        changes = payload.model_dump(exclude_unset=True)
        if not changes:
            raise ValueError("At least one permitted product field must be provided.")
        async with self.session.begin():
            product = await self.repository.get_product_detail(product_id)
            if product is None:
                raise ValueError("Customer product was not found.")
            previous = self._product_audit_data(product)
            if "family_id" in changes:
                family_id = changes["family_id"]
                if family_id is None:
                    raise ValueError("A product must belong to a product family.")
                family = await self.repository.get_family(family_id)
                if family is None:
                    raise ValueError("Product family was not found.")
                if not family.is_active:
                    raise ValueError("Products cannot be moved into an inactive family.")
                if product.variants and product.family_id != family.id:
                    raise ValueError("A product with provider mappings cannot be moved to another family.")
                changes["family"] = family
            for field, value in changes.items():
                if field in {"name", "network_identifier", "validity_unit", "meter_type", "service_identifier", "card_country", "card_format"}:
                    value = self._optional_text(value)
                    if field == "name" and value is None:
                        raise ValueError("Product name cannot be empty.")
                elif field == "description":
                    value = value.strip() if value else None
                setattr(product, field, value)
            await self.repository.save(product)
            await self._audit(
                admin_id=admin_id,
                request_id=request_id,
                action="admin.catalogue.product.updated",
                resource_type="customer_product",
                resource_id=product.id,
                description="Customer product updated.",
                old_value=previous,
                new_value=self._product_audit_data(product),
            )
        return await self.get_product(product_id)

    async def list_variants(
        self,
        *,
        page: int,
        page_size: int,
        family_id: UUID | None,
        product_id: UUID | None,
        provider_id: UUID | None,
        is_available: bool | None,
    ) -> dict[str, Any]:
        variants, total = await self.repository.list_variants(
            page=page,
            page_size=page_size,
            family_id=family_id,
            product_id=product_id,
            provider_id=provider_id,
            is_available=is_available,
        )
        return self._page([self._variant_data(item) for item in variants], page, page_size, total)

    async def get_variant(self, variant_id: UUID) -> dict[str, Any]:
        variant = await self.repository.get_variant_by_id(variant_id)
        if variant is None:
            raise ValueError("Provider product variant was not found.")
        return self._variant_data(variant)

    async def update_variant_availability(
        self,
        variant_id: UUID,
        *,
        admin_id: UUID,
        is_available: bool,
        request_id: str | None,
    ) -> dict[str, Any]:
        async with self.session.begin():
            variant = await self.repository.get_variant_by_id(variant_id)
            if variant is None:
                raise ValueError("Provider product variant was not found.")
            previous = {"is_available": variant.is_available}
            variant.is_available = is_available
            await self.repository.save(variant)
            await self._audit(
                admin_id=admin_id,
                request_id=request_id,
                action="admin.catalogue.provider_variant.availability_changed",
                resource_type="provider_product_variant",
                resource_id=variant.id,
                description="Provider product variant availability changed.",
                old_value=previous,
                new_value={"is_available": variant.is_available},
            )
        return await self.get_variant(variant_id)

    async def sync_capabilities(self) -> list[dict[str, Any]]:
        return self.sync_service.capability_data()

    async def trigger_sync(
        self,
        *,
        admin_id: UUID,
        payload: CatalogueSyncRequest,
        request_id: str | None,
    ) -> dict[str, Any]:
        if not self.sync_service.supports_catalogue_sync(payload.provider_code, payload.family_code):
            raise ValueError(self.sync_service.unsupported_capability_message(payload.provider_code, payload.family_code))
        run = await self.sync_service.sync_provider_catalogue(
            payload.provider_code,
            family_code=payload.family_code,
            network=payload.network,
            initiated_by=admin_id,
            trigger_source="admin",
            request_id=request_id,
        )
        async with self.session.begin():
            await self._audit(
                admin_id=admin_id,
                request_id=request_id,
                action="admin.catalogue.sync.triggered",
                resource_type="catalogue_sync_run",
                resource_id=run.id,
                description="Catalogue synchronization triggered.",
                new_value={
                    "provider": payload.provider_code,
                    "family": payload.family_code,
                    "network": payload.network,
                    "status": run.status,
                },
            )
        return await self.get_sync_run(run.id)

    async def list_sync_runs(
        self,
        *,
        page: int,
        page_size: int,
        provider_id: UUID | None,
        family_id: UUID | None,
        run_status: str | None,
    ) -> dict[str, Any]:
        runs, total = await self.repository.list_sync_runs(
            page=page,
            page_size=page_size,
            provider_id=provider_id,
            family_id=family_id,
            run_status=run_status,
        )
        return self._page([self._sync_run_data(item) for item in runs], page, page_size, total)

    async def get_sync_run(self, run_id: UUID) -> dict[str, Any]:
        run = await self.repository.get_sync_run(run_id)
        if run is None:
            raise ValueError("Catalogue synchronization run was not found.")
        return self._sync_run_data(run)

    async def list_prices(
        self,
        *,
        page: int,
        page_size: int,
        product_id: UUID | None,
        family_id: UUID | None,
        currency: str | None,
        effective_status: str | None,
    ) -> dict[str, Any]:
        prices, total = await self.repository.list_prices(
            page=page,
            page_size=page_size,
            product_id=product_id,
            family_id=family_id,
            currency=currency,
            effective_status=effective_status,
        )
        return self._page([self._price_data(item) for item in prices], page, page_size, total)

    async def current_price(self, *, product_id: UUID, currency: str) -> dict[str, Any]:
        product = await self.repository.get_product(product_id)
        if product is None:
            raise ValueError("Customer product was not found.")
        price = await self.repository.get_effective_price(product_id=product_id, currency=currency)
        if price is None:
            raise ValueError("No current customer selling price was found.")
        return self._price_data(price)

    async def create_price(
        self,
        *,
        admin_id: UUID,
        payload: SellingPriceCreate,
        request_id: str | None,
    ) -> dict[str, Any]:
        price = await self.selling_price_service.create_price(
            admin_id=admin_id,
            **payload.model_dump(),
            request_id=request_id,
        )
        return await self._price_detail_data(price.id)

    async def revise_price(
        self,
        price_id: UUID,
        *,
        admin_id: UUID,
        payload: SellingPriceRevision,
        request_id: str | None,
    ) -> dict[str, Any]:
        current = await self.repository.get_price(price_id)
        if current is None:
            raise ValueError("Customer selling price was not found.")
        revised = await self.selling_price_service.create_price(
            admin_id=admin_id,
            product_id=current.product_id,
            currency=payload.currency or current.currency,
            pricing_method=payload.pricing_method,
            fixed_amount=payload.fixed_amount,
            fixed_fee=payload.fixed_fee,
            percentage=payload.percentage,
            rate=payload.rate,
            effective_from=payload.effective_from,
            effective_until=payload.effective_until,
            evidence_note=payload.evidence_note,
            request_id=request_id,
        )
        return await self._price_detail_data(revised.id)

    async def deactivate_price(
        self,
        price_id: UUID,
        *,
        admin_id: UUID,
        request_id: str | None,
    ) -> dict[str, Any]:
        price = await self.selling_price_service.deactivate_price(
            price_id=price_id,
            admin_id=admin_id,
            request_id=request_id,
        )
        return await self._price_detail_data(price.id)

    async def _price_detail_data(self, price_id: UUID) -> dict[str, Any]:
        price = await self.repository.get_price_detail(price_id)
        if price is None:
            raise RuntimeError("Persisted customer selling-price record could not be reloaded.")
        return self._price_data(price)

    async def _family_data(self, family: ProductFamily, *, product_count: int | None = None) -> dict[str, Any]:
        return {
            **self._family_audit_data(family),
            "product_count": (
                product_count
                if product_count is not None
                else await self.repository.count_products_for_family(family.id)
            ),
            "created_at": family.created_at,
            "updated_at": family.updated_at,
        }

    @staticmethod
    def _family_audit_data(family: ProductFamily) -> dict[str, Any]:
        return {
            "id": str(family.id),
            "code": family.code,
            "name": family.name,
            "description": family.description,
            "is_active": family.is_active,
            "sort_order": family.sort_order,
        }

    @staticmethod
    def _product_data(product: CustomerProduct) -> dict[str, Any]:
        family = product.family
        return {
            **CatalogueAdministrationService._product_audit_data(product),
            "family_code": family.code,
            "family_name": family.name,
            "provider_variant_count": len(product.variants) if "variants" in product.__dict__ else 0,
            "selling_price_count": len(product.selling_prices) if "selling_prices" in product.__dict__ else 0,
            "created_at": product.created_at,
            "updated_at": product.updated_at,
        }

    @staticmethod
    def _product_audit_data(product: CustomerProduct) -> dict[str, Any]:
        return {
            "id": str(product.id),
            "family_id": str(product.family_id),
            "code": product.code,
            "name": product.name,
            "description": product.description,
            "currency": product.currency,
            "service_mode": product.service_mode,
            "is_active": product.is_active,
            "sort_order": product.sort_order,
            "network_identifier": product.network_identifier,
            "denomination": str(product.denomination) if product.denomination is not None else None,
            "validity_days": product.validity_days,
            "validity_unit": product.validity_unit,
            "meter_type": product.meter_type,
            "service_identifier": product.service_identifier,
            "card_country": product.card_country,
            "card_format": product.card_format,
            "display_metadata": product.display_metadata,
        }

    @staticmethod
    def _variant_data(variant: ProviderProductVariant) -> dict[str, Any]:
        product = variant.product
        family = product.family
        provider = variant.provider
        return {
            "id": variant.id,
            "product_id": product.id,
            "product_code": product.code,
            "product_name": product.name,
            "family_id": family.id,
            "family_code": family.code,
            "provider_id": provider.id,
            "provider_code": provider.code,
            "provider_name": provider.name,
            "provider_package_identifier": variant.provider_package_identifier,
            "provider_package_name": variant.provider_package_name,
            "provider_service_identifier": variant.provider_service_identifier,
            "provider_network_identifier": variant.provider_network_identifier,
            "source_metadata": CatalogueAdministrationService._safe_source_metadata(
                variant.provider_category_metadata
            ),
            "is_available": variant.is_available,
            "priority": variant.priority,
            "last_synced_at": variant.last_synced_at,
            "sync_status": variant.sync_status,
            "sync_error": variant.sync_error,
            "created_at": variant.created_at,
            "updated_at": variant.updated_at,
        }

    @staticmethod
    def _price_data(price: CustomerSellingPrice) -> dict[str, Any]:
        product = price.product
        return {
            "id": price.id,
            "product_id": product.id,
            "product_code": product.code,
            "product_name": product.name,
            "family_id": product.family_id,
            "family_code": product.family.code,
            "currency": price.currency,
            "pricing_method": price.pricing_method,
            "fixed_amount": CatalogueAdministrationService._decimal_string(price.fixed_amount),
            "fixed_fee": CatalogueAdministrationService._decimal_string(price.fixed_fee),
            "percentage": CatalogueAdministrationService._decimal_string(price.percentage),
            "rate": CatalogueAdministrationService._decimal_string(price.rate),
            "effective_from": price.effective_from,
            "effective_until": price.effective_until,
            "is_active": price.is_active,
            "effective_status": CatalogueAdministrationService._price_status(price),
            "revision": price.revision,
            "evidence_note": price.evidence_note,
            "created_by": price.created_by,
            "updated_by": price.updated_by,
            "created_at": price.created_at,
            "updated_at": price.updated_at,
        }

    @staticmethod
    def _sync_run_data(run: CatalogSyncRun) -> dict[str, Any]:
        provider = run.provider
        family = run.product_family
        return {
            "id": run.id,
            "provider_id": run.provider_id,
            "provider_code": provider.code if provider else run.provider_code_snapshot,
            "provider_name": provider.name if provider else run.provider_name_snapshot,
            "product_family_id": run.product_family_id,
            "product_family_code": family.code if family else None,
            "product_family_name": family.name if family else None,
            "trigger_source": run.trigger_source,
            "initiated_by": run.initiated_by,
            "status": run.status,
            "started_at": run.started_at,
            "completed_at": run.completed_at,
            "added_count": run.added_count,
            "updated_count": run.updated_count,
            "deactivated_count": run.deactivated_count,
            "error_summary": run.error_summary,
        }

    async def _audit(
        self,
        *,
        admin_id: UUID,
        request_id: str | None,
        action: str,
        resource_type: str,
        resource_id: UUID,
        description: str,
        old_value: dict[str, Any] | None = None,
        new_value: dict[str, Any] | None = None,
    ) -> None:
        await self.audit_repository.create_audit_log(
            AuditLog(
                actor_type="admin",
                actor_id=str(admin_id),
                action=action,
                category="admin_catalogue",
                description=description,
                resource_type=resource_type,
                resource_id=str(resource_id),
                request_id=request_id,
                old_value=json.dumps(old_value, default=str) if old_value is not None else None,
                new_value=json.dumps(new_value, default=str) if new_value is not None else None,
            )
        )

    @classmethod
    def _safe_source_metadata(cls, value: str | None) -> dict[str, Any]:
        if not value:
            return {}
        try:
            parsed = json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return {}
        if not isinstance(parsed, dict):
            return {}
        return cls._sanitize_metadata(parsed)

    @classmethod
    def _sanitize_metadata(cls, value: Any) -> Any:
        if isinstance(value, dict):
            return {
                str(key): cls._sanitize_metadata(item)
                for key, item in value.items()
                if not any(
                    marker in re.sub(r"[^a-z0-9]", "", str(key).casefold())
                    for marker in _METADATA_SECRET_MARKERS
                )
            }
        if isinstance(value, list):
            return [cls._sanitize_metadata(item) for item in value]
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        return str(value)

    @staticmethod
    def _price_status(price: CustomerSellingPrice) -> str:
        now = datetime.now(timezone.utc)
        effective_from = CustomerSellingPriceService._normalize_datetime(price.effective_from)
        effective_until = (
            CustomerSellingPriceService._normalize_datetime(price.effective_until)
            if price.effective_until
            else None
        )
        if not price.is_active:
            return "inactive"
        if effective_from > now:
            return "upcoming"
        if effective_until is not None and effective_until <= now:
            return "expired"
        return "current"

    @staticmethod
    def _decimal_string(value: Decimal | None) -> str | None:
        return str(value) if value is not None else None

    @staticmethod
    def _optional_text(value: str | None) -> str | None:
        return value.strip() or None if value else None

    @staticmethod
    def _page(items: list[dict[str, Any]], page: int, page_size: int, total: int) -> dict[str, Any]:
        return {
            "items": items,
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": (total + page_size - 1) // page_size,
        }
