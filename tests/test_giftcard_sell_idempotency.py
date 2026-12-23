from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.services.giftcard.trading import GiftCardTradingService
from app.utils.exceptions import ValidationException, WalletException


class WalletRepository:
    async def update_balance_fields(self, wallet, **fields):
        for field, value in fields.items():
            setattr(wallet, field, value)


class TransactionRepository:
    async def update_transaction(self, transaction, **fields):
        for field, value in fields.items():
            setattr(transaction, field, value)
        return transaction


def make_service() -> GiftCardTradingService:
    return GiftCardTradingService(
        wallet_service=SimpleNamespace(),
        provider_service=SimpleNamespace(),
        transaction_repository=TransactionRepository(),
        user_repository=SimpleNamespace(),
        wallet_repository=WalletRepository(),
    )


def make_transaction() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(),
        reference="sell-idempotency-test",
        transaction_type="giftcard_sell",
        amount=Decimal("100.00"),
        currency="USD",
        payout_amount=Decimal("125000.00"),
        payout_currency="NGN",
        credited_amount=None,
        credited_currency=None,
        credit_applied=False,
        wallet_id=uuid4(),
        metadata_payload="{}",
    )


def make_wallet(currency: str = "NGN") -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(),
        currency=currency,
        available_balance=Decimal("1000000.00"),
        ledger_balance=Decimal("1000000.00"),
    )


@pytest.mark.asyncio
async def test_repeated_completed_sell_credits_only_once() -> None:
    service = make_service()
    transaction = make_transaction()
    wallet = make_wallet()

    async def get_wallet(_transaction, *, for_update=False):
        assert for_update is True
        return wallet

    service._get_wallet_for_transaction = get_wallet

    await service._handle_successful_trade(transaction)
    await service._handle_successful_trade(transaction)

    assert wallet.available_balance == Decimal("1125000.00")
    assert wallet.ledger_balance == Decimal("1125000.00")
    assert transaction.credit_applied is True
    assert transaction.credited_amount == Decimal("125000.00")
    assert transaction.credited_currency == "NGN"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending", "failed", "cancelled"])
async def test_non_successful_sell_does_not_credit(status: str) -> None:
    service = make_service()
    transaction = make_transaction()
    transaction.status = status
    wallet = make_wallet()

    assert wallet.available_balance == Decimal("1000000.00")
    assert transaction.credit_applied is False


@pytest.mark.asyncio
async def test_currency_mismatch_does_not_credit() -> None:
    service = make_service()
    transaction = make_transaction()
    wallet = make_wallet(currency="USD")

    async def get_wallet(_transaction, *, for_update=False):
        return wallet

    service._get_wallet_for_transaction = get_wallet

    with pytest.raises(WalletException):
        await service._handle_successful_trade(transaction)

    assert wallet.available_balance == Decimal("1000000.00")
    assert transaction.credit_applied is False


@pytest.mark.asyncio
@pytest.mark.parametrize(("provider_status", "expected_status"), [
    ("pending", "pending"),
    ("failed", "failed"),
    ("cancelled", "failed"),
    ("unknown-provider-status", None),
])
async def test_verified_unsuccessful_provider_status_does_not_credit(
    provider_status: str,
    expected_status: str | None,
) -> None:
    transaction = make_transaction()
    transaction.status = "pending"
    transaction.provider_name = "Sogo"
    transaction.provider_reference = "SOGO-REF"
    transaction.provider_transaction_id = None
    transaction.external_reference = None
    transaction.card_amount = Decimal("100.00")
    transaction.card_currency = "USD"
    transaction.category = "giftcard"
    transaction.created_at = None
    transaction.updated_at = None
    transaction.description = "Gift card sale"

    class Session:
        def in_transaction(self):
            return True

    class LockedTransactionRepository(TransactionRepository):
        session = Session()

        async def get_by_reference(self, reference):
            assert reference == transaction.reference
            return transaction

        async def get_by_reference_for_update(self, reference):
            assert reference == transaction.reference
            return transaction

    service = make_service()
    service.transaction_repository = LockedTransactionRepository()
    wallet = make_wallet()

    async def unexpected_wallet_lookup(*args, **kwargs):
        raise AssertionError("an unsuccessful provider status must not credit the wallet")

    service._get_wallet_for_transaction = unexpected_wallet_lookup

    if expected_status is None:
        with pytest.raises(ValidationException, match="status is not recognized"):
            await service.process_verified_provider_status(
                reference=transaction.reference,
                provider_response={
                    "status": provider_status,
                    "provider": "Sogo",
                    "provider_reference": "SOGO-REF",
                    "payout_amount": "125000",
                    "payout_currency": "NGN",
                },
                provider_name="sogo",
            )
        assert transaction.status == "pending"
    else:
        result = await service.process_verified_provider_status(
            reference=transaction.reference,
            provider_response={
                "status": provider_status,
                "provider": "Sogo",
                "provider_reference": "SOGO-REF",
                "payout_amount": "125000",
                "payout_currency": "NGN",
            },
            provider_name="sogo",
        )
        assert result["status"] == expected_status
    assert transaction.credit_applied is False
    assert wallet.available_balance == Decimal("1000000.00")


@pytest.mark.asyncio
async def test_verified_completed_provider_status_credits_once() -> None:
    transaction = make_transaction()
    transaction.status = "pending"
    transaction.provider_name = "Sogo"
    transaction.provider_reference = "SOGO-REF"
    transaction.provider_transaction_id = None
    transaction.external_reference = None
    transaction.card_amount = Decimal("100.00")
    transaction.card_currency = "USD"
    transaction.category = "giftcard"
    transaction.created_at = None
    transaction.updated_at = None
    transaction.description = "Gift card sale"
    wallet = make_wallet()

    class Session:
        def in_transaction(self):
            return True

    class LockedTransactionRepository(TransactionRepository):
        session = Session()

        async def get_by_reference(self, reference):
            assert reference == transaction.reference
            return transaction

        async def get_by_reference_for_update(self, reference):
            assert reference == transaction.reference
            return transaction

    service = make_service()
    service.transaction_repository = LockedTransactionRepository()

    async def get_wallet(_transaction, *, for_update=False):
        assert for_update is True
        return wallet

    service._get_wallet_for_transaction = get_wallet
    verified_response = {
        "status": "completed",
        "provider": "Sogo",
        "provider_reference": "SOGO-REF",
        "payout_amount": "125000",
        "payout_currency": "NGN",
    }

    await service.process_verified_provider_status(
        reference=transaction.reference,
        provider_response=verified_response,
        provider_name="sogo",
    )
    await service.process_verified_provider_status(
        reference=transaction.reference,
        provider_response=verified_response,
        provider_name="sogo",
    )

    assert wallet.available_balance == Decimal("1125000.00")
    assert wallet.ledger_balance == Decimal("1125000.00")
    assert transaction.credit_applied is True
    assert transaction.credited_amount == Decimal("125000")
