from __future__ import annotations

from typing import AsyncIterator
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.catalogue_repository import CatalogueRepository
from app.schemas.customer_catalogue_schema import (
    PublicFamilyPage,
    PublicProductPage,
    PublicProductResponse,
    QuoteCreateRequest,
    QuoteResponse,
)
from app.models.catalogue import CustomerQuote
from app.services.customer_catalogue_service import (
    CustomerCatalogueNotFound,
    CustomerCatalogueService,
    IdempotencyConflict,
    InvalidQuoteInput,
    QuoteConflict,
    QuoteNotSupported,
)


router = APIRouter(prefix="/catalogue", tags=["Customer Catalogue"])


async def get_customer_catalogue_session() -> AsyncIterator[AsyncSession]:
    from app.config.database import get_db

    async for session in get_db():
        yield session


async def get_customer_catalogue_service(
    session: AsyncSession = Depends(get_customer_catalogue_session),
) -> CustomerCatalogueService:
    return CustomerCatalogueService(session, CatalogueRepository(session))


def get_customer_id(request: Request) -> UUID:
    identity = getattr(request.state, "auth_user", None) or getattr(request.state, "user", None)
    if identity is None:
        raise HTTPException(status_code=401, detail="Authentication is required.")
    if getattr(identity, "identity_type", None) != "user":
        raise HTTPException(status_code=403, detail="A customer identity is required.")
    try:
        return UUID(str(getattr(identity, "user_id", "")))
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=401, detail="Customer identity is invalid.") from exc


@router.get("/families", response_model=PublicFamilyPage)
async def list_customer_product_families(
    customer_id: UUID = Depends(get_customer_id),
    service: CustomerCatalogueService = Depends(get_customer_catalogue_service),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    search: str | None = Query(default=None, max_length=100),
) -> dict:
    return await service.list_families(page=page, page_size=page_size, search=search)


@router.get("/products", response_model=PublicProductPage)
async def list_customer_products(
    customer_id: UUID = Depends(get_customer_id),
    service: CustomerCatalogueService = Depends(get_customer_catalogue_service),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    family_code: str | None = Query(default=None, min_length=1, max_length=50),
    search: str | None = Query(default=None, max_length=100),
) -> dict:
    return await service.list_products(
        page=page,
        page_size=page_size,
        family_code=family_code,
        search=search,
    )


@router.get("/products/{product_id}", response_model=PublicProductResponse)
async def get_customer_product(
    product_id: UUID,
    customer_id: UUID = Depends(get_customer_id),
    service: CustomerCatalogueService = Depends(get_customer_catalogue_service),
) -> dict:
    try:
        return await service.get_product(product_id)
    except CustomerCatalogueNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/quotes", response_model=QuoteResponse, status_code=201)
async def create_customer_quote(
    payload: QuoteCreateRequest,
    response: Response,
    customer_id: UUID = Depends(get_customer_id),
    service: CustomerCatalogueService = Depends(get_customer_catalogue_service),
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=128),
) -> dict:
    try:
        quote, created = await service.create_quote(
            customer_id=customer_id,
            payload=payload,
            idempotency_key=idempotency_key,
        )
    except CustomerCatalogueNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except QuoteConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (InvalidQuoteInput, QuoteNotSupported) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except IdempotencyConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not created:
        response.status_code = 200
    return _quote_data(quote)


@router.get("/quotes/{reference}", response_model=QuoteResponse)
async def get_customer_quote(
    reference: str,
    customer_id: UUID = Depends(get_customer_id),
    service: CustomerCatalogueService = Depends(get_customer_catalogue_service),
) -> dict:
    try:
        return _quote_data(await service.get_quote(customer_id=customer_id, reference=reference))
    except CustomerCatalogueNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def _quote_data(quote: CustomerQuote) -> dict:
    return {
        "reference": quote.reference,
        "product_id": quote.product_id,
        "product_code": quote.product_code,
        "product_name": quote.product_name,
        "family_code": quote.family_code,
        "family_name": quote.family_name,
        "currency": quote.currency,
        "amount": quote.amount,
        "price_revision": quote.price_revision,
        "face_value": quote.face_value,
        "face_value_currency": quote.face_value_currency,
        "card_type": quote.card_type,
        "country": quote.country,
        "status": "consumed" if quote.consumed_at is not None else quote.status,
        "created_at": quote.created_at,
        "expires_at": quote.expires_at,
        "consumed_at": quote.consumed_at,
    }
