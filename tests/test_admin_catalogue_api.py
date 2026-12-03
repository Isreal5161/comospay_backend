from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.database.base import Base
from app.integrations.airtime.exceptions import NoProviderAvailableError
from app.models import Admin, CatalogSyncRun, CustomerProduct, CustomerSellingPrice, ProductFamily, Provider
from app.models.audit_log import AuditLog
from app.models.provider_acquisition_cost import ProviderAcquisitionCost, ProviderCostSnapshot
from app.models.catalogue import ProviderProductVariant
from app.middleware.admin_middleware import AdminMiddleware
from app.middleware.auth_middleware import AuthMiddleware
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.catalogue_repository import CatalogueRepository
from app.schemas.catalogue_admin_schema import (
    CatalogueSyncRequest,
    ProductCreate,
    ProductFamilyCreate,
    ProductFamilyUpdate,
    ProductUpdate,
    SellingPriceCreate,
)
from app.services.admin.catalogue import CatalogueAdministrationService
from app.services.catalogue_service import CustomerSellingPriceService
from app.services.catalogue_sync_service import CatalogueSyncService
from app.services.auth.session_service import SessionService
from app.services.auth.token_service import TokenService
from app.routes import admin_routes


@pytest_asyncio.fixture
async def catalogue_admin_session():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as connection:
        await connection.run_sync(
            lambda sync_connection: Base.metadata.create_all(
                sync_connection,
                tables=[
                    Admin.__table__,
                    Provider.__table__,
                    ProductFamily.__table__,
                    CustomerProduct.__table__,
                    ProviderProductVariant.__table__,
                    CustomerSellingPrice.__table__,
                    CatalogSyncRun.__table__,
                    ProviderAcquisitionCost.__table__,
                    ProviderCostSnapshot.__table__,
                    AuditLog.__table__,
                ],
            )
        )
    factory = async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    async with factory() as session:
        yield session
    await engine.dispose()


@pytest_asyncio.fixture
async def catalogue_admin_service(catalogue_admin_session):
    repository = CatalogueRepository(catalogue_admin_session)
    audit_repository = AuditLogRepository(catalogue_admin_session)
    price_service = CustomerSellingPriceService(
        catalogue_admin_session,
        repository,
        audit_repository=audit_repository,
    )
    sync_service = CatalogueSyncService(
        catalogue_admin_session,
        repository=repository,
    )
    return CatalogueAdministrationService(
        session=catalogue_admin_session,
        repository=repository,
        audit_repository=audit_repository,
        selling_price_service=price_service,
        sync_service=sync_service,
    )


async def _seed_admin(session) -> Admin:
    admin = Admin(
        email="catalogue-admin@example.com",
        username="catalogue-admin",
        role="admin",
        status="active",
        is_active=True,
    )
    session.add(admin)
    await session.flush()
    await session.commit()
    return admin


@pytest.mark.asyncio
async def test_catalogue_admin_family_and_product_lifecycle(catalogue_admin_session, catalogue_admin_service):
    admin = await _seed_admin(catalogue_admin_session)

    family = await catalogue_admin_service.create_family(
        admin_id=admin.id,
        payload=ProductFamilyCreate(code="data", name="Data", description="Data bundles"),
        request_id="phase3-family-test",
    )
    assert family["code"] == "data"

    family_id = catalogue_admin_service.repository.get_family_by_code
    created_family = await family_id("data")
    assert created_family is not None
    await catalogue_admin_session.commit()

    updated = await catalogue_admin_service.update_family(
        created_family.id,
        admin_id=admin.id,
        payload=ProductFamilyUpdate(name="Mobile Data", is_active=True),
        request_id="phase3-family-update",
    )
    assert updated["name"] == "Mobile Data"
    await catalogue_admin_session.commit()

    product = await catalogue_admin_service.create_product(
        admin_id=admin.id,
        payload=ProductCreate(
            family_id=created_family.id,
            code="mtn-1gb",
            name="MTN 1GB",
            currency="NGN",
            service_mode="fixed_package",
            denomination=Decimal("1000"),
            validity_days=30,
            network_identifier="mtn",
        ),
        request_id="phase3-product-test",
    )
    assert product["code"] == "mtn-1gb"
    assert product["currency"] == "NGN"

    created_product = await catalogue_admin_service.repository.get_product_by_code("mtn-1gb")
    assert created_product is not None
    await catalogue_admin_session.commit()
    updated_product = await catalogue_admin_service.update_product(
        created_product.id,
        admin_id=admin.id,
        payload=ProductUpdate(name="MTN 1GB Bundle", is_active=False),
        request_id="phase3-product-update",
    )
    assert updated_product["name"] == "MTN 1GB Bundle"
    assert updated_product["is_active"] is False


@pytest.mark.asyncio
async def test_catalogue_admin_variant_availability_and_duplicate_identity(catalogue_admin_session, catalogue_admin_service):
    admin = await _seed_admin(catalogue_admin_session)
    family = ProductFamily(code="data", name="Data", is_active=True)
    product = CustomerProduct(
        family=family,
        code="data-1",
        name="Data 1",
        currency="NGN",
        service_mode="fixed_package",
        is_active=True,
    )
    provider = Provider(code="aidapay", name="AidaPay", category="data", is_active=True, status="active")
    variant = ProviderProductVariant(
        product=product,
        provider=provider,
        provider_package_identifier="mtndata-1",
        provider_package_name="MTN 1GB",
        is_available=True,
        sync_status="succeeded",
    )
    catalogue_admin_session.add_all([family, product, provider, variant])
    await catalogue_admin_session.flush()
    await catalogue_admin_session.commit()

    result = await catalogue_admin_service.update_variant_availability(
        variant.id,
        admin_id=admin.id,
        is_available=False,
        request_id="phase3-variant-test",
    )
    assert result["is_available"] is False
    assert result["provider_package_identifier"] == "mtndata-1"


@pytest.mark.asyncio
async def test_catalogue_admin_sync_capabilities_and_price_overlap(catalogue_admin_session, catalogue_admin_service):
    admin = await _seed_admin(catalogue_admin_session)
    family = ProductFamily(code="data", name="Data", is_active=True)
    product = CustomerProduct(
        family=family,
        code="data-1",
        name="Data 1",
        currency="NGN",
        service_mode="fixed_package",
        is_active=True,
    )
    catalogue_admin_session.add_all([family, product])
    await catalogue_admin_session.flush()
    await catalogue_admin_session.commit()

    capabilities = await catalogue_admin_service.sync_capabilities()
    aidapay_data = next(
        item for item in capabilities
        if item["provider_code"] == "aidapay" and item["family_code"] == "data"
    )
    sogo_gift_cards = next(
        item for item in capabilities
        if item["provider_code"] == "sogo" and item["family_code"] == "gift_cards"
    )
    sogo_data = next(
        item for item in capabilities
        if item["provider_code"] == "sogo" and item["family_code"] == "data"
    )
    clubconnect = next(
        item for item in capabilities
        if item["provider_code"] == "clubconnect" and item["family_code"] == "data"
    )
    assert aidapay_data["supported"] is True
    assert sogo_gift_cards["supported"] is True
    assert sogo_gift_cards["implementation_status"] == "verified implementation"
    assert sogo_gift_cards["live_api_verified"] is False
    assert sogo_data["supported"] is False
    assert clubconnect["supported"] is False

    now = datetime.now(timezone.utc)
    payload = SellingPriceCreate(
        product_id=product.id,
        currency="NGN",
        pricing_method="fixed_amount",
        fixed_amount=Decimal("1200"),
        effective_from=now,
    )
    first = await catalogue_admin_service.create_price(
        admin_id=admin.id,
        payload=payload,
        request_id="phase3-price-test",
    )
    assert first["currency"] == "NGN"
    assert first["effective_status"] == "current"
    await catalogue_admin_session.commit()

    overlapping = SellingPriceCreate(
        product_id=product.id,
        currency="NGN",
        pricing_method="fixed_amount",
        fixed_amount=Decimal("1300"),
        effective_from=now,
    )
    with pytest.raises(ValueError, match="overlaps"):
        await catalogue_admin_service.create_price(
            admin_id=admin.id,
            payload=overlapping,
            request_id="phase3-overlap-test",
        )


@pytest.mark.asyncio
async def test_catalogue_admin_rejects_unsupported_sync(catalogue_admin_service):
    assert catalogue_admin_service.sync_service.supports_catalogue_sync("clubconnect", "data") is False
    assert "deferred" in catalogue_admin_service.sync_service.unsupported_capability_message(
        "clubconnect",
        "data",
    ).lower()
    assert catalogue_admin_service.sync_service.supports_catalogue_sync("vtung", "airtime") is False


def test_source_metadata_sanitizer_removes_normalized_nested_credentials():
    raw = json.dumps(
        {
            "apiKey": "camel-api-secret",
            "api_key": "snake-api-secret",
            "api-key": "kebab-api-secret",
            "authorizationHeader": "authorization-secret",
            "password": "password-secret",
            "catalogueLabel": "Airtime bundle",
            "nested": [
                {
                    "clientSecret": "client-secret",
                    "provider.credentials": "provider-secret",
                    "refresh-token": "refresh-secret",
                    "description": "Safe description",
                }
            ],
        }
    )

    sanitized = CatalogueAdministrationService._safe_source_metadata(raw)
    serialized = json.dumps(sanitized)

    for secret in (
        "camel-api-secret",
        "snake-api-secret",
        "kebab-api-secret",
        "authorization-secret",
        "password-secret",
        "client-secret",
        "provider-secret",
        "refresh-secret",
    ):
        assert secret not in serialized
    assert sanitized["catalogueLabel"] == "Airtime bundle"
    assert sanitized["nested"][0]["description"] == "Safe description"


@pytest.mark.asyncio
async def test_family_list_batches_product_counts(catalogue_admin_session, catalogue_admin_service, monkeypatch):
    catalogue_admin_session.add_all(
        [
            ProductFamily(code=f"family-{index}", name=f"Family {index}", is_active=True)
            for index in range(5)
        ]
    )
    await catalogue_admin_session.commit()
    original = catalogue_admin_service.repository.count_products_by_family
    calls = 0

    async def count_once(family_ids):
        nonlocal calls
        calls += 1
        return await original(family_ids)

    monkeypatch.setattr(catalogue_admin_service.repository, "count_products_by_family", count_once)

    result = await catalogue_admin_service.list_families(page=1, page_size=20, is_active=None)

    assert len(result["items"]) == 5
    assert all(item["product_count"] == 0 for item in result["items"])
    assert calls == 1


@pytest.mark.asyncio
async def test_selling_price_service_rejects_non_increasing_effective_range(
    catalogue_admin_session,
    catalogue_admin_service,
):
    admin = await _seed_admin(catalogue_admin_session)
    family = ProductFamily(code="range-data", name="Data", is_active=True)
    product = CustomerProduct(
        family=family,
        code="range-data-1",
        name="Data 1",
        currency="NGN",
        service_mode="fixed_package",
        is_active=True,
    )
    catalogue_admin_session.add_all([family, product])
    await catalogue_admin_session.commit()
    effective_from = datetime.now(timezone.utc)

    with pytest.raises(ValueError, match="effective_until must be later"):
        await catalogue_admin_service.selling_price_service.create_price(
            admin_id=admin.id,
            product_id=product.id,
            currency="NGN",
            pricing_method="fixed_amount",
            fixed_amount=Decimal("1000"),
            effective_from=effective_from,
            effective_until=effective_from,
        )

    assert await catalogue_admin_session.scalar(
        select(func.count()).select_from(CustomerSellingPrice)
    ) == 0


@pytest.mark.asyncio
async def test_admin_catalogue_routes_enforce_identity_roles_and_response_contracts(
    catalogue_admin_session,
    catalogue_admin_service,
    monkeypatch,
    caplog,
):
    admin = await _seed_admin(catalogue_admin_session)
    auditor = Admin(
        email="catalogue-auditor@example.com",
        username="catalogue-auditor",
        role="auditor",
        status="active",
        is_active=True,
    )
    family = ProductFamily(code="route-data", name="Route Data", is_active=True)
    product = CustomerProduct(
        family=family,
        code="route-data-1",
        name="Route Data 1",
        currency="NGN",
        service_mode="fixed_package",
        is_active=True,
    )
    provider = Provider(
        code="aidapay",
        name="AidaPay",
        category="airtime",
        status="active",
        is_active=True,
    )
    catalogue_admin_session.add_all([auditor, family, product, provider])
    await catalogue_admin_session.commit()
    admin_id = admin.id
    auditor_id = auditor.id
    family_id = family.id
    product_id = product.id
    provider_id = provider.id

    claims_by_token = {}
    for token, identity_type, identity_id, role, email in (
        ("admin-token", "admin", admin_id, "admin", admin.email),
        ("auditor-token", "admin", auditor_id, "auditor", auditor.email),
        ("customer-token", "user", uuid4(), "user", "customer@example.test"),
    ):
        claims_by_token[token] = {
            "type": "access",
            "session_id": f"session-{token}",
            "user_id": str(identity_id),
            "sub": str(identity_id),
            "identity_type": identity_type,
            "role": role,
            "email": email,
            "exp": 9999999999,
        }

    def validate_token(self, token, *, expected_type=None):
        return claims_by_token[token]

    async def check_revoked_token(self, *, token, fail_closed=False):
        return False

    async def validate_session(self, *, session_id):
        token = session_id.removeprefix("session-")
        return {"user_id": claims_by_token[token]["user_id"]}

    async def get_current_admin(self, admin_id):
        async with async_sessionmaker(bind=catalogue_admin_session.bind)() as auth_session:
            return await auth_session.get(Admin, admin_id)

    class RouteProviderManager:
        def __init__(self):
            self.records = [{"provider_name": "MTN", "provider_code": "mtn"}]
            self.failure: Exception | None = None

        async def execute(self, operation, *, preferred_provider=None, **kwargs):
            if self.failure is not None:
                raise self.failure
            assert operation == "fetch_supported_networks"
            return {
                "provider": preferred_provider,
                "data": {"success": True, "data": self.records},
            }

    monkeypatch.setattr(TokenService, "validate_token", validate_token)
    monkeypatch.setattr(TokenService, "check_revoked_token", check_revoked_token)
    monkeypatch.setattr(SessionService, "validate_session", validate_session)
    monkeypatch.setattr(AdminMiddleware, "_get_current_admin", get_current_admin)

    app = FastAPI()
    app.include_router(admin_routes.router)
    app.add_middleware(AdminMiddleware)
    app.add_middleware(AuthMiddleware, public_paths=["/health"])

    async def override_catalogue_service():
        try:
            yield catalogue_admin_service
        finally:
            if catalogue_admin_session.in_transaction():
                await catalogue_admin_session.rollback()

    app.dependency_overrides[admin_routes.get_catalogue_administration_service] = override_catalogue_service
    provider_manager = RouteProviderManager()
    catalogue_admin_service.sync_service = CatalogueSyncService(
        catalogue_admin_session,
        provider_manager=provider_manager,
    )
    invalid_at = datetime.now(timezone.utc).isoformat()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        unauthenticated = await client.get("/admin/catalogue/families")
        customer = await client.get(
            "/admin/catalogue/families",
            headers={"Authorization": "Bearer customer-token"},
        )
        read_only = await client.get(
            "/admin/catalogue/families",
            headers={"Authorization": "Bearer auditor-token"},
        )
        denied_mutation = await client.post(
            "/admin/catalogue/families",
            headers={"Authorization": "Bearer auditor-token"},
            json={"code": "auditor-created", "name": "Forbidden"},
        )
        created = await client.post(
            "/admin/catalogue/families",
            headers={"Authorization": "Bearer admin-token"},
            json={"code": "admin-created", "name": "Authorized"},
        )
        family_detail = await client.get(
            f"/admin/catalogue/families/{family_id}",
            headers={"Authorization": "Bearer admin-token"},
        )
        product_list = await client.get(
            "/admin/catalogue/products",
            headers={"Authorization": "Bearer admin-token"},
        )
        product_detail = await client.get(
            f"/admin/catalogue/products/{product_id}",
            headers={"Authorization": "Bearer admin-token"},
        )
        variants = await client.get(
            "/admin/catalogue/variants",
            headers={"Authorization": "Bearer admin-token"},
        )
        capabilities = await client.get(
            "/admin/catalogue/sync/capabilities",
            headers={"Authorization": "Bearer admin-token"},
        )
        sync_runs = await client.get(
            "/admin/catalogue/sync-runs",
            headers={"Authorization": "Bearer admin-token"},
        )
        unconfigured_provider_sync = await client.post(
            "/admin/catalogue/sync",
            headers={"Authorization": "Bearer admin-token"},
            json={"provider_code": "VTUGate", "family_code": "airtime"},
        )
        prices = await client.get(
            "/admin/catalogue/prices",
            headers={"Authorization": "Bearer admin-token"},
        )
        price_created = await client.post(
            "/admin/catalogue/prices",
            headers={"Authorization": "Bearer admin-token"},
            json={
                "product_id": str(product_id),
                "currency": "NGN",
                "pricing_method": "fixed_amount",
                "fixed_amount": "1200.00",
                "effective_from": datetime.now(timezone.utc).isoformat(),
            },
        )
        current_price = await client.get(
            f"/admin/catalogue/products/{product_id}/prices/current?currency=NGN",
            headers={"Authorization": "Bearer admin-token"},
        )
        successful_sync = await client.post(
            "/admin/catalogue/sync",
            headers={"Authorization": "Bearer admin-token"},
            json={"provider_code": "aidapay", "family_code": "airtime"},
        )
        provider_manager.records = [
            {"provider_name": "MTN", "provider_code": "mtn-new"},
            {"provider_name": "Missing identifier"},
        ]
        partial_sync = await client.post(
            "/admin/catalogue/sync",
            headers={"Authorization": "Bearer admin-token"},
            json={"provider_code": "aidapay", "family_code": "airtime"},
        )
        provider_manager.records = []
        failed_sync = await client.post(
            "/admin/catalogue/sync",
            headers={"Authorization": "Bearer admin-token"},
            json={"provider_code": "aidapay", "family_code": "airtime"},
        )
        provider_manager.failure = NoProviderAvailableError("api_key=provider-secret-must-not-leak")
        credential_failure = await client.post(
            "/admin/catalogue/sync",
            headers={"Authorization": "Bearer admin-token"},
            json={"provider_code": "aidapay", "family_code": "airtime"},
        )
        provider_manager.failure = None
        unsupported_sync = await client.post(
            "/admin/catalogue/sync",
            headers={"Authorization": "Bearer admin-token"},
            json={"provider_code": "clubconnect", "family_code": "data"},
        )
        await catalogue_admin_session.commit()
        airtime_family = await catalogue_admin_service.repository.get_family_by_code("airtime")
        catalogue_admin_session.add(
            CatalogSyncRun(
                provider_id=provider_id,
                product_family_id=airtime_family.id,
                trigger_source="admin",
                status="running",
                initiated_by=admin_id,
            )
        )
        await catalogue_admin_session.commit()
        overlapping_sync = await client.post(
            "/admin/catalogue/sync",
            headers={"Authorization": "Bearer admin-token"},
            json={"provider_code": "aidapay", "family_code": "airtime"},
        )
        missing = await client.get(
            f"/admin/catalogue/families/{uuid4()}",
            headers={"Authorization": "Bearer admin-token"},
        )
        invalid_price = await client.post(
            "/admin/catalogue/prices",
            headers={"Authorization": "Bearer admin-token"},
            json={
                "product_id": str(product_id),
                "currency": "NGN",
                "pricing_method": "fixed_amount",
                "fixed_amount": "1200.00",
                "effective_from": invalid_at,
                "effective_until": invalid_at,
            },
        )

    assert unauthenticated.status_code == 401
    assert customer.status_code == 403
    assert read_only.status_code == 200
    assert read_only.json()["data"]["items"][0]["code"] == "route-data"
    assert denied_mutation.status_code == 403
    assert created.status_code == 201
    assert created.json()["data"]["code"] == "admin-created"
    assert set(created.json()["data"]) == {
        "id",
        "code",
        "name",
        "description",
        "is_active",
        "sort_order",
        "product_count",
        "created_at",
        "updated_at",
    }
    assert family_detail.status_code == 200
    assert product_list.status_code == 200
    assert product_list.json()["data"]["items"][0]["code"] == "route-data-1"
    assert product_detail.status_code == 200
    assert product_detail.json()["data"]["family_code"] == "route-data"
    assert variants.status_code == 200
    assert variants.json()["data"]["items"] == []
    assert capabilities.status_code == 200
    assert capabilities.json()["data"]
    assert sync_runs.status_code == 200
    assert prices.status_code == 200
    assert price_created.status_code == 201
    assert price_created.json()["data"]["currency"] == "NGN"
    assert current_price.status_code == 200
    assert current_price.json()["data"]["fixed_amount"] == "1200.00"
    assert successful_sync.status_code == 200
    assert successful_sync.json()["data"]["status"] == "succeeded"
    assert partial_sync.status_code == 200
    assert partial_sync.json()["data"]["status"] == "succeeded_with_errors"
    assert failed_sync.status_code == 200
    assert failed_sync.json()["data"]["status"] == "failed"
    assert failed_sync.json()["message"].startswith("Catalogue synchronization failed")
    assert unconfigured_provider_sync.status_code == 200
    assert unconfigured_provider_sync.json()["data"]["status"] == "failed"
    assert unconfigured_provider_sync.json()["data"]["provider_code"] == "vtugate"
    assert unconfigured_provider_sync.json()["data"]["provider_name"] == "VTUGate"
    assert unconfigured_provider_sync.json()["data"]["error_summary"] == "configured provider record was not found"
    assert credential_failure.status_code == 200
    assert "provider-secret-must-not-leak" not in credential_failure.text
    assert "provider-secret-must-not-leak" not in caplog.text
    assert unsupported_sync.status_code == 422
    assert overlapping_sync.status_code == 409
    assert missing.status_code == 404
    assert invalid_price.status_code == 422
    persisted_audit = await catalogue_admin_session.scalar(
        select(AuditLog).where(AuditLog.action == "admin.catalogue.family.created")
    )
    assert persisted_audit is not None
    assert persisted_audit.actor_id == str(admin_id)
    persisted_variants = list(
        (
            await catalogue_admin_session.scalars(
                select(ProviderProductVariant).where(ProviderProductVariant.provider_id == provider_id)
            )
        ).all()
    )
    assert len(persisted_variants) == 2
    assert all(variant.is_available for variant in persisted_variants)
    assert await catalogue_admin_session.scalar(
        select(func.count()).select_from(CustomerSellingPrice)
    ) == 1
