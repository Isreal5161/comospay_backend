from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base


class ProductFamily(Base):
    __tablename__ = "product_families"

    __table_args__ = (
        UniqueConstraint("code", name="uq_product_families_code"),
        CheckConstraint("sort_order >= 0", name="ck_product_families_sort_order_non_negative"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4, index=True)
    code: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true", index=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc), nullable=False)

    products: Mapped[list["CustomerProduct"]] = relationship(back_populates="family")
    sync_runs: Mapped[list["CatalogSyncRun"]] = relationship(back_populates="product_family")


class CustomerProduct(Base):
    __tablename__ = "customer_products"

    __table_args__ = (
        UniqueConstraint("code", name="uq_customer_products_code"),
        CheckConstraint("sort_order >= 0", name="ck_customer_products_sort_order_non_negative"),
        CheckConstraint(
            "currency IS NULL OR (length(currency) = 3 AND currency = upper(currency))",
            name="ck_customer_products_currency_format",
        ),
        CheckConstraint("denomination IS NULL OR denomination > 0", name="ck_customer_products_denomination_positive"),
        CheckConstraint("validity_days IS NULL OR validity_days > 0", name="ck_customer_products_validity_positive"),
        CheckConstraint(
            "service_mode IN ('fixed_package', 'amount_based', 'rate_based')",
            name="ck_customer_products_service_mode",
        ),
        Index("ix_customer_products_family_active", "family_id", "is_active"),
        Index("ix_customer_products_family_network", "family_id", "network_identifier"),
        Index("ix_customer_products_currency_active", "currency", "is_active"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4, index=True)
    family_id: Mapped[UUID] = mapped_column(ForeignKey("product_families.id"), nullable=False, index=True)
    code: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    currency: Mapped[str | None] = mapped_column(String(10), nullable=True, index=True)
    service_mode: Mapped[str] = mapped_column(String(30), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true", index=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    network_identifier: Mapped[str | None] = mapped_column(String(120), nullable=True)
    denomination: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    validity_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    validity_unit: Mapped[str | None] = mapped_column(String(30), nullable=True)
    meter_type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    service_identifier: Mapped[str | None] = mapped_column(String(180), nullable=True)
    card_country: Mapped[str | None] = mapped_column(String(100), nullable=True)
    card_format: Mapped[str | None] = mapped_column(String(50), nullable=True)
    display_metadata: Mapped[str | None] = mapped_column(Text, nullable=True)
    catalogue_origin: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="admin_created",
        server_default="legacy_unclassified",
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc), nullable=False)

    family: Mapped["ProductFamily"] = relationship(back_populates="products")
    variants: Mapped[list["ProviderProductVariant"]] = relationship(back_populates="product")
    selling_prices: Mapped[list["CustomerSellingPrice"]] = relationship(back_populates="product")


class ProviderProductVariant(Base):
    __tablename__ = "provider_product_variants"

    __table_args__ = (
        UniqueConstraint(
            "product_id",
            "provider_id",
            "provider_package_identifier",
            name="uq_provider_product_variant_mapping",
        ),
        CheckConstraint("priority >= 0", name="ck_provider_product_variant_priority_non_negative"),
        CheckConstraint(
            "sync_status IN ('never_synced', 'pending', 'succeeded', 'failed', 'unavailable')",
            name="ck_provider_product_variant_sync_status",
        ),
        Index("ix_provider_product_variant_provider_available", "provider_id", "is_available"),
        Index("ix_provider_product_variant_product_priority", "product_id", "priority"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4, index=True)
    product_id: Mapped[UUID] = mapped_column(ForeignKey("customer_products.id"), nullable=False, index=True)
    provider_id: Mapped[UUID] = mapped_column(ForeignKey("providers.id"), nullable=False, index=True)
    provider_package_identifier: Mapped[str] = mapped_column(String(255), nullable=False)
    provider_package_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    provider_service_identifier: Mapped[str | None] = mapped_column(String(180), nullable=True)
    provider_network_identifier: Mapped[str | None] = mapped_column(String(180), nullable=True)
    provider_category_metadata: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_available: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true", index=True)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sync_status: Mapped[str] = mapped_column(String(30), nullable=False, default="never_synced", server_default="never_synced")
    sync_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc), nullable=False)

    product: Mapped["CustomerProduct"] = relationship(back_populates="variants")
    provider: Mapped["Provider"] = relationship(back_populates="catalogue_variants")


class CustomerSellingPrice(Base):
    __tablename__ = "customer_selling_prices"

    __table_args__ = (
        UniqueConstraint("product_id", "currency", "revision", name="uq_customer_selling_price_revision"),
        CheckConstraint("effective_until IS NULL OR effective_until > effective_from", name="ck_customer_selling_price_effective_range"),
        CheckConstraint(
            "length(currency) = 3 AND currency = upper(currency)",
            name="ck_customer_selling_prices_currency_format",
        ),
        CheckConstraint(
            "pricing_method IN ('fixed_amount', 'fixed_fee', 'percentage_markup', 'giftcard_rate')",
            name="ck_customer_selling_price_method",
        ),
        CheckConstraint("fixed_amount IS NULL OR fixed_amount >= 0", name="ck_customer_selling_price_fixed_amount_non_negative"),
        CheckConstraint("fixed_fee IS NULL OR fixed_fee >= 0", name="ck_customer_selling_price_fixed_fee_non_negative"),
        CheckConstraint("percentage IS NULL OR (percentage >= 0 AND percentage <= 100)", name="ck_customer_selling_price_percentage_range"),
        CheckConstraint("rate IS NULL OR rate >= 0", name="ck_customer_selling_price_rate_non_negative"),
        CheckConstraint("revision >= 1", name="ck_customer_selling_price_revision_positive"),
        CheckConstraint(
            "(pricing_method = 'fixed_amount' AND fixed_amount > 0 AND fixed_fee IS NULL AND percentage IS NULL AND rate IS NULL)"
            " OR (pricing_method = 'fixed_fee' AND fixed_fee IS NOT NULL AND fixed_amount IS NULL AND percentage IS NULL AND rate IS NULL)"
            " OR (pricing_method = 'percentage_markup' AND percentage IS NOT NULL AND percentage >= 0 AND fixed_amount IS NULL AND fixed_fee IS NULL AND rate IS NULL)"
            " OR (pricing_method = 'giftcard_rate' AND rate IS NOT NULL AND rate > 0 AND fixed_amount IS NULL AND fixed_fee IS NULL AND percentage IS NULL)",
            name="ck_customer_selling_price_method_values",
        ),
        Index("ix_customer_selling_price_product_currency_active", "product_id", "currency", "is_active"),
        Index("ix_customer_selling_price_effective", "product_id", "currency", "effective_from", "effective_until"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4, index=True)
    product_id: Mapped[UUID] = mapped_column(ForeignKey("customer_products.id"), nullable=False, index=True)
    currency: Mapped[str] = mapped_column(String(10), nullable=False)
    pricing_method: Mapped[str] = mapped_column(String(30), nullable=False)
    fixed_amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    fixed_fee: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    percentage: Mapped[Decimal | None] = mapped_column(Numeric(7, 4), nullable=True)
    rate: Mapped[Decimal | None] = mapped_column(Numeric(18, 8), nullable=True)
    effective_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    effective_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true", index=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    evidence_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[UUID] = mapped_column(ForeignKey("admins.id"), nullable=False)
    updated_by: Mapped[UUID] = mapped_column(ForeignKey("admins.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc), nullable=False)

    product: Mapped["CustomerProduct"] = relationship(back_populates="selling_prices")


class CustomerQuote(Base):
    __tablename__ = "customer_quotes"

    __table_args__ = (
        UniqueConstraint("reference", name="uq_customer_quotes_reference"),
        UniqueConstraint("customer_id", "idempotency_key", name="uq_customer_quotes_customer_idempotency"),
        CheckConstraint("length(currency) = 3 AND currency = upper(currency)", name="ck_customer_quotes_currency"),
        CheckConstraint("amount > 0", name="ck_customer_quotes_amount_positive"),
        CheckConstraint("price_revision >= 1", name="ck_customer_quotes_price_revision_positive"),
        CheckConstraint("status IN ('active', 'expired')", name="ck_customer_quotes_status"),
        CheckConstraint("expires_at > created_at", name="ck_customer_quotes_expiry"),
        CheckConstraint(
            "(consumed_at IS NULL AND purchase_transaction_reference IS NULL) OR "
            "(consumed_at IS NOT NULL AND purchase_transaction_reference IS NOT NULL)",
            name="ck_customer_quotes_consumption_pair",
        ),
        CheckConstraint("face_value IS NULL OR face_value > 0", name="ck_customer_quotes_face_value_positive"),
        CheckConstraint(
            "face_value_currency IS NULL OR "
            "(length(face_value_currency) = 3 AND face_value_currency = upper(face_value_currency))",
            name="ck_customer_quotes_face_value_currency",
        ),
        Index("ix_customer_quotes_customer_created", "customer_id", "created_at"),
        Index("ix_customer_quotes_status_expiry", "status", "expires_at"),
        UniqueConstraint("purchase_transaction_reference", name="uq_customer_quotes_purchase_transaction"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4, index=True)
    reference: Mapped[str] = mapped_column(String(64), nullable=False)
    customer_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True)
    product_id: Mapped[UUID] = mapped_column(ForeignKey("customer_products.id", ondelete="RESTRICT"), nullable=False, index=True)
    selling_price_id: Mapped[UUID] = mapped_column(ForeignKey("customer_selling_prices.id", ondelete="RESTRICT"), nullable=False)
    product_code: Mapped[str] = mapped_column(String(100), nullable=False)
    product_name: Mapped[str] = mapped_column(String(255), nullable=False)
    family_code: Mapped[str] = mapped_column(String(50), nullable=False)
    family_name: Mapped[str] = mapped_column(String(150), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    price_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    face_value: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    face_value_currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    card_type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    country: Mapped[str | None] = mapped_column(String(100), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active", server_default="active")
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    purchase_transaction_reference: Mapped[str | None] = mapped_column(String(100), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc), nullable=False)


class CatalogSyncRun(Base):
    __tablename__ = "catalog_sync_runs"

    __table_args__ = (
        CheckConstraint(
            "status IN ('running', 'succeeded', 'succeeded_with_errors', 'failed')",
            name="ck_catalog_sync_runs_status",
        ),
        CheckConstraint("added_count >= 0", name="ck_catalog_sync_runs_added_count_non_negative"),
        CheckConstraint("updated_count >= 0", name="ck_catalog_sync_runs_updated_count_non_negative"),
        CheckConstraint("deactivated_count >= 0", name="ck_catalog_sync_runs_deactivated_count_non_negative"),
        Index("ix_catalog_sync_runs_provider_status", "provider_id", "status"),
        Index("ix_catalog_sync_runs_family_started", "product_family_id", "started_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4, index=True)
    provider_id: Mapped[UUID | None] = mapped_column(ForeignKey("providers.id"), nullable=True, index=True)
    provider_code_snapshot: Mapped[str | None] = mapped_column(String(100), nullable=True)
    provider_name_snapshot: Mapped[str | None] = mapped_column(String(255), nullable=True)
    product_family_id: Mapped[UUID | None] = mapped_column(ForeignKey("product_families.id"), nullable=True, index=True)
    trigger_source: Mapped[str] = mapped_column(String(50), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="running", server_default="running")
    added_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    updated_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    deactivated_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    error_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    failure_code: Mapped[str | None] = mapped_column(String(50), nullable=True)
    initiated_by: Mapped[UUID | None] = mapped_column(ForeignKey("admins.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)

    product_family: Mapped["ProductFamily | None"] = relationship(back_populates="sync_runs")
    provider: Mapped["Provider | None"] = relationship(back_populates="catalogue_sync_runs")
    initiator: Mapped["Admin | None"] = relationship(back_populates="catalogue_sync_runs")


class ProviderProductDiscovery(Base):
    __tablename__ = "provider_product_discoveries"

    __table_args__ = (
        UniqueConstraint(
            "provider_id",
            "product_family_id",
            "provider_package_identifier",
            name="uq_provider_product_discovery_identity",
        ),
        CheckConstraint(
            "status IN ('awaiting_review', 'mapped', 'rejected')",
            name="ck_provider_product_discovery_status",
        ),
        Index(
            "ix_provider_product_discovery_status_seen",
            "status",
            "last_seen_at",
        ),
        Index(
            "ix_provider_product_discovery_provider_family",
            "provider_id",
            "product_family_id",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    provider_id: Mapped[UUID] = mapped_column(ForeignKey("providers.id"), nullable=False)
    product_family_id: Mapped[UUID] = mapped_column(ForeignKey("product_families.id"), nullable=False)
    provider_package_identifier: Mapped[str] = mapped_column(String(255), nullable=False)
    provider_package_name: Mapped[str] = mapped_column(String(255), nullable=False)
    provider_service_identifier: Mapped[str | None] = mapped_column(String(180), nullable=True)
    provider_network_identifier: Mapped[str | None] = mapped_column(String(180), nullable=True)
    network_identifier: Mapped[str | None] = mapped_column(String(120), nullable=True)
    service_mode: Mapped[str] = mapped_column(String(30), nullable=False)
    currency: Mapped[str | None] = mapped_column(String(10), nullable=True)
    denomination: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    validity_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    card_country: Mapped[str | None] = mapped_column(String(100), nullable=True)
    card_format: Mapped[str | None] = mapped_column(String(50), nullable=True)
    source_metadata: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    is_available: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="awaiting_review", server_default="awaiting_review")
    mapped_product_id: Mapped[UUID | None] = mapped_column(ForeignKey("customer_products.id"), nullable=True)
    reviewed_by: Mapped[UUID | None] = mapped_column(ForeignKey("admins.id"), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc), nullable=False)

    provider: Mapped["Provider"] = relationship()
    product_family: Mapped["ProductFamily"] = relationship()
    mapped_product: Mapped["CustomerProduct | None"] = relationship()


class CatalogueMappingEvent(Base):
    __tablename__ = "catalogue_mapping_events"

    __table_args__ = (
        CheckConstraint(
            "action IN ('mapped', 'remapped', 'rejected', 'reopened')",
            name="ck_catalogue_mapping_event_action",
        ),
        Index("ix_catalogue_mapping_event_discovery_created", "discovery_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    discovery_id: Mapped[UUID] = mapped_column(
        ForeignKey("provider_product_discoveries.id", ondelete="RESTRICT"),
        nullable=False,
    )
    action: Mapped[str] = mapped_column(String(20), nullable=False)
    previous_product_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("customer_products.id", ondelete="RESTRICT"),
        nullable=True,
    )
    new_product_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("customer_products.id", ondelete="RESTRICT"),
        nullable=True,
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    admin_id: Mapped[UUID] = mapped_column(ForeignKey("admins.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)


class ProviderProductCostObservation(Base):
    __tablename__ = "provider_product_cost_observations"

    __table_args__ = (
        CheckConstraint(
            "evidence_class IN ('VERIFIED_ACTUAL', 'VERIFIED_CONTRACTUAL', 'ADMIN_CONFIGURED', 'UNAVAILABLE')",
            name="ck_provider_product_cost_evidence_class",
        ),
        CheckConstraint(
            "(evidence_class = 'UNAVAILABLE' AND cost_amount IS NULL) OR "
            "(evidence_class != 'UNAVAILABLE' AND cost_amount > 0)",
            name="ck_provider_product_cost_amount",
        ),
        CheckConstraint(
            "effective_until IS NULL OR effective_until > effective_from",
            name="ck_provider_product_cost_effective_range",
        ),
        CheckConstraint(
            "length(currency) = 3 AND currency = upper(currency)",
            name="ck_provider_product_cost_currency",
        ),
        Index(
            "ix_provider_product_cost_product_provider_effective",
            "customer_product_id",
            "provider_id",
            "effective_from",
        ),
        Index(
            "ix_provider_product_cost_variant_observed",
            "provider_variant_id",
            "observed_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    provider_id: Mapped[UUID] = mapped_column(ForeignKey("providers.id"), nullable=False)
    provider_variant_id: Mapped[UUID | None] = mapped_column(ForeignKey("provider_product_variants.id"), nullable=True)
    customer_product_id: Mapped[UUID] = mapped_column(ForeignKey("customer_products.id"), nullable=False)
    service_category: Mapped[str] = mapped_column(String(50), nullable=False)
    provider_product_identifier: Mapped[str] = mapped_column(String(255), nullable=False)
    network_identifier: Mapped[str | None] = mapped_column(String(180), nullable=True)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    cost_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    evidence_class: Mapped[str] = mapped_column(String(30), nullable=False)
    source_reference: Mapped[str | None] = mapped_column(String(500), nullable=True)
    effective_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    effective_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[UUID] = mapped_column(ForeignKey("admins.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)

    provider: Mapped["Provider"] = relationship()
    variant: Mapped["ProviderProductVariant | None"] = relationship()
    customer_product: Mapped["CustomerProduct"] = relationship()
