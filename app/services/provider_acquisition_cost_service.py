from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit_log import AuditLog
from app.models.provider import Provider
from app.models.provider_acquisition_cost import (
    ProviderAcquisitionCost,
    ProviderCostEvidence,
    ProviderCostSnapshot,
)
from app.repositories.audit_log_repository import AuditLogRepository
from app.models.transaction import Transaction
from app.repositories.platform_income_repository import PlatformIncomeRepository
from app.repositories.provider_acquisition_cost_repository import (
    ProviderAcquisitionCostRepository,
    _PROVIDER_CATEGORIES,
    _SERVICE_TRANSACTION_TYPES,
    _SUCCESS_STATUSES,
)

_MONEY = Decimal("0.01")
_SUPPORTED_CONFIG_SERVICES = frozenset(_PROVIDER_CATEGORIES)


class ProviderCostSnapshotService:
    """Apply configured cost rules without treating them as verified provider debits."""

    def __init__(self, repository: ProviderAcquisitionCostRepository) -> None:
        self.repository = repository

    async def capture_successful_transaction(self, transaction: Transaction) -> ProviderCostSnapshot | None:
        if str(transaction.status or "").strip().lower() not in _SUCCESS_STATUSES:
            return None

        service_type, network_identifier, product_identifier = self.repository.service_details(transaction)
        if transaction.transaction_type not in _SERVICE_TRANSACTION_TYPES.get(service_type, set()):
            service_type = str(transaction.category or transaction.transaction_type).strip().lower()
        if service_type not in _SERVICE_TRANSACTION_TYPES:
            return None

        existing = await self.repository.get_transaction_snapshot(transaction.id)
        if existing is not None:
            return existing

        provider_identifier = str(transaction.provider_name or "").strip() or None
        provider = await self._resolve_provider(provider_identifier, service_type)
        timestamp = datetime.now(timezone.utc)
        transaction_time = transaction.created_at
        configuration = None
        evidence = None
        reason = None
        if provider is None:
            reason = "The successful transaction has no unambiguous matching provider record."
        elif transaction_time is None or transaction_time.tzinfo is None:
            reason = "The transaction initiation timestamp is unavailable or lacks a timezone; no historical cost estimate was assigned."
        else:
            evidence = await self.repository.find_verified_cost_evidence(
                transaction_id=transaction.id,
                provider_id=provider.id,
                service_type=service_type,
                network_identifier=network_identifier,
                product_identifier=product_identifier,
                currency=str(transaction.currency).strip().upper(),
                at=transaction_time.astimezone(timezone.utc),
            )
            if evidence is None:
                try:
                    configuration = await self.repository.find_matching_configuration(
                        provider_id=provider.id,
                        service_type=service_type,
                        network_identifier=network_identifier,
                        product_identifier=product_identifier,
                        currency=str(transaction.currency).strip().upper(),
                        at=transaction_time.astimezone(timezone.utc),
                    )
                except ValueError as exc:
                    reason = str(exc)
                if configuration is None:
                    reason = reason or "No historically recorded admin-configured acquisition cost was available at transaction initiation; no historical estimate was assigned."

        cost_amount: Decimal | None = None
        gross_margin: Decimal | None = None
        source_class = "UNAVAILABLE"
        configuration_id = None
        evidence_id = None
        evidence_source = None
        evidence_reference = None
        evidence_effective_from = None
        evidence_effective_until = None
        if evidence is not None:
            cost_amount = self._calculate_cost(evidence, Decimal(transaction.amount))
            gross_margin = (Decimal(transaction.amount) - cost_amount).quantize(
                _MONEY,
                rounding=ROUND_HALF_UP,
            )
            source_class = evidence.evidence_class
            evidence_id = evidence.id
            evidence_source = evidence.evidence_source
            evidence_reference = evidence.evidence_reference
            evidence_effective_from = evidence.effective_from
            evidence_effective_until = evidence.effective_until
        elif configuration is not None:
            cost_amount = self._calculate_cost(configuration, Decimal(transaction.amount))
            gross_margin = (Decimal(transaction.amount) - cost_amount).quantize(
                _MONEY,
                rounding=ROUND_HALF_UP,
            )
            source_class = "ADMIN_CONFIGURED"
            configuration_id = configuration.id

        snapshot = ProviderCostSnapshot(
            transaction_id=transaction.id,
            provider_id=provider.id if provider is not None else None,
            configuration_id=configuration_id,
            evidence_id=evidence_id,
            provider_identifier=provider_identifier,
            service_type=service_type,
            network_identifier=network_identifier,
            product_identifier=product_identifier,
            provider_reference=str(
                transaction.provider_reference or transaction.provider_transaction_id or ""
            ).strip() or None,
            selling_amount=Decimal(transaction.amount).quantize(
                _MONEY,
                rounding=ROUND_HALF_UP,
            ),
            currency=str(transaction.currency).strip().upper(),
            cost_amount=cost_amount,
            gross_margin=gross_margin,
            source_class=source_class,
            evidence_source=evidence_source,
            evidence_reference=evidence_reference,
            evidence_effective_from=evidence_effective_from,
            evidence_effective_until=evidence_effective_until,
            cost_snapshot_at=timestamp,
            reason=reason,
        )
        persisted = await self.repository.create_snapshot(snapshot)
        if evidence is not None:
            if cost_amount is None:
                raise RuntimeError("Verified provider-cost evidence did not produce a cost amount.")
            await self._recognize_verified_margin(
                transaction,
                service_type=service_type,
                evidence=evidence,
                cost_amount=cost_amount,
            )
        return persisted

    async def reverse_transaction_income(
        self,
        transaction: Transaction,
        *,
        event_reference: str,
        source_reference: str | None = None,
    ) -> None:
        repository = PlatformIncomeRepository(self.repository.session)
        income_records = await repository.get_for_transaction(transaction.id)
        for income in income_records:
            remaining = Decimal(income.amount) - Decimal(income.reversal_amount)
            if income.status != "recognized" or remaining <= 0:
                continue
            await repository.record_reversal(
                platform_income_id=income.id,
                amount=remaining,
                currency=income.currency,
                event_reference=f"{event_reference}:{income.id}",
                source_reference=source_reference,
            )

    async def _recognize_verified_margin(
        self,
        transaction: Transaction,
        *,
        service_type: str,
        evidence: ProviderCostEvidence,
        cost_amount: Decimal,
    ) -> None:
        service_category = "data" if service_type == "awoof_data" else service_type
        await PlatformIncomeRepository(self.repository.session).record_verified_service_margin(
            transaction_id=transaction.id,
            provider_cost=cost_amount,
            provider_cost_currency=str(transaction.currency).strip().upper(),
            provider_cost_reference=evidence.evidence_reference,
            service_category=service_category,
            cost_evidence_class=evidence.evidence_class,
        )


    async def _resolve_provider(self, identifier: str | None, service_type: str) -> Provider | None:
        if not identifier:
            return None
        expected_category = _PROVIDER_CATEGORIES.get(service_type)
        candidates = [
            provider
            for provider in await self.repository.list_providers()
            if str(provider.category or "").strip().lower() == expected_category
            and identifier.lower()
            in {
                str(provider.name or "").strip().lower(),
                str(provider.code or "").strip().lower(),
            }
        ]
        return candidates[0] if len(candidates) == 1 else None

    @staticmethod
    def _calculate_cost(
        configuration: ProviderAcquisitionCost | ProviderCostEvidence,
        selling_amount: Decimal,
    ) -> Decimal:
        if configuration.cost_method == "fixed_amount":
            value = Decimal(configuration.cost_value)
        elif configuration.cost_method == "percentage_of_selling_amount":
            value = selling_amount * Decimal(configuration.cost_value) / Decimal("100")
        else:
            raise ValueError(f"Unsupported provider cost method: {configuration.cost_method}")
        return value.quantize(_MONEY, rounding=ROUND_HALF_UP)


class ProviderAcquisitionCostAdministrationService:
    """Administrative validation and lifecycle for configured provider costs."""

    def __init__(
        self,
        session: AsyncSession,
        repository: ProviderAcquisitionCostRepository,
        audit_repository: AuditLogRepository | None = None,
    ) -> None:
        self.session = session
        self.repository = repository
        self.audit_repository = audit_repository or AuditLogRepository(session)

    async def list_providers(self) -> list[dict[str, Any]]:
        return [
            {
                "id": str(provider.id),
                "name": provider.name,
                "code": provider.code,
                "category": str(provider.category).strip().lower(),
                "is_active": bool(provider.is_active),
            }
            for provider in await self.repository.list_providers()
        ]

    async def list_configurations(self, **filters: Any) -> dict[str, Any]:
        page = filters.pop("page", 1)
        page_size = filters.pop("page_size", 20)
        rows, total = await self.repository.list_configurations(
            page=page,
            page_size=page_size,
            **filters,
        )
        return {
            "items": [self._configuration_data(configuration, provider) for configuration, provider in rows],
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": (total + page_size - 1) // page_size,
        }

    async def list_evidence(self, **filters: Any) -> dict[str, Any]:
        page = filters.pop("page", 1)
        page_size = filters.pop("page_size", 20)
        evidence_class = filters.pop("evidence_class", None)
        status = filters.pop("status", None)
        rows, total = await self.repository.list_cost_evidence(
            page=page,
            page_size=page_size,
            evidence_class=evidence_class,
            status=status,
            **filters,
        )
        return {
            "items": [self._evidence_data(evidence, provider) for evidence, provider in rows],
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": (total + page_size - 1) // page_size,
        }

    async def create_actual_evidence(
        self,
        *,
        admin_id: UUID,
        payload: dict[str, Any],
        request_id: str | None = None,
    ) -> dict[str, Any]:
        async with self.session.begin():
            transaction = await self.repository.get_transaction_by_reference(
                str(payload["transaction_reference"]).strip(),
                lock=True,
            )
            if transaction is None:
                raise ValueError("The successful provider transaction was not found.")
            if str(transaction.status or "").strip().lower() not in _SUCCESS_STATUSES:
                raise ValueError("Actual provider cost evidence can only be attached to a successful transaction.")
            service_type, network_identifier, product_identifier = self.repository.service_details(transaction)
            if service_type not in {"airtime", "data", "awoof_data", "electricity", "tv"}:
                raise ValueError("Actual cost evidence is not supported for this transaction service.")
            provider_reference = str(
                transaction.provider_reference or transaction.provider_transaction_id or ""
            ).strip()
            if not provider_reference:
                raise ValueError("The transaction has no provider reference for cost attribution.")
            provider = await self._resolve_provider(transaction.provider_name, service_type)
            if provider is None:
                raise ValueError("The transaction provider identity cannot be resolved unambiguously.")
            currency = str(payload["currency"]).strip().upper()
            if currency != str(transaction.currency).strip().upper():
                raise ValueError("Actual provider cost currency must match the successful transaction.")
            effective_from = self._normalize_datetime(payload["effective_from"])
            effective_until = payload.get("effective_until")
            if effective_until is not None:
                effective_until = self._normalize_datetime(effective_until)
                if effective_until <= effective_from:
                    raise ValueError("Effective-until must be later than effective-from.")
            if transaction.created_at is None:
                raise ValueError("The successful provider transaction has no initiation timestamp.")
            transaction_time = self._normalize_stored_datetime(transaction.created_at)
            if effective_from > transaction_time or (
                effective_until is not None and effective_until <= transaction_time
            ):
                raise ValueError("Actual cost evidence dates must cover the transaction initiation time.")
            cost_value = self._positive_cost_value(payload["cost_value"])
            evidence_source = self._required_evidence_text(payload["evidence_source"], "source", 120)
            evidence_reference = self._required_evidence_text(
                payload["evidence_reference"],
                "reference",
                255,
            )
            evidence_note = self._required_evidence_text(payload["evidence_note"], "note", 2000)
            evidence = ProviderCostEvidence(
                evidence_class="VERIFIED_ACTUAL",
                provider_id=provider.id,
                transaction_id=transaction.id,
                service_type=service_type,
                network_identifier=network_identifier,
                product_identifier=product_identifier,
                currency=currency,
                cost_method="fixed_amount",
                cost_value=cost_value,
                evidence_source=evidence_source,
                evidence_reference=evidence_reference,
                evidence_note=evidence_note,
                effective_from=effective_from,
                effective_until=effective_until,
                status="pending_review",
                submitted_by=admin_id,
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            )
            await self.repository.create_cost_evidence(evidence)
            await self._write_audit(
                admin_id=admin_id,
                request_id=request_id,
                action="admin.provider_cost.evidence.submitted",
                description="Actual provider-cost evidence submitted for independent review.",
                resource_id=evidence.id,
                new_value=self._evidence_audit_data(evidence),
            )
        return self._evidence_data(evidence, provider)

    async def _resolve_provider(
        self,
        identifier: str | None,
        service_type: str,
    ) -> Provider | None:
        normalized_identifier = str(identifier or "").strip().lower()
        if not normalized_identifier:
            return None
        expected_category = _PROVIDER_CATEGORIES.get(service_type)
        candidates = [
            provider
            for provider in await self.repository.list_providers()
            if str(provider.category or "").strip().lower() == expected_category
            and normalized_identifier
            in {
                str(provider.name or "").strip().lower(),
                str(provider.code or "").strip().lower(),
            }
        ]
        return candidates[0] if len(candidates) == 1 else None

    async def create_contractual_evidence(
        self,
        *,
        admin_id: UUID,
        payload: dict[str, Any],
        request_id: str | None = None,
    ) -> dict[str, Any]:
        async with self.session.begin():
            provider = await self.repository.get_provider(payload["provider_id"])
            service_type = self._validate_service(provider, payload["service_type"])
            if service_type not in {"airtime", "data", "awoof_data", "electricity", "tv"}:
                raise ValueError("Contractual cost evidence is not supported for this service.")
            values = self._normalized_payload(payload)
            values["service_type"] = service_type
            values["provider_id"] = provider.id
            evidence_source = self._required_evidence_text(payload["evidence_source"], "source", 120)
            evidence_reference = self._required_evidence_text(
                payload["evidence_reference"],
                "reference",
                255,
            )
            evidence_note = self._required_evidence_text(payload["evidence_note"], "note", 2000)
            evidence = ProviderCostEvidence(
                **values,
                evidence_class="VERIFIED_CONTRACTUAL",
                evidence_source=evidence_source,
                evidence_reference=evidence_reference,
                evidence_note=evidence_note,
                status="pending_review",
                submitted_by=admin_id,
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            )
            await self.repository.create_cost_evidence(evidence)
            await self._write_audit(
                admin_id=admin_id,
                request_id=request_id,
                action="admin.provider_cost.evidence.submitted",
                description="Contractual provider-cost evidence submitted for independent review.",
                resource_id=evidence.id,
                new_value=self._evidence_audit_data(evidence),
            )
        return self._evidence_data(evidence, provider)

    async def review_evidence(
        self,
        evidence_id: UUID,
        *,
        admin_id: UUID,
        decision: str,
        review_note: str,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        decision = decision.strip().lower()
        if decision not in {"verify", "reject"}:
            raise ValueError("Evidence decision must be verify or reject.")
        review_note = self._required_evidence_text(review_note, "review note", 2000)
        async with self.session.begin():
            evidence = await self.repository.get_cost_evidence(evidence_id, lock=True)
            if evidence is None:
                raise ValueError("Provider cost evidence was not found.")
            if evidence.status != "pending_review":
                raise ValueError("Only pending provider cost evidence can be reviewed.")
            if evidence.submitted_by == admin_id:
                raise ValueError("A different administrator must review submitted cost evidence.")
            previous_value = self._evidence_audit_data(evidence)
            if decision == "verify":
                if evidence.evidence_class == "VERIFIED_CONTRACTUAL":
                    await self.repository.lock_configuration_scope(
                        provider_id=evidence.provider_id,
                        service_type=evidence.service_type,
                        network_identifier=evidence.network_identifier,
                        product_identifier=evidence.product_identifier,
                        currency=evidence.currency,
                    )
                    overlapping = await self.repository.overlapping_verified_contractual_evidence(evidence)
                    if overlapping is not None:
                        raise ValueError(
                            "Verified contractual cost evidence overlaps an existing verified rule for this scope."
                        )
                elif evidence.transaction_id is not None:
                    transaction = await self.session.get(Transaction, evidence.transaction_id)
                    provider = await self.repository.get_provider(evidence.provider_id)
                    if (
                        transaction is None
                        or str(transaction.status or "").strip().lower() not in _SUCCESS_STATUSES
                        or str(transaction.currency).strip().upper() != evidence.currency
                        or transaction.created_at is None
                        or provider is None
                        or str(transaction.provider_name or "").strip().lower()
                        not in {provider.name.strip().lower(), provider.code.strip().lower()}
                        or not self._transaction_matches_evidence(transaction, evidence)
                    ):
                        raise ValueError("The actual-cost transaction is no longer eligible for verification.")
                    transaction_time = self._normalize_stored_datetime(transaction.created_at)
                    evidence_effective_from = self._normalize_stored_datetime(evidence.effective_from)
                    evidence_effective_until = (
                        self._normalize_stored_datetime(evidence.effective_until)
                        if evidence.effective_until is not None
                        else None
                    )
                    if evidence_effective_from > transaction_time or (
                        evidence_effective_until is not None
                        and evidence_effective_until <= transaction_time
                    ):
                        raise ValueError("The actual-cost evidence dates no longer cover the transaction.")
                evidence.status = "verified"
            else:
                evidence.status = "rejected"
            evidence.reviewed_by = admin_id
            evidence.reviewed_at = datetime.now(timezone.utc)
            evidence.review_note = review_note
            evidence.updated_at = evidence.reviewed_at
            await self.repository.save_cost_evidence(evidence)
            await self._write_audit(
                admin_id=admin_id,
                request_id=request_id,
                action=f"admin.provider_cost.evidence.{decision}d",
                description=f"Provider-cost evidence was {decision}d by an independent administrator.",
                resource_id=evidence.id,
                old_value=previous_value,
                new_value=self._evidence_audit_data(evidence),
            )
            provider = await self.repository.get_provider(evidence.provider_id)
            if provider is None:
                raise RuntimeError("The provider linked to cost evidence could not be reloaded.")
            if decision == "verify":
                await self._apply_verified_evidence(evidence, provider)
        return self._evidence_data(evidence, provider)

    async def _apply_verified_evidence(
        self,
        evidence: ProviderCostEvidence,
        provider: Provider,
    ) -> None:
        transactions: list[Transaction]
        if evidence.transaction_id is not None:
            transaction = await self.session.get(Transaction, evidence.transaction_id)
            transactions = [transaction] if transaction is not None else []
            for transaction in transactions:
                snapshot_service = ProviderCostSnapshotService(self.repository)
                snapshot = await snapshot_service.capture_successful_transaction(transaction)
                cost_amount = snapshot_service._calculate_cost(
                    evidence,
                    Decimal(transaction.amount),
                )
                gross_margin = (
                    Decimal(transaction.amount) - cost_amount
                ).quantize(_MONEY, rounding=ROUND_HALF_UP)
                if snapshot is None:
                    snapshot = await self.repository.create_snapshot(
                        ProviderCostSnapshot(
                            transaction_id=transaction.id,
                            provider_id=provider.id,
                            evidence_id=evidence.id,
                            provider_identifier=(
                                str(transaction.provider_name or "").strip() or None
                            ),
                            service_type=evidence.service_type,
                            network_identifier=evidence.network_identifier,
                            product_identifier=evidence.product_identifier,
                            provider_reference=(
                                str(
                                    transaction.provider_reference
                                    or transaction.provider_transaction_id
                                    or ""
                                ).strip()
                                or None
                            ),
                            selling_amount=Decimal(transaction.amount).quantize(
                                _MONEY,
                                rounding=ROUND_HALF_UP,
                            ),
                            currency=evidence.currency,
                            cost_amount=cost_amount,
                            gross_margin=gross_margin,
                            source_class=evidence.evidence_class,
                            evidence_source=evidence.evidence_source,
                            evidence_reference=evidence.evidence_reference,
                            evidence_effective_from=evidence.effective_from,
                            evidence_effective_until=evidence.effective_until,
                            cost_snapshot_at=datetime.now(timezone.utc),
                            reason=None,
                        )
                    )
                else:
                    snapshot.evidence_id = evidence.id
                    snapshot.configuration_id = None
                    snapshot.cost_amount = cost_amount
                    snapshot.gross_margin = gross_margin
                    snapshot.source_class = evidence.evidence_class
                    snapshot.evidence_source = evidence.evidence_source
                    snapshot.evidence_reference = evidence.evidence_reference
                    snapshot.evidence_effective_from = evidence.effective_from
                    snapshot.evidence_effective_until = evidence.effective_until
                    snapshot.reason = None
                    self.session.add(snapshot)
                    await self.session.flush()
                await snapshot_service._recognize_verified_margin(
                    transaction,
                    service_type=evidence.service_type,
                    evidence=evidence,
                    cost_amount=cost_amount,
                )
        else:
            candidates = await self.repository.list_successful_transactions_for_cost_evidence(evidence)
            transactions = [
                transaction
                for transaction in candidates
                if str(transaction.provider_name or "").strip().lower()
                in {provider.name.strip().lower(), provider.code.strip().lower()}
                and self._transaction_matches_evidence(transaction, evidence)
            ]
        snapshot_service = ProviderCostSnapshotService(self.repository)
        for transaction in transactions:
            await snapshot_service.capture_successful_transaction(transaction)

    @classmethod
    def _transaction_matches_evidence(
        cls,
        transaction: Transaction,
        evidence: ProviderCostEvidence,
    ) -> bool:
        service_type, network_identifier, product_identifier = (
            ProviderAcquisitionCostRepository.service_details(transaction)
        )
        return (
            service_type == evidence.service_type
            and (
                evidence.network_identifier is None
                or evidence.network_identifier == network_identifier
            )
            and (
                evidence.product_identifier is None
                or evidence.product_identifier == product_identifier
            )
        )

    async def get_configuration(self, config_id: UUID) -> dict[str, Any]:
        configuration = await self.repository.get_configuration(config_id)
        if configuration is None:
            raise ValueError("Provider acquisition-cost configuration was not found.")
        provider = await self.repository.get_provider(configuration.provider_id)
        if provider is None:
            raise ValueError("The provider linked to this configuration was not found.")
        return self._configuration_data(configuration, provider)

    async def create_configuration(
        self,
        *,
        admin_id: UUID,
        payload: dict[str, Any],
        request_id: str | None = None,
    ) -> dict[str, Any]:
        async with self.session.begin():
            provider_id = payload["provider_id"]
            provider = await self.repository.get_provider(provider_id)
            service_type = self._validate_service(provider, payload["service_type"])
            values = self._normalized_payload(payload)
            values["service_type"] = service_type
            values["provider_id"] = provider.id
            await self.repository.lock_configuration_scope(
                provider_id=values["provider_id"],
                service_type=values["service_type"],
                network_identifier=values["network_identifier"],
                product_identifier=values["product_identifier"],
                currency=values["currency"],
            )
            if await self.repository.overlapping_configuration(
                provider_id=values["provider_id"],
                service_type=values["service_type"],
                network_identifier=values["network_identifier"],
                product_identifier=values["product_identifier"],
                currency=values["currency"],
                effective_from=values["effective_from"],
                effective_until=values["effective_until"],
            ):
                raise ValueError("An active provider-cost configuration overlaps this provider, service, currency, and product scope.")
            now = datetime.now(timezone.utc)
            configuration = ProviderAcquisitionCost(
                **values,
                is_active=True,
                evidence_note=payload["evidence_note"].strip(),
                created_by=admin_id,
                updated_by=admin_id,
                created_at=now,
                updated_at=now,
            )
            await self.repository.create_configuration(configuration)
            await self._write_audit(
                admin_id=admin_id,
                request_id=request_id,
                action="admin.provider_cost.configuration.created",
                description="Provider acquisition-cost configuration created.",
                resource_id=configuration.id,
                new_value=self._configuration_audit_data(configuration),
            )
        return self._configuration_data(configuration, provider)

    async def update_configuration(
        self,
        config_id: UUID,
        *,
        admin_id: UUID,
        payload: dict[str, Any],
        request_id: str | None = None,
    ) -> dict[str, Any]:
        async with self.session.begin():
            current = await self.repository.get_configuration(config_id, lock=True)
            if current is None:
                raise ValueError("Provider acquisition-cost configuration was not found.")
            previous_value = self._configuration_audit_data(current)
            effective_from = payload.get("effective_from") or datetime.now(timezone.utc)
            effective_from = self._normalize_datetime(effective_from)
            if effective_from <= self._normalize_stored_datetime(current.effective_from):
                raise ValueError("A new configuration version must start after the current version.")
            provider_id = payload.get("provider_id", current.provider_id)
            provider = await self.repository.get_provider(provider_id)
            service_type = self._validate_service(provider, payload.get("service_type", current.service_type))
            merged = {
                "provider_id": provider_id,
                "service_type": service_type,
                "network_identifier": payload.get("network_identifier", current.network_identifier),
                "product_identifier": payload.get("product_identifier", current.product_identifier),
                "currency": payload.get("currency", current.currency),
                "cost_method": payload.get("cost_method", current.cost_method),
                "cost_value": payload.get("cost_value", current.cost_value),
                "effective_from": effective_from,
                "effective_until": payload.get("effective_until"),
            }
            values = self._normalized_payload(merged)
            await self.repository.lock_configuration_scope(
                provider_id=values["provider_id"],
                service_type=values["service_type"],
                network_identifier=values["network_identifier"],
                product_identifier=values["product_identifier"],
                currency=values["currency"],
            )
            if await self.repository.overlapping_configuration(
                provider_id=values["provider_id"],
                service_type=values["service_type"],
                network_identifier=values["network_identifier"],
                product_identifier=values["product_identifier"],
                currency=values["currency"],
                effective_from=values["effective_from"],
                effective_until=values["effective_until"],
                exclude_id=current.id,
            ):
                raise ValueError("The new version overlaps another active configuration for the same scope.")
            current_end = (
                self._normalize_stored_datetime(current.effective_until)
                if current.effective_until
                else None
            )
            if current_end is None or effective_from < current_end:
                current.effective_until = effective_from
                current.is_active = False
                current.updated_by = admin_id
                current.updated_at = datetime.now(timezone.utc)
                await self.repository.save_configuration(current)
            now = datetime.now(timezone.utc)
            revised = ProviderAcquisitionCost(
                **values,
                is_active=True,
                evidence_note=payload.get("evidence_note", current.evidence_note).strip(),
                created_by=admin_id,
                updated_by=admin_id,
                created_at=now,
                updated_at=now,
            )
            await self.repository.create_configuration(revised)
            await self._write_audit(
                admin_id=admin_id,
                request_id=request_id,
                action="admin.provider_cost.configuration.revised",
                description="Provider acquisition-cost configuration version created.",
                resource_id=revised.id,
                old_value=previous_value,
                new_value={
                    **self._configuration_audit_data(revised),
                    "supersedes_id": str(current.id),
                },
            )
        return self._configuration_data(revised, provider)

    async def deactivate_configuration(
        self,
        config_id: UUID,
        *,
        admin_id: UUID,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        async with self.session.begin():
            configuration = await self.repository.get_configuration(config_id, lock=True)
            if configuration is None:
                raise ValueError("Provider acquisition-cost configuration was not found.")
            previous_value = self._configuration_audit_data(configuration)
            now = datetime.now(timezone.utc)
            effective_from = self._normalize_stored_datetime(configuration.effective_from)
            effective_until = (
                self._normalize_stored_datetime(configuration.effective_until)
                if configuration.effective_until
                else None
            )
            if now > effective_from and (effective_until is None or now < effective_until):
                configuration.effective_until = now
            configuration.is_active = False
            configuration.updated_by = admin_id
            configuration.updated_at = now
            await self.repository.save_configuration(configuration)
            await self._write_audit(
                admin_id=admin_id,
                request_id=request_id,
                action="admin.provider_cost.configuration.deactivated",
                description="Provider acquisition-cost configuration deactivated.",
                resource_id=configuration.id,
                old_value=previous_value,
                new_value=self._configuration_audit_data(configuration),
            )
            provider = await self.repository.get_provider(configuration.provider_id)
        if provider is None:
            raise ValueError("The provider linked to this configuration was not found.")
        return self._configuration_data(configuration, provider)

    async def _write_audit(
        self,
        *,
        admin_id: UUID,
        request_id: str | None,
        action: str,
        description: str,
        resource_id: UUID,
        old_value: dict[str, Any] | None = None,
        new_value: dict[str, Any] | None = None,
    ) -> None:
        await self.audit_repository.create_audit_log(
            AuditLog(
                actor_type="admin",
                actor_id=str(admin_id),
                action=action,
                category="admin_provider_cost",
                description=description,
                resource_type="provider_acquisition_cost",
                resource_id=str(resource_id),
                request_id=request_id,
                old_value=json.dumps(old_value, default=str) if old_value is not None else None,
                new_value=json.dumps(new_value, default=str) if new_value is not None else None,
            )
        )

    @staticmethod
    def _configuration_audit_data(configuration: ProviderAcquisitionCost) -> dict[str, Any]:
        return {
            "id": str(configuration.id),
            "provider_id": str(configuration.provider_id),
            "service_type": configuration.service_type,
            "network_identifier": configuration.network_identifier,
            "product_identifier": configuration.product_identifier,
            "currency": configuration.currency,
            "cost_method": configuration.cost_method,
            "cost_value": str(configuration.cost_value),
            "is_active": configuration.is_active,
            "effective_from": configuration.effective_from.isoformat(),
            "effective_until": configuration.effective_until.isoformat() if configuration.effective_until else None,
            "evidence_note": configuration.evidence_note,
            "created_by": str(configuration.created_by),
            "updated_by": str(configuration.updated_by),
        }

    async def list_history(self, config_id: UUID, *, page: int = 1, page_size: int = 20) -> dict[str, Any]:
        current = await self.repository.get_configuration(config_id)
        if current is None:
            raise ValueError("Provider acquisition-cost configuration was not found.")
        history, total = await self.repository.list_configurations(
            page=page,
            page_size=page_size,
            provider_id=current.provider_id,
            service_type=current.service_type,
            network_identifier=current.network_identifier,
            product_identifier=current.product_identifier,
            currency=current.currency,
        )
        return {
            "items": [self._configuration_data(configuration, provider) for configuration, provider in history],
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": (total + page_size - 1) // page_size,
        }

    async def transactions_for_configuration(
        self, config_id: UUID, *, page: int = 1, page_size: int = 20
    ) -> dict[str, Any]:
        configuration = await self.repository.get_configuration(config_id)
        if configuration is None:
            raise ValueError("Provider acquisition-cost configuration was not found.")
        rows, total = await self.repository.list_snapshots(
            page=page,
            page_size=page_size,
            configuration_id=config_id,
        )
        return {
            "items": [self._snapshot_data(snapshot, transaction) for snapshot, transaction in rows],
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": (total + page_size - 1) // page_size,
        }

    async def list_awaiting(self, **filters: Any) -> dict[str, Any]:
        page = filters.pop("page", 1)
        page_size = filters.pop("page_size", 20)
        rows, total = await self.repository.list_awaiting_transactions(
            page=page, page_size=page_size, **filters
        )
        items = []
        for transaction, snapshot in rows:
            if snapshot is None:
                reason = "No transaction-time cost snapshot exists."
            elif snapshot.source_class == "ADMIN_CONFIGURED":
                reason = "Admin-configured cost is not verified provider-debit evidence."
            else:
                reason = snapshot.reason or "No verified transaction-time cost evidence is available."
            items.append(
                {
                    "transaction_id": str(transaction.id),
                    "reference": transaction.reference,
                    "service_type": self.repository.service_details(transaction)[0],
                    "provider_identifier": transaction.provider_name,
                    "provider_reference": transaction.provider_reference or transaction.provider_transaction_id,
                    "selling_amount": str(Decimal(transaction.amount).quantize(_MONEY)),
                    "currency": transaction.currency,
                    "status": transaction.status,
                    "source_class": snapshot.source_class if snapshot is not None else "UNAVAILABLE",
                    "reason": reason,
                    "created_at": transaction.created_at.isoformat() if transaction.created_at else None,
                }
            )
        return {
            "items": items,
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": (total + page_size - 1) // page_size,
        }

    async def list_snapshots(self, **filters: Any) -> dict[str, Any]:
        page = filters.pop("page", 1)
        page_size = filters.pop("page_size", 20)
        rows, total = await self.repository.list_snapshots(
            page=page,
            page_size=page_size,
            **filters,
        )
        return {
            "items": [self._snapshot_data(snapshot, transaction) for snapshot, transaction in rows],
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": (total + page_size - 1) // page_size,
        }

    async def report(self, **filters: Any) -> list[dict[str, Any]]:
        rows = await self.repository.finance_breakdown(**filters)
        return [
            {
                **row,
                "selling_amount": self._money(row["selling_amount"]),
                "provider_cost": self._money(row["provider_cost"]) if row["provider_cost"] is not None else None,
                "margin": self._money(row["margin"]) if row["margin"] is not None else None,
            }
            for row in rows
        ]

    @staticmethod
    def _positive_cost_value(value: Any) -> Decimal:
        normalized = Decimal(str(value))
        if not normalized.is_finite() or normalized <= 0:
            raise ValueError("Provider cost must be a positive finite Decimal.")
        return normalized

    @staticmethod
    def _required_evidence_text(value: Any, label: str, max_length: int) -> str:
        normalized = str(value).strip()
        if not normalized or len(normalized) > max_length:
            raise ValueError(f"Provider-cost evidence requires a valid {label}.")
        return normalized

    @staticmethod
    def _evidence_audit_data(evidence: ProviderCostEvidence) -> dict[str, Any]:
        return {
            "id": str(evidence.id),
            "evidence_class": evidence.evidence_class,
            "provider_id": str(evidence.provider_id),
            "transaction_id": str(evidence.transaction_id) if evidence.transaction_id else None,
            "service_type": evidence.service_type,
            "network_identifier": evidence.network_identifier,
            "product_identifier": evidence.product_identifier,
            "currency": evidence.currency,
            "cost_method": evidence.cost_method,
            "cost_value": str(evidence.cost_value),
            "evidence_source": evidence.evidence_source,
            "evidence_reference": evidence.evidence_reference,
            "evidence_note": evidence.evidence_note,
            "effective_from": evidence.effective_from.isoformat(),
            "effective_until": evidence.effective_until.isoformat() if evidence.effective_until else None,
            "status": evidence.status,
            "submitted_by": str(evidence.submitted_by),
            "reviewed_by": str(evidence.reviewed_by) if evidence.reviewed_by else None,
            "reviewed_at": evidence.reviewed_at.isoformat() if evidence.reviewed_at else None,
            "review_note": evidence.review_note,
        }

    @classmethod
    def _evidence_data(
        cls,
        evidence: ProviderCostEvidence,
        provider: Provider,
    ) -> dict[str, Any]:
        return {
            **cls._evidence_audit_data(evidence),
            "provider_name": provider.name,
            "provider_code": provider.code,
            "cost_value": str(evidence.cost_value),
            "created_at": evidence.created_at.isoformat(),
            "updated_at": evidence.updated_at.isoformat(),
        }

    @staticmethod
    def _validate_service(provider: Provider | None, service_type: str) -> str:
        normalized_service = str(service_type).strip().lower()
        if normalized_service not in _SUPPORTED_CONFIG_SERVICES:
            raise ValueError("This service does not support acquisition-cost configuration.")
        if provider is None:
            raise ValueError("Provider was not found.")
        expected_category = _PROVIDER_CATEGORIES[normalized_service]
        if str(provider.category or "").strip().lower() != expected_category:
            raise ValueError("The selected provider is not registered for this service category.")
        return normalized_service

    @staticmethod
    def _normalized_payload(payload: dict[str, Any]) -> dict[str, Any]:
        value = Decimal(str(payload["cost_value"]))
        if not value.is_finite() or value <= 0:
            raise ValueError("Provider cost must be a positive finite Decimal.")
        cost_method = str(payload["cost_method"]).strip().lower()
        if cost_method not in {"fixed_amount", "percentage_of_selling_amount"}:
            raise ValueError("Unsupported provider-cost calculation method.")
        if cost_method == "fixed_amount" and value.quantize(_MONEY) <= 0:
            raise ValueError("Fixed provider cost must be at least one minor currency unit.")
        currency = str(payload["currency"]).strip().upper()
        if len(currency) < 3 or len(currency) > 10:
            raise ValueError("A valid currency code is required.")
        effective_from = ProviderAcquisitionCostAdministrationService._normalize_datetime(
            payload["effective_from"]
        )
        effective_until = payload.get("effective_until")
        if effective_until is not None:
            effective_until = ProviderAcquisitionCostAdministrationService._normalize_datetime(effective_until)
            if effective_until <= effective_from:
                raise ValueError("Effective-until must be later than effective-from.")
        return {
            "provider_id": payload["provider_id"],
            "service_type": str(payload["service_type"]).strip().lower(),
            "network_identifier": ProviderAcquisitionCostAdministrationService._normalize_identifier(
                payload.get("network_identifier")
            ),
            "product_identifier": ProviderAcquisitionCostAdministrationService._normalize_identifier(
                payload.get("product_identifier")
            ),
            "currency": currency,
            "cost_method": cost_method,
            "cost_value": value,
            "effective_from": effective_from,
            "effective_until": effective_until,
        }

    @staticmethod
    def _normalize_identifier(value: Any) -> str | None:
        if value is None:
            return None
        normalized = str(value).strip()
        return normalized or None

    @staticmethod
    def _normalize_datetime(value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("Effective dates must include a timezone.")
        return value.astimezone(timezone.utc)

    @staticmethod
    def _normalize_stored_datetime(value: datetime) -> datetime:
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    @staticmethod
    def _money(value: Decimal) -> str:
        return str(Decimal(value).quantize(_MONEY, rounding=ROUND_HALF_UP))

    @classmethod
    def _configuration_data(
        cls, configuration: ProviderAcquisitionCost, provider: Provider
    ) -> dict[str, Any]:
        return {
            "id": str(configuration.id),
            "provider_id": str(provider.id),
            "provider_name": provider.name,
            "provider_code": provider.code,
            "provider_category": provider.category,
            "service_type": configuration.service_type,
            "network_identifier": configuration.network_identifier,
            "product_identifier": configuration.product_identifier,
            "currency": configuration.currency,
            "cost_method": configuration.cost_method,
            "cost_value": str(configuration.cost_value),
            "source_class": "ADMIN_CONFIGURED",
            "is_active": configuration.is_active,
            "effective_from": configuration.effective_from.isoformat(),
            "effective_until": configuration.effective_until.isoformat() if configuration.effective_until else None,
            "evidence_note": configuration.evidence_note,
            "created_by": str(configuration.created_by),
            "updated_by": str(configuration.updated_by),
            "created_at": configuration.created_at.isoformat(),
            "updated_at": configuration.updated_at.isoformat(),
        }

    @classmethod
    def _snapshot_data(cls, snapshot: ProviderCostSnapshot, transaction: Transaction) -> dict[str, Any]:
        return {
            "id": str(snapshot.id),
            "transaction_id": str(transaction.id),
            "reference": transaction.reference,
            "provider_identifier": snapshot.provider_identifier,
            "provider_reference": snapshot.provider_reference,
            "service_type": snapshot.service_type,
            "network_identifier": snapshot.network_identifier,
            "product_identifier": snapshot.product_identifier,
            "selling_amount": cls._money(snapshot.selling_amount),
            "currency": snapshot.currency,
            "cost_amount": cls._money(snapshot.cost_amount) if snapshot.cost_amount is not None else None,
            "gross_margin": cls._money(snapshot.gross_margin) if snapshot.gross_margin is not None else None,
            "source_class": snapshot.source_class,
            "reason": snapshot.reason,
            "configuration_id": str(snapshot.configuration_id) if snapshot.configuration_id else None,
            "evidence_id": str(snapshot.evidence_id) if snapshot.evidence_id else None,
            "evidence_source": snapshot.evidence_source,
            "evidence_reference": snapshot.evidence_reference,
            "evidence_effective_from": (
                snapshot.evidence_effective_from.isoformat()
                if snapshot.evidence_effective_from
                else None
            ),
            "evidence_effective_until": (
                snapshot.evidence_effective_until.isoformat()
                if snapshot.evidence_effective_until
                else None
            ),
            "cost_snapshot_at": snapshot.cost_snapshot_at.isoformat(),
            "created_at": transaction.created_at.isoformat() if transaction.created_at else None,
        }
