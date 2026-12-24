from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID

from app.models.catalogue import CustomerQuote, CustomerProduct, ProviderProductVariant
from app.models.provider import Provider
from app.repositories.catalogue_repository import CatalogueRepository


class CataloguePurchaseError(ValueError):
    """A customer quote cannot authorize the requested catalogue purchase."""


@dataclass(frozen=True, slots=True)
class CataloguePurchaseSelection:
    quote_reference: str
    amount: Decimal
    fulfilment_amount: Decimal
    currency: str
    selling_price_id: UUID
    price_revision: int
    product_code: str
    product: CustomerProduct
    variant: ProviderProductVariant
    provider: Provider
    provider_package_code: str


class CataloguePurchaseService:
    """Resolve and atomically consume an owned, current quote for fulfilment."""

    _FAMILY_BY_TRANSACTION = {
        "airtime_purchase": "airtime",
        "data_purchase": "data",
        "electricity_purchase": "electricity",
        "tv_purchase": "tv",
    }

    def __init__(self, repository: CatalogueRepository) -> None:
        self.repository = repository

    @classmethod
    def supports_family(cls, family_code: str) -> bool:
        return family_code in cls._FAMILY_BY_TRANSACTION.values()

    async def consume_quote(
        self,
        *,
        customer_id: UUID,
        quote_reference: str,
        transaction_reference: str,
        transaction_type: str,
    ) -> CataloguePurchaseSelection:
        expected_family = self._FAMILY_BY_TRANSACTION.get(transaction_type)
        if expected_family is None:
            raise CataloguePurchaseError("This transaction type does not support customer catalogue quotes.")

        reference = quote_reference.strip()
        if not reference:
            raise CataloguePurchaseError("A customer quote reference is required.")

        await self.repository.lock_customer_quote_purchase(reference=reference)
        quote = await self.repository.get_customer_quote_for_update(
            customer_id=customer_id,
            reference=reference,
        )
        if quote is None:
            raise CataloguePurchaseError("Customer quote was not found for this customer.")
        if quote.consumed_at is not None or quote.purchase_transaction_reference is not None:
            raise CataloguePurchaseError("Customer quote has already been used.")

        now = datetime.now(timezone.utc)
        if quote.status != "active" or self._as_utc(quote.expires_at) <= now:
            raise CataloguePurchaseError("Customer quote has expired; request a fresh quote.")

        product = await self.repository.get_product_detail(quote.product_id)
        if (
            product is None
            or not product.is_active
            or product.family is None
            or not product.family.is_active
        ):
            raise CataloguePurchaseError("Quoted customer product is disabled or unavailable.")
        if product.family.code != expected_family:
            raise CataloguePurchaseError("Customer quote does not match this purchase service.")

        await self.repository.lock_selling_price_scope(
            product_id=product.id,
            currency=quote.currency,
        )
        current_price = await self.repository.get_effective_price(
            product_id=product.id,
            currency=quote.currency,
            at=now,
        )
        if (
            current_price is None
            or current_price.id != quote.selling_price_id
            or current_price.revision != quote.price_revision
            or current_price.pricing_method != "fixed_amount"
            or current_price.fixed_amount != quote.amount
        ):
            raise CataloguePurchaseError("Customer quote price is stale; request a fresh quote.")

        variants = sorted(
            product.variants,
            key=lambda item: (item.priority, str(item.id)),
        )
        selected = next(
            (
                variant
                for variant in variants
                if variant.is_available
                and variant.sync_status == "succeeded"
                and variant.provider is not None
                and variant.provider.is_active
                and str(variant.provider.status).strip().lower() == "active"
            ),
            None,
        )
        if selected is None or selected.provider is None:
            raise CataloguePurchaseError("Quoted customer product has no available provider mapping.")

        package_code = self._provider_package_code(
            selected,
            family_code=product.family.code,
        )
        consumed = await self.repository.consume_customer_quote_atomic(
            customer_id=customer_id,
            reference=reference,
            transaction_reference=transaction_reference,
            consumed_at=now,
        )
        if not consumed:
            raise CataloguePurchaseError("Customer quote has already been used.")
        quote.consumed_at = now
        quote.purchase_transaction_reference = transaction_reference
        quote.updated_at = now
        return CataloguePurchaseSelection(
            quote_reference=quote.reference,
            amount=quote.amount,
            fulfilment_amount=product.denomination or quote.amount,
            currency=quote.currency,
            selling_price_id=quote.selling_price_id,
            price_revision=quote.price_revision,
            product_code=quote.product_code,
            product=product,
            variant=selected,
            provider=selected.provider,
            provider_package_code=package_code,
        )

    @staticmethod
    def _provider_package_code(
        variant: ProviderProductVariant,
        *,
        family_code: str,
    ) -> str:
        identifier = variant.provider_package_identifier.strip()
        if family_code in {"data", "tv"}:
            service_identifier = (variant.provider_service_identifier or "").strip()
            prefix = f"{service_identifier}:"
            if not service_identifier or not identifier.startswith(prefix):
                raise CataloguePurchaseError("Mapped provider package identifier is incomplete.")
            package_code = identifier[len(prefix):]
            if not package_code:
                raise CataloguePurchaseError("Mapped provider package identifier is incomplete.")
            return package_code
        if not identifier:
            raise CataloguePurchaseError("Mapped provider product identifier is missing.")
        return identifier

    @staticmethod
    def _as_utc(value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
