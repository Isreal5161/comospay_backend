from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Awaitable, Callable, Literal, Protocol, cast
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Request, Response, status, status as http_status
from pydantic import BaseModel, ConfigDict, Field

from app.schemas.admin_schema import (
    AdminCreate,
    AdminUpdate,
    AdminUserDetailResponse,
    AdminUserListResponse,
    AdminUserManagementResponse,
    DashboardResponse,
)
from app.schemas.api_key_schema import APIKeyCreate, APIKeyRevokeSchema, APIKeyUpdate
from app.schemas.audit_log_schema import AuditLogFilterSchema
from app.schemas.kyc_schema import KYCApprovalSchema
from app.schemas.provider_schema import ProviderCreate
from app.utils.exceptions import AppException, AuthenticationException, AuthorizationException
from app.utils.logger import get_logger, log_api_event
from app.utils.response import success_response


class AdminService(Protocol):
    """Protocol for admin service dependency injection."""


class AdminDashboardRequest(BaseModel):
    """Request schema for dashboard queries."""

    period: str | None = Field(default=None, max_length=50, description="Optional reporting period.")
    start_date: str | None = Field(default=None, description="Optional start date filter.")
    end_date: str | None = Field(default=None, description="Optional end date filter.")


class UserManagementRequest(BaseModel):
    """Request schema for admin user management operations."""

    action: str = Field(..., max_length=50, description="User management action to perform.")
    reason: str | None = Field(default=None, description="Administrative reason for the action.")
    status: str | None = Field(default=None, max_length=50, description="Target user status.")
    metadata: dict[str, Any] | None = Field(default=None, description="Optional metadata payload.")


class WalletAdjustmentRequest(BaseModel):
    """Request schema for wallet adjustment operations."""

    user_id: UUID = Field(..., description="Identifier of the affected user.")
    wallet_id: UUID = Field(..., description="Identifier of the affected wallet.")
    amount: Decimal = Field(..., description="Adjustment amount; negative values debit the wallet.")
    currency: str = Field(..., min_length=3, max_length=10, description="Currency code.")
    reason: str = Field(..., min_length=1, max_length=500, description="Reason for the adjustment.")
    reference: str = Field(..., min_length=1, max_length=100, description="Idempotency reference for the adjustment.")


class WalletStateChangeRequest(BaseModel):
    """Request schema for wallet state change operations."""

    reason: str | None = Field(default=None, description="Optional reason for the state change.")


class WalletFundsMutationRequest(BaseModel):
    """Request schema for wallet lock and unlock operations."""

    amount: float = Field(..., description="Amount to mutate.")
    reason: str = Field(..., description="Reason for the operation.")
    reference: str | None = Field(default=None, description="Optional reference value.")


class WalletReconciliationRequest(BaseModel):
    """Request schema for wallet reconciliation operations."""

    dry_run: bool = Field(default=True, description="Whether to run reconciliation in dry-run mode.")


class TransactionReverseRequest(BaseModel):
    """Request schema for transaction reversal operations."""

    transaction_id: UUID = Field(..., description="Identifier of the transaction to reverse.")
    reason: str = Field(..., description="Reason for the reversal.")
    reference: str | None = Field(default=None, description="Optional reference value.")


class TransactionRetryRequest(BaseModel):
    """Request schema for transaction retry operations."""

    reason: str | None = Field(default=None, description="Optional reason for retrying the transaction.")


class TransactionResolveRequest(BaseModel):
    """Request schema for transaction resolution operations."""

    provider_status: str | None = Field(default=None, description="Optional provider status used for reconciliation.")


class ProviderManagementRequest(BaseModel):
    """Request schema for provider management operations."""

    action: str = Field(..., max_length=50, description="Provider action to perform.")
    config: dict[str, Any] | None = Field(default=None, description="Optional provider configuration payload.")


class SystemSettingsRequest(BaseModel):
    """Request schema for updating system settings."""

    updates: dict[str, Any] = Field(..., description="System settings updates to apply.")


class NotificationBroadcastRequest(BaseModel):
    """Request schema for admin notification broadcasts."""

    model_config = ConfigDict(extra="forbid")

    message: str = Field(..., min_length=1, max_length=5000, description="Broadcast message content.")
    title: str | None = Field(default=None, max_length=255, description="Optional broadcast title.")
    notification_type: Literal["Push", "In-App", "Email", "SMS", "Broadcast"] | None = Field(
        default=None,
        description="Notification channel selected in the Admin interface.",
    )
    audience: Literal[
        "All Users",
        "Verified Users",
        "Unverified Users",
        "Inactive Users",
        "Users with Wallet Balance",
        "Users by Network",
    ] | None = Field(default=None, description="Recipient audience selected in the Admin interface.")
    preview: str | None = Field(default=None, max_length=255, description="Optional notification preview text.")
    channel: str | None = Field(default=None, max_length=50, description="Legacy channel field.")
    recipients: list[UUID] | None = Field(
        default=None,
        max_length=5000,
        description="Optional explicit recipient user identifiers.",
    )
    metadata: dict[str, Any] | None = Field(default=None, description="Optional broadcast metadata.")


class NotificationRecipientReconciliationRequest(BaseModel):
    """Request schema for evidence-backed Admin email outcome reconciliation."""

    model_config = ConfigDict(extra="forbid")

    outcome: Literal["uncertain", "accepted", "rejected", "failed"] = Field(
        ...,
        description="Provider outcome; accepted means provider acceptance, not delivery.",
    )
    evidence_reference: str = Field(
        ...,
        min_length=1,
        max_length=255,
        pattern=r"^[A-Za-z0-9._:/-]+$",
        description="Non-secret provider log, case, or incident reference; URLs are not accepted.",
    )


class ReportGenerationRequest(BaseModel):
    """Request schema for report generation requests."""

    report_type: str = Field(..., max_length=100, description="Report type to generate.")
    format: str = Field(default="json", max_length=20, description="Output format.")
    period: str | None = Field(default=None, max_length=50, description="Optional reporting period.")
    start_date: str | None = Field(default=None, description="Optional start date filter.")
    end_date: str | None = Field(default=None, description="Optional end date filter.")


class FraudReviewRequest(BaseModel):
    """Validated request for a persisted fraud investigation transition."""

    model_config = ConfigDict(extra="forbid")

    signal_id: str = Field(..., min_length=1, max_length=80)
    action: Literal["review", "dismiss", "escalate", "resolve"]
    reason: str | None = Field(default=None, max_length=500)


class SupportTicketReplyRequest(BaseModel):
    """Validated request body for a support-message reply."""

    model_config = ConfigDict(extra="forbid")

    content: str = Field(..., min_length=1, max_length=5000)
    is_internal: bool = Field(default=False)


class SupportTicketUpdateRequest(BaseModel):
    """Validated request for changing support ticket state."""

    model_config = ConfigDict(extra="forbid")

    status: str | None = Field(default=None, max_length=32)
    priority: str | None = Field(default=None, max_length=32)
    assignee_id: UUID | None = Field(default=None)
    note: str | None = Field(default=None, max_length=500)


class AdminController:
    """Thin FastAPI controller for administrative operations."""

    def __init__(self, admin_service: AdminService, logger: logging.Logger | None = None) -> None:
        self.admin_service = admin_service
        self.logger = logger or get_logger(__name__)
        self.router = APIRouter(prefix="/admin", tags=["Admin"])
        self._register_routes()

    def _register_routes(self) -> None:
        self.router.get(
            "/dashboard",
            status_code=status.HTTP_200_OK,
            response_model=DashboardResponse,
        )(self.get_dashboard)
        self.router.get("/me", status_code=status.HTTP_200_OK)(self.get_me)
        self.router.get("/fraud", status_code=status.HTTP_200_OK)(self.list_fraud)
        self.router.post("/fraud/review", status_code=status.HTTP_200_OK)(self.review_fraud_signal)
        self.router.get("/support", status_code=status.HTTP_200_OK)(self.list_support_tickets)
        self.router.get("/support/assignees", status_code=status.HTTP_200_OK)(self.list_support_assignees)
        self.router.get("/support/{ticket_id}", status_code=status.HTTP_200_OK)(self.get_support_ticket)
        self.router.post("/support/{ticket_id}/reply", status_code=status.HTTP_200_OK)(self.reply_to_support_ticket)
        self.router.patch("/support/{ticket_id}/status", status_code=status.HTTP_200_OK)(self.update_support_ticket)
        self.router.get(
            "/users",
            status_code=status.HTTP_200_OK,
            response_model=AdminUserListResponse,
        )(self.list_users)
        self.router.get(
            "/users/{user_id}",
            status_code=status.HTTP_200_OK,
            response_model=AdminUserDetailResponse,
        )(self.get_user)
        self.router.post(
            "/users/{user_id}/manage",
            status_code=status.HTTP_200_OK,
            response_model=AdminUserManagementResponse,
        )(self.manage_user)
        self.router.get("/kyc", status_code=status.HTTP_200_OK)(self.list_kyc)
        self.router.post("/users/{user_id}/kyc/{kyc_id}/review", status_code=status.HTTP_200_OK)(self.review_kyc)
        self.router.post("/wallets/adjust", status_code=status.HTTP_200_OK)(self.adjust_wallet)
        self.router.get("/wallets", status_code=status.HTTP_200_OK)(self.list_wallets)
        self.router.get("/wallets/search", status_code=status.HTTP_200_OK)(self.search_wallets)
        self.router.get("/wallets/{wallet_id}", status_code=status.HTTP_200_OK)(self.get_wallet_details)
        self.router.get("/wallets/user/{user_id}", status_code=status.HTTP_200_OK)(self.get_user_wallet)
        self.router.get("/wallets/{wallet_id}/history", status_code=status.HTTP_200_OK)(self.wallet_history)
        self.router.get(
            "/users/{user_id}/wallets/{wallet_id}/ledger/reference",
            status_code=status.HTTP_200_OK,
        )(self.get_user_ledger_by_reference)
        self.router.get("/wallets/{wallet_id}/analytics", status_code=status.HTTP_200_OK)(self.wallet_analytics)
        self.router.post("/wallets/{wallet_id}/freeze", status_code=status.HTTP_200_OK)(self.freeze_wallet)
        self.router.post("/wallets/{wallet_id}/unfreeze", status_code=status.HTTP_200_OK)(self.unfreeze_wallet)
        self.router.post("/wallets/{wallet_id}/lock", status_code=status.HTTP_200_OK)(self.lock_wallet)
        self.router.post("/wallets/{wallet_id}/unlock", status_code=status.HTTP_200_OK)(self.unlock_wallet)
        self.router.post("/wallets/{wallet_id}/reconcile", status_code=status.HTTP_200_OK)(self.reconcile_wallet)
        self.router.get("/transactions", status_code=status.HTTP_200_OK)(self.list_transactions)
        self.router.get("/users/{user_id}/transactions", status_code=status.HTTP_200_OK)(self.list_user_transactions)
        self.router.get("/transactions/{transaction_id}", status_code=status.HTTP_200_OK)(self.get_transaction_details)
        self.router.post("/transactions/{transaction_id}/reverse", status_code=status.HTTP_200_OK)(self.reverse_transaction)
        self.router.post("/transactions/{transaction_id}/retry", status_code=status.HTTP_200_OK)(self.retry_failed_transaction)
        self.router.post("/transactions/{transaction_id}/resolve", status_code=status.HTTP_200_OK)(self.resolve_transaction)
        self.router.get("/transactions/{transaction_id}/timeline", status_code=status.HTTP_200_OK)(self.transaction_timeline)
        self.router.get("/providers", status_code=status.HTTP_200_OK)(self.list_providers)
        self.router.post("/providers/{provider_id}/configure", status_code=status.HTTP_200_OK)(self.configure_provider)
        self.router.get("/settings", status_code=status.HTTP_200_OK)(self.get_system_settings)
        self.router.put("/settings", status_code=status.HTTP_200_OK)(self.update_system_settings)
        self.router.get("/audit-logs", status_code=status.HTTP_200_OK)(self.list_audit_logs)
        self.router.post("/api-keys", status_code=status.HTTP_201_CREATED)(self.create_api_key)
        self.router.put("/api-keys/{api_key_id}", status_code=status.HTTP_200_OK)(self.update_api_key)
        self.router.post("/api-keys/{api_key_id}/revoke", status_code=status.HTTP_200_OK)(self.revoke_api_key)
        self.router.get("/notifications", status_code=status.HTTP_200_OK)(self.list_notification_history)
        self.router.post("/notifications/broadcast", status_code=status.HTTP_201_CREATED)(self.broadcast_notification)
        self.router.get("/statistics", status_code=status.HTTP_200_OK)(self.get_platform_statistics)
        self.router.get("/finance", status_code=status.HTTP_200_OK)(self.get_finance_report)
        self.router.get("/finance/transactions/{transaction_id}", status_code=status.HTTP_200_OK)(
            self.get_finance_transaction
        )
        self.router.get("/monitoring", status_code=status.HTTP_200_OK)(self.get_service_monitoring)
        self.router.post("/reports", status_code=status.HTTP_200_OK)(self.generate_report)
        self.router.post("/admins", status_code=status.HTTP_201_CREATED)(self.create_admin_account)
        self.router.put("/admins/{admin_id}", status_code=status.HTTP_200_OK)(self.update_admin_account)
        self.router.post("/sessions/{session_id}/revoke", status_code=status.HTTP_200_OK)(self.revoke_user_session)
        self.router.get("/users/{user_id}/sessions", status_code=status.HTTP_200_OK)(self.list_user_sessions)
        self.router.post(
            "/users/{user_id}/sessions/{session_id}/revoke",
            status_code=status.HTTP_200_OK,
        )(self.revoke_user_session_for_user)
        self.router.post("/users/{user_id}/sessions/revoke-all", status_code=status.HTTP_200_OK)(self.revoke_all_user_sessions)
        self.router.get("/users/{user_id}/sessions/count", status_code=status.HTTP_200_OK)(self.get_active_session_count)

    async def get_dashboard(self, payload: AdminDashboardRequest | None = None, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Handle administrator dashboard requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        request_payload = payload.model_dump() if payload else {}
        return await self._execute(
            action="get_dashboard",
            handler=self._resolve_handler("get_dashboard_stats"),
            payload={"admin_id": target_admin_id, **request_payload},
            success_message="Dashboard data retrieved successfully.",
        )

    async def get_me(self, request: Request) -> dict[str, Any]:
        """Resolve and return the authoritative profile for the Admin JWT identity."""
        auth_user = getattr(request.state, "auth_user", None) if request is not None else None
        if auth_user is None or getattr(auth_user, "identity_type", "user") != "admin":
            raise AuthorizationException(detail="An Admin identity is required.")
        raw_admin_id = getattr(auth_user, "user_id", None)
        try:
            admin_id = UUID(str(raw_admin_id))
        except (ValueError, TypeError) as exc:
            raise AuthenticationException("Admin identity is invalid.") from exc
        return await self._execute(
            action="get_admin_profile",
            handler=self._resolve_handler("get_admin_profile"),
            payload={"admin_id": admin_id, "token_role": str(getattr(auth_user, "role", ""))},
            success_message="Admin profile retrieved successfully.",
        )

    async def list_fraud(
        self,
        page: int = 1,
        page_size: int = 20,
        search: str | None = None,
        status: str | None = None,
        risk_level: str | None = None,
        event_type: str | None = None,
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        """Handle fraud monitoring requests."""
        target_admin_id = self._require_authenticated_admin_id(request)
        return await self._execute(
            action="list_fraud",
            handler=self._resolve_handler("list_fraud"),
            payload={
                "admin_id": target_admin_id,
                "page": page,
                "page_size": page_size,
                "search": search,
                "status": status,
                "risk_level": risk_level,
                "event_type": event_type,
            },
            success_message="Fraud review data retrieved successfully.",
        )

    async def review_fraud_signal(
        self,
        payload: FraudReviewRequest,
        *,
        request: Request,
    ) -> dict[str, Any]:
        """Handle manual fraud review requests."""
        target_admin_id = self._require_authenticated_admin_id(request)
        auth_user = getattr(request.state, "auth_user", None)
        role = str(getattr(auth_user, "role", "")).strip().lower().replace(" ", "_")
        if role not in {"admin", "super_admin"}:
            raise AuthorizationException(detail="Your administrator role cannot review fraud signals.")
        return await self._execute(
            action="review_fraud_signal",
            handler=self._resolve_handler("review_fraud_signal"),
            payload={
                "reviewer_admin_id": target_admin_id,
                **payload.model_dump(exclude_unset=True),
            },
            success_message="Fraud signal reviewed successfully.",
        )

    async def list_support_tickets(
        self,
        page: int = 1,
        page_size: int = 20,
        search: str | None = None,
        status: str | None = None,
        priority: str | None = None,
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        target_admin_id = self._require_authenticated_admin_id(request)
        return await self._execute(
            action="list_support_tickets",
            handler=self._resolve_handler("list_support_tickets"),
            payload={
                "admin_id": target_admin_id,
                "page": page,
                "page_size": page_size,
                "search": search,
                "status": status,
                "priority": priority,
            },
            success_message="Support tickets retrieved successfully.",
        )

    async def list_support_assignees(self, *, request: Request) -> dict[str, Any]:
        target_admin_id = self._require_authenticated_admin_id(request)
        return await self._execute(
            action="list_support_assignees",
            handler=self._resolve_handler("list_support_assignees"),
            payload={"admin_id": target_admin_id},
            success_message="Support assignees retrieved successfully.",
        )

    async def get_support_ticket(
        self,
        ticket_id: str,
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        target_admin_id = self._require_authenticated_admin_id(request)
        return await self._execute(
            action="get_support_ticket",
            handler=self._resolve_handler("get_support_ticket"),
            payload={"admin_id": target_admin_id, "ticket_id": ticket_id},
            success_message="Support ticket retrieved successfully.",
        )

    async def reply_to_support_ticket(
        self,
        ticket_id: str,
        payload: SupportTicketReplyRequest,
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        target_admin_id = self._require_authenticated_admin_id(request)
        return await self._execute(
            action="reply_to_support_ticket",
            handler=self._resolve_handler("reply_to_support_ticket"),
            payload={
                "admin_id": target_admin_id,
                "ticket_id": ticket_id,
                "content": payload.content,
                "is_internal": payload.is_internal,
            },
            success_message="Support reply saved successfully.",
        )

    async def update_support_ticket(
        self,
        ticket_id: str,
        payload: SupportTicketUpdateRequest,
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        target_admin_id = self._require_authenticated_admin_id(request)
        update_payload = payload.model_dump(exclude_unset=True)
        service_payload: dict[str, Any] = {
            "admin_id": target_admin_id,
            "ticket_id": ticket_id,
        }
        for key, value in update_payload.items():
            service_payload[key] = value
        if "assignee_id" in update_payload:
            service_payload["assignee_provided"] = True
        return await self._execute(
            action="update_support_ticket",
            handler=self._resolve_handler("update_support_ticket"),
            payload=service_payload,
            success_message="Support ticket updated successfully.",
        )

    @staticmethod
    def _require_authenticated_admin_id(request: Request) -> UUID:
        auth_user = getattr(request.state, "auth_user", None) or getattr(request.state, "user", None)
        if auth_user is None or getattr(auth_user, "identity_type", None) != "admin":
            raise AuthorizationException(detail="An Admin identity is required.")
        role = str(getattr(auth_user, "role", "") or "").strip().lower().replace(" ", "_")
        if not role:
            raise AuthorizationException(detail="Administrator role is invalid.")
        try:
            return UUID(str(getattr(auth_user, "user_id", "")))
        except (ValueError, TypeError) as exc:
            raise AuthorizationException(detail="Administrator identity is invalid.") from exc

    async def list_users(
        self,
        page: int = 1,
        page_size: int = 20,
        search: str | None = None,
        status: str | None = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        """Handle user management listing requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="list_users",
            handler=self._resolve_handler("list_users"),
            payload={
                "admin_id": target_admin_id,
                "page": page,
                "page_size": page_size,
                "search": search,
                "status": status,
                "sort_by": sort_by,
                "sort_order": sort_order,
            },
            success_message="Users retrieved successfully.",
        )

    async def get_user(self, user_id: UUID, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Handle user lookup requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="get_user",
            handler=self._resolve_handler("get_user"),
            payload={"admin_id": target_admin_id, "user_id": user_id},
            success_message="User retrieved successfully.",
        )

    async def get_user_activity(
        self,
        user_id: UUID,
        page: int = 1,
        page_size: int = 20,
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="get_user_activity",
            handler=self._resolve_handler("get_user_activity"),
            payload={
                "admin_id": target_admin_id,
                "user_id": user_id,
                "page": page,
                "page_size": page_size,
            },
            success_message="User admin activity retrieved successfully.",
        )

    async def manage_user(self, user_id: UUID, payload: UserManagementRequest, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Handle user management requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="manage_user",
            handler=self._resolve_handler("manage_user"),
            payload={
                "admin_id": target_admin_id,
                "user_id": user_id,
                "action": payload.action,
                "reason": payload.reason,
                "status": payload.status,
                "metadata": payload.metadata,
            },
            success_message="User management action completed successfully.",
        )

    async def review_kyc(
        self,
        user_id: UUID,
        kyc_id: UUID,
        payload: KYCApprovalSchema,
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        """Handle KYC approval and rejection requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="review_kyc",
            handler=self._resolve_handler("review_kyc"),
            payload={
                "admin_id": target_admin_id,
                "user_id": user_id,
                "kyc_id": kyc_id,
                "action": payload.approval_status,
                "review_notes": payload.review_notes,
            },
            success_message="KYC review completed successfully.",
        )

    async def list_kyc(
        self,
        page: int = 1,
        page_size: int = 20,
        search: str | None = None,
        status: str | None = None,
        document_type: str | None = None,
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="list_kyc",
            handler=self._resolve_handler("list_kyc"),
            payload={
                "admin_id": target_admin_id,
                "page": page,
                "page_size": page_size,
                "search": search,
                "status": status,
                "document_type": document_type,
            },
            success_message="KYC records retrieved successfully.",
        )

    async def get_user_kyc(
        self,
        user_id: UUID,
        page: int = 1,
        page_size: int = 20,
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="get_user_kyc",
            handler=self._resolve_handler("get_user_kyc"),
            payload={
                "admin_id": target_admin_id,
                "user_id": user_id,
                "page": page,
                "page_size": page_size,
            },
            success_message="User KYC records retrieved successfully.",
        )

    async def adjust_wallet(self, payload: WalletAdjustmentRequest, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Handle wallet adjustment requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="adjust_wallet",
            handler=self._resolve_handler("adjust_wallet"),
            payload={
                "admin_id": target_admin_id,
                "user_id": payload.user_id,
                "wallet_id": payload.wallet_id,
                "amount": payload.amount,
                "currency": payload.currency,
                "reason": payload.reason,
                "reference": payload.reference,
            },
            success_message="Wallet adjustment completed successfully.",
        )

    async def list_wallets(
        self,
        page: int = 1,
        page_size: int = 20,
        status: str | None = None,
        wallet_type: str | None = None,
        currency: str | None = None,
        query: str | None = None,
        order_by: str = "created_at",
        descending: bool = True,
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        """Handle wallet listing requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="list_wallets",
            handler=self._resolve_handler("list_wallets"),
            payload={
                "admin_id": target_admin_id,
                "page": page,
                "page_size": page_size,
                "status": status,
                "wallet_type": wallet_type,
                "currency": currency,
                "query": query,
                "order_by": order_by,
                "descending": descending,
            },
            success_message="Wallets retrieved successfully.",
        )

    async def get_wallet_details(self, wallet_id: UUID, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Handle wallet detail lookup requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="get_wallet_details",
            handler=self._resolve_handler("get_wallet_details"),
            payload={"admin_id": target_admin_id, "wallet_id": wallet_id},
            success_message="Wallet retrieved successfully.",
        )

    async def get_user_wallet(self, user_id: UUID, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Handle user wallet lookup requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="get_user_wallet",
            handler=self._resolve_handler("get_user_wallet"),
            payload={"admin_id": target_admin_id, "user_id": user_id},
            success_message="User wallet retrieved successfully.",
        )

    async def get_user_wallet_profile(
        self,
        user_id: UUID,
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="get_user_wallet_profile",
            handler=self._resolve_handler("get_user_wallet_profile"),
            payload={"admin_id": target_admin_id, "user_id": user_id},
            success_message="User wallet profile retrieved successfully.",
        )

    async def search_wallets(
        self,
        query: str,
        page: int = 1,
        page_size: int = 20,
        status: str | None = None,
        wallet_type: str | None = None,
        currency: str | None = None,
        order_by: str = "created_at",
        descending: bool = True,
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        """Handle wallet search requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="search_wallets",
            handler=self._resolve_handler("search_wallets"),
            payload={
                "admin_id": target_admin_id,
                "query": query,
                "page": page,
                "page_size": page_size,
                "status": status,
                "wallet_type": wallet_type,
                "currency": currency,
                "order_by": order_by,
                "descending": descending,
            },
            success_message="Wallet search completed successfully.",
        )

    async def wallet_history(
        self,
        wallet_id: UUID,
        page: int = 1,
        page_size: int = 20,
        sort_by: str = "created_at",
        sort_desc: bool = True,
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        """Handle wallet transaction history requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="wallet_history",
            handler=self._resolve_handler("wallet_history"),
            payload={
                "admin_id": target_admin_id,
                "wallet_id": wallet_id,
                "page": page,
                "page_size": page_size,
                "sort_by": sort_by,
                "sort_desc": sort_desc,
            },
            success_message="Wallet history retrieved successfully.",
        )

    async def get_user_ledger(
        self,
        user_id: UUID,
        wallet_id: UUID,
        page: int = 1,
        page_size: int = 20,
        currency: str | None = None,
        status_filter: str | None = None,
        entry_type: str | None = None,
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="get_user_ledger",
            handler=self._resolve_handler("get_user_ledger"),
            payload={
                "admin_id": target_admin_id,
                "user_id": user_id,
                "wallet_id": wallet_id,
                "page": page,
                "page_size": page_size,
                "currency": currency,
                "status": status_filter,
                "entry_type": entry_type,
            },
            success_message="Wallet ledger retrieved successfully.",
        )

    async def list_admin_adjustments(
        self,
        *,
        page: int = 1,
        page_size: int = 20,
        search: str | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        request: Request,
    ) -> dict[str, Any]:
        target_admin_id = self._resolve_effective_admin_id(admin_id=None, request=request)
        return await self._execute(
            action="list_admin_adjustments",
            handler=self._resolve_handler("list_admin_adjustments"),
            payload={
                "admin_id": target_admin_id,
                "page": page,
                "page_size": page_size,
                "search": search,
                "start_date": start_date,
                "end_date": end_date,
            },
            success_message="Admin wallet adjustments retrieved successfully.",
        )

    async def get_user_ledger_by_reference(
        self,
        user_id: UUID,
        wallet_id: UUID,
        transaction_reference: str,
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="get_user_ledger_by_reference",
            handler=self._resolve_handler("get_user_ledger_by_reference"),
            payload={
                "admin_id": target_admin_id,
                "user_id": user_id,
                "wallet_id": wallet_id,
                "transaction_reference": transaction_reference,
            },
            success_message="Wallet ledger reference retrieved successfully.",
        )

    async def wallet_analytics(
        self,
        wallet_id: UUID,
        start_date: str | None = None,
        end_date: str | None = None,
        status: str | None = None,
        transaction_type: str | None = None,
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        """Handle wallet analytics requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="wallet_analytics",
            handler=self._resolve_handler("wallet_analytics"),
            payload={
                "admin_id": target_admin_id,
                "wallet_id": wallet_id,
                "start_date": start_date,
                "end_date": end_date,
                "status": status,
                "transaction_type": transaction_type,
            },
            success_message="Wallet analytics retrieved successfully.",
        )

    async def freeze_wallet(
        self,
        wallet_id: UUID,
        payload: WalletStateChangeRequest | None = None,
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        """Handle wallet freeze requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        request_payload = payload.model_dump(exclude_unset=True) if payload else {}
        return await self._execute(
            action="freeze_wallet",
            handler=self._resolve_handler("freeze_wallet"),
            payload={"admin_id": target_admin_id, "wallet_id": wallet_id, **request_payload},
            success_message="Wallet frozen successfully.",
        )

    async def unfreeze_wallet(self, wallet_id: UUID, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Handle wallet unfreeze requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="unfreeze_wallet",
            handler=self._resolve_handler("unfreeze_wallet"),
            payload={"admin_id": target_admin_id, "wallet_id": wallet_id},
            success_message="Wallet unfrozen successfully.",
        )

    async def lock_wallet(
        self,
        wallet_id: UUID,
        payload: WalletFundsMutationRequest,
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        """Handle wallet lock requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="lock_wallet",
            handler=self._resolve_handler("lock_wallet"),
            payload={"admin_id": target_admin_id, "wallet_id": wallet_id, **payload.model_dump(exclude_unset=True)},
            success_message="Wallet funds locked successfully.",
        )

    async def unlock_wallet(
        self,
        wallet_id: UUID,
        payload: WalletFundsMutationRequest,
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        """Handle wallet unlock requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="unlock_wallet",
            handler=self._resolve_handler("unlock_wallet"),
            payload={"admin_id": target_admin_id, "wallet_id": wallet_id, **payload.model_dump(exclude_unset=True)},
            success_message="Wallet funds unlocked successfully.",
        )

    async def reconcile_wallet(
        self,
        wallet_id: UUID,
        payload: WalletReconciliationRequest | None = None,
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        """Handle wallet reconciliation requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        request_payload = payload.model_dump(exclude_unset=True) if payload else {}
        return await self._execute(
            action="reconcile_wallet",
            handler=self._resolve_handler("reconcile_wallet"),
            payload={"admin_id": target_admin_id, "wallet_id": wallet_id, **request_payload},
            success_message="Wallet reconciliation completed successfully.",
        )

    async def list_transactions(
        self,
        *,
        page: int = 1,
        page_size: int = 20,
        user_id: UUID | None = None,
        status: str | None = None,
        category: str | None = None,
        transaction_type: str | None = None,
        currency: str | None = None,
        search: str | None = None,
        provider: str | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        order_by: str = "created_at",
        descending: bool = True,
        admin_id: UUID | None = None,
        request: Request,
    ) -> dict[str, Any]:
        """Handle transaction monitoring requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="list_transactions",
            handler=self._resolve_handler("list_transactions"),
            payload={
                "admin_id": target_admin_id,
                "page": page,
                "page_size": page_size,
                "user_id": str(user_id) if user_id else None,
                "status": status,
                "category": category,
                "transaction_type": transaction_type,
                "currency": currency,
                "search": search,
                "provider": provider,
                "start_date": start_date,
                "end_date": end_date,
                "order_by": order_by,
                "descending": descending,
            },
            success_message="Transactions retrieved successfully.",
        )

    async def list_payments(
        self,
        *,
        page: int = 1,
        page_size: int = 20,
        payment_category: str | None = None,
        status: str | None = None,
        method: str | None = None,
        search: str | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        descending: bool = True,
        request: Request,
    ) -> dict[str, Any]:
        target_admin_id = self._resolve_effective_admin_id(admin_id=None, request=request)
        return await self._execute(
            action="list_payments",
            handler=self._resolve_handler("list_payments"),
            payload={
                "admin_id": target_admin_id,
                "page": page,
                "page_size": page_size,
                "payment_category": payment_category,
                "status": status,
                "method": method,
                "search": search,
                "start_date": start_date,
                "end_date": end_date,
                "descending": descending,
            },
            success_message="Payments retrieved successfully.",
        )

    async def get_payment_details(
        self,
        transaction_id: UUID,
        *,
        request: Request,
    ) -> dict[str, Any]:
        target_admin_id = self._resolve_effective_admin_id(admin_id=None, request=request)
        return await self._execute(
            action="get_payment_details",
            handler=self._resolve_handler("get_payment_details"),
            payload={"admin_id": target_admin_id, "transaction_id": transaction_id},
            success_message="Payment details retrieved successfully.",
        )

    async def list_user_transactions(
        self,
        user_id: UUID,
        *,
        page: int = 1,
        page_size: int = 20,
        status: str | None = None,
        category: str | None = None,
        transaction_type: str | None = None,
        currency: str | None = None,
        search: str | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        order_by: str = "created_at",
        descending: bool = True,
        request: Request,
    ) -> dict[str, Any]:
        return await self.list_transactions(
            page=page,
            page_size=page_size,
            user_id=user_id,
            status=status,
            category=category,
            transaction_type=transaction_type,
            currency=currency,
            search=search,
            start_date=start_date,
            end_date=end_date,
            order_by=order_by,
            descending=descending,
            request=request,
        )

    async def get_user_transaction_details(
        self,
        user_id: UUID,
        transaction_id: UUID,
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="get_user_transaction_details",
            handler=self._resolve_handler("get_user_transaction_details"),
            payload={
                "admin_id": target_admin_id,
                "user_id": user_id,
                "transaction_id": transaction_id,
            },
            success_message="User transaction retrieved successfully.",
        )

    async def reverse_transaction(self, transaction_id: UUID, payload: TransactionReverseRequest, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Handle transaction reversal requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="reverse_transaction",
            handler=self._resolve_handler("reverse_transaction"),
            payload={
                "admin_id": target_admin_id,
                "transaction_id": transaction_id,
                "reason": payload.reason,
                "reference": payload.reference,
            },
            success_message="Transaction reversal completed successfully.",
        )

    async def get_transaction_details(self, transaction_id: UUID, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Handle transaction detail retrieval requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="get_transaction_details",
            handler=self._resolve_handler("get_transaction_details"),
            payload={"admin_id": target_admin_id, "transaction_id": transaction_id},
            success_message="Transaction retrieved successfully.",
        )

    async def retry_failed_transaction(self, transaction_id: UUID, payload: TransactionRetryRequest | None = None, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Handle retry requests for failed transactions."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        request_payload = payload.model_dump(exclude_unset=True) if payload else {}
        return await self._execute(
            action="retry_failed_transaction",
            handler=self._resolve_handler("retry_failed_transaction"),
            payload={"admin_id": target_admin_id, "transaction_id": transaction_id, **request_payload},
            success_message="Transaction retry completed successfully.",
        )

    async def resolve_transaction(self, transaction_id: UUID, payload: TransactionResolveRequest | None = None, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Handle transaction resolution requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        request_payload = payload.model_dump(exclude_unset=True) if payload else {}
        return await self._execute(
            action="resolve_transaction",
            handler=self._resolve_handler("resolve_transaction"),
            payload={"admin_id": target_admin_id, "transaction_id": transaction_id, **request_payload},
            success_message="Transaction resolution completed successfully.",
        )

    async def transaction_timeline(self, transaction_id: UUID, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Handle transaction timeline requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="transaction_timeline",
            handler=self._resolve_handler("transaction_timeline"),
            payload={"admin_id": target_admin_id, "transaction_id": transaction_id},
            success_message="Transaction timeline retrieved successfully.",
        )

    async def list_providers(self, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Handle provider management listing requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="list_providers",
            handler=self._resolve_handler("list_providers"),
            payload={"admin_id": target_admin_id},
            success_message="Providers retrieved successfully.",
        )

    async def list_provider_setup(self, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="list_provider_setup",
            handler=self._resolve_handler("list_provider_setup"),
            payload={"admin_id": target_admin_id},
            success_message="Provider setup readiness retrieved successfully.",
        )

    async def initialize_provider_identities(
        self,
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="initialize_provider_identities",
            handler=self._resolve_handler("initialize_provider_identities"),
            payload={
                "admin_id": target_admin_id,
                "request_id": getattr(request.state, "request_id", None),
            },
            success_message="Provider identities initialized without runtime credentials.",
        )

    async def test_provider_connection(
        self,
        provider_id: UUID,
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="test_provider_connection",
            handler=self._resolve_handler("test_provider_connection"),
            payload={
                "provider_id": str(provider_id),
                "admin_id": target_admin_id,
                "request_id": getattr(request.state, "request_id", None),
            },
            success_message="Provider connectivity verified with a non-transactional operation.",
        )

    async def create_provider_identity(
        self,
        payload: ProviderCreate,
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="create_provider_identity",
            handler=self._resolve_handler("create_provider_identity"),
            payload={
                "admin_id": target_admin_id,
                "payload": payload,
                "request_id": getattr(request.state, "request_id", None),
            },
            success_message="Provider identity registered without runtime secrets.",
        )

    async def configure_provider(self, provider_id: UUID, payload: ProviderManagementRequest, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Handle provider configuration requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="configure_provider",
            handler=self._resolve_handler("configure_provider"),
            payload={
                "admin_id": target_admin_id,
                "provider_id": provider_id,
                "action": payload.action,
                "config": payload.config,
            },
            success_message="Provider configuration updated successfully.",
        )

    async def activate_provider(self, provider_id: UUID, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Activate a provider only after independent backend validation."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="activate_provider",
            handler=self._resolve_handler("activate_provider"),
            payload={
                "admin_id": target_admin_id,
                "provider_id": provider_id,
                "request_id": getattr(request.state, "request_id", None),
            },
            success_message="Provider activated successfully.",
        )

    async def deactivate_provider(self, provider_id: UUID, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Deactivate a provider with authorization and audit logging."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="deactivate_provider",
            handler=self._resolve_handler("deactivate_provider"),
            payload={
                "admin_id": target_admin_id,
                "provider_id": provider_id,
                "request_id": getattr(request.state, "request_id", None),
            },
            success_message="Provider deactivated successfully.",
        )

    async def get_system_settings(self, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Handle system settings retrieval requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="get_system_settings",
            handler=self._resolve_handler("get_system_settings"),
            payload={"admin_id": target_admin_id},
            success_message="System settings retrieved successfully.",
        )

    async def update_system_settings(self, payload: SystemSettingsRequest, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Handle system settings update requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="update_system_settings",
            handler=self._resolve_handler("update_system_settings"),
            payload={"admin_id": target_admin_id, "updates": payload.updates},
            success_message="System settings updated successfully.",
        )

    async def list_audit_logs(self, payload: AuditLogFilterSchema | None = None, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Handle audit log requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        request_payload = payload.model_dump(exclude_unset=True) if payload else {}
        return await self._execute(
            action="list_audit_logs",
            handler=self._resolve_handler("list_audit_logs"),
            payload={"admin_id": target_admin_id, **request_payload},
            success_message="Audit logs retrieved successfully.",
        )

    async def create_api_key(self, payload: APIKeyCreate, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Handle API key creation requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="create_api_key",
            handler=self._resolve_handler("create_api_key"),
            payload={"admin_id": target_admin_id, **payload.model_dump(exclude_unset=True)},
            success_message="API key created successfully.",
        )

    async def update_api_key(self, api_key_id: UUID, payload: APIKeyUpdate, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Handle API key update requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="update_api_key",
            handler=self._resolve_handler("update_api_key"),
            payload={"admin_id": target_admin_id, "key_id": str(api_key_id), **payload.model_dump(exclude_unset=True)},
            success_message="API key updated successfully.",
        )

    async def revoke_api_key(self, api_key_id: UUID, payload: APIKeyRevokeSchema, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Handle API key revocation requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="revoke_api_key",
            handler=self._resolve_handler("revoke_api_key"),
            payload={"admin_id": target_admin_id, "key_id": str(api_key_id), **payload.model_dump(exclude_unset=True)},
            success_message="API key revoked successfully.",
        )

    async def broadcast_notification(
        self,
        payload: NotificationBroadcastRequest,
        admin_id: UUID | None = None,
        *,
        request: Request,
        idempotency_key: UUID = Header(..., alias="Idempotency-Key"),
        response: Response,
    ) -> dict[str, Any]:
        """Handle notification broadcast requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        result = await self._execute(
            action="broadcast_notification",
            handler=self._resolve_handler("broadcast_notification"),
            payload={
                "admin_id": target_admin_id,
                "idempotency_key": idempotency_key,
                **payload.model_dump(exclude_unset=True),
            },
            success_message="Notification broadcast completed successfully.",
        )
        data = result.get("data")
        if isinstance(data, dict):
            if data.get("status") == "Processing":
                response.status_code = status.HTTP_202_ACCEPTED
            elif data.get("replayed"):
                response.status_code = status.HTTP_200_OK
        return result

    async def list_notification_history(
        self,
        page: int = 1,
        page_size: int = 50,
        *,
        request: Request,
    ) -> dict[str, Any]:
        target_admin_id = self._resolve_effective_admin_id(admin_id=None, request=request)
        return await self._execute(
            action="list_notification_history",
            handler=self._resolve_handler("list_notification_history"),
            payload={
                "admin_id": target_admin_id,
                "page": page,
                "page_size": page_size,
            },
            success_message="Notification history retrieved successfully.",
        )

    async def get_notification_submission_status(
        self,
        idempotency_key: UUID,
        *,
        request: Request,
    ) -> dict[str, Any]:
        target_admin_id = self._resolve_effective_admin_id(admin_id=None, request=request)
        return await self._execute(
            action="get_notification_submission_status",
            handler=self._resolve_handler("get_notification_submission_status"),
            payload={
                "admin_id": target_admin_id,
                "idempotency_key": idempotency_key,
            },
            success_message="Notification submission status retrieved successfully.",
        )

    async def reconcile_notification_recipient(
        self,
        idempotency_key: UUID,
        notification_id: UUID,
        payload: NotificationRecipientReconciliationRequest,
        *,
        request: Request,
    ) -> dict[str, Any]:
        target_admin_id = self._resolve_effective_admin_id(admin_id=None, request=request)
        return await self._execute(
            action="reconcile_notification_recipient",
            handler=self._resolve_handler("reconcile_notification_recipient"),
            payload={
                "admin_id": target_admin_id,
                "idempotency_key": idempotency_key,
                "notification_id": notification_id,
                **payload.model_dump(),
            },
            success_message="Notification recipient outcome reconciled.",
        )

    async def get_platform_statistics(self, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Handle platform statistics requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="get_platform_statistics",
            handler=self._resolve_handler("get_platform_statistics"),
            payload={"admin_id": target_admin_id},
            success_message="Platform statistics retrieved successfully.",
        )

    async def get_finance_report(
        self,
        page: int = 1,
        page_size: int = 20,
        search: str | None = None,
        category: str | None = None,
        status: str | None = None,
        provider: str | None = None,
        currency: str | None = None,
        service_type: str | None = None,
        source_class: str | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        """Return date-filtered finance aggregates and a paginated activity list."""
        if page < 1 or page_size < 1 or page_size > 100:
            raise HTTPException(status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid pagination parameters.")
        if (start_date is not None and start_date.tzinfo is None) or (end_date is not None and end_date.tzinfo is None):
            raise HTTPException(
                status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Date filters must include a timezone.",
            )
        if start_date is not None:
            start_date = start_date.astimezone(timezone.utc)
        if end_date is not None:
            end_date = end_date.astimezone(timezone.utc)
        if start_date is not None and end_date is not None and end_date < start_date:
            raise HTTPException(status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY, detail="End date must be on or after start date.")
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="get_finance_report",
            handler=self._resolve_handler("get_finance_report"),
            payload={
                "admin_id": target_admin_id,
                "page": page,
                "page_size": page_size,
                "search": search,
                "category": category,
                "status": status,
                "provider": provider,
                "currency": currency,
                "service_type": service_type,
                "source_class": source_class,
                "start_date": start_date,
                "end_date": end_date,
            },
            success_message="Finance report retrieved successfully.",
        )

    async def get_finance_transaction(
        self,
        transaction_id: UUID,
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="get_finance_transaction",
            handler=self._resolve_handler("get_finance_transaction"),
            payload={"admin_id": target_admin_id, "transaction_id": transaction_id},
            success_message="Finance transaction retrieved successfully.",
        )

    async def get_service_monitoring(self, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Handle service monitoring requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="get_service_monitoring",
            handler=self._resolve_handler("get_service_monitoring"),
            payload={"admin_id": target_admin_id},
            success_message="Service monitoring data retrieved successfully.",
        )

    async def generate_report(self, payload: ReportGenerationRequest, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Handle report generation requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="generate_report",
            handler=self._resolve_handler("generate_report"),
            payload={"admin_id": target_admin_id, **payload.model_dump(exclude_unset=True)},
            success_message="Report generated successfully.",
        )

    async def create_admin_account(self, payload: AdminCreate, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Handle administrator account creation requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="create_admin_account",
            handler=self._resolve_handler("create_admin_account"),
            payload={"admin_id": target_admin_id, **payload.model_dump(exclude_unset=True)},
            success_message="Admin account created successfully.",
        )

    async def update_admin_account(self, admin_id_value: UUID, payload: AdminUpdate, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Handle administrator account update requests."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="update_admin_account",
            handler=self._resolve_handler("update_admin_account"),
            payload={"admin_id": str(admin_id_value), "performed_by_admin_id": str(target_admin_id), **payload.model_dump(exclude_unset=True)},
            success_message="Admin account updated successfully.",
        )

    async def revoke_user_session(
        self,
        session_id: str,
        user_id: UUID,
        reason: str | None = None,
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        """Handle revocation of a specific user session."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="revoke_user_session",
            handler=self._resolve_handler("revoke_user_session"),
            payload={"admin_id": target_admin_id, "user_id": user_id, "session_id": session_id, "reason": reason},
            success_message="Session revoked successfully.",
        )

    async def revoke_user_session_for_user(
        self,
        user_id: UUID,
        session_id: str,
        reason: str | None = None,
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        """Revoke a session only when it belongs to the selected user."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="revoke_user_session",
            handler=self._resolve_handler("revoke_user_session"),
            payload={
                "admin_id": target_admin_id,
                "user_id": user_id,
                "session_id": session_id,
                "reason": reason,
            },
            success_message="Session revoked successfully.",
        )

    async def list_user_sessions(self, user_id: UUID, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Handle listing active sessions for a user."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="list_user_sessions",
            handler=self._resolve_handler("list_user_sessions"),
            payload={"admin_id": target_admin_id, "user_id": user_id},
            success_message="User sessions retrieved successfully.",
        )

    async def get_user_session_history(
        self,
        user_id: UUID,
        page: int = 1,
        page_size: int = 20,
        admin_id: UUID | None = None,
        *,
        request: Request,
    ) -> dict[str, Any]:
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="get_user_session_history",
            handler=self._resolve_handler("get_user_session_history"),
            payload={
                "admin_id": target_admin_id,
                "user_id": user_id,
                "page": page,
                "page_size": page_size,
            },
            success_message="User session history retrieved successfully.",
        )

    async def revoke_all_user_sessions(self, user_id: UUID, reason: str | None = None, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Handle revoking all active sessions for a user."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="revoke_all_user_sessions",
            handler=self._resolve_handler("revoke_all_user_sessions"),
            payload={"admin_id": target_admin_id, "user_id": user_id, "reason": reason},
            success_message="All user sessions revoked successfully.",
        )

    async def get_active_session_count(self, user_id: UUID, admin_id: UUID | None = None, *, request: Request) -> dict[str, Any]:
        """Handle retrieval of active session count for a user."""
        target_admin_id = self._resolve_effective_admin_id(admin_id=admin_id, request=request)
        return await self._execute(
            action="get_active_session_count",
            handler=self._resolve_handler("get_active_session_count"),
            payload={"admin_id": target_admin_id, "user_id": user_id},
            success_message="Active session count retrieved successfully.",
        )

    def _resolve_effective_admin_id(self, *, admin_id: UUID | None, request: Request | None) -> UUID:
        if request is not None:
            authenticated_admin_id = self._resolve_authenticated_admin_id(request)
            if authenticated_admin_id is not None:
                return authenticated_admin_id
            raise AuthorizationException(detail="An Admin identity is required.")
        if admin_id is not None:
            return admin_id
        return self._resolve_admin_id()

    def _resolve_authenticated_admin_id(self, request: Request | None) -> UUID | None:
        if request is None:
            return None
        auth_user = getattr(request.state, "auth_user", None) or getattr(request.state, "user", None)
        if auth_user is None or getattr(auth_user, "identity_type", None) != "admin":
            return None
        raw_admin_id = getattr(auth_user, "user_id", None)
        if raw_admin_id is None:
            auth_payload = getattr(request.state, "auth_payload", None)
            if isinstance(auth_payload, dict):
                raw_admin_id = auth_payload.get("user_id") or auth_payload.get("sub")
        if raw_admin_id is None:
            return None
        try:
            return UUID(str(raw_admin_id))
        except (ValueError, TypeError):
            return None

    async def _execute(
        self,
        action: str,
        handler: Callable[..., Awaitable[Any]],
        payload: dict[str, Any],
        success_message: str,
    ) -> dict[str, Any]:
        try:
            result = await handler(**payload)
        except Exception as exc:
            raise self._handle_exception(exc, action)

        log_api_event(self.logger, "admin_request_succeeded", action=action)
        return success_response(data=result, message=success_message)

    def _handle_exception(self, exc: Exception, action: str) -> HTTPException:
        log_api_event(self.logger, "admin_request_failed", action=action, error=str(exc))
        if isinstance(exc, HTTPException):
            raise exc
        if isinstance(exc, AppException):
            raise exc
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while processing the request.",
        )

    def _resolve_handler(self, method_name: str) -> Callable[..., Awaitable[Any]]:
        handler = getattr(self.admin_service, method_name, None)
        if handler is None or not callable(handler):
            raise AttributeError(f"Admin service does not implement '{method_name}'.")
        return cast(Callable[..., Awaitable[Any]], handler)

    def _resolve_admin_id(self) -> UUID:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required.")
