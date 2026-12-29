from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import IntegrityError
from sqlalchemy import select

from app.config.mail import SMTPConnectionCheckError, SMTPEmailProvider
from app.integrations.airtime.aidapay import AidaPayProvider
from app.integrations.airtime.exceptions import ProviderTemporaryFailure, ProviderUnavailableError
from app.integrations.airtime.vtugate import VTUGateProvider
from app.integrations.giftcards.exceptions import SogoProviderUnavailableError
from app.integrations.giftcards.sogo import SogoGiftCardProvider
from app.integrations.payments.flutterwave.banks import FlutterwaveBankService
from app.integrations.payments.flutterwave.client import FlutterwaveClient
from app.integrations.payments.flutterwave.exceptions import FlutterwaveError
from app.models.audit_log import AuditLog
from app.models.catalogue import CatalogSyncRun
from app.models.provider import Provider
from app.repositories.admin_repository import AdminRepository
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.provider_repository import ProviderRepository
from app.services.provider.health import ProviderHealthService
from app.services.provider.selector import ProviderSelector
from app.services.provider_runtime_configuration import (
    production_configuration_fingerprint,
    runtime_configuration_status,
    service_integration_statuses,
    sogo_partner_approval_attestation_status,
)
from app.schemas.provider_schema import ProviderCreate
from app.utils.provider_identifiers import normalize_provider_identifier
from app.utils.exceptions import AuthorizationException, ProviderException, ValidationException


class ProviderAdministrationService:
    """Service for managing providers and integrations."""

    _KNOWN_IDENTITIES = {
        "aidapay": "AidaPay",
        "vtugate": "VTUGate",
        "sogo": "Sogo",
        "clubconnect": "ClubKonnect",
        "vtung": "VTU.ng",
        "flutterwave": "Flutterwave",
        "smtp": "SMTP",
    }
    _SELECTOR_CATEGORIES = {
        "aidapay": "VTU",
        "vtugate": "VTU",
        "clubconnect": "VTU",
        "vtung": "VTU",
        "sogo": "Gift Cards",
        "flutterwave": "payment",
        "smtp": "Email",
    }
    _CONNECTION_TESTS = {"aidapay", "vtugate", "sogo", "flutterwave", "smtp"}
    _ACTIVATION_SUPPORTED = {"aidapay", "vtugate", "sogo", "flutterwave", "smtp"}
    _CATALOGUE_CATEGORIES = {
        "aidapay": ["airtime", "data", "electricity", "tv"],
        "vtugate": ["airtime", "data", "electricity"],
        "clubconnect": [],
        "vtung": [],
        "sogo": ["gift_cards"],
        "flutterwave": [],
        "smtp": [],
    }

    def __init__(
        self,
        logger: logging.Logger | None = None,
        provider_repository: ProviderRepository | None = None,
        admin_repository: AdminRepository | None = None,
        audit_repository: AuditLogRepository | None = None,
        provider_health_service: ProviderHealthService | None = None,
        provider_selector: ProviderSelector | None = None,
        session: AsyncSession | None = None,
    ) -> None:
        self.logger = logger or logging.getLogger(__name__)
        self.provider_repository = provider_repository
        self.admin_repository = admin_repository
        self.audit_repository = audit_repository
        self.provider_health_service = provider_health_service
        self.provider_selector = provider_selector
        self.session = session

    async def list_providers(self, **payload: Any) -> dict[str, Any]:
        if self.provider_repository is None:
            raise ValidationException(detail="Provider persistence is unavailable.", error_code="PROVIDER_UNAVAILABLE")

        page = payload.get("page")
        page_size = payload.get("page_size")
        category = payload.get("category")
        status = payload.get("status")
        providers, total = await self.provider_repository.get_all_providers(
            page=page,
            page_size=page_size,
            category=category,
            status=status,
        )
        return {
            "success": True,
            "data": {"items": [self._serialize_provider(item) for item in providers], "total": total},
            "meta": {"source": "admin.providers", "page": page, "page_size": page_size},
        }

    async def list_provider_setup(self) -> dict[str, Any]:
        if self.provider_repository is None:
            raise ValidationException(detail="Provider persistence is unavailable.", error_code="PROVIDER_UNAVAILABLE")
        providers = await self.provider_repository.list_registered_providers()
        latest_sync_by_provider: dict[UUID, CatalogSyncRun] = {}
        provider_ids = [provider.id for provider in providers]
        if provider_ids and self.session is not None:
            result = await self.session.execute(
                select(CatalogSyncRun)
                .where(CatalogSyncRun.provider_id.in_(provider_ids))
                .order_by(CatalogSyncRun.started_at.desc())
            )
            for run in result.scalars().all():
                if run.provider_id is not None:
                    latest_sync_by_provider.setdefault(run.provider_id, run)
        items = []
        for code, name in self._KNOWN_IDENTITIES.items():
            matches = [
                provider
                for provider in providers
                if normalize_provider_identifier(provider.code) == code
                or normalize_provider_identifier(provider.name) == code
            ]
            if len(matches) > 1:
                raise ValidationException(
                    detail=f"Provider identity '{name}' resolves to multiple database records.",
                    error_code="PROVIDER_IDENTITY_AMBIGUOUS",
                )
            provider = matches[0] if matches else None
            runtime = self._provider_runtime_status(code, provider)
            runtime["production_readiness_ready"] = (
                bool(runtime["production_readiness_ready"])
                and self._connection_evidence_is_current(provider)
            )
            if code == "clubconnect":
                runtime["configuration_notes"].append(
                    "Provider activation is blocked until its catalogue and connection response contracts are verified."
                )
            items.append(
                {
                    "id": str(provider.id) if provider else None,
                    "code": provider.code if provider else code,
                    "name": provider.name if provider else name,
                    "category": provider.category if provider else None,
                    "status": provider.status if provider else "not_configured",
                    "is_active": bool(provider.is_active) if provider else False,
                    "environment": provider.environment if provider else None,
                    "supported_categories": self._supported_categories(code),
                    "catalogue_categories": self._CATALOGUE_CATEGORIES[code],
                    "connection_test_supported": code in self._CONNECTION_TESTS,
                    "activation_supported": code in self._ACTIVATION_SUPPORTED,
                    "health_status": provider.health_status if provider else None,
                    "connection_evidence_current": self._connection_evidence_is_current(provider),
                    "last_checked_at": provider.last_checked_at.isoformat() if provider and provider.last_checked_at else None,
                    "last_successful_check_at": (
                        provider.last_successful_check_at.isoformat()
                        if provider and provider.last_successful_check_at
                        else None
                    ),
                    "last_failed_check_at": (
                        provider.last_failed_check_at.isoformat()
                        if provider and provider.last_failed_check_at
                        else None
                    ),
                    "last_catalogue_sync_at": (
                        latest_sync_by_provider[provider.id].started_at.isoformat()
                        if provider and provider.id in latest_sync_by_provider
                        else None
                    ),
                    "last_catalogue_sync_status": (
                        latest_sync_by_provider[provider.id].status
                        if provider and provider.id in latest_sync_by_provider
                        else None
                    ),
                    "catalogue_retrieval_ready": (
                        bool(self._CATALOGUE_CATEGORIES[code])
                        and provider is not None
                        and provider.environment == "production"
                        and bool(runtime["runtime_configuration_ready"])
                        and bool(runtime.get("production_endpoint_validated", True))
                    ),
                    "catalogue_sync_eligible": (
                        bool(self._CATALOGUE_CATEGORIES[code])
                        and provider is not None
                        and bool(provider.is_active)
                        and str(provider.status).strip().lower() == "active"
                        and str(provider.environment).strip().lower() == "production"
                        and bool(runtime["runtime_configuration_ready"])
                        and bool(runtime.get("production_endpoint_validated", False))
                    ),
                    **runtime,
                }
            )
        return {
            "items": items,
            "service_integrations": service_integration_statuses(),
        }

    async def initialize_provider_identities(
        self,
        *,
        admin_id: UUID,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        if self.provider_repository is None or self.session is None:
            raise ValidationException(detail="Provider persistence is unavailable.", error_code="PROVIDER_UNAVAILABLE")

        created: list[dict[str, str]] = []
        existing: list[dict[str, str]] = []
        async with self.session.begin_nested():
            await self._require_authorized_admin({"admin_id": admin_id})
            created, existing = await self._ensure_known_provider_identities(actor_admin_id=admin_id)
        await self.session.commit()
        return {"created": created, "existing": existing}

    async def initialize_provider_identities_on_startup(self) -> dict[str, list[dict[str, str]]]:
        if self.provider_repository is None or self.session is None:
            raise ValidationException(detail="Provider persistence is unavailable.", error_code="PROVIDER_UNAVAILABLE")

        async with self.session.begin_nested():
            created, existing = await self._ensure_known_provider_identities()
        return {"created": created, "existing": existing}

    async def _ensure_known_provider_identities(
        self,
        *,
        actor_admin_id: UUID | None = None,
    ) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
        repository = self.provider_repository
        session = self.session
        if repository is None or session is None:
            raise ValidationException(detail="Provider persistence is unavailable.", error_code="PROVIDER_UNAVAILABLE")

        created: list[dict[str, str]] = []
        existing: list[dict[str, str]] = []
        for code, name in self._KNOWN_IDENTITIES.items():
            provider = await repository.get_provider_by_normalized_identifier(code)
            if provider is not None:
                existing.append({"id": str(provider.id), "code": provider.code, "name": provider.name})
                continue
            try:
                async with session.begin_nested():
                    provider = await repository.create_provider(
                        Provider(
                            code=code,
                            name=name,
                            category=self._SELECTOR_CATEGORIES[code],
                            description="Provider identity initialized without runtime credentials.",
                            status="inactive",
                            is_active=False,
                            environment="production",
                            priority=0,
                        )
                    )
            except IntegrityError:
                provider = await repository.get_provider_by_normalized_identifier(code)
                if provider is None:
                    raise
                existing.append({"id": str(provider.id), "code": provider.code, "name": provider.name})
                continue

            identity = {"id": str(provider.id), "code": provider.code, "name": provider.name}
            created.append(identity)
            if actor_admin_id is not None:
                await self._create_audit_log(
                    actor_admin_id=actor_admin_id,
                    action="admin.provider.identity_initialized",
                    description="Provider identity initialized without runtime credentials.",
                    resource_id=str(provider.id),
                    old_value={},
                    new_value=identity,
                )
            elif self.audit_repository is not None:
                await self.audit_repository.create_audit_log(
                    AuditLog(
                        actor_type="system",
                        action="system.provider.identity_initialized",
                        category="admin_provider",
                        description="Provider identity initialized without runtime credentials.",
                        resource_type="provider",
                        resource_id=str(provider.id),
                        old_value="{}",
                        new_value=json.dumps(identity),
                    )
                )
        return created, existing

    async def test_provider_connection(
        self,
        *,
        provider_id: str,
        admin_id: UUID,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        if self.provider_repository is None or self.session is None:
            raise ValidationException(detail="Provider persistence is unavailable.", error_code="PROVIDER_UNAVAILABLE")

        try:
            provider_uuid = UUID(str(provider_id))
        except (ValueError, TypeError) as exc:
            raise ValidationException(detail="Provider identifier is invalid.", error_code="INVALID_PROVIDER_ID") from exc

        async with self.session.begin():
            await self._require_authorized_admin({"admin_id": admin_id})
            provider = await self.provider_repository.get_provider_by_id(provider_uuid)
            if provider is None:
                raise ValidationException(detail="Provider not found.", error_code="PROVIDER_NOT_FOUND")
            code = normalize_provider_identifier(provider.code or provider.name)
            if code == "clubkonnect":
                code = "clubconnect"
            if code not in self._CONNECTION_TESTS:
                raise ValidationException(
                    detail="A verified, non-transactional connection test is not implemented for this provider.",
                    error_code="PROVIDER_CONNECTION_TEST_UNSUPPORTED",
                )
            if str(provider.environment).strip().lower() != "production":
                raise ValidationException(
                    detail="A provider must be explicitly configured for production before a live connection test.",
                    error_code="PROVIDER_PRODUCTION_ENVIRONMENT_REQUIRED",
                )
            runtime = self._provider_runtime_status(code, provider)
            if not runtime["runtime_configuration_ready"] or not runtime.get("production_endpoint_validated", True):
                missing = ", ".join(runtime["missing_configuration"])
                raise ValidationException(
                    detail=f"Provider runtime configuration is incomplete: {missing}.",
                    error_code="PROVIDER_RUNTIME_CONFIGURATION_MISSING",
                )
            provider_code = code

        failure_message: str | None = None
        try:
            verified = await self._run_connection_probe(provider_code)
            if not verified:
                failure_message = (
                    "The provider responded, but its response did not confirm successful authentication."
                )
        except (
            ProviderTemporaryFailure,
            ProviderUnavailableError,
            SogoProviderUnavailableError,
            FlutterwaveError,
            SMTPConnectionCheckError,
        ) as exc:
            failure_message = self._safe_connection_failure(exc)

        checked_at = datetime.now(timezone.utc)
        async with self.session.begin():
            provider = await self.provider_repository.get_provider_by_id(provider_uuid)
            if provider is None:
                raise ValidationException(detail="Provider not found.", error_code="PROVIDER_NOT_FOUND")
            previous = {
                "health_status": provider.health_status,
                "last_checked_at": provider.last_checked_at.isoformat() if provider.last_checked_at else None,
            }
            provider.health_status = "unhealthy" if failure_message else "healthy"
            provider.last_checked_at = checked_at
            if failure_message:
                provider.last_failed_check_at = checked_at
            else:
                provider.last_successful_check_at = checked_at
            if not failure_message:
                self._record_connection_fingerprint(provider)
            await self.provider_repository.update_provider(
                provider,
                health_status=provider.health_status,
                last_checked_at=checked_at,
                last_successful_check_at=provider.last_successful_check_at,
                last_failed_check_at=provider.last_failed_check_at,
                metadata_payload=provider.metadata_payload,
            )
            await self._create_audit_log(
                actor_admin_id=admin_id,
                action="admin.provider.connection_tested",
                description=(
                    "Provider connection test failed."
                    if failure_message
                    else "Provider connectivity verified with a non-transactional operation."
                ),
                resource_id=str(provider.id),
                old_value=previous,
                new_value={
                    "health_status": provider.health_status,
                    "last_checked_at": checked_at.isoformat(),
                },
            )

        if failure_message:
            raise ProviderException(
                detail=failure_message,
                error_code="PROVIDER_CONNECTION_FAILED",
            )
        return {
            "provider_id": str(provider_uuid),
            "provider_code": provider_code,
            "status": "verified",
            "verified_at": checked_at.isoformat(),
            "check_type": (
                "smtp_starttls_noop"
                if provider_code == "smtp"
                else "non_transactional_authentication_and_api_access"
            ),
        }

    async def activate_provider(
        self,
        *,
        provider_id: str,
        admin_id: UUID,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        _ = request_id
        return await self.configure_provider(
            provider_id=str(provider_id),
            admin_id=admin_id,
            action="enable",
            config={},
        )

    async def deactivate_provider(
        self,
        *,
        provider_id: str,
        admin_id: UUID,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        _ = request_id
        return await self.configure_provider(
            provider_id=str(provider_id),
            admin_id=admin_id,
            action="disable",
            config={},
        )

    async def _run_connection_probe(self, provider_code: str) -> bool:
        if provider_code == "aidapay":
            response = await AidaPayProvider().health_check()
            return isinstance(response, dict) and response.get("success") is True
        if provider_code == "vtugate":
            response = await VTUGateProvider().health_check()
            return isinstance(response, dict) and response.get("status") is True
        if provider_code == "sogo":
            response = await SogoGiftCardProvider().health_check()
            return isinstance(response, dict) and response.get("status") == "healthy"
        if provider_code == "flutterwave":
            client = FlutterwaveClient()
            try:
                response = await FlutterwaveBankService(client=client).list_banks(country="NG")
            finally:
                await client.close()
            return response.status == "success" and bool(response.data)
        if provider_code == "smtp":
            response = await SMTPEmailProvider().health_check()
            return response.get("status") == "healthy"
        return False

    @staticmethod
    def _safe_connection_failure(exc: Exception) -> str:
        message = str(exc).casefold()
        if "401" in message or any(marker in message for marker in ("auth", "unauthor", "credential")):
            return "Provider authentication was rejected. Verify the configured credentials and permissions."
        if "403" in message or "forbidden" in message:
            return "Provider access was denied. Verify that the configured credentials have permission for this operation."
        if "429" in message:
            return "The provider rate-limited the connection check. Wait before retrying."
        if any(marker in message for marker in ("timeout", "temporar", "unavailable", "connection")):
            return "The provider endpoint is temporarily unavailable or could not be reached."
        return "The provider connection test failed. Verify its credentials, endpoint, and API permissions."

    async def create_provider_identity(
        self,
        *,
        admin_id: UUID,
        payload: ProviderCreate,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        if self.provider_repository is None or self.session is None:
            raise ValidationException(detail="Provider persistence is unavailable.", error_code="PROVIDER_UNAVAILABLE")
        if payload.metadata_payload:
            raise ValidationException(
                detail="Provider metadata cannot be used to store runtime credentials or setup data.",
                error_code="PROVIDER_METADATA_UNSUPPORTED",
            )
        if not payload.category.strip():
            raise ValidationException(
                detail="Provider category is required.",
                error_code="PROVIDER_CATEGORY_REQUIRED",
            )

        try:
            async with self.session.begin():
                await self._require_authorized_admin({"admin_id": admin_id})
                normalized_code = normalize_provider_identifier(payload.code)
                canonical_name = self._KNOWN_IDENTITIES.get(normalized_code)
                if canonical_name is None:
                    raise ValidationException(
                        detail="Only the supported provider identities can be registered through this setup flow.",
                        error_code="UNSUPPORTED_PROVIDER_IDENTITY",
                    )
                if normalize_provider_identifier(payload.name) != normalized_code:
                    raise ValidationException(
                        detail="Provider name and code must identify the same supported provider.",
                        error_code="PROVIDER_IDENTITY_MISMATCH",
                    )
                category = payload.category.strip().lower()
                if category not in self._supported_categories(normalized_code):
                    raise ValidationException(
                        detail=f"{canonical_name} does not support catalogue category '{category}'.",
                        error_code="PROVIDER_CATEGORY_UNSUPPORTED",
                    )
                existing = await self.provider_repository.get_provider_by_normalized_identifier(normalized_code)
                if existing is not None:
                    raise ValidationException(
                        detail=f"{canonical_name} is already registered as provider '{existing.code}'.",
                        error_code="PROVIDER_ALREADY_REGISTERED",
                    )
                provider = await self.provider_repository.create_provider(
                    Provider(
                        code=normalized_code,
                        name=canonical_name,
                        category=category,
                        description=payload.description.strip() if payload.description else None,
                        status="inactive",
                        is_active=False,
                        environment=payload.environment,
                        priority=payload.priority or 0,
                        base_url=None,
                        credential_ref=None,
                        metadata_payload=None,
                    )
                )
                await self._create_audit_log(
                    actor_admin_id=admin_id,
                    action="admin.provider.identity_created",
                    description="Provider identity registered without runtime secrets.",
                    resource_id=str(provider.id),
                    old_value={},
                    new_value=self._serialize_provider(provider),
                )
        except IntegrityError as exc:
            if any(marker in str(exc.orig).lower() for marker in ("uq_providers_code", "uq_providers_name")):
                raise ValidationException(
                    detail=f"{canonical_name} is already registered.",
                    error_code="PROVIDER_ALREADY_REGISTERED",
                ) from exc
            raise
        return self._serialize_provider(provider)

    async def configure_provider(self, *, provider_id: str, **payload: Any) -> dict[str, Any]:
        if self.provider_repository is None or self.session is None:
            raise ValidationException(detail="Provider persistence is unavailable.", error_code="PROVIDER_UNAVAILABLE")

        action = str(payload.get("action") or "update").strip().lower()
        raw_config = payload.get("config")
        config = dict(raw_config) if isinstance(raw_config, dict) else {}
        if action == "attest_sogo_partner_approval":
            reference = config.get("evidence_reference")
            if set(config) != {"evidence_reference"} or not isinstance(reference, str):
                raise ValidationException(
                    detail="An external Sogo partner approval evidence reference is required.",
                    error_code="SOGO_APPROVAL_EVIDENCE_REFERENCE_REQUIRED",
                )
            reference = reference.strip()
            if not reference or len(reference) > 255:
                raise ValidationException(
                    detail="The Sogo approval evidence reference must contain 1 to 255 characters.",
                    error_code="SOGO_APPROVAL_EVIDENCE_REFERENCE_INVALID",
                )
            actor_admin_id = await self._require_authorized_admin(payload)
            try:
                provider_uuid = UUID(str(provider_id))
            except (ValueError, TypeError) as exc:
                raise ValidationException(
                    detail="Provider identifier is invalid.",
                    error_code="INVALID_PROVIDER_ID",
                ) from exc
            provider = await self.provider_repository.get_provider_by_id(provider_uuid)
            if provider is None:
                raise ValidationException(detail="Provider not found.", error_code="PROVIDER_NOT_FOUND")
            if normalize_provider_identifier(provider.code or provider.name) != "sogo":
                raise ValidationException(
                    detail="An approval attestation can only be recorded for Sogo.",
                    error_code="SOGO_APPROVAL_PROVIDER_INVALID",
                )
            return await self._record_sogo_partner_approval_attestation(
                provider=provider,
                admin_id=actor_admin_id,
                evidence_reference=reference,
            )

        environment = config.get("environment")
        if environment is not None:
            normalized_environment = str(environment).strip().lower()
            if normalized_environment not in {"sandbox", "production"}:
                raise ValidationException(
                    detail="Provider environment must be sandbox or production.",
                    error_code="PROVIDER_ENVIRONMENT_INVALID",
                )
            config["environment"] = normalized_environment
        actor_admin_id = await self._require_authorized_admin(payload)
        supported_fields = {
            "description",
            "environment",
            "priority",
            "api_version",
            "is_active",
            "status",
            "health_status",
        }
        if any(key not in supported_fields for key in config):
            raise ValidationException(
                detail="Provider identity and runtime adapter settings are managed separately; use the approved runtime configuration mechanism.",
                error_code="PROVIDER_RUNTIME_CONFIGURATION_UNSUPPORTED",
            )

        try:
            provider_uuid = UUID(str(provider_id))
        except (ValueError, TypeError) as exc:
            raise ValidationException(detail="Provider identifier is invalid.", error_code="INVALID_PROVIDER_ID") from exc

        if action in {"enable", "disable"}:
            provider = await self.provider_repository.get_provider_by_id_for_update(provider_uuid)
        else:
            provider = await self.provider_repository.get_provider_by_id(provider_uuid)
        if provider is None:
            raise ValidationException(detail="Provider not found.", error_code="PROVIDER_NOT_FOUND")

        if action == "disable" and not bool(provider.is_active) and str(provider.status).strip().lower() == "inactive":
            return {
                "success": True,
                "data": self._serialize_provider(provider),
                "meta": {"source": "admin.providers", "action": "disable", "already_inactive": True},
            }

        old_payload = self._serialize_provider(provider)
        update_fields = self._extract_provider_updates(config)
        connection_critical_change = (
            "environment" in update_fields
            and str(update_fields["environment"]).strip().lower()
            != str(provider.environment).strip().lower()
        ) or "api_version" in update_fields
        if connection_critical_change:
            provider.health_status = None
            provider.last_checked_at = None
            provider.last_successful_check_at = None
            provider.last_failed_check_at = None
            provider.is_active = False
            provider.status = "inactive"
            self._clear_connection_fingerprint(provider)
            update_fields["metadata_payload"] = provider.metadata_payload
            update_fields["is_active"] = False
            update_fields["status"] = "inactive"
        priority = update_fields.pop("priority", None)
        state_updates = (
            {}
            if connection_critical_change and action == "update"
            else self._extract_provider_state_updates(action=action, config=update_fields)
        )
        if state_updates.get("is_active") is True or str(state_updates.get("status", "")).lower() == "active":
            code = normalize_provider_identifier(provider.code or provider.name)
            if code == "clubkonnect":
                code = "clubconnect"
            if code not in self._ACTIVATION_SUPPORTED:
                raise ValidationException(
                    detail="This provider adapter does not currently implement an activatable service.",
                    error_code="PROVIDER_ADAPTER_UNAVAILABLE",
                )
            if str(provider.environment).strip().lower() != "production":
                raise ValidationException(
                    detail="A provider must be configured for production before activation.",
                    error_code="PROVIDER_PRODUCTION_ENVIRONMENT_REQUIRED",
                )
            runtime = self._provider_runtime_status(code, provider)
            if not runtime["runtime_configuration_ready"] or not runtime.get("production_endpoint_validated", True):
                missing = ", ".join(runtime["missing_configuration"])
                raise ValidationException(
                    detail=f"Provider runtime configuration is incomplete: {missing}.",
                    error_code="PROVIDER_RUNTIME_CONFIGURATION_MISSING",
                )
            if provider.health_status != "healthy" or provider.last_successful_check_at is None:
                raise ValidationException(
                    detail="Run a successful provider connection test before enabling this provider.",
                    error_code="PROVIDER_CONNECTION_NOT_VERIFIED",
                )
            if not self._connection_evidence_matches_current_configuration(provider):
                raise ValidationException(
                    detail="The provider environment or runtime configuration changed after the successful connection check.",
                    error_code="PROVIDER_CONNECTION_EVIDENCE_STALE",
                )
            if bool(provider.is_active) and str(provider.status).strip().lower() == "active":
                return {
                    "success": True,
                    "data": self._serialize_provider(provider),
                    "meta": {"source": "admin.providers", "action": "enable", "already_active": True},
                }

        async with self.session.begin_nested():
            updated = provider
            updated = await self._apply_provider_configuration(provider=updated, update_fields=update_fields)

            if priority is not None:
                if self.provider_selector is None:
                    raise ValidationException(detail="Provider selector is unavailable.", error_code="PROVIDER_SELECTOR_UNAVAILABLE")
                updated = await self.provider_selector.update_provider_priority(provider_id=updated.id, priority=int(priority))

            if state_updates:
                if self.provider_health_service is None:
                    raise ValidationException(detail="Provider health service is unavailable.", error_code="PROVIDER_HEALTH_UNAVAILABLE")
                updated = await self.provider_health_service.update_provider_state(provider_id=updated.id, **state_updates)

            if self.provider_selector is not None:
                await self.provider_selector.invalidate_provider_cache(category=provider.category)
                if updated.category != provider.category:
                    await self.provider_selector.invalidate_provider_cache(category=updated.category)

            if updated is provider and priority is None and not state_updates and not update_fields:
                raise ValidationException(detail="No provider configuration updates were supplied.", error_code="PROVIDER_UPDATE_REQUIRED")

            if action == "enable":
                audit_action = "admin.provider.activated"
                audit_description = "Provider activated explicitly by an authorized administrator."
            elif action == "disable":
                audit_action = "admin.provider.deactivated"
                audit_description = "Provider deactivated explicitly by an authorized administrator."
            else:
                audit_action = "admin.provider.configure"
                audit_description = "Provider configuration updated by administrator."
            await self._create_audit_log(
                actor_admin_id=actor_admin_id,
                action=audit_action,
                description=audit_description,
                resource_id=str(updated.id),
                old_value=old_payload,
                new_value=self._serialize_provider(updated),
            )

        response_provider = updated
        if action in {"enable", "disable"}:
            await self.session.commit()
            await self.session.refresh(response_provider)
            persisted_active = bool(response_provider.is_active)
            persisted_status = str(response_provider.status).strip().lower()
            if action == "enable" and (not persisted_active or persisted_status != "active"):
                raise ValidationException(
                    detail="Provider activation could not be confirmed after saving.",
                    error_code="PROVIDER_STATE_NOT_CONFIRMED",
                )
            if action == "disable" and (persisted_active or persisted_status != "inactive"):
                raise ValidationException(
                    detail="Provider deactivation could not be confirmed after saving.",
                    error_code="PROVIDER_STATE_NOT_CONFIRMED",
                )

        return {
            "success": True,
            "data": self._serialize_provider(response_provider),
            "meta": {"source": "admin.providers", "action": action},
        }

    async def _require_authorized_admin(self, payload: dict[str, Any]) -> UUID:
        raw_admin_id = payload.get("admin_id")
        if raw_admin_id is None:
            raise AuthorizationException(detail="Admin identity is required.", error_code="ADMIN_ID_REQUIRED")
        try:
            admin_id = UUID(str(raw_admin_id))
        except (ValueError, TypeError) as exc:
            raise AuthorizationException(detail="Admin identity is invalid.", error_code="ADMIN_ID_INVALID") from exc

        if self.admin_repository is not None:
            admin = await self.admin_repository.get_by_id(admin_id)
            if admin is None or not bool(getattr(admin, "is_active", False)):
                raise AuthorizationException(detail="Admin is not authorized.", error_code="ADMIN_NOT_AUTHORIZED")
        return admin_id

    def _serialize_provider(self, provider: Any) -> dict[str, Any]:
        code = normalize_provider_identifier(provider.code or provider.name)
        runtime = self._provider_runtime_status(code, provider)
        connection_evidence_current = self._connection_evidence_is_current(provider)
        runtime["production_readiness_ready"] = (
            bool(runtime["production_readiness_ready"])
            and connection_evidence_current
        )
        return {
            "id": str(provider.id),
            "code": provider.code,
            "name": provider.name,
            "category": provider.category,
            "description": provider.description,
            "status": provider.status,
            "is_active": provider.is_active,
            "environment": provider.environment,
            "priority": provider.priority,
            "api_version": provider.api_version,
            "health_status": provider.health_status,
            "connection_evidence_current": connection_evidence_current,
            "supported_categories": self._supported_categories(provider.code),
            "catalogue_categories": self._CATALOGUE_CATEGORIES.get(
                code,
                [],
            ),
            "activation_supported": code in self._ACTIVATION_SUPPORTED,
            "connection_test_supported": (
                code in self._CONNECTION_TESTS
            ),
            "last_checked_at": provider.last_checked_at.isoformat() if provider.last_checked_at else None,
            "last_successful_check_at": (
                provider.last_successful_check_at.isoformat()
                if provider.last_successful_check_at
                else None
            ),
            "last_failed_check_at": (
                provider.last_failed_check_at.isoformat()
                if provider.last_failed_check_at
                else None
            ),
            "catalogue_retrieval_ready": (
                bool(self._CATALOGUE_CATEGORIES.get(code))
                and provider.environment == "production"
                and bool(runtime["runtime_configuration_ready"])
                and bool(runtime.get("production_endpoint_validated", True))
            ),
            "catalogue_sync_eligible": (
                bool(self._CATALOGUE_CATEGORIES.get(code))
                and bool(provider.is_active)
                and str(provider.status).strip().lower() == "active"
                and str(provider.environment).strip().lower() == "production"
                and bool(runtime["runtime_configuration_ready"])
                and bool(runtime.get("production_endpoint_validated", False))
            ),
            **runtime,
            "updated_at": provider.updated_at.isoformat() if provider.updated_at else None,
        }

    @classmethod
    def _supported_categories(cls, code: str) -> list[str]:
        normalized = normalize_provider_identifier(code)
        if normalized == "clubkonnect":
            normalized = "clubconnect"
        return {
            "aidapay": ["airtime", "data", "electricity", "tv"],
            "vtugate": ["airtime", "data", "electricity", "tv", "education"],
            "sogo": ["gift_cards"],
            "clubconnect": [],
            "vtung": [],
            "flutterwave": ["payment"],
        }.get(normalized, [])

    def _provider_runtime_status(self, code: str, provider: Any | None) -> dict[str, Any]:
        approval = sogo_partner_approval_attestation_status(
            getattr(provider, "metadata_payload", None)
        )
        runtime = runtime_configuration_status(
            code,
            provider_environment=getattr(provider, "environment", None),
            sogo_partner_approval_attested=bool(approval),
        )
        runtime.setdefault("production_readiness_ready", False)
        runtime.setdefault("production_endpoint_validated", False)
        runtime["sogo_partner_approval_attested"] = bool(approval)
        runtime["sogo_partner_approval_attested_at"] = approval.get("attested_at")
        return runtime

    def _connection_evidence_is_current(self, provider: Any | None) -> bool:
        return bool(
            provider is not None
            and provider.health_status == "healthy"
            and provider.last_successful_check_at is not None
            and self._connection_evidence_matches_current_configuration(provider)
        )

    async def _record_sogo_partner_approval_attestation(
        self,
        *,
        provider: Any,
        admin_id: UUID,
        evidence_reference: str,
    ) -> dict[str, Any]:
        if self.audit_repository is None:
            raise ValidationException(
                detail="Provider approval cannot be recorded without audit history.",
                error_code="PROVIDER_AUDIT_UNAVAILABLE",
            )
        metadata: dict[str, Any] = {}
        if isinstance(provider.metadata_payload, str) and provider.metadata_payload.strip():
            try:
                decoded = json.loads(provider.metadata_payload)
            except json.JSONDecodeError as exc:
                raise ValidationException(
                    detail="Provider metadata is invalid; approval was not recorded.",
                    error_code="PROVIDER_METADATA_INVALID",
                ) from exc
            if not isinstance(decoded, dict):
                raise ValidationException(
                    detail="Provider metadata is invalid; approval was not recorded.",
                    error_code="PROVIDER_METADATA_INVALID",
                )
            metadata = decoded

        previous = sogo_partner_approval_attestation_status(provider.metadata_payload)
        attested_at = datetime.now(timezone.utc)
        approval_attestation = {
            "attested_by": str(admin_id),
            "attested_at": attested_at.isoformat(),
            "evidence_reference": evidence_reference,
        }
        metadata.pop("sogo_partner_sell_approval", None)
        metadata["sogo_partner_sell_approval_attestation"] = approval_attestation
        async with self.session.begin_nested():
            await self.provider_repository.update_provider(
                provider,
                metadata_payload=json.dumps(metadata, sort_keys=True),
            )
            await self._create_audit_log(
                actor_admin_id=admin_id,
                action="admin.provider.sogo_partner_approval_attested",
                description=(
                    "An administrator attested that externally obtained evidence confirms "
                    "Sogo sell-partner approval; CosMozPay did not independently verify the reference."
                ),
                resource_id=str(provider.id),
                old_value=previous,
                new_value=approval_attestation,
            )
        return {
            "success": True,
            "data": self._serialize_provider(provider),
            "meta": {"source": "admin.providers", "action": "attest_sogo_partner_approval"},
        }

    def _extract_provider_updates(self, config: dict[str, Any]) -> dict[str, Any]:
        allowed_fields = {
            "description",
            "environment",
            "priority",
            "api_version",
        }
        return {key: value for key, value in config.items() if key in allowed_fields}

    def _extract_provider_state_updates(self, *, action: str, config: dict[str, Any]) -> dict[str, Any]:
        updates: dict[str, Any] = {}
        if action == "enable":
            updates["is_active"] = True
            updates["status"] = "active"
        elif action == "disable":
            updates["is_active"] = False
            updates["status"] = "inactive"

        for field in ("is_active", "status", "health_status"):
            if field in config:
                updates[field] = config.pop(field)
        requested_status = updates.get("status")
        requested_active = updates.get("is_active")
        status_active = str(requested_status).strip().lower() == "active" if requested_status is not None else None
        if requested_active is not None and status_active is not None and requested_active != status_active:
            raise ValidationException(
                detail="Provider status and activation state must agree.",
                error_code="PROVIDER_STATE_MISMATCH",
            )
        if requested_active is not None:
            updates["status"] = "active" if requested_active else "inactive"
        elif status_active is not None:
            updates["is_active"] = status_active
            updates["status"] = "active" if status_active else "inactive"
        return updates

    async def _apply_provider_configuration(
        self,
        *,
        provider: Any,
        update_fields: dict[str, Any],
    ) -> Any:
        if self.provider_repository is None:
            raise ValidationException(detail="Provider persistence is unavailable.", error_code="PROVIDER_UNAVAILABLE")

        if not update_fields:
            return provider
        return await self.provider_repository.update_provider(provider, **update_fields)

    def _clear_connection_fingerprint(self, provider: Any) -> None:
        existing: dict[str, Any] = {}
        if isinstance(provider.metadata_payload, str) and provider.metadata_payload.strip():
            try:
                decoded = json.loads(provider.metadata_payload)
                if isinstance(decoded, dict):
                    existing = decoded
            except json.JSONDecodeError:
                existing = {}
        existing.pop("cosmozpay_connection_fingerprint", None)
        provider.metadata_payload = json.dumps(existing, sort_keys=True) if existing else None

    def _connection_evidence_matches_current_configuration(self, provider: Any) -> bool:
        if not isinstance(provider.metadata_payload, str) or not provider.metadata_payload.strip():
            return False
        try:
            decoded = json.loads(provider.metadata_payload)
        except json.JSONDecodeError:
            return False
        stored = decoded.get("cosmozpay_connection_fingerprint") if isinstance(decoded, dict) else None
        if not isinstance(stored, str):
            return False
        code = normalize_provider_identifier(provider.code or provider.name)
        if code == "clubkonnect":
            code = "clubconnect"
        current = production_configuration_fingerprint(code)
        return stored == current

    def _record_connection_fingerprint(self, provider: Any) -> None:
        existing: dict[str, Any] = {}
        if isinstance(provider.metadata_payload, str) and provider.metadata_payload.strip():
            try:
                decoded = json.loads(provider.metadata_payload)
                if isinstance(decoded, dict):
                    existing = decoded
            except json.JSONDecodeError:
                existing = {}
        code = normalize_provider_identifier(provider.code or provider.name)
        if code == "clubkonnect":
            code = "clubconnect"
        existing["cosmozpay_connection_fingerprint"] = production_configuration_fingerprint(code)
        provider.metadata_payload = json.dumps(existing, sort_keys=True)

    async def _create_audit_log(
        self,
        *,
        actor_admin_id: UUID,
        action: str,
        description: str,
        resource_id: str,
        old_value: dict[str, Any],
        new_value: dict[str, Any],
    ) -> None:
        if self.audit_repository is None:
            return
        await self.audit_repository.create_audit_log(
            AuditLog(
                actor_type="admin",
                actor_id=str(actor_admin_id),
                action=action,
                category="admin_provider",
                description=description,
                resource_type="provider",
                resource_id=resource_id,
                old_value=json.dumps(old_value, default=str),
                new_value=json.dumps(new_value, default=str),
            )
        )
