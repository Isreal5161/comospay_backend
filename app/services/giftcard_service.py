from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any, Awaitable, Callable
from uuid import UUID

from app.models.provider import Provider
from app.models.transaction import Transaction
from app.schemas.giftcard_schema import GiftCardSellSubmission
from app.services.giftcard.pricing import GiftCardPricingService
from app.services.giftcard.reconciliation import GiftCardReconciliationService
from app.services.giftcard.settlement import GiftCardSettlementService
from app.services.giftcard.trading import GiftCardTradingService
from app.services.giftcard.valuation import GiftCardValuationService
from app.utils.exceptions import ValidationException
from app.utils.provider_identifiers import normalize_provider_identifier


class GiftCardService:
    """Thin public facade for gift card-domain orchestration."""

    def __init__(
        self,
        *,
        trading_service: GiftCardTradingService,
        valuation_service: GiftCardValuationService,
        pricing_service: GiftCardPricingService,
        settlement_service: GiftCardSettlementService,
        reconciliation_service: GiftCardReconciliationService,
        provider_integration_builder: Callable[[Provider], Any] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.trading_service = trading_service
        self.valuation_service = valuation_service
        self.pricing_service = pricing_service
        self.settlement_service = settlement_service
        self.reconciliation_service = reconciliation_service
        self.provider_integration_builder = provider_integration_builder
        self.logger = logger or logging.getLogger(__name__)

    def build_provider_operation(
        self,
        *,
        operation: str,
        payload: dict[str, Any],
        provider_name: str | None = None,
    ) -> Callable[[Provider], Awaitable[Any]]:
        """Build a provider callback for the shared Gift Card execution flow."""

        async def provider_operation(provider: Provider) -> Any:
            integration = self._build_provider_integration(provider=provider, provider_name=provider_name)
            if integration is None:
                raise ValidationException("No provider integration is available for the selected provider.")

            if operation in {"buy", "sell", "submit"}:
                return await integration.submit_card(card_data=payload)
            if operation in {"status", "get_status", "reconcile"}:
                return await integration.get_transaction_status(
                    provider_reference=payload.get("provider_reference")
                )
            if operation == "verify":
                return await integration.verify_card(card_data=payload)
            if operation in {"valuation", "exchange_rate"}:
                return await integration.get_exchange_rate(
                    card_type=str(payload.get("card_type") or ""),
                    country=payload.get("country"),
                    currency=payload.get("currency"),
                    amount=payload.get("amount"),
                )
            if operation == "supported_cards":
                return await integration.get_supported_cards()
            if operation == "health_check":
                return await integration.health_check()
            raise ValidationException("Unsupported Gift Card provider operation.")

        return provider_operation

    def _build_provider_integration(
        self,
        *,
        provider: Provider,
        provider_name: str | None = None,
    ) -> Any | None:
        """Resolve the selected provider's integration without performing I/O."""
        if self.provider_integration_builder is None:
            return None
        resolved_name = (provider_name or provider.code or provider.name or "").strip().lower()
        if not resolved_name:
            return None
        if provider_name and normalize_provider_identifier(provider.code or provider.name) != normalize_provider_identifier(provider_name):
            raise ValidationException("Selected provider does not match the requested provider.")
        return self.provider_integration_builder(provider)

    async def buy_giftcard(
        self,
        *,
        user_id: UUID,
        brand: str,
        card_type: str,
        amount: Decimal | float | int,
        transaction_pin: str,
        country: str | None = None,
        currency: str = "NGN",
        wallet_id: UUID | None = None,
        description: str | None = None,
        provider_name: str | None = None,
        provider_operation: Callable[[Provider], Awaitable[Any]] | None = None,
        metadata_payload: str | None = None,
        reference: str | None = None,
    ) -> dict[str, Any]:
        """Delegate gift card purchase initiation to the trading service."""
        self._log_entry("buy_giftcard", user_id=user_id, brand=brand, card_type=card_type)
        operation = provider_operation or self.build_provider_operation(
            operation="buy",
            payload={
                "reference": reference,
                "brand": brand,
                "card_type": card_type,
                "amount": str(amount),
                "currency": currency,
                "country": country,
                "user_id": str(user_id),
                "wallet_id": str(wallet_id) if wallet_id else None,
                "description": description,
                "metadata_payload": metadata_payload,
            },
            provider_name=provider_name,
        )
        result = await self.trading_service.buy_giftcard(
            user_id=user_id,
            brand=brand,
            card_type=card_type,
            amount=amount,
            transaction_pin=transaction_pin,
            country=country,
            currency=currency,
            wallet_id=wallet_id,
            description=description,
            provider_name=provider_name,
            provider_operation=operation,
            metadata_payload=metadata_payload,
            reference=reference,
        )
        self._log_completion("buy_giftcard", reference=result.get("reference"))
        return result

    async def sell_giftcard(
        self,
        *,
        user_id: UUID,
        brand: str,
        card_type: str,
        amount: Decimal | float | int,
        transaction_pin: str,
        country: str | None = None,
        currency: str = "NGN",
        wallet_id: UUID | None = None,
        description: str | None = None,
        provider_name: str | None = None,
        provider_operation: Callable[[Provider], Awaitable[Any]] | None = None,
        metadata_payload: str | None = None,
        reference: str | None = None,
        submission: GiftCardSellSubmission | None = None,
    ) -> dict[str, Any]:
        """Delegate gift card sell initiation to the trading service."""
        self._log_entry("sell_giftcard", user_id=user_id, brand=brand, card_type=card_type)
        result = await self.trading_service.sell_giftcard(
            user_id=user_id,
            brand=brand,
            card_type=card_type,
            amount=amount,
            transaction_pin=transaction_pin,
            country=country,
            currency=currency,
            wallet_id=wallet_id,
            description=description,
            provider_name=provider_name,
            provider_operation=provider_operation,
            metadata_payload=metadata_payload,
            reference=reference,
            submission=submission,
        )
        self._log_completion("sell_giftcard", reference=result.get("reference"))
        return result

    async def process_giftcard_trade(
        self,
        *,
        transaction: Transaction | None = None,
        reference: str | None = None,
        provider_operation: Callable[[Provider], Awaitable[Any]] | None = None,
        provider_name: str | None = None,
        metadata_payload: str | None = None,
    ) -> dict[str, Any]:
        """Delegate gift card trade execution to the trading service."""
        self._log_entry("process_giftcard_trade", reference=reference)
        result = await self.trading_service.process_giftcard_trade(
            transaction=transaction,
            reference=reference,
            provider_operation=provider_operation,
            provider_name=provider_name,
            metadata_payload=metadata_payload,
        )
        self._log_completion("process_giftcard_trade", reference=result.get("reference") or reference)
        return result

    async def retry_giftcard_trade(
        self,
        *,
        transaction: Transaction | None = None,
        reference: str | None = None,
        provider_operation: Callable[[Provider], Awaitable[Any]] | None = None,
        provider_name: str | None = None,
        metadata_payload: str | None = None,
    ) -> dict[str, Any]:
        """Delegate gift card trade retry to the trading service."""
        self._log_entry("retry_giftcard_trade", reference=reference)
        result = await self.trading_service.retry_giftcard_trade(
            transaction=transaction,
            reference=reference,
            provider_operation=provider_operation,
            provider_name=provider_name,
            metadata_payload=metadata_payload,
        )
        self._log_completion("retry_giftcard_trade", reference=result.get("reference") or reference)
        return result

    async def get_trade_status(self, *, reference: str) -> dict[str, Any]:
        """Delegate gift card trade status lookup to the trading service."""
        self._log_entry("get_trade_status", reference=reference)
        result = await self.trading_service.get_trade_status(reference=reference)
        self._log_completion("get_trade_status", reference=reference)
        return result

    async def get_trade_details(self, *, reference: str) -> dict[str, Any]:
        """Delegate gift card trade detail lookup to the trading service."""
        self._log_entry("get_trade_details", reference=reference)
        result = await self.trading_service.get_trade_details(reference=reference)
        self._log_completion("get_trade_details", reference=reference)
        return result

    async def calculate_valuation(
        self,
        *,
        amount: Decimal | float | int,
        brand: str,
        card_type: str,
        country: str | None = None,
        currency: str = "NGN",
        provider_name: str | None = None,
        promotion_code: str | None = None,
        provider_operation: Callable[[Provider], Awaitable[Any]] | None = None,
    ) -> dict[str, Any]:
        """Delegate gift card valuation to the valuation service."""
        self._log_entry("calculate_valuation", brand=brand, card_type=card_type)
        result = await self.valuation_service.calculate_valuation(
            amount=amount,
            brand=brand,
            card_type=card_type,
            country=country,
            currency=currency,
            provider_name=provider_name,
            promotion_code=promotion_code,
            provider_operation=provider_operation,
        )
        self._log_completion("calculate_valuation")
        return result

    async def calculate_pricing(
        self,
        *,
        amount: Decimal | float | int,
        brand: str,
        card_type: str,
        country: str | None = None,
        denomination: str | None = None,
        card_format: str | None = None,
        currency: str = "NGN",
        provider_name: str | None = None,
        promotion_code: str | None = None,
        provider_operation: Callable[[Provider], Awaitable[Any]] | None = None,
    ) -> dict[str, Any]:
        """Delegate gift card pricing to the pricing service."""
        self._log_entry("calculate_pricing", brand=brand, card_type=card_type)
        result = await self.pricing_service.calculate_pricing(
            amount=amount,
            brand=brand,
            card_type=card_type,
            country=country,
            denomination=denomination,
            card_format=card_format,
            currency=currency,
            provider_name=provider_name,
            promotion_code=promotion_code,
            provider_operation=provider_operation,
        )
        self._log_completion("calculate_pricing")
        return result

    async def settle_giftcard_transaction(
        self,
        *,
        transaction: Transaction | None = None,
        reference: str | None = None,
        provider_operation: Callable[[Provider], Awaitable[Any]] | None = None,
        provider_name: str | None = None,
        partial_amount: Decimal | float | int | None = None,
        settlement_reference: str | None = None,
    ) -> dict[str, Any]:
        """Delegate gift card settlement to the settlement service."""
        self._log_entry("settle_giftcard_transaction", reference=reference)
        result = await self.settlement_service.settle_giftcard_transaction(
            transaction=transaction,
            reference=reference,
            provider_operation=provider_operation,
            provider_name=provider_name,
            partial_amount=partial_amount,
            settlement_reference=settlement_reference,
        )
        self._log_completion("settle_giftcard_transaction", reference=result.get("reference") or reference)
        return result

    async def retry_giftcard_settlement(
        self,
        *,
        transaction: Transaction | None = None,
        reference: str | None = None,
        provider_operation: Callable[[Provider], Awaitable[Any]] | None = None,
        provider_name: str | None = None,
        partial_amount: Decimal | float | int | None = None,
        settlement_reference: str | None = None,
    ) -> dict[str, Any]:
        """Delegate gift card settlement retry to the settlement service."""
        self._log_entry("retry_giftcard_settlement", reference=reference)
        result = await self.settlement_service.retry_giftcard_settlement(
            transaction=transaction,
            reference=reference,
            provider_operation=provider_operation,
            provider_name=provider_name,
            partial_amount=partial_amount,
            settlement_reference=settlement_reference,
        )
        self._log_completion("retry_giftcard_settlement", reference=result.get("reference") or reference)
        return result

    async def get_settlement_status(self, *, reference: str) -> dict[str, Any]:
        """Delegate settlement status lookup to the settlement service."""
        self._log_entry("get_settlement_status", reference=reference)
        result = await self.settlement_service.get_settlement_status(reference=reference)
        self._log_completion("get_settlement_status", reference=reference)
        return result

    async def reconcile_transaction(
        self,
        *,
        reference: str,
        provider_operation: Callable[[Provider], Awaitable[Any]] | None = None,
        provider_name: str | None = None,
    ) -> dict[str, Any]:
        """Delegate gift card transaction reconciliation to the reconciliation service."""
        self._log_entry("reconcile_transaction", reference=reference)
        result = await self.reconciliation_service.reconcile_transaction(
            reference=reference,
            provider_operation=provider_operation,
            provider_name=provider_name,
        )
        self._log_completion("reconcile_transaction", reference=reference)
        return result

    async def process_webhook(
        self,
        *,
        provider_name: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Process a gift-card event, verifying Sogo state with its transaction lookup."""
        if not isinstance(payload, dict) or not payload:
            raise ValidationException("Gift card webhook payload is required.")

        normalized_provider = str(provider_name or "").strip().lower()
        if not normalized_provider:
            raise ValidationException("Gift card webhook provider is required.")

        data = payload.get("data")
        data_payload = data if isinstance(data, dict) else {}
        if normalized_provider == "sogo":
            return await self._process_sogo_webhook(data_payload=data_payload, payload=payload)

        reference = str(
            payload.get("reference")
            or payload.get("transaction_reference")
            or payload.get("internal_reference")
            or data_payload.get("reference")
            or data_payload.get("transaction_reference")
            or ""
        ).strip()
        provider_reference = str(
            payload.get("provider_reference")
            or payload.get("provider_ref")
            or payload.get("transaction_id")
            or payload.get("transaction_ref")
            or data_payload.get("provider_reference")
            or data_payload.get("provider_ref")
            or data_payload.get("transaction_id")
            or ""
        ).strip()
        if not reference:
            reconciliation_service = getattr(self, "reconciliation_service", None)
            repository = getattr(reconciliation_service, "transaction_repository", None)
            if repository is not None and provider_reference:
                transaction = await repository.get_by_provider_reference(
                    provider_name=normalized_provider,
                    provider_reference=provider_reference,
                )
                if transaction is not None:
                    reference = transaction.reference
        if not reference:
            raise ValidationException("Gift card webhook transaction reference is required.")

        raw_status = (
            payload.get("status")
            or payload.get("event_type")
            or payload.get("event")
            or data_payload.get("status")
            or data_payload.get("event")
        )
        normalized_status = str(raw_status or "").strip().lower()
        if normalized_status.startswith("transaction_"):
            normalized_status = normalized_status.split("_", 1)[1]
        elif normalized_status.startswith("transaction."):
            normalized_status = normalized_status.split(".", 1)[1]

        status_map = {
            "success": "succeeded",
            "succeeded": "succeeded",
            "completed": "succeeded",
            "settled": "succeeded",
            "paid": "succeeded",
            "failure": "failed",
            "failed": "failed",
            "cancelled": "cancelled",
            "declined": "failed",
            "pending": "pending",
            "processing": "pending",
            "queued": "pending",
            "timeout": "timeout",
            "timed_out": "timeout",
            "duplicate": "duplicate",
        }
        event_status = status_map.get(normalized_status)
        if event_status is None:
            raise ValidationException("Gift card webhook status is not recognized.")

        payout_amount = payload.get("payout_amount")
        if payout_amount is None:
            payout_amount = data_payload.get("payout_amount")
        payout_currency = payload.get("payout_currency")
        if payout_currency is None:
            payout_currency = data_payload.get("payout_currency")

        async def provider_response(_provider: Provider) -> dict[str, Any]:
            response: dict[str, Any] = {
                "status": event_status,
                "provider": normalized_provider,
                "provider_reference": provider_reference or reference,
                "provider_transaction_id": provider_reference or None,
            }
            if isinstance(payout_amount, dict):
                raw_payout = payout_amount.get("raw")
                response["payout_amount"] = raw_payout
                if not payout_currency:
                    payout_currency_value = payout_amount.get("currency")
                    if payout_currency_value is not None:
                        response["payout_currency"] = str(payout_currency_value)
            elif payout_amount is not None:
                response["payout_amount"] = payout_amount
            if payout_currency is not None:
                response["payout_currency"] = str(payout_currency)
            return response

        if normalized_provider == "sogo":
            return await self.trading_service.process_giftcard_trade(
                reference=reference,
                provider_operation=provider_response,
                provider_name=normalized_provider,
            )
        return await self.reconciliation_service.reconcile_transaction(
            reference=reference,
            provider_operation=provider_response,
            provider_name=normalized_provider,
        )

    async def _process_sogo_webhook(
        self,
        *,
        data_payload: dict[str, Any],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        repository = getattr(self.reconciliation_service, "transaction_repository", None)
        if repository is None:
            raise ValidationException("Gift card transaction repository is required for Sogo webhook processing.")

        internal_reference = str(payload.get("internal_reference") or "").strip()
        provider_reference = str(
            payload.get("provider_reference")
            or payload.get("provider_ref")
            or data_payload.get("provider_reference")
            or data_payload.get("provider_ref")
            or data_payload.get("reference")
            or payload.get("reference")
            or ""
        ).strip()

        transaction = None
        if internal_reference:
            transaction = await repository.get_by_reference(internal_reference)
            if transaction is not None and not provider_reference:
                provider_reference = str(transaction.provider_reference or "").strip()
        elif provider_reference:
            transaction = await repository.get_by_provider_reference(
                provider_name=None,
                provider_reference=provider_reference,
            )

        if transaction is None or not provider_reference:
            raise ValidationException("Sogo webhook transaction reference was not found.")
        if normalize_provider_identifier(str(transaction.provider_name or "")) != "sogo":
            raise ValidationException("Sogo webhook reference does not belong to Sogo.")
        if transaction.transaction_type != "giftcard_sell":
            raise ValidationException("Sogo webhook reference is not a gift-card sale.")
        if transaction.provider_reference and transaction.provider_reference != provider_reference:
            raise ValidationException("Sogo webhook provider reference does not match the transaction.")

        provider_operation = self.build_provider_operation(
            operation="status",
            payload={"provider_reference": provider_reference},
            provider_name="sogo",
        )
        provider_response = await self.trading_service.lookup_provider_transaction_status(
            provider_reference=provider_reference,
            provider_identifier="sogo",
            provider_operation=provider_operation,
        )
        return await self.trading_service.process_verified_provider_status(
            reference=transaction.reference,
            provider_response=provider_response,
            provider_name="sogo",
        )

    async def reconcile_pending_transactions(
        self,
        *,
        provider_operation: Callable[[Provider], Awaitable[Any]] | None = None,
        provider_name: str | None = None,
        page_size: int | None = None,
    ) -> list[dict[str, Any]]:
        """Delegate pending gift card reconciliation to the reconciliation service."""
        self._log_entry("reconcile_pending_transactions")
        result = await self.reconciliation_service.reconcile_pending_transactions(
            provider_operation=provider_operation,
            provider_name=provider_name,
            page_size=page_size,
        )
        self._log_completion("reconcile_pending_transactions")
        return result

    async def reconcile_failed_transactions(
        self,
        *,
        provider_operation: Callable[[Provider], Awaitable[Any]] | None = None,
        provider_name: str | None = None,
        page_size: int | None = None,
    ) -> list[dict[str, Any]]:
        """Delegate failed gift card reconciliation to the reconciliation service."""
        self._log_entry("reconcile_failed_transactions")
        result = await self.reconciliation_service.reconcile_failed_transactions(
            provider_operation=provider_operation,
            provider_name=provider_name,
            page_size=page_size,
        )
        self._log_completion("reconcile_failed_transactions")
        return result

    async def retry_reconciliation(
        self,
        *,
        reference: str,
        provider_operation: Callable[[Provider], Awaitable[Any]] | None = None,
        provider_name: str | None = None,
    ) -> dict[str, Any]:
        """Delegate reconciliation retry to the reconciliation service."""
        self._log_entry("retry_reconciliation", reference=reference)
        result = await self.reconciliation_service.retry_transaction(
            reference=reference,
            provider_operation=provider_operation,
            provider_name=provider_name,
        )
        self._log_completion("retry_reconciliation", reference=reference)
        return result

    async def detect_discrepancies(
        self,
        *,
        transaction: Transaction,
        provider_operation: Callable[[Provider], Awaitable[Any]] | None = None,
        provider_name: str | None = None,
    ) -> dict[str, Any] | None:
        """Delegate discrepancy detection to the reconciliation service."""
        self._log_entry("detect_discrepancies", reference=transaction.reference)
        result = await self.reconciliation_service.detect_discrepancies(
            transaction=transaction,
            provider_operation=provider_operation,
            provider_name=provider_name,
        )
        self._log_completion("detect_discrepancies", reference=transaction.reference)
        return result

    async def generate_reconciliation_report(self, *, page_size: int | None = None) -> dict[str, Any]:
        """Delegate reconciliation report generation to the reconciliation service."""
        self._log_entry("generate_reconciliation_report")
        result = await self.reconciliation_service.generate_reconciliation_report(page_size=page_size)
        self._log_completion("generate_reconciliation_report")
        return result

    async def get_transaction_user_id_by_reference(self, reference: str) -> UUID | None:
        """Get the user_id for a transaction by reference. Used for authorization checks."""
        transaction = await self.transaction_repository.get_by_reference(reference)
        if transaction is None:
            return None
        return transaction.user_id

    def _log_entry(self, operation: str, **context: Any) -> None:
        self.logger.info("giftcard_service_entry", extra={"operation": operation, **context})

    def _log_completion(self, operation: str, **context: Any) -> None:
        self.logger.info("giftcard_service_completion", extra={"operation": operation, **context})


__all__ = ["GiftCardService"]
