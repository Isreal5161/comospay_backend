from __future__ import annotations

import json
import logging
from decimal import Decimal
from typing import Any, Awaitable, Callable
from uuid import UUID, uuid4

from app.models.provider import Provider
from app.models.transaction import Transaction
from app.models.wallet import Wallet
from app.integrations.airtime.manager import ProviderManager
from app.repositories.transaction_repository import TransactionRepository
from app.services.provider_acquisition_cost_service import ProviderCostSnapshotService
from app.services.catalogue_purchase_service import CataloguePurchaseError, CataloguePurchaseService
from app.repositories.user_repository import UserRepository
from app.repositories.wallet_repository import WalletRepository
from app.services.provider_service import ProviderService
from app.services.ledger_service import LedgerService
from app.services.vtu.status import normalize_vtu_status
from app.services.wallet_service import WalletService
from app.utils.exceptions import PaymentException, ValidationException, WalletException


class TVPurchaseService:
    """Manage TV subscription purchase workflows using injected wallet, provider, and repository services."""

    def __init__(
        self,
        *,
        wallet_service: WalletService,
        provider_service: ProviderService,
        provider_manager: ProviderManager | None = None,
        transaction_repository: TransactionRepository,
        user_repository: UserRepository,
        wallet_repository: WalletRepository,
        ledger_service: LedgerService | None = None,
        cost_snapshot_service: ProviderCostSnapshotService | None = None,
        catalogue_purchase_service: CataloguePurchaseService | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.wallet_service = wallet_service
        self.provider_service = provider_service
        self.provider_manager = provider_manager or ProviderManager()
        self.transaction_repository = transaction_repository
        self.user_repository = user_repository
        self.wallet_repository = wallet_repository
        self.ledger_service = ledger_service
        self.cost_snapshot_service = cost_snapshot_service
        self.catalogue_purchase_service = catalogue_purchase_service
        self.logger = logger or logging.getLogger(__name__)

    async def purchase_tv(
        self,
        *,
        user_id: UUID,
        provider: str = "",
        smart_card_number: str,
        amount: Decimal | float | int = Decimal("0"),
        quote_reference: str | None = None,
        transaction_pin: str,
        package_code: str | None = None,
        service_type: str | None = None,
        wallet_id: UUID | None = None,
        currency: str = "NGN",
        description: str | None = None,
        provider_name: str | None = None,
        provider_operation: Callable[[Provider], Awaitable[Any]] | None = None,
        metadata_payload: str | None = None,
    ) -> dict[str, Any]:
        """Create a pending TV subscription purchase and dispatch it through provider orchestration."""
        amount_value = self._normalize_amount(amount)
        if not quote_reference:
            raise ValidationException("A customer catalogue quote is required for TV purchases.")
        if self.catalogue_purchase_service is None:
            raise ValidationException("Customer catalogue purchasing is unavailable.")

        reference = self.generate_reference()
        self.logger.info(
            "tv_purchase_started",
            extra={
                "reference": reference,
                "user_id": str(user_id),
                "provider": provider,
                "smart_card_number": smart_card_number,
                "amount": str(amount_value),
                "package_code": package_code,
                "service_type": service_type,
            },
        )

        async with self._transaction_scope():
            await self._ensure_user_exists(user_id)
            wallet = await self._resolve_wallet(user_id=user_id, wallet_id=wallet_id)
            await self.wallet_service.verify_transaction_pin(user_id=user_id, pin=transaction_pin)
            catalogue_metadata: dict[str, Any] | None = None
            if quote_reference is not None and self.catalogue_purchase_service is not None:
                try:
                    selection = await self.catalogue_purchase_service.consume_quote(
                        customer_id=user_id,
                        quote_reference=quote_reference,
                        transaction_reference=reference,
                        transaction_type="tv_purchase",
                    )
                except CataloguePurchaseError as exc:
                    raise ValidationException(str(exc)) from exc
                amount_value = selection.amount
                currency = selection.currency
                provider_name = selection.provider.code or selection.provider.name
                provider = (
                    selection.variant.provider_network_identifier
                    or selection.variant.provider_service_identifier
                    or selection.product.network_identifier
                    or ""
                )
                package_code = selection.provider_package_code
                service_type = selection.variant.provider_package_name
                catalogue_metadata = {
                    "quote_reference": selection.quote_reference,
                    "product_id": str(selection.product.id),
                    "product_code": selection.product_code,
                    "selling_price_id": str(selection.selling_price_id),
                    "price_revision": selection.price_revision,
                    "variant_id": str(selection.variant.id),
                    "provider_code": provider_name,
                    "provider_package_identifier": selection.variant.provider_package_identifier,
                    "provider_package_code": package_code,
                    "provider_service_identifier": selection.variant.provider_service_identifier,
                    "provider_network_identifier": provider,
                    "fulfilment_amount": str(selection.fulfilment_amount),
                }
            self._validate_purchase_request(
                user_id=user_id,
                provider=provider,
                smart_card_number=smart_card_number,
                amount=amount_value,
                transaction_pin=transaction_pin,
                package_code=package_code,
                catalogue_quote=True,
            )
            if self.wallet_repository is not None:
                wallet = await self.wallet_repository.get_by_id_for_update(wallet.id)
                if wallet is None or wallet.user_id != user_id:
                    raise ValidationException("Wallet was not found.")
            await self.wallet_service.verify_transaction_pin(user_id=user_id, pin=transaction_pin)
            if not wallet.is_active or wallet.is_frozen or wallet.is_suspended:
                raise WalletException("Wallet is not active for TV purchase.")
            if wallet.available_balance < amount_value:
                raise WalletException("Insufficient wallet balance for TV purchase.")

            transaction = Transaction(
                reference=reference,
                user_id=user_id,
                wallet_id=wallet.id,
                transaction_type="tv_purchase",
                category="tv",
                amount=amount_value,
                currency=currency,
                charges=Decimal("0"),
                total_amount=amount_value,
                status="pending",
                provider_name=provider_name,
                description=description or f"TV subscription purchase for {smart_card_number}",
                metadata_payload=self._serialize_metadata(
                    {
                        "provider": provider,
                        "smart_card_number": smart_card_number,
                        "package_code": package_code,
                        "service_type": service_type,
                        "wallet_id": str(wallet.id),
                        "requested_amount": str(amount_value),
                        **({"catalogue_purchase": catalogue_metadata} if catalogue_metadata else {}),
                    }
                ),
            )
            transaction = await self.transaction_repository.create_transaction(transaction)
            await self._debit_wallet(transaction=transaction, wallet=wallet, amount=amount_value)

        return await self.process_tv_purchase(
            transaction=transaction,
            provider_operation=provider_operation,
            provider_name=provider_name,
            metadata_payload=metadata_payload,
        )

    async def process_tv_purchase(
        self,
        *,
        transaction: Transaction | None = None,
        reference: str | None = None,
        provider_operation: Callable[[Provider], Awaitable[Any]] | None = None,
        provider_name: str | None = None,
        metadata_payload: str | None = None,
    ) -> dict[str, Any]:
        """Dispatch a pending TV purchase to the provider and update its outcome."""
        transaction_reference = transaction.reference if transaction is not None else reference
        if not transaction_reference:
            raise ValidationException("TV purchase reference is required.")
        async with self._transaction_scope():
            resolved = await self.transaction_repository.get_by_reference_for_update(transaction_reference)
            if resolved is None:
                raise ValidationException("TV purchase reference was not found.")
            if resolved.status in {"succeeded", "completed", "settled"}:
                return await self._build_response(resolved)
            metadata = self._parse_metadata(resolved.metadata_payload)
            catalogue_purchase = metadata.get("catalogue_purchase")
            fulfilment_amount = str(resolved.amount)
            if isinstance(catalogue_purchase, dict):
                provider_name = str(catalogue_purchase.get("provider_code") or "")
                fulfilment_amount = str(catalogue_purchase.get("fulfilment_amount") or resolved.amount)
            if metadata.get("provider_attempted") is True:
                raise PaymentException(
                    detail="TV provider outcome is pending reconciliation. Do not retry this purchase."
                )
            metadata["provider_attempted"] = True
            metadata["provider_outcome_uncertain"] = True
            resolved.metadata_payload = self._serialize_metadata(metadata)
            await self.transaction_repository.update_transaction(
                resolved,
                metadata_payload=resolved.metadata_payload,
            )

        self.logger.info("tv_purchase_provider_execution", extra={"reference": resolved.reference})
        try:
            provider_response = self._normalize_provider_manager_response(
                await self.provider_manager.execute(
                    "subscribe_tv",
                    preferred_provider=provider_name,
                    smart_card_number=self._extract_smart_card(resolved),
                    provider_code=self._extract_provider_code(resolved),
                    package=self._extract_package(resolved),
                    package_code=self._extract_package_code(resolved),
                    amount=fulfilment_amount,
                    reference=resolved.reference,
                )
            )
        except Exception as exc:
            await self._mark_provider_outcome_pending(transaction=resolved)
            self.logger.error(
                "tv_purchase_provider_outcome_uncertain",
                extra={"reference": resolved.reference, "error_type": type(exc).__name__},
            )
            raise PaymentException(
                detail="TV provider outcome could not be confirmed. Check transaction status before retrying."
            ) from exc

        status = self._normalize_status(provider_response.get("status"))
        async with self._transaction_scope():
            transaction_record = await self.transaction_repository.get_by_reference_for_update(resolved.reference)
            if transaction_record is None:
                raise ValidationException("Purchase transaction was not found.")
            if transaction_record.status in {"succeeded", "completed", "settled"}:
                return await self._build_response(transaction_record)

            transaction_record.status = status
            transaction_record.provider_name = provider_response.get("provider") or provider_name or transaction_record.provider_name
            transaction_record.provider_reference = provider_response.get("provider_reference") or transaction_record.provider_reference
            transaction_record.provider_transaction_id = provider_response.get("provider_transaction_id") or transaction_record.provider_transaction_id
            transaction_record.external_reference = transaction_record.provider_reference
            transaction_record.metadata_payload = self._serialize_metadata(
                {
                    **self._parse_metadata(transaction_record.metadata_payload),
                    "provider_response": {
                        "status": status,
                        "provider": provider_response.get("provider") or provider_name,
                        "provider_reference": provider_response.get("provider_reference"),
                        "provider_transaction_id": provider_response.get("provider_transaction_id"),
                    },
                    "attempted": True,
                    "provider_attempted": status not in {"failed", "cancelled", "reversed"},
                    "provider_outcome_uncertain": status not in {"succeeded", "completed", "settled", "failed", "cancelled", "reversed"},
                }
            )
            transaction_record = await self.transaction_repository.update_transaction(
                transaction_record,
                status=transaction_record.status,
                provider_name=transaction_record.provider_name,
                provider_reference=transaction_record.provider_reference,
                provider_transaction_id=transaction_record.provider_transaction_id,
                external_reference=transaction_record.external_reference,
                metadata_payload=transaction_record.metadata_payload,
            )

            if status in {"succeeded", "completed", "settled"} and self.cost_snapshot_service is not None:
                await self.cost_snapshot_service.capture_successful_transaction(transaction_record)

            if status in {"failed", "cancelled", "reversed"}:
                reason = "Provider reported a failed TV purchase."
                await self._reverse_wallet_debit(transaction=transaction_record, reason=reason)
                transaction_record.status = "reversed" if status == "reversed" else "failed"
                metadata = self._parse_metadata(transaction_record.metadata_payload)
                metadata["failure_reason"] = reason
                metadata["provider_attempted"] = False
                metadata["provider_outcome_uncertain"] = False
                metadata["reversed"] = metadata.get("reversal_applied") is True
                transaction_record.metadata_payload = self._serialize_metadata(metadata)
                await self.transaction_repository.update_transaction(
                    transaction_record,
                    status=transaction_record.status,
                    metadata_payload=transaction_record.metadata_payload,
                )
            elif status in {"succeeded", "completed", "settled"}:
                self.logger.info("tv_purchase_succeeded", extra={"reference": transaction_record.reference})
            else:
                self.logger.info("tv_purchase_pending", extra={"reference": transaction_record.reference, "status": status})

            return await self._build_response(transaction_record)

    async def retry_tv_purchase(
        self,
        *,
        transaction: Transaction | None = None,
        reference: str | None = None,
        provider_operation: Callable[[Provider], Awaitable[Any]] | None = None,
        provider_name: str | None = None,
        metadata_payload: str | None = None,
    ) -> dict[str, Any]:
        """Retry a pending or failed TV purchase through provider orchestration."""
        transaction_reference = transaction.reference if transaction is not None else reference
        if not transaction_reference:
            raise ValidationException("TV purchase reference is required.")
        async with self._transaction_scope():
            resolved = await self.transaction_repository.get_by_reference_for_update(transaction_reference)
            if resolved is None:
                raise ValidationException("TV purchase reference was not found.")
            if resolved.status in {"succeeded", "completed", "settled"}:
                return await self._build_response(resolved)
            metadata = self._parse_metadata(resolved.metadata_payload)
            if resolved.status == "pending" and metadata.get("provider_attempted") is True:
                raise PaymentException(
                    detail="TV provider outcome is pending reconciliation. Do not retry this purchase."
                )
            if resolved.status in {"failed", "cancelled", "reversed"}:
                wallet = await self._get_wallet_for_transaction(resolved)
                await self._debit_wallet(transaction=resolved, wallet=wallet, amount=resolved.amount)
                metadata = self._parse_metadata(resolved.metadata_payload)
            resolved.status = "pending"
            metadata["provider_attempted"] = False
            metadata["provider_outcome_uncertain"] = False
            resolved.metadata_payload = self._serialize_metadata(metadata)
            await self.transaction_repository.update_transaction(
                resolved,
                status=resolved.status,
                metadata_payload=resolved.metadata_payload,
            )

        self.logger.info("tv_purchase_retry", extra={"reference": resolved.reference, "status": resolved.status})
        return await self.process_tv_purchase(
            transaction=resolved,
            provider_operation=provider_operation,
            provider_name=provider_name,
            metadata_payload=metadata_payload,
        )

    async def reverse_reconciled_failure(self, *, transaction: Transaction, reason: str) -> None:
        """Reverse a failed transaction while its transaction row is locked by reconciliation."""
        await self._reverse_wallet_debit(transaction=transaction, reason=reason)
        if self.cost_snapshot_service is not None:
            await self.cost_snapshot_service.reverse_transaction_income(
                transaction,
                event_reference=f"tv-reconciliation-reversal:{transaction.reference}",
                source_reference=reason,
            )

    async def get_purchase_status(self, *, reference: str) -> dict[str, Any]:
        """Retrieve the current lifecycle state of a TV purchase."""
        if not reference or not isinstance(reference, str) or not reference.strip():
            raise ValidationException("TV purchase reference is required.")
        transaction = await self.transaction_repository.get_by_reference(reference)
        if transaction is None:
            raise ValidationException("TV purchase reference was not found.")
        return await self._build_response(transaction)

    async def get_purchase_details(self, *, reference: str) -> dict[str, Any]:
        """Fetch detailed TV purchase transaction data."""
        transaction = await self.transaction_repository.get_by_reference(reference)
        if transaction is None:
            raise ValidationException("TV purchase reference was not found.")
        return await self._build_response(transaction, include_metadata=True)

    def generate_reference(self) -> str:
        """Create a unique reference for a new TV purchase."""
        return f"tv-{uuid4().hex[:12]}"

    async def _ensure_user_exists(self, user_id: UUID) -> None:
        user = await self.user_repository.get_by_id(user_id)
        if user is None:
            raise ValidationException("User was not found.")

    async def _resolve_wallet(self, *, user_id: UUID, wallet_id: UUID | None) -> Wallet:
        if wallet_id is not None:
            wallet = await self.wallet_repository.get_by_id(wallet_id)
            if wallet is None:
                raise ValidationException("Wallet was not found.")
            if wallet.user_id != user_id:
                raise ValidationException("Wallet ownership does not match the provided user.")
            return wallet
        wallet = await self.wallet_repository.get_user_wallet(user_id=user_id)
        if wallet is None:
            raise ValidationException("Wallet was not found.")
        return wallet

    async def _get_wallet_for_transaction(self, transaction: Transaction) -> Wallet:
        if transaction.wallet_id is None:
            raise ValidationException("Transaction wallet was not found.")
        wallet = await self.wallet_repository.get_by_id(transaction.wallet_id)
        if wallet is None:
            raise ValidationException("Wallet was not found.")
        return wallet

    async def _debit_wallet(self, *, transaction: Transaction, wallet: Wallet, amount: Decimal) -> None:
        metadata = self._parse_metadata(transaction.metadata_payload)
        if metadata.get("debit_applied") is True:
            return
        if transaction.wallet_id is None:
            raise ValidationException("Wallet reference is missing for debit.")
        locked_wallet = await self.wallet_repository.get_by_id_for_update(transaction.wallet_id)
        if locked_wallet is None or locked_wallet.user_id != transaction.user_id:
            raise ValidationException("Wallet was not found for debit.")
        if not locked_wallet.is_active or locked_wallet.is_frozen or locked_wallet.is_suspended:
            raise WalletException("Wallet is not active for TV purchase.")
        if locked_wallet.available_balance < amount:
            raise WalletException("Insufficient wallet balance for TV purchase.")
        if self.ledger_service is None:
            raise ValidationException("TV purchase ledger service is unavailable.")
        opening_balance = locked_wallet.available_balance
        locked_wallet.available_balance = locked_wallet.available_balance - amount
        locked_wallet.ledger_balance = locked_wallet.ledger_balance - amount
        await self.wallet_repository.update_balance_fields(
            locked_wallet,
            available_balance=locked_wallet.available_balance,
            ledger_balance=locked_wallet.ledger_balance,
        )
        await self.ledger_service.create_debit_entry(
            wallet_id=locked_wallet.id,
            user_id=locked_wallet.user_id,
            transaction_reference=transaction.reference,
            transaction_type="TV_PURCHASE",
            opening_balance=opening_balance,
            amount=amount,
            currency=locked_wallet.currency,
            description=transaction.description or "TV subscription purchase",
            related_transaction_id=transaction.id,
            status="POSTED",
            metadata={"source": "tv_purchase"},
        )
        metadata["debit_applied"] = True
        metadata["reversal_applied"] = False
        metadata["reversed"] = False
        metadata.pop("reversal_reason", None)
        transaction.metadata_payload = self._serialize_metadata(metadata)
        await self.transaction_repository.update_transaction(transaction, metadata_payload=transaction.metadata_payload)

    async def _reverse_wallet_debit(self, *, transaction: Transaction, reason: str | None = None) -> None:
        metadata = self._parse_metadata(transaction.metadata_payload)
        if metadata.get("debit_applied") is not True:
            metadata["reversal_reason"] = reason or "wallet_debit_not_required"
            transaction.metadata_payload = self._serialize_metadata(metadata)
            await self.transaction_repository.update_transaction(transaction, metadata_payload=transaction.metadata_payload)
            return
        if transaction.wallet_id is None:
            raise ValidationException("Wallet reference is missing for reversal.")

        wallet = await self.wallet_repository.get_by_id_for_update(transaction.wallet_id)
        if wallet is None or wallet.user_id != transaction.user_id:
            raise ValidationException("Wallet was not found for reversal.")
        if self.ledger_service is None:
            raise ValidationException("TV purchase ledger service is unavailable.")
        opening_balance = wallet.available_balance
        wallet.available_balance = wallet.available_balance + transaction.amount
        wallet.ledger_balance = wallet.ledger_balance + transaction.amount
        await self.wallet_repository.update_balance_fields(
            wallet,
            available_balance=wallet.available_balance,
            ledger_balance=wallet.ledger_balance,
        )
        await self.ledger_service.create_credit_entry(
            wallet_id=wallet.id,
            user_id=wallet.user_id,
            transaction_reference=transaction.reference,
            transaction_type="TV_PURCHASE_REVERSAL",
            opening_balance=opening_balance,
            amount=transaction.amount,
            currency=wallet.currency,
            description=reason or "TV purchase failure reversal",
            related_transaction_id=transaction.id,
            status="POSTED",
            metadata={"source": "tv_purchase_reversal"},
        )
        if self.cost_snapshot_service is not None:
            await self.cost_snapshot_service.reverse_transaction_income(
                transaction,
                event_reference=f"tv-refund:{transaction.reference}",
                source_reference=reason,
            )
        metadata["debit_applied"] = False
        metadata["reversal_applied"] = True
        metadata["reversal_reason"] = reason or "tv_purchase_reversed"
        transaction.metadata_payload = self._serialize_metadata(metadata)
        await self.transaction_repository.update_transaction(transaction, metadata_payload=transaction.metadata_payload)

    async def _handle_provider_failure(self, *, transaction: Transaction, reason: str) -> None:
        async with self._transaction_scope():
            current = await self.transaction_repository.get_by_reference_for_update(transaction.reference)
            if current is None:
                raise ValidationException("Purchase transaction was not found.")
            if current.status in {"succeeded", "completed", "settled"}:
                return
            await self._reverse_wallet_debit(transaction=current, reason=reason)
            if current.status not in {"failed", "cancelled", "reversed"}:
                current.status = "failed"
            metadata = self._parse_metadata(current.metadata_payload)
            metadata["failure_reason"] = reason
            metadata["reversed"] = metadata.get("reversal_applied") is True
            current.metadata_payload = self._serialize_metadata(
                metadata
            )
            await self.transaction_repository.update_transaction(current, status=current.status, metadata_payload=current.metadata_payload)
            self.logger.warning("tv_purchase_failed", extra={"reference": current.reference, "reason": reason})

    async def _mark_provider_outcome_pending(self, *, transaction: Transaction) -> None:
        async with self._transaction_scope():
            current = await self.transaction_repository.get_by_reference_for_update(transaction.reference)
            if current is None:
                raise ValidationException("Purchase transaction was not found.")
            if current.status in {"succeeded", "completed", "settled"}:
                return
            metadata = self._parse_metadata(current.metadata_payload)
            metadata["provider_outcome_uncertain"] = True
            metadata["provider_error"] = "provider outcome could not be confirmed"
            current.status = "pending"
            current.metadata_payload = self._serialize_metadata(metadata)
            await self.transaction_repository.update_transaction(
                current,
                status=current.status,
                metadata_payload=current.metadata_payload,
            )

    async def _resolve_transaction(self, transaction: Transaction | None, reference: str | None) -> Transaction:
        if transaction is not None:
            return transaction
        if not reference or not isinstance(reference, str) or not reference.strip():
            raise ValidationException("TV purchase transaction reference is required.")
        resolved = await self.transaction_repository.get_by_reference(reference.strip())
        if resolved is None:
            raise ValidationException("TV purchase transaction was not found.")
        return resolved

    def _validate_purchase_request(
        self,
        *,
        user_id: UUID,
        provider: str,
        smart_card_number: str,
        amount: Decimal,
        transaction_pin: str,
        package_code: str | None = None,
        catalogue_quote: bool = False,
    ) -> None:
        if user_id is None:
            raise ValidationException("User ID is required.")
        if not catalogue_quote and (not provider or not isinstance(provider, str) or not provider.strip()):
            raise ValidationException("TV provider is required.")
        if not smart_card_number or not isinstance(smart_card_number, str) or not smart_card_number.strip():
            raise ValidationException("Smart card number is required.")
        if amount <= Decimal("0"):
            raise ValidationException("Amount must be greater than zero.")
        if not transaction_pin or not isinstance(transaction_pin, str) or not transaction_pin.strip():
            raise ValidationException("Transaction PIN is required.")
        if package_code is not None and not isinstance(package_code, str):
            raise ValidationException("Package code must be a string.")

    def _normalize_amount(self, amount: Decimal | float | int) -> Decimal:
        if isinstance(amount, Decimal):
            return amount
        return Decimal(str(amount))

    async def _build_response(self, transaction: Transaction, include_metadata: bool = False) -> dict[str, Any]:
        response: dict[str, Any] = {
            "reference": transaction.reference,
            "status": transaction.status,
            "amount": str(transaction.amount),
            "currency": transaction.currency,
            "provider_name": transaction.provider_name,
            "provider_reference": transaction.provider_reference,
            "provider_transaction_id": transaction.provider_transaction_id,
            "description": transaction.description,
            "created_at": transaction.created_at.isoformat(),
            "updated_at": transaction.updated_at.isoformat(),
        }
        if include_metadata:
            response["metadata_payload"] = self._parse_metadata(transaction.metadata_payload)
        return response

    def _extract_provider(self, transaction: Transaction) -> str:
        payload = self._parse_metadata(transaction.metadata_payload)
        return str(payload.get("provider") or "").strip()

    def _extract_provider_code(self, transaction: Transaction) -> str:
        payload = self._parse_metadata(transaction.metadata_payload)
        return str(payload.get("provider") or "").strip()

    def _extract_smart_card(self, transaction: Transaction) -> str:
        payload = self._parse_metadata(transaction.metadata_payload)
        return str(payload.get("smart_card_number") or "").strip()

    def _extract_package_code(self, transaction: Transaction) -> str | None:
        payload = self._parse_metadata(transaction.metadata_payload)
        return str(payload.get("package_code") or "").strip() or None

    def _extract_package(self, transaction: Transaction) -> str:
        payload = self._parse_metadata(transaction.metadata_payload)
        package = str(payload.get("service_type") or "").strip()
        if package:
            return package
        return str(payload.get("package_code") or "").strip()

    def _extract_service_type(self, transaction: Transaction) -> str | None:
        payload = self._parse_metadata(transaction.metadata_payload)
        return str(payload.get("service_type") or "").strip() or None

    def _parse_metadata(self, metadata_payload: str | None) -> dict[str, Any]:
        if not metadata_payload or not isinstance(metadata_payload, str):
            return {}
        try:
            return json.loads(metadata_payload)
        except Exception:
            return {}

    def _serialize_metadata(self, payload: dict[str, Any]) -> str:
        try:
            return json.dumps(payload)
        except Exception:
            return "{}"

    def _normalize_status(self, status: Any) -> str:
        return normalize_vtu_status(status)

    def _normalize_provider_manager_response(self, result: Any) -> dict[str, Any]:
        if not isinstance(result, dict):
            raise ValidationException("Provider response is invalid.")

        provider_name = result.get("provider")
        payload = result.get("data") if isinstance(result.get("data"), dict) else result

        transaction_container = None
        if isinstance(payload, dict):
            if isinstance(payload.get("transaction_data"), dict):
                transaction_container = payload.get("transaction_data")
            elif isinstance(payload.get("data"), dict) and isinstance(payload["data"].get("transaction_data"), dict):
                transaction_container = payload["data"]["transaction_data"]

        response_data = transaction_container or payload

        status_value = response_data.get("status") if isinstance(response_data, dict) else None
        if status_value is None and isinstance(payload, dict):
            status_value = payload.get("status")
        if status_value is None and isinstance(result.get("success"), bool):
            status_value = "succeeded" if result.get("success") is True else "failed"

        provider_reference = None
        provider_transaction_id = None
        message = None
        token = None
        receipt = None
        metadata: dict[str, Any] | Any = response_data

        if isinstance(response_data, dict):
            provider_reference = response_data.get("transaction_hash") or response_data.get("ref") or response_data.get("provider_reference")
            provider_transaction_id = response_data.get("transaction_id") or response_data.get("transaction_hash") or response_data.get("provider_transaction_id")
            message = response_data.get("message")
            token = response_data.get("token")
            receipt = response_data.get("receipt")

        if provider_reference is None and isinstance(payload, dict):
            provider_reference = payload.get("provider_reference") or payload.get("ref")
        if provider_transaction_id is None and isinstance(payload, dict):
            provider_transaction_id = payload.get("provider_transaction_id")
        if message is None and isinstance(payload, dict):
            message = payload.get("message")
        if token is None and isinstance(payload, dict):
            token = payload.get("token")
        if receipt is None and isinstance(payload, dict):
            receipt = payload.get("receipt")

        return {
            "status": self._normalize_status(status_value),
            "provider": provider_name or (response_data.get("provider") if isinstance(response_data, dict) else None),
            "provider_reference": provider_reference,
            "provider_transaction_id": provider_transaction_id,
            "message": message or result.get("message"),
            "token": token,
            "receipt": receipt,
            "metadata": metadata,
        }

    def _transaction_scope(self):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def scope():
            session = self.transaction_repository.session
            if session.in_transaction():
                yield
                return
            async with session.begin():
                yield

        return scope()


__all__ = ["TVPurchaseService"]
