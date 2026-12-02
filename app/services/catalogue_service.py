from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import json
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit_log import AuditLog
from app.models.catalogue import CustomerSellingPrice
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.catalogue_repository import CatalogueRepository


class CustomerSellingPriceService:
    def __init__(
        self,
        session: AsyncSession,
        repository: CatalogueRepository,
        audit_repository: AuditLogRepository | None = None,
    ) -> None:
        self.session = session
        self.repository = repository
        self.audit_repository = audit_repository

    async def create_price(
        self,
        *,
        admin_id: UUID,
        product_id: UUID,
        currency: str,
        pricing_method: str,
        fixed_amount: Decimal | None = None,
        fixed_fee: Decimal | None = None,
        percentage: Decimal | None = None,
        rate: Decimal | None = None,
        effective_from: datetime,
        effective_until: datetime | None = None,
        evidence_note: str | None = None,
        request_id: str | None = None,
    ) -> CustomerSellingPrice:
        async with self.session.begin():
            product = await self.repository.get_product(product_id)
            if product is None:
                raise ValueError("Customer product was not found.")
            normalized_currency = self._normalize_currency(currency)
            effective_from = self._normalize_datetime(effective_from)
            effective_until = self._normalize_optional_datetime(effective_until)
            if effective_until is not None and effective_until <= effective_from:
                raise ValueError("effective_until must be later than effective_from.")
            values = self._validate_pricing_values(
                pricing_method=pricing_method,
                fixed_amount=fixed_amount,
                fixed_fee=fixed_fee,
                percentage=percentage,
                rate=rate,
            )
            await self.repository.lock_selling_price_scope(
                product_id=product.id,
                currency=normalized_currency,
            )
            overlapping = await self.repository.get_overlapping_price(
                product_id=product.id,
                currency=normalized_currency,
                effective_from=effective_from,
                effective_until=effective_until,
            )
            previous_price = self._audit_data(overlapping) if overlapping is not None else None
            if overlapping is not None:
                overlapping_from = self._normalize_datetime(overlapping.effective_from)
                if (
                    overlapping.effective_until is None
                    and effective_from > overlapping_from
                    and effective_until is not None
                    and effective_from < effective_until
                ):
                    overlapping.effective_until = effective_from
                    overlapping.is_active = False
                    overlapping.updated_by = admin_id
                    overlapping.updated_at = datetime.now(timezone.utc)
                    await self.repository.save(overlapping)
                    overlapping = await self.repository.get_overlapping_price(
                        product_id=product.id,
                        currency=normalized_currency,
                        effective_from=effective_from,
                        effective_until=effective_until,
                        exclude_id=overlapping.id,
                    )
                elif (
                    overlapping.effective_until is None
                    and effective_from > overlapping_from
                ):
                    overlapping.effective_until = effective_from
                    overlapping.is_active = False
                    overlapping.updated_by = admin_id
                    overlapping.updated_at = datetime.now(timezone.utc)
                    await self.repository.save(overlapping)
                    overlapping = None
            if overlapping is not None:
                raise ValueError("An active customer selling price overlaps this product and currency scope.")

            now = datetime.now(timezone.utc)
            revision = await self.repository.get_max_revision(
                product_id=product.id,
                currency=normalized_currency,
            ) + 1
            price = CustomerSellingPrice(
                product_id=product.id,
                currency=normalized_currency,
                effective_from=effective_from,
                effective_until=effective_until,
                is_active=True,
                revision=revision,
                evidence_note=evidence_note.strip() if evidence_note and evidence_note.strip() else None,
                created_by=admin_id,
                updated_by=admin_id,
                created_at=now,
                updated_at=now,
                **values,
            )
            await self.repository.add(price)
            await self._write_audit(
                admin_id=admin_id,
                request_id=request_id,
                action="admin.catalogue.selling_price.created",
                resource_id=price.id,
                description="Customer selling-price revision created.",
                old_value=previous_price,
                new_value=self._audit_data(price),
            )
        return price

    async def deactivate_price(
        self,
        *,
        price_id: UUID,
        admin_id: UUID,
        request_id: str | None = None,
    ) -> CustomerSellingPrice:
        async with self.session.begin():
            price = await self.session.get(CustomerSellingPrice, price_id)
            if price is None:
                raise ValueError("Customer selling price was not found.")
            previous = self._audit_data(price)
            now = datetime.now(timezone.utc)
            effective_from = self._normalize_datetime(price.effective_from)
            existing_until = (
                self._normalize_datetime(price.effective_until)
                if price.effective_until is not None
                else None
            )
            if effective_from <= now:
                candidate_until = now
                if existing_until is not None and existing_until < candidate_until:
                    candidate_until = existing_until
                if candidate_until > effective_from:
                    price.effective_until = candidate_until
            price.is_active = False
            price.updated_by = admin_id
            price.updated_at = now
            await self.repository.save(price)
            await self._write_audit(
                admin_id=admin_id,
                request_id=request_id,
                action="admin.catalogue.selling_price.deactivated",
                resource_id=price.id,
                description="Customer selling price deactivated.",
                old_value=previous,
                new_value=self._audit_data(price),
            )
        return price

    async def _write_audit(
        self,
        *,
        admin_id: UUID,
        request_id: str | None,
        action: str,
        resource_id: UUID,
        description: str,
        old_value: dict[str, Any] | None,
        new_value: dict[str, Any] | None,
    ) -> None:
        if self.audit_repository is None:
            return
        await self.audit_repository.create_audit_log(
            AuditLog(
                actor_type="admin",
                actor_id=str(admin_id),
                action=action,
                category="admin_catalogue",
                description=description,
                resource_type="customer_selling_price",
                resource_id=str(resource_id),
                request_id=request_id,
                old_value=json.dumps(old_value, default=str) if old_value is not None else None,
                new_value=json.dumps(new_value, default=str) if new_value is not None else None,
            )
        )

    @staticmethod
    def _audit_data(price: CustomerSellingPrice) -> dict[str, Any]:
        return {
            "id": str(price.id),
            "product_id": str(price.product_id),
            "currency": price.currency,
            "pricing_method": price.pricing_method,
            "fixed_amount": str(price.fixed_amount) if price.fixed_amount is not None else None,
            "fixed_fee": str(price.fixed_fee) if price.fixed_fee is not None else None,
            "percentage": str(price.percentage) if price.percentage is not None else None,
            "rate": str(price.rate) if price.rate is not None else None,
            "effective_from": price.effective_from.isoformat(),
            "effective_until": price.effective_until.isoformat() if price.effective_until else None,
            "is_active": price.is_active,
            "revision": price.revision,
        }

    @staticmethod
    def _normalize_currency(currency: str) -> str:
        normalized = (currency or "").strip().upper()
        if len(normalized) != 3:
            raise ValueError("Currency must be a three-letter code.")
        return normalized

    @staticmethod
    def _normalize_datetime(value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    @classmethod
    def _normalize_optional_datetime(cls, value: datetime | None) -> datetime | None:
        return cls._normalize_datetime(value) if value is not None else None

    @staticmethod
    def _validate_pricing_values(
        *,
        pricing_method: str,
        fixed_amount: Decimal | None,
        fixed_fee: Decimal | None,
        percentage: Decimal | None,
        rate: Decimal | None,
    ) -> dict[str, Any]:
        method = (pricing_method or "").strip().lower()
        if method not in {"fixed_amount", "fixed_fee", "percentage_markup", "giftcard_rate"}:
            raise ValueError("Unsupported customer selling-price method.")
        values = {
            "pricing_method": method,
            "fixed_amount": fixed_amount,
            "fixed_fee": fixed_fee,
            "percentage": percentage,
            "rate": rate,
        }
        if method == "fixed_amount":
            if fixed_amount is None or fixed_amount <= 0:
                raise ValueError("Fixed amount must be positive.")
            if fixed_fee is not None or percentage is not None or rate is not None:
                raise ValueError("Fixed amount cannot include other pricing values.")
        elif method == "fixed_fee":
            if fixed_fee is None or fixed_fee < 0:
                raise ValueError("Fixed fee cannot be negative.")
            if fixed_amount is not None or percentage is not None or rate is not None:
                raise ValueError("Fixed fee cannot include other pricing values.")
        elif method == "percentage_markup":
            if percentage is None or percentage < 0 or percentage > 100:
                raise ValueError("Percentage markup must be between 0 and 100.")
            if fixed_amount is not None or fixed_fee is not None or rate is not None:
                raise ValueError("Percentage markup cannot include other pricing values.")
        else:
            if rate is None or rate <= 0:
                raise ValueError("Gift-card rate must be positive.")
            if fixed_amount is not None or fixed_fee is not None or percentage is not None:
                raise ValueError("Gift-card rate cannot include other pricing values.")
        return values
