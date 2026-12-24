from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import IntegrityError

from app.models.audit_log import AuditLog
from app.models.provider import Provider
from app.repositories.admin_repository import AdminRepository
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.provider_repository import ProviderRepository
from app.services.provider.health import ProviderHealthService
from app.services.provider.selector import ProviderSelector
from app.services.provider_runtime_configuration import runtime_configuration_status
from app.schemas.provider_schema import ProviderCreate
from app.utils.provider_identifiers import normalize_provider_identifier
from app.utils.exceptions import AuthorizationException, ValidationException


class ProviderAdministrationService:
    """Service for managing providers and integrations."""

    _KNOWN_IDENTITIES = {
        "aidapay": "AidaPay",
        "vtugate": "VTUGate",
        "sogo": "Sogo",
        "clubconnect": "ClubKonnect",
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
            runtime = runtime_configuration_status(code)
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
                    **runtime,
                }
            )
        return {"items": items}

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
                        detail="Only the configured catalogue providers can be registered through this setup flow.",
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

        provider = await self.provider_repository.get_provider_by_id(provider_uuid)
        if provider is None:
            raise ValidationException(detail="Provider not found.", error_code="PROVIDER_NOT_FOUND")

        old_payload = self._serialize_provider(provider)
        update_fields = self._extract_provider_updates(config)
        priority = update_fields.pop("priority", None)
        state_updates = self._extract_provider_state_updates(action=action, config=update_fields)
        if state_updates.get("is_active") is True or str(state_updates.get("status", "")).lower() == "active":
            runtime = runtime_configuration_status(provider.code)
            if not runtime["runtime_configuration_ready"]:
                missing = ", ".join(runtime["missing_configuration"])
                raise ValidationException(
                    detail=f"Provider runtime configuration is incomplete: {missing}.",
                    error_code="PROVIDER_RUNTIME_CONFIGURATION_MISSING",
                )

        async with self.session.begin():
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

            await self._create_audit_log(
                actor_admin_id=actor_admin_id,
                action="admin.provider.configure",
                description="Provider configuration updated by administrator.",
                resource_id=str(updated.id),
                old_value=old_payload,
                new_value=self._serialize_provider(updated),
            )

        return {
            "success": True,
            "data": self._serialize_provider(updated),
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
        runtime = runtime_configuration_status(provider.code)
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
            "supported_categories": self._supported_categories(provider.code),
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
            "vtugate": ["airtime", "data", "electricity"],
            "sogo": ["gift_cards"],
            "clubconnect": [],
        }.get(normalized, [])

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
