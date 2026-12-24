from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


class PublicFamilyResponse(BaseModel):
    id: UUID
    code: str
    name: str
    description: str | None
    product_count: int


class PublicFamilyPage(BaseModel):
    items: list[PublicFamilyResponse]
    page: int
    page_size: int
    total: int
    total_pages: int


class PublicProductResponse(BaseModel):
    id: UUID
    family_code: str
    family_name: str
    code: str
    name: str
    description: str | None
    currency: str | None
    service_mode: Literal["fixed_package", "amount_based", "rate_based"]
    denomination: Decimal | None
    validity_days: int | None
    validity_unit: str | None
    network_identifier: str | None
    meter_type: str | None
    card_country: str | None
    card_format: str | None
    availability: Literal["available", "unavailable", "unknown", "unsupported"]


class PublicProductPage(BaseModel):
    items: list[PublicProductResponse]
    page: int
    page_size: int
    total: int
    total_pages: int


class QuoteCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product_id: UUID
    currency: str = Field(min_length=3, max_length=3)
    face_value: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=4)
    face_value_currency: str | None = Field(default=None, min_length=3, max_length=3)
    card_type: str | None = Field(default=None, min_length=1, max_length=50)
    country: str | None = Field(default=None, min_length=1, max_length=100)
    subtype: str | None = Field(default=None, min_length=1, max_length=100)

    @field_validator("currency", "face_value_currency")
    @classmethod
    def normalize_currency(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip().upper()
        if not normalized.isalpha():
            raise ValueError("Currency must contain three alphabetic characters.")
        return normalized

    @field_validator("card_type", "country", "subtype")
    @classmethod
    def normalize_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("Value must not be blank.")
        return normalized


class QuoteResponse(BaseModel):
    reference: str
    product_id: UUID
    product_code: str
    product_name: str
    family_code: str
    family_name: str
    currency: str
    amount: Decimal
    price_revision: int
    face_value: Decimal | None
    face_value_currency: str | None
    card_type: str | None
    country: str | None
    status: Literal["active", "expired", "consumed"]
    created_at: datetime
    expires_at: datetime
    consumed_at: datetime | None = None
