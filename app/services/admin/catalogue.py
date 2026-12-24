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
    CatalogueMappingEvent,
    CatalogSyncRun,
    CustomerProduct,
    CustomerSellingPrice,
    ProductFamily,
    ProviderProductCostObservation,
    ProviderProductDiscovery,
    ProviderProductVariant,
)
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.catalogue_repository import CatalogueRepository
from app.schemas.catalogue_admin_schema import (
    CatalogueSyncRequest,
    CatalogueDiscoveryMappingRequest,
    CatalogueDiscoveryRejectRequest,
    ProductCreate,
    ProductFamilyCreate,
    ProductFamilyUpdate,
    ProductUpdate,
    SellingPriceCreate,
    SellingPriceRevision,
    ProviderProductCostObservationCreate,
)
from app.services.catalogue_service import CustomerSellingPriceService
from app.services.catalogue_sync_service import CatalogueSyncService
from app.utils.provider_identifiers import normalize_provider_identifier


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

    async def list_discoveries(
        self,
        *,
        page: int,
        page_size: int,
        status: str | None,
        provider_id: UUID | None,
        family_id: UUID | None,
    ) -> dict[str, Any]:
        discoveries, total = await self.repository.list_discoveries(
            page=page,
            page_size=page_size,
            status=status,
            provider_id=provider_id,
            family_id=family_id,
        )
        return self._page(
            [self._discovery_data(item) for item in discoveries],
            page,
            page_size,
            total,
        )

    async def map_discovery(
        self,
        discovery_id: UUID,
        *,
        admin_id: UUID,
        payload: CatalogueDiscoveryMappingRequest,
        request_id: str | None,
    ) -> dict[str, Any]:
        async with self.session.begin():
            discovery = await self.repository.get_discovery_for_update(discovery_id)
            if discovery is None:
                raise ValueError("Provider product discovery was not found.")
            if discovery.status == "rejected":
                raise ValueError("Rejected provider discoveries cannot be mapped.")

            previous_product_id = discovery.mapped_product_id
            if payload.product_id is not None:
                product = await self.repository.get_product_detail(payload.product_id)
                if product is None:
                    raise ValueError("Customer product was not found.")
                await self._validate_discovery_product_compatibility(discovery, product)
            else:
                assert payload.new_product is not None
                values = payload.new_product.model_dump()
                if values["family_id"] != discovery.product_family_id:
                    raise ValueError("A discovered product must be mapped within its source product family.")
                family = await self.repository.get_family(discovery.product_family_id)
                if family is None or not family.is_active:
                    raise ValueError("The discovery product family is unavailable.")
                if values["service_mode"] != discovery.service_mode:
                    raise ValueError("New customer product service mode must match the provider discovery.")
                if (
                    discovery.currency
                    and values.get("currency")
                    and discovery.currency.upper() != values["currency"].upper()
                ):
                    raise ValueError("Provider discovery and customer product currencies must match.")
                code = values["code"].strip()
                if await self.repository.get_product_by_code(code) is not None:
                    raise ValueError("A customer product with this code already exists.")
                values["code"] = code
                values["name"] = values["name"].strip()
                values["catalogue_origin"] = "provider_discovery"
                values["card_country"] = (
                    values.get("card_country") or discovery.card_country
                )
                values["card_format"] = values.get("card_format") or discovery.card_format
                values["network_identifier"] = (
                    values["network_identifier"].strip()
                    if values.get("network_identifier")
                    else discovery.network_identifier
                )
                values["validity_unit"] = values.get("validity_unit") or (
                    "days" if values.get("validity_days") else None
                )
                product = CustomerProduct(**values, family=family)
                await self.repository.add(product)
                await self._audit(
                    admin_id=admin_id,
                    request_id=request_id,
                    action="admin.catalogue.discovery.product_created",
                    resource_type="customer_product",
                    resource_id=product.id,
                    description="Customer product created from an explicitly reviewed provider discovery.",
                    new_value=self._product_audit_data(product),
                )

            await self._validate_discovery_product_compatibility(discovery, product)
            await self.repository.lock_provider_package_scope(
                provider_id=discovery.provider_id,
                provider_package_identifier=discovery.provider_package_identifier,
            )
            variant = await self.repository.get_variant(
                provider_id=discovery.provider_id,
                provider_package_identifier=discovery.provider_package_identifier,
            )
            now = datetime.now(timezone.utc)
            if variant is None:
                variant = ProviderProductVariant(
                    product_id=product.id,
                    provider_id=discovery.provider_id,
                    provider_package_identifier=discovery.provider_package_identifier,
                )
            variant.product_id = product.id
            variant.provider_package_name = discovery.provider_package_name
            variant.provider_service_identifier = discovery.provider_service_identifier
            variant.provider_network_identifier = discovery.provider_network_identifier
            variant.provider_category_metadata = discovery.source_metadata
            variant.is_available = discovery.is_available
            variant.last_synced_at = discovery.last_seen_at
            variant.sync_status = "succeeded" if discovery.is_available else "unavailable"
            variant.sync_error = None
            if variant.id is None:
                await self.repository.add(variant)
            else:
                await self.repository.save(variant)

            discovery.status = "mapped"
            discovery.mapped_product_id = product.id
            discovery.reviewed_by = admin_id
            discovery.reviewed_at = now
            await self.repository.save(discovery)
            action = "mapped" if previous_product_id is None else "remapped"
            await self.repository.add(
                CatalogueMappingEvent(
                    discovery_id=discovery.id,
                    action=action,
                    previous_product_id=previous_product_id,
                    new_product_id=product.id,
                    admin_id=admin_id,
                    created_at=now,
                )
            )
            await self._audit(
                admin_id=admin_id,
                request_id=request_id,
                action=f"admin.catalogue.discovery.{action}",
                resource_type="provider_product_discovery",
                resource_id=discovery.id,
                description="Provider discovery was explicitly mapped to a customer product.",
                old_value={"product_id": str(previous_product_id) if previous_product_id else None},
                new_value={"product_id": str(product.id), "variant_id": str(variant.id)},
            )
        result = await self.repository.get_discovery(discovery_id)
        if result is None:
            raise RuntimeError("Persisted provider discovery could not be reloaded.")
        return self._discovery_data(result)

    async def reject_discovery(
        self,
        discovery_id: UUID,
        *,
        admin_id: UUID,
        payload: CatalogueDiscoveryRejectRequest,
        request_id: str | None,
    ) -> dict[str, Any]:
        reason = payload.reason.strip()
        if not reason:
            raise ValueError("A rejection reason is required.")
        async with self.session.begin():
            discovery = await self.repository.get_discovery_for_update(discovery_id)
            if discovery is None:
                raise ValueError("Provider product discovery was not found.")
            previous_product_id = discovery.mapped_product_id
            discovery.status = "rejected"
            discovery.is_available = False
            discovery.reviewed_by = admin_id
            discovery.reviewed_at = datetime.now(timezone.utc)
            await self.repository.save(discovery)
            await self.repository.lock_provider_package_scope(
                provider_id=discovery.provider_id,
                provider_package_identifier=discovery.provider_package_identifier,
            )
            variant = await self.repository.get_variant(
                provider_id=discovery.provider_id,
                provider_package_identifier=discovery.provider_package_identifier,
            )
            if variant is not None:
                variant.is_available = False
                variant.sync_status = "unavailable"
                variant.sync_error = reason
                await self.repository.save(variant)
            await self.repository.add(
                CatalogueMappingEvent(
                    discovery_id=discovery.id,
                    action="rejected",
                    previous_product_id=previous_product_id,
                    new_product_id=None,
                    reason=reason,
                    admin_id=admin_id,
                )
            )
            await self._audit(
                admin_id=admin_id,
                request_id=request_id,
                action="admin.catalogue.discovery.rejected",
                resource_type="provider_product_discovery",
                resource_id=discovery.id,
                description="Provider discovery rejected and any mapped variant disabled.",
                old_value={"product_id": str(previous_product_id) if previous_product_id else None},
                new_value={"reason": reason},
            )
        result = await self.repository.get_discovery(discovery_id)
        if result is None:
            raise RuntimeError("Persisted provider discovery could not be reloaded.")
        return self._discovery_data(result)

    async def _validate_discovery_product_compatibility(
        self,
        discovery: ProviderProductDiscovery,
        product: CustomerProduct,
    ) -> None:
        if product.family_id != discovery.product_family_id:
            raise ValueError("Customer product must belong to the discovery product family.")
        if product.service_mode != discovery.service_mode:
            raise ValueError("Customer product service mode is incompatible with the provider discovery.")
        if product.currency and discovery.currency and product.currency.upper() != discovery.currency.upper():
            raise ValueError("Customer product currency is incompatible with the provider discovery.")
        if (
            product.network_identifier
            and discovery.network_identifier
            and normalize_provider_identifier(product.network_identifier)
            != normalize_provider_identifier(discovery.network_identifier)
        ):
            raise ValueError("Customer product network is incompatible with the provider discovery.")
        if discovery.card_country and (
            not product.card_country
            or product.card_country.casefold() != discovery.card_country.casefold()
        ):
            raise ValueError("Customer product card country must match the provider discovery.")
        if discovery.card_format and (
            not product.card_format
            or product.card_format.casefold() != discovery.card_format.casefold()
        ):
            raise ValueError("Customer product card format must match the provider discovery.")

    async def provider_product_comparison(self, product_id: UUID) -> dict[str, Any]:
        product = await self.repository.get_product_detail(product_id)
        if product is None:
            raise ValueError("Customer product was not found.")
        now = datetime.now(timezone.utc)
        current_prices = [
            price
            for price in product.selling_prices
            if self._price_status(price) == "current"
            and (product.currency is None or price.currency == product.currency)
        ]
        current_prices.sort(key=lambda price: (price.currency, -price.revision))
        selling_price = current_prices[0] if current_prices else None
        observations = await self.repository.list_product_cost_observations(
            product_id=product.id,
            at=now,
        )
        by_variant: dict[UUID, ProviderProductCostObservation] = {}
        for observation in observations:
            if observation.provider_variant_id is None:
                continue
            by_variant.setdefault(observation.provider_variant_id, observation)

        providers = []
        for variant in sorted(product.variants, key=lambda row: (row.priority, row.provider_package_identifier)):
            provider = variant.provider
            metadata = self._safe_source_metadata(variant.provider_category_metadata)
            catalogue_value = metadata.get("provider_reported_catalogue_price")
            catalogue_currency = metadata.get("provider_reported_currency")
            observation = by_variant.get(variant.id)
            cost = None
            margin = {"amount": None, "currency": None, "classification": "UNAVAILABLE"}
            if observation is not None:
                cost = {
                    "amount": str(observation.cost_amount) if observation.cost_amount is not None else None,
                    "currency": observation.currency,
                    "evidence_class": observation.evidence_class,
                    "source_reference": observation.source_reference,
                    "effective_from": observation.effective_from,
                    "observed_at": observation.observed_at,
                    "expires_at": observation.expires_at,
                }
                if (
                    selling_price is not None
                    and selling_price.pricing_method == "fixed_amount"
                    and selling_price.fixed_amount is not None
                    and observation.cost_amount is not None
                    and observation.currency == selling_price.currency
                ):
                    amount = selling_price.fixed_amount - observation.cost_amount
                    margin = {
                        "amount": str(amount),
                        "currency": selling_price.currency,
                        "classification": (
                            "VERIFIED"
                            if observation.evidence_class in {"VERIFIED_ACTUAL", "VERIFIED_CONTRACTUAL"}
                            else "ESTIMATED"
                        ),
                    }
            providers.append(
                {
                    "provider_id": str(provider.id),
                    "provider_code": provider.code,
                    "provider_name": provider.name,
                    "variant_id": str(variant.id),
                    "provider_product_identifier": variant.provider_package_identifier,
                    "provider_catalogue_value": str(catalogue_value) if catalogue_value is not None else None,
                    "provider_catalogue_currency": catalogue_currency,
                    "catalogue_value_is_not_acquisition_cost": True,
                    "is_available": variant.is_available and provider.is_active and provider.status.lower() == "active",
                    "cost": cost,
                    "margin": margin,
                }
            )
        return {
            "product": {
                "id": str(product.id),
                "code": product.code,
                "name": product.name,
                "currency": product.currency,
                "selling_price": (
                    {
                        "amount": str(selling_price.fixed_amount) if selling_price.fixed_amount is not None else None,
                        "currency": selling_price.currency,
                        "pricing_method": selling_price.pricing_method,
                        "effective_from": selling_price.effective_from,
                    }
                    if selling_price is not None
                    else None
                ),
            },
            "providers": providers,
        }

    async def list_provider_product_cost_history(
        self,
        product_id: UUID,
        *,
        page: int,
        page_size: int,
    ) -> dict[str, Any]:
        product = await self.repository.get_product(product_id)
        if product is None:
            raise ValueError("Customer product was not found.")
        records, total = await self.repository.list_product_cost_history(
            product_id=product_id,
            page=page,
            page_size=page_size,
        )
        return self._page([self._cost_observation_data(row) for row in records], page, page_size, total)

    async def create_provider_product_cost_observation(
        self,
        product_id: UUID,
        *,
        admin_id: UUID,
        payload: ProviderProductCostObservationCreate,
        request_id: str | None,
    ) -> dict[str, Any]:
        async with self.session.begin():
            product = await self.repository.get_product_detail(product_id)
            if product is None:
                raise ValueError("Customer product was not found.")
            variant = await self.repository.get_variant_by_id(payload.variant_id)
            if variant is None or variant.product_id != product_id:
                raise ValueError("Provider variant is not mapped to this customer product.")
            if product.currency and product.currency.upper() != payload.currency:
                raise ValueError("Provider cost currency must match the customer product currency.")
            now = datetime.now(timezone.utc)
            record = ProviderProductCostObservation(
                provider_id=variant.provider_id,
                provider_variant_id=variant.id,
                customer_product_id=product.id,
                service_category=product.family.code,
                provider_product_identifier=variant.provider_package_identifier,
                network_identifier=variant.provider_network_identifier,
                currency=payload.currency,
                cost_amount=payload.amount,
                evidence_class="ADMIN_CONFIGURED",
                source_reference=payload.source_reference.strip(),
                effective_from=payload.effective_from,
                effective_until=payload.effective_until,
                observed_at=now,
                expires_at=payload.expires_at,
                created_by=admin_id,
                created_at=now,
            )
            await self.repository.add(record)
            await self._audit(
                admin_id=admin_id,
                request_id=request_id,
                action="admin.catalogue.provider_cost_observation.created",
                resource_type="provider_product_cost_observation",
                resource_id=record.id,
                description="Admin-configured provider cost estimate recorded.",
                new_value=self._cost_observation_data(record),
            )
        return self._cost_observation_data(record)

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
            if is_available and variant.sync_status != "succeeded":
                raise ValueError("A provider variant cannot be enabled until a successful sync confirms availability.")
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
            "catalogue_origin": product.catalogue_origin,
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
    def _discovery_data(discovery: ProviderProductDiscovery) -> dict[str, Any]:
        return {
            "id": str(discovery.id),
            "provider_id": str(discovery.provider_id),
            "provider_code": discovery.provider.code,
            "provider_name": discovery.provider.name,
            "family_id": str(discovery.product_family_id),
            "family_code": discovery.product_family.code,
            "family_name": discovery.product_family.name,
            "provider_package_identifier": discovery.provider_package_identifier,
            "provider_package_name": discovery.provider_package_name,
            "provider_service_identifier": discovery.provider_service_identifier,
            "provider_network_identifier": discovery.provider_network_identifier,
            "network_identifier": discovery.network_identifier,
            "service_mode": discovery.service_mode,
            "currency": discovery.currency,
            "denomination": (
                str(discovery.denomination) if discovery.denomination is not None else None
            ),
            "validity_days": discovery.validity_days,
            "card_country": discovery.card_country,
            "card_format": discovery.card_format,
            "source_metadata": CatalogueAdministrationService._safe_source_metadata(
                discovery.source_metadata
            ),
            "is_available": discovery.is_available,
            "status": discovery.status,
            "mapped_product_id": (
                str(discovery.mapped_product_id) if discovery.mapped_product_id else None
            ),
            "reviewed_by": str(discovery.reviewed_by) if discovery.reviewed_by else None,
            "reviewed_at": discovery.reviewed_at,
            "first_seen_at": discovery.first_seen_at,
            "last_seen_at": discovery.last_seen_at,
        }

    @staticmethod
    def _cost_observation_data(
        observation: ProviderProductCostObservation,
    ) -> dict[str, Any]:
        return {
            "id": str(observation.id),
            "provider_id": str(observation.provider_id),
            "provider_variant_id": (
                str(observation.provider_variant_id)
                if observation.provider_variant_id
                else None
            ),
            "customer_product_id": str(observation.customer_product_id),
            "service_category": observation.service_category,
            "provider_product_identifier": observation.provider_product_identifier,
            "network_identifier": observation.network_identifier,
            "amount": str(observation.cost_amount) if observation.cost_amount is not None else None,
            "currency": observation.currency,
            "evidence_class": observation.evidence_class,
            "source_reference": observation.source_reference,
            "effective_from": observation.effective_from,
            "effective_until": observation.effective_until,
            "observed_at": observation.observed_at,
            "expires_at": observation.expires_at,
            "created_by": str(observation.created_by),
            "created_at": observation.created_at,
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
            "failure_code": run.failure_code,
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
