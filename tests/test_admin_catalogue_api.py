from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from types import SimpleNamespace
from uuid import UUID, uuid4
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.database.base import Base
from app.controllers.admin_controller import AdminController, ProviderManagementRequest
from app.integrations.airtime.exceptions import NoProviderAvailableError
from app.models import (
    Admin,
    CatalogueMappingEvent,
    CatalogSyncRun,
    CustomerProduct,
    CustomerSellingPrice,
    ProductFamily,
    Provider,
    ProviderProductCostObservation,
    ProviderProductDiscovery,
)
from app.models.audit_log import AuditLog
from app.models.provider_acquisition_cost import ProviderAcquisitionCost, ProviderCostSnapshot
from app.models.catalogue import ProviderProductVariant
from app.middleware.admin_middleware import AdminMiddleware
from app.middleware.auth_middleware import AuthMiddleware
from app.repositories.admin_repository import AdminRepository
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.catalogue_repository import CatalogueRepository
from app.repositories.provider_repository import ProviderRepository
from app.schemas.catalogue_admin_schema import (
    CatalogueSyncRequest,
    ProductCreate,
    ProductFamilyCreate,
    ProductFamilyUpdate,
    ProductUpdate,
    SellingPriceCreate,
)
from app.schemas.provider_schema import ProviderCreate
from app.services.admin.catalogue import CatalogueAdministrationService
from app.services.admin.providers import ProviderAdministrationService
from app.services.admin_service import AdminService
from app.services.catalogue_service import CustomerSellingPriceService
from app.services.catalogue_sync_service import CatalogueSyncService
from app.utils.provider_identifiers import normalize_provider_identifier
from app.services.auth.session_service import SessionService
from app.services.auth.token_service import TokenService
from app.services.provider.health import ProviderHealthService
from app.routes import admin_routes
from app.utils.exceptions import AuthorizationException, ProviderException, ValidationException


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
                    ProviderProductDiscovery.__table__,
                    CatalogueMappingEvent.__table__,
                    ProviderProductCostObservation.__table__,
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


def _admin_service_facade(provider_service) -> AdminService:
    placeholder = SimpleNamespace()
    return AdminService(
        dashboard_service=placeholder,
        user_service=placeholder,
        kyc_service=placeholder,
        wallet_service=placeholder,
        transaction_service=placeholder,
        payment_service=placeholder,
        finance_service=placeholder,
        fraud_service=placeholder,
        provider_service=provider_service,
        settings_service=placeholder,
        audit_service=placeholder,
        api_key_service=placeholder,
        notification_service=placeholder,
        monitoring_service=placeholder,
        report_service=placeholder,
        staff_service=placeholder,
        support_service=placeholder,
        security_service=placeholder,
        session_service=placeholder,
        product_service=placeholder,
        marketing_service=placeholder,
        merchant_service=placeholder,
    )


def _admin_request(admin_id: UUID, request_id: str = "provider-check-request") -> SimpleNamespace:
    return SimpleNamespace(
        state=SimpleNamespace(
            auth_user=SimpleNamespace(identity_type="admin", user_id=str(admin_id), role="admin"),
            request_id=request_id,
        )
    )


@pytest.mark.asyncio
async def test_provider_setup_resolves_missing_and_legacy_identities_without_exposing_credentials(
    catalogue_admin_session,
):
    admin = await _seed_admin(catalogue_admin_session)
    admin_id = admin.id
    service = ProviderAdministrationService(
        provider_repository=ProviderRepository(catalogue_admin_session),
        admin_repository=AdminRepository(catalogue_admin_session),
        session=catalogue_admin_session,
    )

    before = await service.list_provider_setup()
    initial = {provider["code"]: provider for provider in before["items"]}
    assert initial["aidapay"]["id"] is None
    assert initial["aidapay"]["status"] == "not_configured"
    assert initial["aidapay"]["category"] is None
    assert initial["aidapay"]["environment"] is None
    assert initial["vtugate"]["id"] is None
    await catalogue_admin_session.commit()

    aidapay = await service.create_provider_identity(
        admin_id=admin_id,
        payload=ProviderCreate(name="AidaPay", code="aidapay", category="airtime"),
    )
    vtugate = await service.create_provider_identity(
        admin_id=admin_id,
        payload=ProviderCreate(name="VTUGate", code="vtugate", category="airtime"),
    )
    assert aidapay["code"] == "aidapay"
    assert aidapay["id"] is not None
    assert aidapay["category"] == "airtime"
    assert aidapay["environment"] == "production"
    assert aidapay["status"] == "inactive"
    assert aidapay["is_active"] is False
    assert vtugate["code"] == "vtugate"
    assert vtugate["status"] == "inactive"
    assert vtugate["is_active"] is False
    assert aidapay["runtime_configuration_ready"] is False
    assert set(aidapay["missing_configuration"]) == {
        "AIDAPAY_API_KEY",
        "AIDAPAY_BASE_URL",
        "AIDAPAY_ACCOUNT_PIN",
    }
    with pytest.raises(ValidationException) as invalid_environment:
        await service.configure_provider(
            provider_id=aidapay["id"],
            admin_id=admin_id,
            config={"environment": "staging"},
        )
    assert invalid_environment.value.error_code == "PROVIDER_ENVIRONMENT_INVALID"

    with pytest.raises(ValidationException) as duplicate:
        await service.create_provider_identity(
            admin_id=admin_id,
            payload=ProviderCreate(name="AidaPay", code="aidapay", category="airtime"),
        )
    assert duplicate.value.error_code == "PROVIDER_ALREADY_REGISTERED"

    with pytest.raises(ValidationException) as unsupported_category:
        await service.create_provider_identity(
            admin_id=admin_id,
            payload=ProviderCreate(name="AidaPay", code="aidapay", category="gift_cards"),
        )
    assert unsupported_category.value.error_code == "PROVIDER_CATEGORY_UNSUPPORTED"

    persisted_aidapay = await ProviderRepository(catalogue_admin_session).get_provider_by_id(
        UUID(aidapay["id"])
    )
    assert persisted_aidapay is not None
    persisted_aidapay.base_url = "https://test-only.invalid"
    persisted_aidapay.credential_ref = "TEST_ONLY_SECRET_SENTINEL"
    persisted_aidapay.metadata_payload = "TEST_ONLY_METADATA_SENTINEL"

    clubconnect = Provider(
        code="clubconnect",
        name="ClubKonnect",
        category="data",
        status="inactive",
        is_active=False,
    )
    catalogue_admin_session.add(clubconnect)
    await catalogue_admin_session.commit()
    setup = await service.list_provider_setup()
    await catalogue_admin_session.commit()
    by_code = {provider["code"]: provider for provider in setup["items"]}
    assert by_code["clubconnect"]["name"] == "ClubKonnect"
    assert by_code["clubconnect"]["id"] == str(clubconnect.id)
    assert by_code["clubconnect"]["category"] == "data"
    assert by_code["clubconnect"]["environment"] == "production"
    serialized_setup = json.dumps(setup)
    assert "TEST_ONLY_SECRET_SENTINEL" not in serialized_setup
    assert "TEST_ONLY_METADATA_SENTINEL" not in serialized_setup


@pytest.mark.asyncio
async def test_provider_identity_initialization_is_idempotent_and_inactive(
    catalogue_admin_session,
):
    admin = await _seed_admin(catalogue_admin_session)
    smtp = Provider(
        code="smtp",
        name="smtp",
        category="Email",
        status="active",
        is_active=True,
        environment="production",
        base_url="https://mail.example.test",
        credential_ref="existing-smtp-credential",
    )
    catalogue_admin_session.add(smtp)
    await catalogue_admin_session.commit()

    service = ProviderAdministrationService(
        provider_repository=ProviderRepository(catalogue_admin_session),
        admin_repository=AdminRepository(catalogue_admin_session),
        audit_repository=AuditLogRepository(catalogue_admin_session),
        session=catalogue_admin_session,
    )

    first = await service.initialize_provider_identities(admin_id=admin.id)
    await catalogue_admin_session.rollback()

    persisted = await ProviderRepository(catalogue_admin_session).list_registered_providers()
    assert len(persisted) == 7
    persisted_smtp = next(provider for provider in persisted if provider.code == "smtp")
    assert persisted_smtp.id == smtp.id
    assert persisted_smtp.status == "active"
    assert persisted_smtp.is_active is True
    assert persisted_smtp.environment == "production"
    assert persisted_smtp.base_url == "https://mail.example.test"
    assert persisted_smtp.credential_ref == "existing-smtp-credential"

    second = await service.initialize_provider_identities(admin_id=admin.id)

    assert {item["code"] for item in first["created"]} == {
        "aidapay",
        "vtugate",
        "sogo",
        "clubconnect",
        "vtung",
        "flutterwave",
    }
    assert {item["code"] for item in first["existing"]} == {"smtp"}
    assert second["created"] == []
    assert {item["code"] for item in second["existing"]} == {
        "aidapay",
        "vtugate",
        "sogo",
        "clubconnect",
        "vtung",
        "flutterwave",
        "smtp",
    }
    providers = await ProviderRepository(catalogue_admin_session).list_registered_providers()
    assert len(providers) == 7
    assert all(
        not provider.is_active
        for provider in providers
        if provider.code != "smtp"
    )
    assert {provider.category for provider in providers} == {"VTU", "Gift Cards", "payment", "Email"}
    assert all(
        provider.environment == "production"
        for provider in providers
    )


@pytest.mark.asyncio
async def test_startup_provider_identity_initialization_persists_inactive_records(
    catalogue_admin_session,
):
    service = ProviderAdministrationService(
        provider_repository=ProviderRepository(catalogue_admin_session),
        audit_repository=AuditLogRepository(catalogue_admin_session),
        session=catalogue_admin_session,
    )

    async with catalogue_admin_session.begin():
        result = await service.initialize_provider_identities_on_startup()

    assert {item["code"] for item in result["created"]} == {
        "aidapay",
        "vtugate",
        "sogo",
        "clubconnect",
        "vtung",
        "flutterwave",
        "smtp",
    }
    await catalogue_admin_session.rollback()
    providers = await ProviderRepository(catalogue_admin_session).list_registered_providers()
    assert len(providers) == 7
    assert all(provider.status == "inactive" for provider in providers)
    assert all(provider.is_active is False for provider in providers)
    assert all(provider.environment == "production" for provider in providers)
    assert all(provider.health_status is None for provider in providers)
    audit_rows = (
        await catalogue_admin_session.scalars(
            select(AuditLog).where(AuditLog.action == "system.provider.identity_initialized")
        )
    ).all()
    assert len(audit_rows) == 7
    assert all(item.actor_type == "system" for item in audit_rows)


@pytest.mark.asyncio
async def test_concurrent_provider_identity_initialization_recovers_unique_conflicts():
    class NestedTransaction:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    class ConcurrentSession:
        def begin_nested(self):
            return NestedTransaction()

    class RacingProviderRepository:
        def __init__(self):
            self.records: list[Provider] = []
            self.first_lookups = 0
            self.lookups_ready = asyncio.Event()
            self.insert_lock = asyncio.Lock()

        async def get_provider_by_normalized_identifier(self, identifier: str):
            normalized = normalize_provider_identifier(identifier)
            matches = [
                item
                for item in self.records
                if normalize_provider_identifier(item.code) == normalized
                or normalize_provider_identifier(item.name) == normalized
            ]
            match = matches[0] if matches else None
            if normalized == "aidapay" and self.first_lookups < 2:
                self.first_lookups += 1
                if self.first_lookups == 2:
                    self.lookups_ready.set()
                await self.lookups_ready.wait()
                return match
            return match

        async def create_provider(self, provider: Provider):
            async with self.insert_lock:
                if any(
                    item.code == provider.code or item.name == provider.name
                    for item in self.records
                ):
                    raise IntegrityError("INSERT", {}, Exception("unique constraint"))
                if provider.id is None:
                    provider.id = uuid4()
                self.records.append(provider)
                return provider

    repository = RacingProviderRepository()
    session = ConcurrentSession()

    async def initialize():
        service = ProviderAdministrationService(
            provider_repository=repository,
            session=session,
        )
        return await service.initialize_provider_identities_on_startup()

    results = await asyncio.gather(initialize(), initialize())

    assert len(repository.records) == 7
    assert len({provider.code for provider in repository.records}) == 7
    assert sum(len(result["created"]) for result in results) == 7
    assert all(provider.status == "inactive" for provider in repository.records)
    assert all(provider.is_active is False for provider in repository.records)
    assert all(provider.environment == "production" for provider in repository.records)


@pytest.mark.asyncio
async def test_provider_setup_distinguishes_service_catalogue_and_connection_capabilities(
    catalogue_admin_session,
):
    service = ProviderAdministrationService(
        provider_repository=ProviderRepository(catalogue_admin_session),
        session=catalogue_admin_session,
    )

    setup = await service.list_provider_setup()
    by_code = {item["code"]: item for item in setup["items"]}

    assert by_code["clubconnect"]["supported_categories"] == []
    assert by_code["clubconnect"]["catalogue_categories"] == []
    assert by_code["clubconnect"]["connection_test_supported"] is False
    assert by_code["vtugate"]["supported_categories"] == [
        "airtime",
        "data",
        "electricity",
        "tv",
        "education",
    ]
    assert by_code["vtugate"]["catalogue_categories"] == [
        "airtime",
        "data",
        "electricity",
    ]
    assert by_code["vtung"]["supported_categories"] == []
    assert by_code["vtung"]["connection_test_supported"] is False
    assert by_code["flutterwave"]["supported_categories"] == ["payment"]
    assert by_code["flutterwave"]["catalogue_categories"] == []
    assert by_code["flutterwave"]["connection_test_supported"] is True
    assert by_code["smtp"]["connection_test_supported"] is True


@pytest.mark.asyncio
async def test_smtp_connection_check_records_non_delivering_health_result(
    catalogue_admin_session,
    monkeypatch,
):
    admin = await _seed_admin(catalogue_admin_session)
    provider = Provider(
        code="smtp",
        name="SMTP",
        category="Email",
        status="active",
        is_active=True,
        environment="production",
    )
    catalogue_admin_session.add(provider)
    await catalogue_admin_session.commit()
    service = ProviderAdministrationService(
        provider_repository=ProviderRepository(catalogue_admin_session),
        admin_repository=AdminRepository(catalogue_admin_session),
        audit_repository=AuditLogRepository(catalogue_admin_session),
        session=catalogue_admin_session,
    )
    monkeypatch.setattr(
        "app.services.admin.providers.runtime_configuration_status",
        lambda _code, **_kwargs: {
            "runtime_configuration_ready": True,
            "production_endpoint_validated": True,
            "production_readiness_ready": True,
            "missing_configuration": [],
            "configuration_notes": [],
        },
    )
    health_check = AsyncMock(return_value={"status": "healthy", "check_type": "smtp_noop"})
    monkeypatch.setattr("app.services.admin.providers.SMTPEmailProvider.health_check", health_check)

    result = await service.test_provider_connection(provider_id=str(provider.id), admin_id=admin.id)

    assert result["status"] == "verified"
    health_check.assert_awaited_once()
    persisted = await ProviderRepository(catalogue_admin_session).get_provider_by_id(provider.id)
    assert persisted is not None
    assert persisted.health_status == "healthy"
    assert persisted.last_successful_check_at is not None


@pytest.mark.parametrize("provider_code", ["aidapay", "vtugate"])
def test_provider_runtime_readiness_uses_database_environment(
    provider_code,
    monkeypatch,
):
    service = ProviderAdministrationService()
    received = {}

    def runtime_status(code, **kwargs):
        received.update(kwargs)
        return {
            "runtime_configuration_ready": True,
            "production_endpoint_validated": True,
            "production_readiness_ready": kwargs["provider_environment"] == "production",
            "missing_configuration": [],
            "configuration_notes": [],
        }

    monkeypatch.setattr(
        "app.services.admin.providers.runtime_configuration_status",
        runtime_status,
    )
    provider = SimpleNamespace(environment="sandbox", metadata_payload=None)

    status = service._provider_runtime_status(provider_code, provider)

    assert received["provider_environment"] == "sandbox"
    assert status["production_readiness_ready"] is False


@pytest.mark.asyncio
async def test_sogo_connection_test_never_creates_approval_attestation_or_activates_provider(
    catalogue_admin_session,
    monkeypatch,
):
    admin = await _seed_admin(catalogue_admin_session)
    provider = Provider(
        code="sogo",
        name="Sogo",
        category="Gift Cards",
        status="inactive",
        is_active=False,
        environment="production",
    )
    catalogue_admin_session.add(provider)
    await catalogue_admin_session.commit()
    service = ProviderAdministrationService(
        provider_repository=ProviderRepository(catalogue_admin_session),
        admin_repository=AdminRepository(catalogue_admin_session),
        audit_repository=AuditLogRepository(catalogue_admin_session),
        session=catalogue_admin_session,
    )
    monkeypatch.setattr(
        "app.services.admin.providers.runtime_configuration_status",
        lambda _code, **_kwargs: {
            "runtime_configuration_ready": True,
            "production_endpoint_validated": True,
            "production_readiness_ready": True,
            "missing_configuration": [],
            "configuration_notes": [],
        },
    )
    adapter = SimpleNamespace(
        health_check=AsyncMock(return_value={"status": "healthy"})
    )
    monkeypatch.setattr(
        "app.services.admin.providers.SogoGiftCardProvider",
        lambda: adapter,
    )

    result = await service.test_provider_connection(
        provider_id=str(provider.id),
        admin_id=admin.id,
    )

    persisted = await ProviderRepository(catalogue_admin_session).get_provider_by_id(provider.id)
    assert result["status"] == "verified"
    adapter.health_check.assert_awaited_once()
    assert persisted is not None
    metadata = json.loads(persisted.metadata_payload)
    assert "sogo_partner_sell_approval_attestation" not in metadata
    assert persisted.is_active is False
    assert persisted.status == "inactive"


@pytest.mark.asyncio
async def test_sogo_partner_approval_attestation_is_audited_and_preserves_provider_metadata(
    catalogue_admin_session,
):
    admin = await _seed_admin(catalogue_admin_session)
    provider = Provider(
        code="sogo",
        name="Sogo",
        category="Gift Cards",
        status="inactive",
        is_active=False,
        environment="production",
        metadata_payload='{"existing_setting":"preserved"}',
    )
    catalogue_admin_session.add(provider)
    await catalogue_admin_session.commit()
    service = ProviderAdministrationService(
        provider_repository=ProviderRepository(catalogue_admin_session),
        admin_repository=AdminRepository(catalogue_admin_session),
        audit_repository=AuditLogRepository(catalogue_admin_session),
        session=catalogue_admin_session,
    )

    result = await service.configure_provider(
        provider_id=str(provider.id),
        admin_id=admin.id,
        action="attest_sogo_partner_approval",
        config={"evidence_reference": "partner-approval-2026-01"},
    )

    persisted = await ProviderRepository(catalogue_admin_session).get_provider_by_id(provider.id)
    assert persisted is not None
    metadata = json.loads(persisted.metadata_payload)
    assert metadata["existing_setting"] == "preserved"
    attestation = metadata["sogo_partner_sell_approval_attestation"]
    assert attestation["attested_by"] == str(admin.id)
    assert attestation["attested_at"]
    assert attestation["evidence_reference"] == "partner-approval-2026-01"
    assert result["data"]["sogo_partner_approval_attested"] is True
    audit = (
        await catalogue_admin_session.execute(
            select(AuditLog).where(
                AuditLog.action == "admin.provider.sogo_partner_approval_attested"
            )
        )
    ).scalar_one()
    assert audit.resource_id == str(provider.id)
    assert "administrator attested" in audit.description.lower()


@pytest.mark.asyncio
async def test_sogo_partner_approval_attestation_requires_authorized_admin(
    catalogue_admin_session,
):
    await _seed_admin(catalogue_admin_session)
    provider = Provider(
        code="sogo",
        name="Sogo",
        category="Gift Cards",
        status="inactive",
        is_active=False,
        environment="production",
    )
    catalogue_admin_session.add(provider)
    await catalogue_admin_session.commit()
    service = ProviderAdministrationService(
        provider_repository=ProviderRepository(catalogue_admin_session),
        admin_repository=AdminRepository(catalogue_admin_session),
        audit_repository=AuditLogRepository(catalogue_admin_session),
        session=catalogue_admin_session,
    )

    with pytest.raises(AuthorizationException):
        await service.configure_provider(
            provider_id=str(provider.id),
            admin_id=uuid4(),
            action="attest_sogo_partner_approval",
            config={"evidence_reference": "external-reference"},
        )

    persisted = await ProviderRepository(catalogue_admin_session).get_provider_by_id(provider.id)
    assert persisted is not None
    assert persisted.metadata_payload is None


@pytest.mark.asyncio
async def test_sogo_partner_approval_attestation_rejects_malformed_metadata_and_missing_audit(
    catalogue_admin_session,
):
    admin = await _seed_admin(catalogue_admin_session)
    provider = Provider(
        code="sogo",
        name="Sogo",
        category="Gift Cards",
        status="inactive",
        is_active=False,
        environment="production",
        metadata_payload="not-json",
    )
    catalogue_admin_session.add(provider)
    await catalogue_admin_session.commit()
    repository = ProviderRepository(catalogue_admin_session)
    audited_service = ProviderAdministrationService(
        provider_repository=repository,
        admin_repository=AdminRepository(catalogue_admin_session),
        audit_repository=AuditLogRepository(catalogue_admin_session),
        session=catalogue_admin_session,
    )
    payload = {
        "admin_id": admin.id,
        "action": "attest_sogo_partner_approval",
        "config": {"evidence_reference": "external-reference"},
    }

    with pytest.raises(ValidationException) as malformed:
        await audited_service.configure_provider(provider_id=str(provider.id), **payload)
    assert malformed.value.error_code == "PROVIDER_METADATA_INVALID"

    provider.metadata_payload = None
    unaudited_service = ProviderAdministrationService(
        provider_repository=repository,
        admin_repository=AdminRepository(catalogue_admin_session),
        session=catalogue_admin_session,
    )
    with pytest.raises(ValidationException) as missing_audit:
        await unaudited_service.configure_provider(provider_id=str(provider.id), **payload)
    assert missing_audit.value.error_code == "PROVIDER_AUDIT_UNAVAILABLE"


@pytest.mark.asyncio
async def test_environment_change_invalidates_previous_connection_evidence(
    catalogue_admin_session,
):
    admin = await _seed_admin(catalogue_admin_session)
    provider = Provider(
        code="aidapay",
        name="AidaPay",
        category="VTU",
        status="inactive",
        is_active=False,
        environment="production",
        health_status="healthy",
        last_checked_at=datetime.now(timezone.utc),
        last_successful_check_at=datetime.now(timezone.utc),
    )
    provider.metadata_payload = '{"cosmozpay_connection_fingerprint":"old"}'
    catalogue_admin_session.add(provider)
    await catalogue_admin_session.commit()
    await catalogue_admin_session.rollback()

    service = ProviderAdministrationService(
        provider_repository=ProviderRepository(catalogue_admin_session),
        admin_repository=AdminRepository(catalogue_admin_session),
        session=catalogue_admin_session,
    )
    await service.configure_provider(
        provider_id=str(provider.id),
        admin_id=admin.id,
        action="update",
        config={"environment": "sandbox"},
    )

    updated = await ProviderRepository(catalogue_admin_session).get_provider_by_id(provider.id)
    assert updated is not None
    assert updated.environment == "sandbox"
    assert updated.health_status is None
    assert updated.last_checked_at is None
    assert updated.last_successful_check_at is None
    assert "cosmozpay_connection_fingerprint" not in (updated.metadata_payload or "")


@pytest.mark.asyncio
async def test_legacy_healthy_status_without_successful_connection_timestamp_cannot_activate_provider(
    catalogue_admin_session,
    monkeypatch,
):
    admin = await _seed_admin(catalogue_admin_session)
    provider = Provider(
        code="smtp",
        name="SMTP",
        category="Email",
        status="active",
        is_active=False,
        health_status="healthy",
        environment="production",
    )
    catalogue_admin_session.add(provider)
    await catalogue_admin_session.commit()
    service = ProviderAdministrationService(
        provider_repository=ProviderRepository(catalogue_admin_session),
        admin_repository=AdminRepository(catalogue_admin_session),
        session=catalogue_admin_session,
    )
    monkeypatch.setattr(
        "app.services.admin.providers.runtime_configuration_status",
        lambda _code, **_kwargs: {
            "runtime_configuration_ready": True,
            "production_endpoint_validated": True,
            "production_readiness_ready": True,
            "missing_configuration": [],
            "configuration_notes": [],
        },
    )

    with pytest.raises(ValidationException) as failure:
        await service.configure_provider(
            provider_id=str(provider.id),
            admin_id=admin.id,
            action="enable",
        )

    assert failure.value.error_code == "PROVIDER_CONNECTION_NOT_VERIFIED"


@pytest.mark.asyncio
async def test_manual_activation_and_deactivation_persist_state_and_audit(
    catalogue_admin_session,
    monkeypatch,
):
    admin = await _seed_admin(catalogue_admin_session)
    provider = Provider(
        code="aidapay",
        name="AidaPay",
        category="VTU",
        status="inactive",
        is_active=False,
        environment="production",
        health_status="healthy",
        last_successful_check_at=datetime.now(timezone.utc),
        metadata_payload='{"cosmozpay_connection_fingerprint":"current"}',
    )
    catalogue_admin_session.add(provider)
    await catalogue_admin_session.commit()
    repository = ProviderRepository(catalogue_admin_session)
    service = ProviderAdministrationService(
        provider_repository=repository,
        admin_repository=AdminRepository(catalogue_admin_session),
        audit_repository=AuditLogRepository(catalogue_admin_session),
        provider_health_service=ProviderHealthService(provider_repository=repository),
        session=catalogue_admin_session,
    )
    monkeypatch.setattr(
        "app.services.admin.providers.runtime_configuration_status",
        lambda _code, **_kwargs: {
            "runtime_configuration_ready": True,
            "production_endpoint_validated": True,
            "production_readiness_ready": True,
            "missing_configuration": [],
            "configuration_notes": [],
        },
    )
    monkeypatch.setattr(
        service,
        "_connection_evidence_matches_current_configuration",
        lambda _provider: True,
    )

    activated = await service.activate_provider(
        provider_id=str(provider.id),
        admin_id=admin.id,
    )

    assert activated["data"]["is_active"] is True
    assert activated["data"]["status"] == "active"

    verification_factory = async_sessionmaker(
        bind=catalogue_admin_session.bind,
        expire_on_commit=False,
        autoflush=False,
    )
    async with verification_factory() as verification_session:
        verification_repository = ProviderRepository(verification_session)
        persisted = await verification_repository.get_provider_by_id(provider.id)
        assert persisted is not None
        assert persisted.is_active is True
        assert persisted.status == "active"

        setup_service = ProviderAdministrationService(
            provider_repository=verification_repository,
            session=verification_session,
        )
        setup = await setup_service.list_provider_setup()
        listed = next(item for item in setup["items"] if item["code"] == "aidapay")
        assert listed["id"] == str(provider.id)
        assert listed["is_active"] is True
        assert listed["status"] == "active"

        catalogue_repository = CatalogueRepository(verification_session)
        resolved = await catalogue_repository.get_provider_by_code_or_name({"aidapay"})
        assert resolved is not None
        assert resolved.id == persisted.id
        await verification_session.commit()

        sync_service = CatalogueSyncService(
            verification_session,
            repository=catalogue_repository,
        )
        monkeypatch.setattr(
            "app.services.catalogue_sync_service.runtime_configuration_status",
            lambda *_args, **_kwargs: {
                "runtime_configuration_ready": True,
                "missing_configuration": [],
            },
        )
        monkeypatch.setattr(
            sync_service,
            "_discover",
            AsyncMock(
                return_value=SimpleNamespace(
                    candidates=[],
                    errors=[],
                    network_scope=None,
                    reconcile_scope=True,
                )
            ),
        )
        sync_run = await sync_service.sync_provider_catalogue(
            "aidapay",
            family_code="airtime",
        )
        assert sync_run.provider_id == provider.id
        assert sync_run.status == "failed"

    activation_audit = (
        await catalogue_admin_session.execute(
            select(AuditLog).where(AuditLog.action == "admin.provider.activated")
        )
    ).scalar_one()
    assert activation_audit.resource_id == str(provider.id)
    assert activation_audit.actor_id == str(admin.id)

    repeated = await service.activate_provider(
        provider_id=str(provider.id),
        admin_id=admin.id,
    )
    assert repeated["meta"]["already_active"] is True

    deactivated = await service.deactivate_provider(
        provider_id=str(provider.id),
        admin_id=admin.id,
    )
    persisted = await repository.get_provider_by_id(provider.id)
    assert deactivated["data"]["is_active"] is False
    assert persisted is not None
    assert persisted.is_active is False
    assert persisted.status == "inactive"

    repeated = await service.deactivate_provider(
        provider_id=str(provider.id),
        admin_id=admin.id,
    )
    assert repeated["meta"]["already_inactive"] is True
    deactivation_audit = (
        await catalogue_admin_session.execute(
            select(AuditLog).where(AuditLog.action == "admin.provider.deactivated")
        )
    ).scalar_one()
    assert deactivation_audit.resource_id == str(provider.id)
    assert deactivation_audit.actor_id == str(admin.id)


@pytest.mark.asyncio
async def test_activation_does_not_return_success_when_commit_fails(
    catalogue_admin_session,
    monkeypatch,
):
    admin = await _seed_admin(catalogue_admin_session)
    provider = Provider(
        code="aidapay",
        name="AidaPay",
        category="VTU",
        status="inactive",
        is_active=False,
        environment="production",
        health_status="healthy",
        last_successful_check_at=datetime.now(timezone.utc),
        metadata_payload='{"cosmozpay_connection_fingerprint":"current"}',
    )
    catalogue_admin_session.add(provider)
    await catalogue_admin_session.commit()
    repository = ProviderRepository(catalogue_admin_session)
    service = ProviderAdministrationService(
        provider_repository=repository,
        admin_repository=AdminRepository(catalogue_admin_session),
        audit_repository=AuditLogRepository(catalogue_admin_session),
        provider_health_service=ProviderHealthService(provider_repository=repository),
        session=catalogue_admin_session,
    )
    monkeypatch.setattr(
        "app.services.admin.providers.runtime_configuration_status",
        lambda _code, **_kwargs: {
            "runtime_configuration_ready": True,
            "production_endpoint_validated": True,
            "production_readiness_ready": True,
            "missing_configuration": [],
            "configuration_notes": [],
        },
    )
    monkeypatch.setattr(
        service,
        "_connection_evidence_matches_current_configuration",
        lambda _provider: True,
    )
    monkeypatch.setattr(
        catalogue_admin_session,
        "commit",
        AsyncMock(side_effect=RuntimeError("simulated commit failure")),
    )

    with pytest.raises(RuntimeError, match="simulated commit failure"):
        await service.activate_provider(
            provider_id=str(provider.id),
            admin_id=admin.id,
        )


@pytest.mark.asyncio
async def test_activation_rejects_missing_provider_and_unauthorized_admin(
    catalogue_admin_session,
):
    admin = await _seed_admin(catalogue_admin_session)
    service = ProviderAdministrationService(
        provider_repository=ProviderRepository(catalogue_admin_session),
        admin_repository=AdminRepository(catalogue_admin_session),
        session=catalogue_admin_session,
    )

    with pytest.raises(ValidationException) as missing:
        await service.activate_provider(
            provider_id=str(uuid4()),
            admin_id=admin.id,
        )
    assert missing.value.error_code == "PROVIDER_NOT_FOUND"

    provider = Provider(
        code="aidapay",
        name="AidaPay",
        category="VTU",
        status="inactive",
        is_active=False,
        environment="production",
    )
    catalogue_admin_session.add(provider)
    await catalogue_admin_session.commit()

    with pytest.raises(AuthorizationException):
        await service.activate_provider(
            provider_id=str(provider.id),
            admin_id=uuid4(),
        )


@pytest.mark.asyncio
async def test_activation_rejects_unsupported_provider(
    catalogue_admin_session,
):
    admin = await _seed_admin(catalogue_admin_session)
    provider = Provider(
        code="clubconnect",
        name="ClubKonnect",
        category="VTU",
        status="inactive",
        is_active=False,
        environment="production",
        health_status="healthy",
        last_successful_check_at=datetime.now(timezone.utc),
    )
    catalogue_admin_session.add(provider)
    await catalogue_admin_session.commit()
    service = ProviderAdministrationService(
        provider_repository=ProviderRepository(catalogue_admin_session),
        admin_repository=AdminRepository(catalogue_admin_session),
        session=catalogue_admin_session,
    )

    with pytest.raises(ValidationException) as failure:
        await service.activate_provider(
            provider_id=str(provider.id),
            admin_id=admin.id,
        )
    assert failure.value.error_code == "PROVIDER_ADAPTER_UNAVAILABLE"


@pytest.mark.asyncio
async def test_provider_connection_test_records_verified_nonfinancial_check(
    catalogue_admin_session,
    monkeypatch,
):
    admin = await _seed_admin(catalogue_admin_session)
    provider = Provider(
        code="aidapay",
        name="AidaPay",
        category="VTU",
        status="inactive",
        is_active=False,
        environment="production",
    )
    catalogue_admin_session.add(provider)
    await catalogue_admin_session.commit()
    service = ProviderAdministrationService(
        provider_repository=ProviderRepository(catalogue_admin_session),
        admin_repository=AdminRepository(catalogue_admin_session),
        audit_repository=AuditLogRepository(catalogue_admin_session),
        session=catalogue_admin_session,
    )
    monkeypatch.setattr(
        "app.services.admin.providers.runtime_configuration_status",
        lambda _code, **_kwargs: {
            "runtime_configuration_ready": True,
            "production_endpoint_validated": True,
            "production_readiness_ready": True,
            "missing_configuration": [],
            "configuration_notes": [],
        },
    )
    monkeypatch.setattr(
        "app.services.admin.providers.AidaPayProvider.health_check",
        AsyncMock(return_value={"success": True, "data": {"balance": "must-not-be-returned"}}),
    )

    result = await service.test_provider_connection(provider_id=str(provider.id), admin_id=admin.id)

    assert result["status"] == "verified"
    assert result["check_type"] == "non_transactional_authentication_and_api_access"
    assert "balance" not in json.dumps(result)
    persisted = await ProviderRepository(catalogue_admin_session).get_provider_by_id(provider.id)
    assert persisted is not None
    assert persisted.health_status == "healthy"
    assert persisted.last_checked_at is not None
    assert persisted.last_successful_check_at is not None
    assert persisted.last_failed_check_at is None
    assert persisted.is_active is False


@pytest.mark.asyncio
async def test_admin_service_facade_delegates_provider_connection_test():
    provider_service = SimpleNamespace(
        test_provider_connection=AsyncMock(return_value={"status": "verified"})
    )
    facade = _admin_service_facade(provider_service)
    provider_id = str(uuid4())
    admin_id = uuid4()

    result = await facade.test_provider_connection(
        provider_id=provider_id,
        admin_id=admin_id,
        request_id="connection-test-request",
    )

    assert result == {"status": "verified"}
    provider_service.test_provider_connection.assert_awaited_once_with(
        provider_id=provider_id,
        admin_id=admin_id,
        request_id="connection-test-request",
    )


@pytest.mark.asyncio
async def test_provider_initialization_route_delegates_through_admin_facade():
    provider_service = SimpleNamespace(
        initialize_provider_identities=AsyncMock(
            return_value={"created": [{"code": "aidapay"}], "existing": []}
        )
    )
    admin_id = uuid4()
    request = _admin_request(admin_id, request_id="initialization-request")
    controller = AdminController(_admin_service_facade(provider_service))

    result = await admin_routes.initialize_provider_identities(
        request=request,
        controller=controller,
    )

    assert result["data"] == {"created": [{"code": "aidapay"}], "existing": []}
    provider_service.initialize_provider_identities.assert_awaited_once_with(
        admin_id=admin_id,
        request_id="initialization-request",
    )


@pytest.mark.asyncio
async def test_provider_initialization_route_rejects_non_writer_admin():
    provider_service = SimpleNamespace(
        initialize_provider_identities=AsyncMock(return_value={"created": [], "existing": []})
    )
    request = _admin_request(uuid4())
    request.state.auth_user.role = "auditor"
    controller = AdminController(_admin_service_facade(provider_service))

    with pytest.raises(HTTPException) as failure:
        await admin_routes.initialize_provider_identities(
            request=request,
            controller=controller,
        )

    assert failure.value.status_code == 403
    provider_service.initialize_provider_identities.assert_not_awaited()


@pytest.mark.parametrize("action", ["update", "enable", "disable"])
@pytest.mark.asyncio
async def test_provider_configuration_and_state_changes_delegate_via_admin_facade(action):
    provider_service = SimpleNamespace(
        configure_provider=AsyncMock(return_value={"success": True, "data": {"status": action}})
    )
    admin_id = uuid4()
    provider_id = uuid4()
    config = {"description": "Reviewed by administrator"}
    request = _admin_request(admin_id)
    controller = AdminController(_admin_service_facade(provider_service))

    result = await admin_routes.configure_provider(
        provider_id=str(provider_id),
        payload=ProviderManagementRequest(action=action, config=config),
        request=request,
        controller=controller,
    )

    assert result["data"]["data"]["status"] == action
    provider_service.configure_provider.assert_awaited_once_with(
        provider_id=provider_id,
        admin_id=admin_id,
        action=action,
        config=config,
    )


@pytest.mark.parametrize(
    ("route_name", "service_method"),
    [
        ("activate_provider", "activate_provider"),
        ("deactivate_provider", "deactivate_provider"),
    ],
)
@pytest.mark.asyncio
async def test_dedicated_provider_state_routes_delegate_to_admin_service(
    route_name,
    service_method,
):
    provider_id = uuid4()
    admin_id = uuid4()
    provider_service = SimpleNamespace(
        activate_provider=AsyncMock(return_value={"success": True, "data": {"is_active": True}}),
        deactivate_provider=AsyncMock(return_value={"success": True, "data": {"is_active": False}}),
    )
    request = _admin_request(admin_id)
    controller = AdminController(_admin_service_facade(provider_service))

    route = getattr(admin_routes, route_name)
    result = await route(
        provider_id=provider_id,
        request=request,
        controller=controller,
    )

    assert result["data"]["data"]["is_active"] is (service_method == "activate_provider")
    getattr(provider_service, service_method).assert_awaited_once_with(
        provider_id=provider_id,
        admin_id=admin_id,
        request_id="provider-check-request",
    )


@pytest.mark.asyncio
async def test_provider_configuration_route_rejects_non_writer_admin():
    provider_service = SimpleNamespace(
        configure_provider=AsyncMock(return_value={"success": True, "data": {}})
    )
    request = _admin_request(uuid4())
    request.state.auth_user.role = "auditor"
    controller = AdminController(_admin_service_facade(provider_service))

    with pytest.raises(HTTPException) as failure:
        await admin_routes.configure_provider(
            provider_id=str(uuid4()),
            payload=ProviderManagementRequest(action="update", config={"description": "not allowed"}),
            request=request,
            controller=controller,
        )

    assert failure.value.status_code == 403
    provider_service.configure_provider.assert_not_awaited()


@pytest.mark.asyncio
async def test_provider_cost_snapshot_route_delegates_query_and_serialization_to_service():
    service = SimpleNamespace(
        list_snapshots=AsyncMock(
            return_value={"items": [], "page": 2, "page_size": 10, "total": 0, "total_pages": 0}
        )
    )
    request = _admin_request(uuid4())

    result = await admin_routes.list_provider_cost_snapshots(
        request=request,
        page=2,
        page_size=10,
        service_type="DATA",
        currency=None,
        source_class="admin_configured",
        service=service,
    )

    assert result["data"]["page"] == 2
    service.list_snapshots.assert_awaited_once_with(
        page=2,
        page_size=10,
        provider_id=None,
        service_type="data",
        currency=None,
        source_class="ADMIN_CONFIGURED",
        start_date=None,
        end_date=None,
    )


@pytest.mark.parametrize(
    ("provider_code", "provider_name", "adapter_path", "response"),
    [
        (
            "aidapay",
            "AidaPay",
            "app.services.admin.providers.AidaPayProvider.health_check",
            {"success": True},
        ),
        (
            "vtugate",
            "VTUGate",
            "app.services.admin.providers.VTUGateProvider.health_check",
            {"status": True},
        ),
    ],
)
@pytest.mark.asyncio
async def test_admin_controller_facade_reaches_mocked_provider_connection_adapter(
    catalogue_admin_session,
    monkeypatch,
    provider_code,
    provider_name,
    adapter_path,
    response,
):
    admin = await _seed_admin(catalogue_admin_session)
    provider = Provider(
        code=provider_code,
        name=provider_name,
        category="VTU",
        status="inactive",
        is_active=False,
        environment="production",
    )
    catalogue_admin_session.add(provider)
    await catalogue_admin_session.commit()
    await catalogue_admin_session.rollback()
    provider_service = ProviderAdministrationService(
        provider_repository=ProviderRepository(catalogue_admin_session),
        admin_repository=AdminRepository(catalogue_admin_session),
        audit_repository=AuditLogRepository(catalogue_admin_session),
        session=catalogue_admin_session,
    )
    monkeypatch.setattr(
        "app.services.admin.providers.runtime_configuration_status",
        lambda _code, **_kwargs: {
            "runtime_configuration_ready": True,
            "production_endpoint_validated": True,
            "missing_configuration": [],
            "configuration_notes": [],
        },
    )
    adapter_check = AsyncMock(return_value=response)
    monkeypatch.setattr(adapter_path, adapter_check)
    controller = AdminController(_admin_service_facade(provider_service))

    result = await controller.test_provider_connection(
        provider.id,
        request=_admin_request(admin.id),
    )

    assert result["data"]["provider_id"] == str(provider.id)
    assert result["data"]["provider_code"] == provider_code
    assert result["data"]["status"] == "verified"
    adapter_check.assert_awaited_once()
    persisted = await ProviderRepository(catalogue_admin_session).get_provider_by_id(provider.id)
    assert persisted is not None
    assert persisted.health_status == "healthy"
    assert persisted.is_active is False


@pytest.mark.parametrize(
    ("scenario", "expected_error"),
    [
        ("missing_provider", "PROVIDER_NOT_FOUND"),
        ("invalid_configuration", "PROVIDER_RUNTIME_CONFIGURATION_MISSING"),
    ],
)
@pytest.mark.asyncio
async def test_admin_controller_facade_returns_controlled_provider_test_errors(
    catalogue_admin_session,
    monkeypatch,
    scenario,
    expected_error,
):
    admin = await _seed_admin(catalogue_admin_session)
    provider_id = uuid4()
    if scenario == "invalid_configuration":
        provider = Provider(
            code="aidapay",
            name="AidaPay",
            category="VTU",
            status="inactive",
            is_active=False,
            environment="production",
        )
        catalogue_admin_session.add(provider)
        await catalogue_admin_session.commit()
        await catalogue_admin_session.rollback()
        provider_id = provider.id
        monkeypatch.setattr(
            "app.services.admin.providers.runtime_configuration_status",
            lambda _code, **_kwargs: {
                "runtime_configuration_ready": False,
                "production_endpoint_validated": False,
                "missing_configuration": ["AIDAPAY_BASE_URL"],
                "configuration_notes": [],
            },
        )
    adapter_check = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(
        "app.services.admin.providers.AidaPayProvider.health_check",
        adapter_check,
    )
    provider_service = ProviderAdministrationService(
        provider_repository=ProviderRepository(catalogue_admin_session),
        admin_repository=AdminRepository(catalogue_admin_session),
        session=catalogue_admin_session,
    )
    controller = AdminController(_admin_service_facade(provider_service))

    with pytest.raises(ValidationException) as failure:
        await controller.test_provider_connection(
            provider_id,
            request=_admin_request(admin.id),
        )

    assert failure.value.error_code == expected_error
    adapter_check.assert_not_awaited()


@pytest.mark.asyncio
async def test_provider_connection_test_rejects_invalid_provider_id(catalogue_admin_session):
    service = ProviderAdministrationService(
        provider_repository=ProviderRepository(catalogue_admin_session),
        session=catalogue_admin_session,
    )

    with pytest.raises(ValidationException) as failure:
        await service.test_provider_connection(
            provider_id="not-a-provider-uuid",
            admin_id=uuid4(),
        )

    assert failure.value.error_code == "INVALID_PROVIDER_ID"


@pytest.mark.asyncio
async def test_provider_connection_test_rejects_unsupported_provider_without_adapter_call(
    catalogue_admin_session,
    monkeypatch,
):
    admin = await _seed_admin(catalogue_admin_session)
    provider = Provider(
        code="clubconnect",
        name="ClubKonnect",
        category="VTU",
        status="inactive",
        is_active=False,
        environment="production",
    )
    catalogue_admin_session.add(provider)
    await catalogue_admin_session.commit()
    await catalogue_admin_session.rollback()
    probe = AsyncMock()
    monkeypatch.setattr(
        "app.services.admin.providers.AidaPayProvider.health_check",
        probe,
    )
    service = ProviderAdministrationService(
        provider_repository=ProviderRepository(catalogue_admin_session),
        admin_repository=AdminRepository(catalogue_admin_session),
        session=catalogue_admin_session,
    )

    with pytest.raises(ValidationException) as failure:
        await service.test_provider_connection(
            provider_id=str(provider.id),
            admin_id=admin.id,
        )

    assert failure.value.error_code == "PROVIDER_CONNECTION_TEST_UNSUPPORTED"
    probe.assert_not_awaited()


@pytest.mark.asyncio
async def test_admin_controller_facade_surfaces_provider_adapter_failure_without_attribute_error(
    catalogue_admin_session,
    monkeypatch,
):
    admin = await _seed_admin(catalogue_admin_session)
    provider = Provider(
        code="vtugate",
        name="VTUGate",
        category="VTU",
        status="inactive",
        is_active=False,
        environment="production",
    )
    catalogue_admin_session.add(provider)
    await catalogue_admin_session.commit()
    await catalogue_admin_session.rollback()
    monkeypatch.setattr(
        "app.services.admin.providers.runtime_configuration_status",
        lambda _code, **_kwargs: {
            "runtime_configuration_ready": True,
            "production_endpoint_validated": True,
            "missing_configuration": [],
            "configuration_notes": [],
        },
    )
    adapter_check = AsyncMock(return_value={"status": False, "message": "provider denied"})
    monkeypatch.setattr(
        "app.services.admin.providers.VTUGateProvider.health_check",
        adapter_check,
    )
    provider_service = ProviderAdministrationService(
        provider_repository=ProviderRepository(catalogue_admin_session),
        admin_repository=AdminRepository(catalogue_admin_session),
        session=catalogue_admin_session,
    )
    controller = AdminController(_admin_service_facade(provider_service))

    with pytest.raises(ProviderException) as failure:
        await controller.test_provider_connection(
            provider.id,
            request=_admin_request(admin.id),
        )

    assert failure.value.error_code == "PROVIDER_CONNECTION_FAILED"
    assert not isinstance(failure.value, AttributeError)
    adapter_check.assert_awaited_once()


@pytest.mark.asyncio
async def test_admin_controller_facade_keeps_provider_connection_authorization(
    catalogue_admin_session,
    monkeypatch,
):
    provider = Provider(
        code="aidapay",
        name="AidaPay",
        category="VTU",
        status="inactive",
        is_active=False,
        environment="production",
    )
    catalogue_admin_session.add(provider)
    await catalogue_admin_session.commit()
    await catalogue_admin_session.rollback()
    adapter_check = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(
        "app.services.admin.providers.AidaPayProvider.health_check",
        adapter_check,
    )
    provider_service = ProviderAdministrationService(
        provider_repository=ProviderRepository(catalogue_admin_session),
        admin_repository=AdminRepository(catalogue_admin_session),
        session=catalogue_admin_session,
    )
    controller = AdminController(_admin_service_facade(provider_service))

    with pytest.raises(AuthorizationException):
        await controller.test_provider_connection(
            provider.id,
            request=_admin_request(uuid4()),
        )

    adapter_check.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_provider_connection_test_is_reported_and_recorded(
    catalogue_admin_session,
    monkeypatch,
):
    admin = await _seed_admin(catalogue_admin_session)
    provider = Provider(
        code="vtugate",
        name="VTUGate",
        category="VTU",
        status="inactive",
        is_active=False,
        environment="production",
    )
    catalogue_admin_session.add(provider)
    await catalogue_admin_session.commit()
    service = ProviderAdministrationService(
        provider_repository=ProviderRepository(catalogue_admin_session),
        admin_repository=AdminRepository(catalogue_admin_session),
        session=catalogue_admin_session,
    )
    monkeypatch.setattr(
        "app.services.admin.providers.runtime_configuration_status",
        lambda _code, **_kwargs: {
            "runtime_configuration_ready": True,
            "production_endpoint_validated": True,
            "production_readiness_ready": True,
            "missing_configuration": [],
            "configuration_notes": [],
        },
    )
    monkeypatch.setattr(
        "app.services.admin.providers.VTUGateProvider.health_check",
        AsyncMock(return_value={"status": False, "message": "bad credentials"}),
    )

    with pytest.raises(ProviderException) as failure:
        await service.test_provider_connection(provider_id=str(provider.id), admin_id=admin.id)

    assert failure.value.status_code == 502
    assert "bad credentials" not in failure.value.detail
    persisted = await ProviderRepository(catalogue_admin_session).get_provider_by_id(provider.id)
    assert persisted is not None
    assert persisted.health_status == "unhealthy"
    assert persisted.last_checked_at is not None
    assert persisted.last_failed_check_at is not None
    assert persisted.last_successful_check_at is None
    assert persisted.is_active is False


@pytest.mark.asyncio
async def test_flutterwave_connection_check_uses_read_only_bank_list_and_hides_response(
    catalogue_admin_session,
    monkeypatch,
):
    admin = await _seed_admin(catalogue_admin_session)
    provider = Provider(
        code="flutterwave",
        name="Flutterwave",
        category="payment",
        status="inactive",
        is_active=False,
        environment="production",
    )
    catalogue_admin_session.add(provider)
    await catalogue_admin_session.commit()
    service = ProviderAdministrationService(
        provider_repository=ProviderRepository(catalogue_admin_session),
        admin_repository=AdminRepository(catalogue_admin_session),
        audit_repository=AuditLogRepository(catalogue_admin_session),
        session=catalogue_admin_session,
    )
    monkeypatch.setattr(
        "app.services.admin.providers.runtime_configuration_status",
        lambda _code, **_kwargs: {
            "runtime_configuration_ready": True,
            "production_endpoint_validated": True,
            "production_readiness_ready": True,
            "missing_configuration": [],
            "configuration_notes": [],
        },
    )
    list_banks = AsyncMock(
        return_value=SimpleNamespace(
            status="success",
            data=[{"name": "Not returned to the caller"}],
        )
    )
    close_client = AsyncMock()
    monkeypatch.setattr(
        "app.services.admin.providers.FlutterwaveBankService.list_banks",
        list_banks,
    )
    monkeypatch.setattr(
        "app.services.admin.providers.FlutterwaveClient.close",
        close_client,
    )

    result = await service.test_provider_connection(provider_id=str(provider.id), admin_id=admin.id)

    assert result["status"] == "verified"
    assert "Not returned to the caller" not in json.dumps(result)
    list_banks.assert_awaited_once()
    assert list_banks.await_args.kwargs == {"country": "NG"}
    close_client.assert_awaited_once()
    persisted = await ProviderRepository(catalogue_admin_session).get_provider_by_id(provider.id)
    assert persisted is not None
    assert persisted.health_status == "healthy"
    assert persisted.last_successful_check_at is not None


def test_flutterwave_rejection_errors_are_actionable_without_echoing_provider_payloads():
    assert ProviderAdministrationService._safe_connection_failure(
        RuntimeError("Flutterwave API error 401")
    ) == "Provider authentication was rejected. Verify the configured credentials and permissions."
    assert ProviderAdministrationService._safe_connection_failure(
        RuntimeError("Flutterwave API error 403")
    ) == "Provider access was denied. Verify that the configured credentials have permission for this operation."


@pytest.mark.asyncio
async def test_provider_product_comparison_preserves_nullable_and_populated_cost_fields(
    catalogue_admin_session,
    catalogue_admin_service,
):
    family = ProductFamily(code="data", name="Data", is_active=True)
    product = CustomerProduct(
        family=family,
        code="data-cost-comparison",
        name="Data cost comparison",
        currency="NGN",
        service_mode="fixed_package",
        is_active=True,
    )
    unavailable_provider = Provider(
        code="unavailable-cost",
        name="Unavailable Cost",
        category="data",
        status="active",
        is_active=True,
    )
    legacy_provider = Provider(
        code="legacy-cost",
        name="Legacy Cost",
        category="data",
        status="active",
        is_active=True,
    )
    unavailable_variant = ProviderProductVariant(
        product=product,
        provider=unavailable_provider,
        provider_package_identifier="unavailable-package",
        is_available=True,
        sync_status="succeeded",
    )
    legacy_variant = ProviderProductVariant(
        product=product,
        provider=legacy_provider,
        provider_package_identifier="legacy-package",
        is_available=True,
        sync_status="succeeded",
    )
    admin = await _seed_admin(catalogue_admin_session)
    now = datetime.now(timezone.utc)
    catalogue_admin_session.add_all([
        family,
        product,
        unavailable_provider,
        legacy_provider,
        unavailable_variant,
        legacy_variant,
    ])
    await catalogue_admin_session.flush()
    catalogue_admin_session.add_all([
        ProviderProductCostObservation(
            provider_id=unavailable_provider.id,
            provider_variant_id=unavailable_variant.id,
            customer_product_id=product.id,
            service_category="data",
            provider_product_identifier="unavailable-package",
            currency="NGN",
            cost_amount=None,
            evidence_class="UNAVAILABLE",
            source_reference=None,
            effective_from=now - timedelta(days=1),
            observed_at=now,
            created_by=admin.id,
        ),
        ProviderProductCostObservation(
            provider_id=legacy_provider.id,
            provider_variant_id=legacy_variant.id,
            customer_product_id=product.id,
            service_category="data",
            provider_product_identifier="legacy-package",
            currency="NGN",
            cost_amount=Decimal("125.00"),
            evidence_class="ADMIN_CONFIGURED",
            source_reference=None,
            effective_from=now - timedelta(days=1),
            observed_at=now,
            created_by=admin.id,
        ),
    ])
    await catalogue_admin_session.commit()

    comparison = await catalogue_admin_service.provider_product_comparison(product.id)
    by_variant = {item["variant_id"]: item for item in comparison["providers"]}
    unavailable = by_variant[str(unavailable_variant.id)]["cost"]
    legacy = by_variant[str(legacy_variant.id)]["cost"]
    assert unavailable["amount"] is None
    assert unavailable["evidence_class"] == "UNAVAILABLE"
    assert unavailable["source_reference"] is None
    assert legacy["amount"] == "125.0000"
    assert legacy["evidence_class"] == "ADMIN_CONFIGURED"
    assert legacy["source_reference"] is None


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
        cost_observation_payload = {
            "variant_id": str(uuid4()),
            "amount": "100.00",
            "currency": "NGN",
            "source_reference": "test-evidence-reference",
            "effective_from": datetime.now(timezone.utc).isoformat(),
        }
        read_only_cost_observation = await client.post(
            f"/admin/catalogue/products/{product_id}/provider-cost-observations",
            headers={"Authorization": "Bearer auditor-token"},
            json=cost_observation_payload,
        )
        self_asserted_verified_cost = await client.post(
            f"/admin/catalogue/products/{product_id}/provider-cost-observations",
            headers={"Authorization": "Bearer admin-token"},
            json={**cost_observation_payload, "evidence_class": "VERIFIED_ACTUAL"},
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
    assert read_only_cost_observation.status_code == 403
    assert self_asserted_verified_cost.status_code == 422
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
    assert len(persisted_variants) == 0
    persisted_discoveries = list(
        (
            await catalogue_admin_session.scalars(
                select(ProviderProductDiscovery).where(
                    ProviderProductDiscovery.provider_id == provider_id
                )
            )
        ).all()
    )
    assert len(persisted_discoveries) == 2
    assert all(item.status == "awaiting_review" for item in persisted_discoveries)
    assert await catalogue_admin_session.scalar(
        select(func.count()).select_from(CustomerSellingPrice)
    ) == 1
