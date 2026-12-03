from __future__ import annotations

from typing import Any, Callable, Coroutine
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy.exc import IntegrityError

from app.schemas.catalogue_admin_schema import (
    CatalogueSyncRequest,
    ProductCreate,
    ProductFamilyCreate,
    ProductFamilyUpdate,
    ProductUpdate,
    SellingPriceCreate,
    SellingPriceRevision,
)
from app.services.admin.catalogue import CatalogueAdministrationService
from app.services.catalogue_sync_service import CatalogueSyncError
from app.utils.response import success_response


class CatalogueAdminController:
    """HTTP-facing orchestration for secured Admin catalogue operations."""

    def __init__(self, service: CatalogueAdministrationService) -> None:
        self.service = service

    async def execute(
        self,
        operation: Callable[..., Coroutine[Any, Any, Any]],
        *,
        message: str,
        status_code: int = status.HTTP_200_OK,
        **kwargs: Any,
    ) -> dict[str, Any]:
        try:
            result = await operation(**kwargs)
        except ValueError as exc:
            detail = str(exc)
            normalized = detail.casefold()
            if "not found" in normalized:
                status_code = status.HTTP_404_NOT_FOUND
            elif any(marker in normalized for marker in ("already exists", "overlap", "already running", "multiple")):
                status_code = status.HTTP_409_CONFLICT
            else:
                status_code = status.HTTP_422_UNPROCESSABLE_ENTITY
            raise HTTPException(status_code=status_code, detail=detail) from exc
        except IntegrityError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The requested catalogue change conflicts with an existing record.",
            ) from exc
        return success_response(result, message, status_code)

    async def trigger_sync(
        self,
        *,
        admin_id: UUID,
        payload: CatalogueSyncRequest,
        request_id: str | None,
    ) -> dict[str, Any]:
        if not self.service.sync_service.supports_catalogue_sync(payload.provider_code, payload.family_code):
            message = self.service.sync_service.unsupported_capability_message(
                payload.provider_code,
                payload.family_code,
            )
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=message)
        try:
            result = await self.service.trigger_sync(
                admin_id=admin_id,
                payload=payload,
                request_id=request_id,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=(
                    status.HTTP_409_CONFLICT
                    if "already running" in str(exc).casefold()
                    else status.HTTP_422_UNPROCESSABLE_ENTITY
                ),
                detail=str(exc),
            ) from exc
        except CatalogueSyncError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Provider catalogue synchronization failed. Inspect the synchronization history.",
            ) from exc
        if result.get("status") == "failed":
            message = "Catalogue synchronization failed; review the provider and error summary."
        elif result.get("status") == "succeeded_with_errors":
            message = "Catalogue synchronization completed with errors; review the error summary."
        else:
            message = "Catalogue synchronization completed."
        return success_response(result, message)
