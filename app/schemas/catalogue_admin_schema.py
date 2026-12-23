from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Generic, Literal, TypeVar
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


T = TypeVar("T")


class AdminSuccessResponse(BaseModel, Generic[T]):
    success: bool
    message: str
    data: T | None
    status_code: int


class AdminPage(BaseModel, Generic[T]):
    items: list[T]
    page: int
    page_size: int
    total: int
    total_pages: int


class ProductFamilyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, max_length=50, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    name: str = Field(min_length=1, max_length=150)
    description: str | None = Field(default=None, max_length=2000)
    sort_order: int = Field(default=0, ge=0)


class ProductFamilyUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=150)
    description: str | None = Field(default=None, max_length=2000)
    sort_order: int | None = Field(default=None, ge=0)
    is_active: bool | None = None


class ProductCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    family_id: UUID
    code: str = Field(min_length=1, max_length=100, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._:-]*$")
    name: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=2000)
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    service_mode: Literal["fixed_package", "amount_based", "rate_based"]
    is_active: bool = True
    sort_order: int = Field(default=0, ge=0)
    network_identifier: str | None = Field(default=None, max_length=120)
    denomination: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=4)
    validity_days: int | None = Field(default=None, gt=0)
    validity_unit: str | None = Field(default=None, max_length=30)
    meter_type: str | None = Field(default=None, max_length=50)
    service_identifier: str | None = Field(default=None, max_length=180)
    card_country: str | None = Field(default=None, max_length=100)
    card_format: str | None = Field(default=None, max_length=50)
    display_metadata: str | None = Field(default=None, max_length=4000)

    @field_validator("currency")
    @classmethod
    def normalize_currency(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip().upper()
        if not normalized.isalpha():
            raise ValueError("Currency must contain three alphabetic characters.")
        return normalized


class ProductUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    family_id: UUID | None = None
    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=2000)
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    service_mode: Literal["fixed_package", "amount_based", "rate_based"] | None = None
    is_active: bool | None = None
    sort_order: int | None = Field(default=None, ge=0)
    network_identifier: str | None = Field(default=None, max_length=120)
    denomination: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=4)
    validity_days: int | None = Field(default=None, gt=0)
    validity_unit: str | None = Field(default=None, max_length=30)
    meter_type: str | None = Field(default=None, max_length=50)
    service_identifier: str | None = Field(default=None, max_length=180)
    card_country: str | None = Field(default=None, max_length=100)
    card_format: str | None = Field(default=None, max_length=50)
    display_metadata: str | None = Field(default=None, max_length=4000)

    @field_validator("currency")
    @classmethod
    def normalize_currency(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip().upper()
        if not normalized.isalpha():
            raise ValueError("Currency must contain three alphabetic characters.")
        return normalized


class ProviderVariantAvailabilityUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_available: bool


class CatalogueDiscoveryMappingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product_id: UUID | None = None
    new_product: ProductCreate | None = None

    @model_validator(mode="after")
    def require_one_mapping_target(self) -> CatalogueDiscoveryMappingRequest:
        if (self.product_id is None) == (self.new_product is None):
            raise ValueError("Provide exactly one of product_id or new_product.")
        return self


class CatalogueDiscoveryRejectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=1000)


class ProviderProductCostObservationCreate(BaseModel):
    """Create an admin-configured estimate; verified evidence requires a separate review process."""

    model_config = ConfigDict(extra="forbid")

    variant_id: UUID
    amount: Decimal = Field(gt=0, max_digits=18, decimal_places=4)
    currency: str = Field(min_length=3, max_length=3)
    evidence_class: Literal["ADMIN_CONFIGURED"] = Field(
        default="ADMIN_CONFIGURED",
        description="Admin-entered estimate only; this request cannot assert verified evidence.",
    )
    source_reference: str = Field(
        min_length=1,
        max_length=500,
        description="Reference supplied for the estimate; it is not independently verified.",
    )
    effective_from: datetime
    effective_until: datetime | None = None
    expires_at: datetime | None = None

    @field_validator("currency")
    @classmethod
    def normalize_cost_currency(cls, value: str) -> str:
        normalized = value.strip().upper()
        if not normalized.isalpha():
            raise ValueError("Currency must contain three alphabetic characters.")
        return normalized

    @field_validator("effective_from", "effective_until", "expires_at")
    @classmethod
    def require_cost_timezone(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            raise ValueError("Cost observation dates must include a timezone.")
        return value

    @model_validator(mode="after")
    def validate_cost_dates(self) -> ProviderProductCostObservationCreate:
        if self.effective_until is not None and self.effective_until <= self.effective_from:
            raise ValueError("effective_until must be later than effective_from.")
        if self.expires_at is not None and self.expires_at <= self.effective_from:
            raise ValueError("expires_at must be later than effective_from.")
        return self


class SellingPriceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product_id: UUID
    currency: str = Field(min_length=3, max_length=3)
    pricing_method: Literal["fixed_amount", "fixed_fee", "percentage_markup", "giftcard_rate"]
    fixed_amount: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    fixed_fee: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    percentage: Decimal | None = Field(default=None, ge=0, le=100, max_digits=7, decimal_places=4)
    rate: Decimal | None = Field(default=None, ge=0, max_digits=18, decimal_places=8)
    effective_from: datetime
    effective_until: datetime | None = None
    evidence_note: str | None = Field(default=None, max_length=2000)

    @field_validator("currency")
    @classmethod
    def normalize_currency(cls, value: str) -> str:
        normalized = value.strip().upper()
        if not normalized.isalpha():
            raise ValueError("Currency must contain three alphabetic characters.")
        return normalized

    @field_validator("effective_from", "effective_until")
    @classmethod
    def require_timezone(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            raise ValueError("Effective dates must include a timezone.")
        return value

    @model_validator(mode="after")
    def validate_effective_range(self) -> SellingPriceCreate:
        if self.effective_until is not None and self.effective_until <= self.effective_from:
            raise ValueError("effective_until must be later than effective_from.")
        return self


class SellingPriceRevision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    currency: str | None = Field(default=None, min_length=3, max_length=3)
    pricing_method: Literal["fixed_amount", "fixed_fee", "percentage_markup", "giftcard_rate"]
    fixed_amount: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    fixed_fee: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    percentage: Decimal | None = Field(default=None, ge=0, le=100, max_digits=7, decimal_places=4)
    rate: Decimal | None = Field(default=None, ge=0, max_digits=18, decimal_places=8)
    effective_from: datetime
    effective_until: datetime | None = None
    evidence_note: str | None = Field(default=None, max_length=2000)

    @field_validator("currency")
    @classmethod
    def normalize_currency(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip().upper()
        if not normalized.isalpha():
            raise ValueError("Currency must contain three alphabetic characters.")
        return normalized

    @field_validator("effective_from", "effective_until")
    @classmethod
    def require_timezone(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            raise ValueError("Effective dates must include a timezone.")
        return value

    @model_validator(mode="after")
    def validate_effective_range(self) -> SellingPriceRevision:
        if self.effective_until is not None and self.effective_until <= self.effective_from:
            raise ValueError("effective_until must be later than effective_from.")
        return self


class CatalogueSyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_code: str = Field(min_length=1, max_length=50)
    family_code: Literal["airtime", "data", "electricity", "tv", "education", "gift_cards"]
    network: str | None = Field(default=None, min_length=1, max_length=120)


class FamilyResponse(BaseModel):
    id: UUID
    code: str
    name: str
    description: str | None
    is_active: bool
    sort_order: int
    product_count: int
    created_at: datetime
    updated_at: datetime


class ProductResponse(BaseModel):
    id: UUID
    family_id: UUID
    family_code: str
    family_name: str
    code: str
    name: str
    description: str | None
    currency: str | None
    service_mode: str
    is_active: bool
    sort_order: int
    network_identifier: str | None
    denomination: str | None
    validity_days: int | None
    validity_unit: str | None
    meter_type: str | None
    service_identifier: str | None
    card_country: str | None
    card_format: str | None
    display_metadata: str | None
    catalogue_origin: str = "legacy_unclassified"
    provider_variant_count: int
    selling_price_count: int
    created_at: datetime
    updated_at: datetime


class ProviderVariantResponse(BaseModel):
    id: UUID
    product_id: UUID
    product_code: str
    product_name: str
    family_id: UUID
    family_code: str
    provider_id: UUID
    provider_code: str
    provider_name: str
    provider_package_identifier: str
    provider_package_name: str | None
    provider_service_identifier: str | None
    provider_network_identifier: str | None
    source_metadata: dict[str, Any]
    is_available: bool
    priority: int
    last_synced_at: datetime | None
    sync_status: str
    sync_error: str | None
    created_at: datetime
    updated_at: datetime


class SellingPriceResponse(BaseModel):
    id: UUID
    product_id: UUID
    product_code: str
    product_name: str
    family_id: UUID
    family_code: str
    currency: str
    pricing_method: str
    fixed_amount: str | None
    fixed_fee: str | None
    percentage: str | None
    rate: str | None
    effective_from: datetime
    effective_until: datetime | None
    is_active: bool
    effective_status: str
    revision: int
    evidence_note: str | None
    created_by: UUID
    updated_by: UUID
    created_at: datetime
    updated_at: datetime


class SyncRunResponse(BaseModel):
    id: UUID
    provider_id: UUID | None
    provider_code: str | None
    provider_name: str | None
    product_family_id: UUID | None
    product_family_code: str | None
    product_family_name: str | None
    trigger_source: str
    initiated_by: UUID | None
    status: str
    started_at: datetime
    completed_at: datetime | None
    added_count: int
    updated_count: int
    deactivated_count: int
    error_summary: str | None
    failure_code: str | None = None


class SyncCapabilityResponse(BaseModel):
    provider_code: str
    family_code: str
    supported: bool
    implementation_status: str
    live_api_verified: bool
    reason: str | None = None
    runtime_configuration_ready: bool = False
    missing_configuration: list[str] = Field(default_factory=list)
    configuration_notes: list[str] = Field(default_factory=list)
