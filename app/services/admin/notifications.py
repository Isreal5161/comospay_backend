from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.mail import SMTPRecipientRefused, SMTPWorkerCapacityError
from app.models.audit_log import AuditLog
from app.repositories.admin_repository import AdminRepository
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.notification_repository import NotificationRepository
from app.services.notification_service import NotificationService
from app.utils.exceptions import AuthorizationException, NotificationException, ValidationException


_AUDIENCES = {
    "All Users",
    "Verified Users",
    "Unverified Users",
    "Inactive Users",
    "Users with Wallet Balance",
    "Users by Network",
}
_CHANNELS = {
    "Push": "push",
    "In-App": "in_app",
    "Email": "email",
    "SMS": "sms",
    "Broadcast": "in_app",
}
_BATCH_SIZE = 100
_MAX_RECIPIENTS = 5000
_IDEMPOTENCY_OPERATION = "admin.notification.broadcast"


class NotificationAdministrationService:
    """Manage authenticated admin notification broadcasts and history."""

    def __init__(
        self,
        logger: logging.Logger | None = None,
        notification_repository: NotificationRepository | None = None,
        notification_service: NotificationService | None = None,
        admin_repository: AdminRepository | None = None,
        audit_repository: AuditLogRepository | None = None,
        session: AsyncSession | None = None,
    ) -> None:
        self.logger = logger or logging.getLogger(__name__)
        self.notification_repository = notification_repository
        self.notification_service = notification_service
        self.admin_repository = admin_repository
        self.audit_repository = audit_repository
        self.session = session

    async def broadcast_notification(self, **payload: Any) -> dict[str, Any]:
        if (
            self.notification_repository is None
            or self.notification_service is None
            or self.admin_repository is None
            or self.session is None
        ):
            raise ValidationException(
                detail="Notification administration dependencies are unavailable.",
                error_code="NOTIFICATION_ADMIN_UNAVAILABLE",
            )

        actor_admin_id = await self._require_authorized_admin(payload)
        try:
            idempotency_key = UUID(str(payload.get("idempotency_key")))
        except (ValueError, TypeError) as exc:
            raise ValidationException(
                detail="A valid Idempotency-Key UUID is required.",
                error_code="INVALID_IDEMPOTENCY_KEY",
            ) from exc

        message = payload.get("message")
        if not isinstance(message, str) or not message.strip():
            raise ValidationException(
                detail="Notification message is required.",
                error_code="NOTIFICATION_MESSAGE_REQUIRED",
            )

        title_value = payload.get("title")
        title = title_value.strip() if isinstance(title_value, str) else ""
        title = title or "CosmozPay Notification"
        message = message.strip()
        preview_value = payload.get("preview")
        preview = preview_value.strip() if isinstance(preview_value, str) else ""

        type_label = payload.get("notification_type")
        if type_label is None:
            legacy_channel = str(payload.get("channel") or "in_app").strip().lower()
            type_label = {
                "in_app": "In-App",
                "email": "Email",
                "sms": "SMS",
                "push": "Push",
            }.get(legacy_channel)
        if not isinstance(type_label, str) or type_label not in _CHANNELS:
            raise ValidationException(
                detail="Select a supported notification type.",
                error_code="INVALID_NOTIFICATION_TYPE",
            )
        channel = _CHANNELS[type_label]
        if channel == "push":
            raise ValidationException(
                detail="Push delivery is unavailable because customer push-device tokens are not stored.",
                error_code="PUSH_DELIVERY_UNAVAILABLE",
            )
        if channel == "sms":
            raise ValidationException(
                detail="SMS delivery is unavailable because no concrete SMS provider adapter is configured.",
                error_code="SMS_DELIVERY_UNAVAILABLE",
            )

        recipients_raw = payload.get("recipients")
        audience = payload.get("audience")
        explicit_user_ids: list[UUID] | None = None
        if recipients_raw is not None:
            audience = "Selected Users"
            explicit_user_ids = []
            raw_values = recipients_raw if isinstance(recipients_raw, list) else [recipients_raw]
            for value in raw_values:
                try:
                    explicit_user_ids.append(UUID(str(value)))
                except (ValueError, TypeError) as exc:
                    raise ValidationException(
                        detail="Recipient identifiers must be valid UUID values.",
                        error_code="INVALID_RECIPIENT_ID",
                    ) from exc
            explicit_user_ids = list(dict.fromkeys(explicit_user_ids))
            if not explicit_user_ids:
                raise ValidationException(
                    detail="At least one recipient is required.",
                    error_code="NOTIFICATION_RECIPIENTS_REQUIRED",
                )
            if len(explicit_user_ids) > _MAX_RECIPIENTS:
                raise ValidationException(
                    detail=f"A notification may target at most {_MAX_RECIPIENTS} recipients.",
                    error_code="NOTIFICATION_RECIPIENT_LIMIT_EXCEEDED",
                )
        else:
            audience = str(audience or "All Users")
            if audience == "Users by Network":
                raise ValidationException(
                    detail="Choose a specific network before sending; this form does not provide a network selection.",
                    error_code="NETWORK_AUDIENCE_UNSPECIFIED",
                )
            if audience not in _AUDIENCES:
                raise ValidationException(
                    detail="Select a supported notification audience.",
                    error_code="INVALID_NOTIFICATION_AUDIENCE",
                )

        request_payload = {
            "title": title,
            "message": message,
            "preview": preview or None,
            "notification_type": type_label,
            "channel": channel,
            "audience": audience,
            "recipients": (
                sorted(str(user_id) for user_id in explicit_user_ids)
                if explicit_user_ids is not None
                else None
            ),
            "metadata": payload.get("metadata") or {},
        }
        payload_hash = hashlib.sha256(
            json.dumps(request_payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        ).hexdigest()

        campaign_id = uuid4()
        reference = f"admin-notification:{campaign_id}"
        campaign_metadata = {
            "admin_notification_type": type_label,
            "audience": audience,
            "preview": preview or None,
        }

        await self.session.rollback()
        submission, claimed = await self.notification_repository.reserve_admin_notification_submission(
            admin_id=actor_admin_id,
            operation=_IDEMPOTENCY_OPERATION,
            idempotency_key=str(idempotency_key),
            payload_hash=payload_hash,
            campaign_id=campaign_id,
        )
        if not claimed:
            if submission.payload_hash != payload_hash:
                await self.session.rollback()
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="This Idempotency-Key was already used for a different notification request.",
                )
            if submission.status == "completed" and submission.response_payload:
                response = json.loads(submission.response_payload)
                response["replayed"] = True
                await self.session.rollback()
                return response
            existing = await self.notification_repository.get_admin_campaign(
                reference=f"admin-notification:{submission.campaign_id}"
            )
            if existing is None:
                await self.session.rollback()
                raise NotificationException(
                    detail="The original campaign is still processing or its outcome is uncertain. Retry with the same key."
                )
            response = self._campaign_response(existing)
            channel = str(existing.get("channel") or "")
            recipient_count = int(existing.get("recipient_count") or 0)
            final_count = (
                int(existing.get("created_count") or 0)
                if channel == "in_app"
                else (
                    int(existing.get("accepted_count") or 0)
                    + int(existing.get("failed_count") or 0)
                    + int(existing.get("rejected_count") or 0)
                    + int(existing.get("uncertain_count") or 0)
                )
            )
            if int(existing.get("pending_count") or 0) == 0 and final_count == recipient_count:
                await self.notification_repository.complete_admin_notification_submission(
                    submission_id=submission.id,
                    response_payload=json.dumps(response, separators=(",", ":")),
                )
                await self.session.commit()
                response["replayed"] = True
                return response
            response.update(
                {
                    "status": "Processing",
                    "replayed": True,
                    "outcome_uncertain": True,
                }
            )
            await self.session.rollback()
            return response

        submission_id = submission.id
        created_records: list[tuple[UUID, str]] = []
        try:
            if explicit_user_ids is not None:
                recipients = await self.notification_repository.get_explicit_broadcast_recipients(
                    user_ids=explicit_user_ids
                )
                if len(recipients) != len(explicit_user_ids):
                    raise ValidationException(
                        detail="One or more recipients are missing or ineligible.",
                        error_code="INVALID_NOTIFICATION_RECIPIENT",
                    )
            else:
                recipients = []
                page = 1
                total = 0
                while True:
                    recipient_page, page_total = await self.notification_repository.get_broadcast_recipients(
                        audience=audience,
                        page=page,
                        page_size=_BATCH_SIZE,
                    )
                    if page == 1:
                        total = page_total
                        if total > _MAX_RECIPIENTS:
                            raise ValidationException(
                                detail=f"This audience exceeds the {_MAX_RECIPIENTS}-recipient limit.",
                                error_code="NOTIFICATION_RECIPIENT_LIMIT_EXCEEDED",
                            )
                    recipients.extend(recipient_page)
                    if len(recipients) >= total or not recipient_page:
                        break
                    page += 1

            if not recipients:
                raise ValidationException(
                    detail="The selected audience contains no eligible users.",
                    error_code="NOTIFICATION_AUDIENCE_EMPTY",
                )
            if channel == "email" and any(not email or not email.strip() for _, email, _ in recipients):
                raise ValidationException(
                    detail="One or more recipients do not have an email address.",
                    error_code="EMAIL_RECIPIENT_UNAVAILABLE",
                )

            if channel == "email" and await self.notification_repository.has_unresolved_admin_email_recipients(
                [user_id for user_id, _, _ in recipients]
            ):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        "One or more recipients have an unresolved Admin email outcome. "
                        "Inspect and reconcile that submission before starting another campaign."
                    ),
                )

            for user_id, email, _ in recipients:
                created = await self.notification_service.create_notification(
                    user_id=user_id,
                    title=title,
                    message=message,
                    notification_type="admin_broadcast",
                    category="admin",
                    reference=reference,
                    metadata=campaign_metadata,
                    channel=channel,
                )
                created_records.append((UUID(str(created["id"])), email))

            if channel == "email":
                claims_created = await self.notification_repository.reserve_admin_notification_recipient_claims(
                    [
                        (user_id, notification_id)
                        for (user_id, _, _), (notification_id, _) in zip(recipients, created_records)
                    ]
                )
                if not claims_created:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=(
                            "One or more recipients have an unresolved Admin email outcome. "
                            "Inspect and reconcile that submission before starting another campaign."
                        ),
                    )

            if channel == "in_app":
                await self.notification_repository.update_delivery_statuses(
                    [notification_id for notification_id, _ in created_records],
                    delivery_status="sent",
                )
            await self._create_audit_log(
                actor_admin_id=actor_admin_id,
                action="admin.notification.broadcast",
                description="Admin notification campaign created.",
                metadata={
                    "campaign_id": str(campaign_id),
                    "recipient_count": len(created_records),
                    "channel": channel,
                    "audience": audience,
                },
                new_value={
                    "title": title,
                    "notification_type": type_label,
                    "audience": audience,
                    "recipient_count": len(created_records),
                },
            )
            if channel == "in_app":
                result = self._new_campaign_response(
                    campaign_id=campaign_id,
                    title=title,
                    notification_type=type_label,
                    audience=audience,
                    channel=channel,
                    recipient_count=len(created_records),
                    accepted_count=0,
                    created_count=len(created_records),
                    failed_count=0,
                    pending_count=0,
                )
                await self.notification_repository.complete_admin_notification_submission(
                    submission_id=submission_id,
                    response_payload=json.dumps(result, separators=(",", ":")),
                )
            await self.session.commit()
        except Exception:
            await self.session.rollback()
            raise

        if channel == "in_app":
            return result

        accepted_count = 0
        failed_count = 0
        rejected_count = 0
        uncertain_count = 0
        for notification_id, email in created_records:
            delivery_status = "uncertain"
            provider_reference = None
            try:
                result = await self.notification_service.send_email(
                    recipients=email,
                    subject=title,
                    template_name="admin_broadcast",
                    template_content=message,
                    template_data={},
                    metadata={"campaign_id": str(campaign_id)},
                    email_type="admin_broadcast",
                    retryable_errors=(),
                    timeout_enabled=True,
                    admin_campaign_execution=True,
                )
                provider_status = str(result.get("status", "")).lower()
                raw_reference = result.get("provider_reference") or result.get("message_id")
                if isinstance(raw_reference, str) and 0 < len(raw_reference.strip()) <= 255:
                    provider_reference = raw_reference.strip()
                if provider_status == "rejected":
                    delivery_status = "rejected"
                elif provider_status in {"failed", "error"}:
                    delivery_status = "failed"
                elif provider_status in {"sent", "accepted", "success"}:
                    delivery_status = "accepted"
                else:
                    raise NotificationException(
                        detail="The email provider did not confirm acceptance."
                    )
            except Exception as exc:
                if self._is_definite_recipient_refusal(exc):
                    delivery_status = "rejected"
                elif self._is_definitely_not_started(exc):
                    delivery_status = "failed"
                else:
                    delivery_status = "uncertain"
                self.logger.warning(
                    "admin_notification_provider_submission_failed",
                    extra={
                        "campaign_id": str(campaign_id),
                        "notification_id": str(notification_id),
                        "channel": channel,
                        "error_type": type(exc).__name__,
                    },
                )
            finally:
                await self.session.rollback()

            delivery_status = await self.notification_repository.update_delivery_status(
                notification_id,
                delivery_status=delivery_status,
                provider_reference=provider_reference,
            )
            await self.session.commit()
            if delivery_status == "accepted":
                accepted_count += 1
            elif delivery_status == "uncertain":
                uncertain_count += 1
            elif delivery_status == "rejected":
                rejected_count += 1
            else:
                failed_count += 1

        response = self._new_campaign_response(
            campaign_id=campaign_id,
            title=title,
            notification_type=type_label,
            audience=audience,
            channel=channel,
            recipient_count=len(created_records),
            accepted_count=accepted_count,
            created_count=0,
            failed_count=failed_count,
            uncertain_count=uncertain_count,
            rejected_count=rejected_count,
            pending_count=0,
        )
        await self.notification_repository.complete_admin_notification_submission(
            submission_id=submission_id,
            response_payload=json.dumps(response, separators=(",", ":")),
        )
        await self.session.commit()
        return response

    async def reconcile_notification_recipient(self, **payload: Any) -> dict[str, Any]:
        if (
            self.notification_repository is None
            or self.admin_repository is None
            or self.audit_repository is None
            or self.session is None
        ):
            raise ValidationException(
                detail="Notification reconciliation dependencies are unavailable.",
                error_code="NOTIFICATION_ADMIN_UNAVAILABLE",
            )

        actor_admin_id = await self._require_authorized_admin(payload)
        try:
            idempotency_key = UUID(str(payload.get("idempotency_key")))
            notification_id = UUID(str(payload.get("notification_id")))
        except (ValueError, TypeError) as exc:
            raise ValidationException(
                detail="A valid submission key and notification identifier are required.",
                error_code="INVALID_NOTIFICATION_RECONCILIATION_ID",
            ) from exc

        outcome = payload.get("outcome")
        if outcome not in {"uncertain", "accepted", "rejected", "failed"}:
            raise ValidationException(
                detail="Choose uncertain, accepted, rejected, or failed as the verified outcome.",
                error_code="INVALID_NOTIFICATION_RECONCILIATION_OUTCOME",
            )
        evidence_reference = payload.get("evidence_reference")
        if (
            not isinstance(evidence_reference, str)
            or not evidence_reference.strip()
            or len(evidence_reference.strip()) > 255
            or "://" in evidence_reference
        ):
            raise ValidationException(
                detail="A non-secret provider log or incident reference is required; URLs are not accepted.",
                error_code="NOTIFICATION_RECONCILIATION_EVIDENCE_REQUIRED",
            )

        submission = await self.notification_repository.get_admin_notification_submission(
            admin_id=actor_admin_id,
            operation=_IDEMPOTENCY_OPERATION,
            idempotency_key=str(idempotency_key),
        )
        if submission is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Notification submission was not found.",
            )

        reference = f"admin-notification:{submission.campaign_id}"
        notification = await self.notification_repository.get_admin_notification_recipient_for_update(
            notification_id=notification_id,
            reference=reference,
        )
        if notification is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Notification recipient was not found in this submission.",
            )
        if outcome in {"accepted", "rejected", "failed"} and notification.status != "uncertain":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Only uncertain outcomes can be resolved using provider evidence.",
            )
        if outcome == "uncertain" and notification.status != "pending":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Only pending outcomes can be marked uncertain.",
            )

        previous_status = notification.status
        await self.notification_repository.reconcile_admin_notification_recipient(
            notification=notification,
            outcome=outcome,
        )
        await self._create_audit_log(
            actor_admin_id=actor_admin_id,
            action="admin.notification.recipient.reconciled",
            description="An Admin email recipient outcome was reconciled using an operator-supplied reference.",
            resource_id=str(notification.id),
            metadata={
                "campaign_id": str(submission.campaign_id),
                "notification_id": str(notification.id),
                "recipient_id": str(notification.user_id),
                "evidence_reference": evidence_reference.strip(),
            },
            new_value={
                "previous_status": previous_status,
                "outcome": outcome,
                "provider_reference": notification.provider_reference,
            },
        )
        if submission.status == "completed":
            campaign = await self.notification_repository.get_admin_campaign(reference=reference)
            if campaign is not None:
                await self.notification_repository.complete_admin_notification_submission(
                    submission_id=submission.id,
                    response_payload=json.dumps(
                        self._campaign_response(campaign),
                        separators=(",", ":"),
                    ),
                )
        await self.session.commit()
        return await self.get_notification_submission_status(
            admin_id=actor_admin_id,
            idempotency_key=idempotency_key,
        )

    async def list_notification_history(self, **payload: Any) -> dict[str, Any]:
        if self.notification_repository is None or self.admin_repository is None:
            raise ValidationException(
                detail="Notification history dependencies are unavailable.",
                error_code="NOTIFICATION_ADMIN_UNAVAILABLE",
            )

        await self._require_authorized_admin(payload)
        page = payload.get("page", 1)
        page_size = payload.get("page_size", 50)
        if not isinstance(page, int) or page < 1:
            raise ValidationException(detail="Page must be a positive integer.")
        if not isinstance(page_size, int) or page_size < 1 or page_size > 100:
            raise ValidationException(detail="Page size must be between 1 and 100.")

        campaigns, total = await self.notification_repository.list_admin_campaigns(
            page=page,
            page_size=page_size,
        )
        items = []
        for campaign in campaigns:
            raw_metadata = campaign.get("metadata_payload")
            metadata = {}
            if isinstance(raw_metadata, str):
                try:
                    parsed_metadata = json.loads(raw_metadata)
                except json.JSONDecodeError:
                    parsed_metadata = {}
                if isinstance(parsed_metadata, dict):
                    metadata = parsed_metadata
            items.append(
                self._campaign_response(
                    campaign,
                    campaign_id=str(campaign["reference"]).removeprefix("admin-notification:"),
                    notification_type=metadata.get("admin_notification_type") or campaign.get("channel"),
                    audience=metadata.get("audience") or "Selected Users",
                )
            )
        return {
            "items": items,
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": max(1, (total + page_size - 1) // page_size),
        }

    async def get_notification_submission_status(self, **payload: Any) -> dict[str, Any]:
        if (
            self.notification_repository is None
            or self.admin_repository is None
        ):
            raise ValidationException(
                detail="Notification submission inspection is unavailable.",
                error_code="NOTIFICATION_ADMIN_UNAVAILABLE",
            )

        actor_admin_id = await self._require_authorized_admin(payload)
        try:
            idempotency_key = UUID(str(payload.get("idempotency_key")))
        except (ValueError, TypeError) as exc:
            raise ValidationException(
                detail="A valid Idempotency-Key UUID is required.",
                error_code="INVALID_IDEMPOTENCY_KEY",
            ) from exc

        submission = await self.notification_repository.get_admin_notification_submission(
            admin_id=actor_admin_id,
            operation=_IDEMPOTENCY_OPERATION,
            idempotency_key=str(idempotency_key),
        )
        if submission is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notification submission was not found.")

        if submission.status == "completed" and submission.response_payload:
            try:
                response = json.loads(submission.response_payload)
            except json.JSONDecodeError as exc:
                raise NotificationException(detail="The stored notification outcome could not be read.") from exc
            uncertain_count = int(response.get("uncertain_count") or 0)
            reference = f"admin-notification:{submission.campaign_id}"
            response.update(
                {
                    "submission_status": "completed",
                    "can_finalize": False,
                    "recipient_outcomes": await self.notification_repository.get_admin_campaign_recipient_outcomes(
                        reference=reference,
                    ),
                    "reconciliation_required": uncertain_count > 0,
                    "reconciliation_message": (
                        "Provider outcomes require manual reconciliation. Do not resend recipients with uncertain outcomes. The SMTP adapter does not provide a message reference."
                        if uncertain_count
                        else None
                    ),
                }
            )
            return response

        campaign = await self.notification_repository.get_admin_campaign(
            reference=f"admin-notification:{submission.campaign_id}"
        )
        if campaign is None:
            return {
                "id": str(submission.campaign_id),
                "title": "CosmozPay Notification",
                "type": "Email",
                "audience": "Unknown",
                "status": "Processing",
                "created_at": submission.created_at.isoformat(),
                "accepted_at": None,
                "sent_at": None,
                "recipient_count": 0,
                "created_count": 0,
                "accepted_count": 0,
                "sent_count": 0,
                "failed_count": 0,
                "rejected_count": 0,
                "uncertain_count": 0,
                "pending_count": 0,
                "replayed": True,
                "outcome_uncertain": True,
                "submission_status": submission.status,
                "reconciliation_required": True,
                "can_finalize": False,
                "recipient_outcomes": [],
                "reconciliation_message": "No recipient records are available. Inspect this reservation before taking any resend action.",
            }

        response = self._campaign_response(campaign)
        pending_count = int(response.get("pending_count") or 0)
        uncertain_count = int(response.get("uncertain_count") or 0)
        recipient_count = int(response.get("recipient_count") or 0)
        terminal_count = sum(
            int(response.get(key) or 0)
            for key in ("accepted_count", "created_count", "failed_count", "rejected_count", "uncertain_count")
        )
        can_finalize = (
            submission.status == "processing"
            and pending_count == 0
            and uncertain_count == 0
            and terminal_count == recipient_count
        )
        response.update(
            {
                "status": "Processing" if pending_count else response["status"],
                "replayed": True,
                "outcome_uncertain": uncertain_count > 0,
                "submission_status": submission.status,
                "reconciliation_required": uncertain_count > 0,
                "can_finalize": can_finalize,
                "recipient_outcomes": await self.notification_repository.get_admin_campaign_recipient_outcomes(
                    reference=f"admin-notification:{submission.campaign_id}",
                ),
                "reconciliation_message": (
                    "Pending recipients remain. Do not start another campaign for these recipients."
                    if pending_count
                    else "Uncertain outcomes require provider evidence. The SMTP adapter does not provide a message reference."
                    if uncertain_count
                    else "All recipient outcomes are terminal. Finalizing with the original key will not resend recipients."
                    if can_finalize
                    else None
                ),
            }
        )
        return response

    def _campaign_response(
        self,
        campaign: dict[str, Any],
        *,
        campaign_id: str | None = None,
        notification_type: str | None = None,
        audience: str | None = None,
    ) -> dict[str, Any]:
        channel = str(campaign.get("channel") or "")
        accepted_count = int(campaign.get("accepted_count") or 0)
        created_count = int(campaign.get("created_count") or 0)
        failed_count = int(campaign.get("failed_count") or 0)
        rejected_count = int(campaign.get("rejected_count") or 0)
        uncertain_count = int(campaign.get("uncertain_count") or 0)
        pending_count = int(campaign.get("pending_count") or 0)
        recipient_count = int(campaign.get("recipient_count") or 0)
        if pending_count:
            campaign_status = "Processing"
        elif channel == "in_app":
            campaign_status = "Created in-app"
        elif uncertain_count and (accepted_count or failed_count):
            campaign_status = "Partially accepted; outcome uncertain"
        elif uncertain_count:
            campaign_status = "Outcome uncertain"
        elif (failed_count or rejected_count) and accepted_count:
            campaign_status = "Partially accepted"
        elif rejected_count and not failed_count:
            campaign_status = "Rejected"
        elif failed_count:
            campaign_status = "Failed"
        else:
            campaign_status = "Accepted by email provider"
        accepted_at = campaign.get("accepted_at") if channel == "email" else None
        accepted_at_text = accepted_at.isoformat() if accepted_at is not None else None
        created_at = campaign.get("created_at")
        created_at_text = created_at.isoformat() if created_at is not None else None
        sent_count = accepted_count if channel == "email" else created_count
        return {
            "id": campaign_id or str(campaign["reference"]).removeprefix("admin-notification:"),
            "title": campaign.get("title") or "CosmozPay Notification",
            "type": notification_type or channel,
            "audience": audience or "Selected Users",
            "status": campaign_status,
            "created_at": created_at_text,
            "accepted_at": accepted_at_text,
            "sent_at": accepted_at_text,
            "recipient_count": recipient_count,
            "created_count": created_count,
            "accepted_count": accepted_count,
            "sent_count": sent_count,
            "failed_count": failed_count,
            "rejected_count": rejected_count,
            "uncertain_count": uncertain_count,
            "pending_count": pending_count,
        }

    def _new_campaign_response(
        self,
        *,
        campaign_id: UUID,
        title: str,
        notification_type: str,
        audience: str,
        channel: str,
        recipient_count: int,
        accepted_count: int,
        created_count: int,
        failed_count: int,
        pending_count: int,
        uncertain_count: int = 0,
        rejected_count: int = 0,
    ) -> dict[str, Any]:
        response = self._campaign_response(
            {
                "reference": f"admin-notification:{campaign_id}",
                "title": title,
                "channel": channel,
                "recipient_count": recipient_count,
                "accepted_count": accepted_count,
                "created_count": created_count,
                "failed_count": failed_count,
                "rejected_count": rejected_count,
                "uncertain_count": uncertain_count,
                "pending_count": pending_count,
                "created_at": datetime.now(timezone.utc),
                "accepted_at": datetime.now(timezone.utc) if accepted_count else None,
            },
            campaign_id=str(campaign_id),
            notification_type=notification_type,
            audience=audience,
        )
        response["replayed"] = False
        return response

    def _is_definite_recipient_refusal(self, error: BaseException) -> bool:
        cause: BaseException | None = error
        while cause is not None:
            if isinstance(cause, SMTPRecipientRefused):
                return True
            cause = cause.__cause__
        return False

    def _is_definitely_not_started(self, error: BaseException) -> bool:
        cause: BaseException | None = error
        while cause is not None:
            if isinstance(cause, SMTPWorkerCapacityError):
                return True
            cause = cause.__cause__
        return False

    async def _require_authorized_admin(self, payload: dict[str, Any]) -> UUID:
        raw_admin_id = payload.get("admin_id")
        if raw_admin_id is None:
            raise AuthorizationException(detail="Admin identity is required.", error_code="ADMIN_ID_REQUIRED")
        try:
            admin_id = UUID(str(raw_admin_id))
        except (ValueError, TypeError) as exc:
            raise AuthorizationException(detail="Admin identity is invalid.", error_code="ADMIN_ID_INVALID") from exc

        admin = await self.admin_repository.get_by_id(admin_id)
        if (
            admin is None
            or not bool(getattr(admin, "is_active", False))
            or str(getattr(admin, "status", "")).lower() != "active"
            or str(getattr(admin, "role", "")).lower().replace(" ", "_") not in {"admin", "super_admin"}
        ):
            raise AuthorizationException(detail="Admin is not authorized.", error_code="ADMIN_NOT_AUTHORIZED")
        return admin_id

    async def _create_audit_log(
        self,
        *,
        actor_admin_id: UUID,
        action: str,
        description: str,
        resource_id: str | None = None,
        metadata: dict[str, Any],
        new_value: dict[str, Any],
    ) -> None:
        if self.audit_repository is None:
            return
        await self.audit_repository.create_audit_log(
            AuditLog(
                actor_type="admin",
                actor_id=str(actor_admin_id),
                action=action,
                category="admin_notification",
                description=description,
                resource_type="notification",
                resource_id=resource_id,
                metadata_payload=json.dumps(metadata, default=str),
                new_value=json.dumps(new_value, default=str),
            )
        )
