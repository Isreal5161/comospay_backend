from __future__ import annotations

import hashlib
import json
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.catalogue import CustomerQuote
from app.repositories.catalogue_repository import CatalogueRepository
from app.schemas.customer_catalogue_schema import QuoteCreateRequest
from app.services.catalogue_purchase_service import CataloguePurchaseService


QUOTE_TTL = timedelta(minutes=30)


class CustomerCatalogueError(Exception):
    pass


class CustomerCatalogueNotFound(CustomerCatalogueError):
    pass


class QuoteConflict(CustomerCatalogueError):
    pass


class QuoteNotSupported(CustomerCatalogueError):
    pass


class InvalidQuoteInput(CustomerCatalogueError):
    pass


class IdempotencyConflict(CustomerCatalogueError):
    pass


class CustomerCatalogueService:
    def __init__(self, session: AsyncSession, repository: CatalogueRepository) -> None:
        self.session = session
        self.repository = repository

    async def list_families(
        self,
        *,
        page: int,
        page_size: int,
        search: str | None,
    ) -> dict[str, Any]:
        items, total = await self.repository.list_public_families(
            page=page,
            page_size=page_size,
            search=search,
        )
        return self._page(items, page=page, page_size=page_size, total=total)

    async def list_products(
        self,
        *,
        page: int,
        page_size: int,
        family_code: str | None,
        search: str | None,
    ) -> dict[str, Any]:
        products, total = await self.repository.list_public_products(
            page=page,
            page_size=page_size,
            family_code=family_code,
            search=search,
        )
        availability = await self.repository.get_public_availability([product.id for product in products])
        items = [self._product_data(product, availability.get(product.id)) for product in products]
        return self._page(items, page=page, page_size=page_size, total=total)

    async def get_product(self, product_id: UUID) -> dict[str, Any]:
        product = await self.repository.get_public_product(product_id)
        if product is None:
            raise CustomerCatalogueNotFound("Customer product was not found.")
        availability = await self.repository.get_public_availability([product.id])
        return self._product_data(product, availability.get(product.id))

    async def create_quote(
        self,
        *,
        customer_id: UUID,
        payload: QuoteCreateRequest,
        idempotency_key: str,
    ) -> tuple[CustomerQuote, bool]:
        key = self._normalize_idempotency_key(idempotency_key)
        fingerprint = self._request_fingerprint(payload)
        expired_replay = False
        try:
            async with self.session.begin():
                await self.repository.lock_customer_quote_scope(
                    customer_id=customer_id,
                    idempotency_key=key,
                )
                existing = await self.repository.get_quote_by_idempotency_key(
                    customer_id=customer_id,
                    idempotency_key=key,
                )
                if existing is not None:
                    self._expire_quote_if_needed(existing, datetime.now(timezone.utc))
                    replay = self._replay(existing, fingerprint)
                    if replay.status == "expired":
                        await self.repository.save(replay)
                        expired_replay = True
                    else:
                        return replay, False

                if not expired_replay:
                    product = await self.repository.get_public_product(payload.product_id)
                    if product is None:
                        raise CustomerCatalogueNotFound("Customer product was not found.")

                    if not CataloguePurchaseService.supports_family(product.family.code):
                        raise QuoteNotSupported(
                            f"{product.family.name} catalogue purchases are not currently supported."
                        )
                    self._validate_product_inputs(product, payload)

                    availability = await self.repository.get_public_availability([product.id])
                    state = self._availability_state(availability.get(product.id))
                    if state != "available":
                        if state == "unknown":
                            raise QuoteConflict("Provider availability is not confirmed for this product.")
                        raise QuoteConflict("This product is not currently available.")

                    await self.repository.lock_selling_price_scope(
                        product_id=product.id,
                        currency=payload.currency,
                    )
                    now = datetime.now(timezone.utc)
                    price = await self.repository.get_effective_price(
                        product_id=product.id,
                        currency=payload.currency,
                        at=now,
                    )
                    if price is None:
                        raise QuoteConflict("No effective customer selling price is configured for this product and currency.")
                    if price.pricing_method != "fixed_amount" or price.fixed_amount is None:
                        raise QuoteNotSupported("Quotes are currently supported only for fixed-amount customer prices.")
                    if price.fixed_amount <= Decimal("0"):
                        raise QuoteConflict("The configured customer selling price is not quoteable.")

                    quote = CustomerQuote(
                        reference=f"QTE_{secrets.token_urlsafe(24)}",
                        customer_id=customer_id,
                        product_id=product.id,
                        selling_price_id=price.id,
                        product_code=product.code,
                        product_name=product.name,
                        family_code=product.family.code,
                        family_name=product.family.name,
                        currency=price.currency,
                        amount=price.fixed_amount,
                        price_revision=price.revision,
                        face_value=payload.face_value if product.family.code == "gift_cards" else None,
                        face_value_currency=(
                            payload.face_value_currency if product.family.code == "gift_cards" else None
                        ),
                        card_type=payload.card_type if product.family.code == "gift_cards" else None,
                        country=payload.country if product.family.code == "gift_cards" else None,
                        status="active",
                        idempotency_key=key,
                        request_fingerprint=fingerprint,
                        created_at=now,
                        expires_at=now + QUOTE_TTL,
                        updated_at=now,
                    )
                    await self.repository.add_quote(quote)
                    return quote, True
            if expired_replay:
                raise QuoteConflict("The quote for this Idempotency-Key has expired.")
        except IntegrityError:
            await self.session.rollback()
            expired_replay = False
            async with self.session.begin():
                existing = await self.repository.get_quote_by_idempotency_key(
                    customer_id=customer_id,
                    idempotency_key=key,
                )
                if existing is None:
                    raise
                self._expire_quote_if_needed(existing, datetime.now(timezone.utc))
                replay = self._replay(existing, fingerprint)
                if replay.status == "expired":
                    await self.repository.save(replay)
                    expired_replay = True
                else:
                    return replay, False
            if expired_replay:
                raise QuoteConflict("The quote for this Idempotency-Key has expired.")

    async def get_quote(self, *, customer_id: UUID, reference: str) -> CustomerQuote:
        async with self.session.begin():
            quote = await self.repository.get_customer_quote(
                customer_id=customer_id,
                reference=reference,
            )
            if quote is None:
                raise CustomerCatalogueNotFound("Quote was not found.")
            now = datetime.now(timezone.utc)
            if self._expire_quote_if_needed(quote, now):
                await self.repository.save(quote)
            return quote

    @classmethod
    def _product_data(cls, product: Any, availability: dict[str, int] | None) -> dict[str, Any]:
        return {
            "id": product.id,
            "family_code": product.family.code,
            "family_name": product.family.name,
            "code": product.code,
            "name": product.name,
            "description": product.description,
            "currency": product.currency,
            "service_mode": product.service_mode,
            "denomination": product.denomination,
            "validity_days": product.validity_days,
            "validity_unit": product.validity_unit,
            "network_identifier": product.network_identifier,
            "meter_type": product.meter_type,
            "card_country": product.card_country,
            "card_format": product.card_format,
            "availability": (
                cls._availability_state(availability)
                if CataloguePurchaseService.supports_family(product.family.code)
                else "unsupported"
            ),
        }

    @staticmethod
    def _availability_state(availability: dict[str, int] | None) -> str:
        if availability is None or availability["active_provider_count"] == 0:
            return "unknown"
        if availability["available_count"] > 0:
            return "available"
        return "unavailable"

    @staticmethod
    def _page(items: list[Any], *, page: int, page_size: int, total: int) -> dict[str, Any]:
        return {
            "items": items,
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": (total + page_size - 1) // page_size,
        }

    @staticmethod
    def _validate_product_inputs(product: Any, payload: QuoteCreateRequest) -> None:
        if product.family.code == "gift_cards":
            if product.service_mode != "fixed_package":
                raise QuoteNotSupported(
                    "Gift-card quotes require an explicitly configured fixed-package customer price; "
                    "provider reference rates do not define a customer quote."
                )
            if payload.subtype is not None:
                raise QuoteNotSupported("Gift-card subtype pricing is not represented by the customer catalogue.")
            if (
                product.denomination is None
                or product.currency is None
                or product.card_format is None
                or product.card_country is None
            ):
                raise QuoteNotSupported(
                    "This gift-card product lacks a configured face value, face-value currency, card type, "
                    "or country."
                )
            if (
                payload.face_value is None
                or payload.face_value_currency is None
                or payload.card_type is None
                or payload.country is None
            ):
                raise InvalidQuoteInput(
                    "Gift-card quotes require face_value, face_value_currency, card_type, and country."
                )
            if payload.face_value != product.denomination:
                raise InvalidQuoteInput("face_value must match the configured product denomination.")
            if payload.face_value_currency != product.currency:
                raise InvalidQuoteInput("face_value_currency must match the configured product currency.")
            if payload.card_type.casefold() != product.card_format.casefold():
                raise InvalidQuoteInput("card_type must match the configured product card format.")
            if payload.country.casefold() != product.card_country.casefold():
                raise InvalidQuoteInput("country must match the configured product country.")
        elif any(
            value is not None
            for value in (payload.face_value, payload.face_value_currency, payload.card_type, payload.country, payload.subtype)
        ):
            raise InvalidQuoteInput("Gift-card details can be supplied only for gift-card products.")
        elif product.service_mode not in {"fixed_package", "amount_based"}:
            raise QuoteNotSupported(
                "Quotes are currently supported only for fixed-package and amount-based products."
            )
        elif product.family.code in {"data", "tv"} and product.service_mode != "fixed_package":
            raise QuoteNotSupported(
                f"{product.family.name} quotes require a fixed-package customer product."
            )

    @staticmethod
    def _normalize_idempotency_key(value: str) -> str:
        key = value.strip()
        if not key or len(key) > 128 or any(ord(char) < 33 or ord(char) > 126 for char in key):
            raise InvalidQuoteInput("Idempotency-Key must contain 1 to 128 visible ASCII characters.")
        return key

    @staticmethod
    def _request_fingerprint(payload: QuoteCreateRequest) -> str:
        body = {
            "product_id": str(payload.product_id),
            "currency": payload.currency,
            "face_value": str(payload.face_value) if payload.face_value is not None else None,
            "face_value_currency": payload.face_value_currency,
            "card_type": payload.card_type,
            "country": payload.country,
            "subtype": payload.subtype,
        }
        canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def _replay(quote: CustomerQuote, fingerprint: str) -> CustomerQuote:
        if quote.request_fingerprint != fingerprint:
            raise IdempotencyConflict("Idempotency-Key was already used for a different quote request.")
        return quote

    @classmethod
    def _expire_quote_if_needed(cls, quote: CustomerQuote, now: datetime) -> bool:
        if quote.status == "active" and cls._normalize_datetime(quote.expires_at) <= now:
            quote.status = "expired"
            quote.updated_at = now
            return True
        return False

    @staticmethod
    def _normalize_datetime(value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
