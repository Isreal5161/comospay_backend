from __future__ import annotations

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.controllers.webhook_controller import WebhookController
from app.services.giftcard_service import GiftCardService
from app.services.webhook.giftcard import GiftCardWebhookService
from app.services.webhook_service import WebhookService
from app.utils.exceptions import ValidationException


class ProviderRepositoryFake:
    def __init__(self, providers):
        self.providers = providers

    async def get_active_providers(self, **kwargs):
        assert kwargs == {"category": "Gift Cards"}
        return [provider for provider in self.providers if provider.is_active]


class GiftCardServiceFake:
    def __init__(self):
        self.calls = []
        self.provider_operations = []

    def build_provider_operation(self, **kwargs):
        operation = {"operation": kwargs.get("operation"), "payload": kwargs.get("payload"), "provider_name": kwargs.get("provider_name")}
        self.provider_operations.append(operation)
        return object()

    async def process_webhook(self, **kwargs):
        self.calls.append(kwargs)
        return {"status": "succeeded", **kwargs}

    async def reconcile_transaction(self, **kwargs):
        self.calls.append(kwargs)
        return {"status": "succeeded", **kwargs}


class IdempotencyFake:
    def __init__(self, accepted=True):
        self.accepted = accepted
        self.calls = []
        self.releases = []
        self.clears = []

    async def check_idempotency(self, **kwargs):
        self.calls.append(kwargs)
        return self.accepted

    async def release_lock(self, **kwargs):
        self.releases.append(kwargs)

    async def clear_lock(self, **kwargs):
        self.clears.append(kwargs)


def provider(*, code="sogo", is_active=True, status="active"):
    return SimpleNamespace(
        id=uuid4(),
        code=code,
        name=f"{code} gift cards",
        category="Gift Cards",
        is_active=is_active,
        status=status,
    )


@pytest.mark.asyncio
async def test_generic_giftcard_webhook_resolves_active_provider_and_delegates():
    giftcard = GiftCardServiceFake()
    service = GiftCardWebhookService(
        giftcard_service=giftcard,
        provider_repository=ProviderRepositoryFake([provider(code="prestmit")]),
    )

    result = await service.process_webhook(
        provider_name="PRESTMIT",
        payload={"transaction_reference": "giftcard-buy-1", "status": "completed"},
    )

    assert result["status"] == "succeeded"
    assert giftcard.calls == [{"reference": "giftcard-buy-1", "provider_name": "prestmit"}]


@pytest.mark.asyncio
async def test_generic_giftcard_webhook_rejects_unknown_or_inactive_provider():
    service = GiftCardWebhookService(
        giftcard_service=GiftCardServiceFake(),
        provider_repository=ProviderRepositoryFake([provider(code="disabled", is_active=False)]),
    )

    with pytest.raises(ValidationException, match="unknown or inactive"):
        await service.process_webhook(provider_name="sogo", payload={"reference": "ref-1"})


@pytest.mark.asyncio
async def test_generic_giftcard_webhook_forwards_provider_reference_unchanged():
    giftcard = GiftCardServiceFake()
    service = GiftCardWebhookService(
        giftcard_service=giftcard,
        provider_repository=ProviderRepositoryFake([provider(code="cardtonic")]),
    )

    class LookupRepository:
        async def get_by_provider_reference(self, *, provider_name, provider_reference):
            assert provider_name == "cardtonic"
            assert provider_reference == "SOGO-REF-42"
            return SimpleNamespace(reference="giftcard-buy-provider-ref")

    service.giftcard_service.reconciliation_service = SimpleNamespace(transaction_repository=LookupRepository())

    await service.process_webhook(
        provider_name="cardtonic",
        payload={"provider_reference": "SOGO-REF-42", "status": "completed"},
    )

    assert giftcard.calls == [{
        "reference": "giftcard-buy-provider-ref",
        "provider_name": "cardtonic",
    }]


@pytest.mark.asyncio
async def test_sogo_webhook_service_delegates_to_authoritative_processing():
    giftcard = GiftCardServiceFake()
    service = GiftCardWebhookService(
        giftcard_service=giftcard,
        provider_repository=ProviderRepositoryFake([provider(code="sogo")]),
    )

    await service.process_webhook(
        provider_name="sogo",
        payload={"id": "evt-sogo-1", "data": {"reference": "SOGO-REF-1"}},
    )

    assert giftcard.calls == [{
        "provider_name": "sogo",
        "payload": {"id": "evt-sogo-1", "data": {"reference": "SOGO-REF-1"}},
    }]


@pytest.mark.asyncio
async def test_generic_giftcard_webhook_rejects_missing_reference_before_reconciliation():
    giftcard = GiftCardServiceFake()
    service = GiftCardWebhookService(
        giftcard_service=giftcard,
        provider_repository=ProviderRepositoryFake([provider(code="cardtonic")]),
    )

    with pytest.raises(ValidationException, match="transaction reference is required"):
        await service.process_webhook(provider_name="cardtonic", payload={"status": "completed"})

    assert not giftcard.calls


@pytest.mark.asyncio
async def test_webhook_service_deduplicates_giftcard_events():
    giftcard = SimpleNamespace(
        process_webhook=lambda **kwargs: None,
    )
    idempotency = IdempotencyFake(accepted=False)
    service = WebhookService(giftcard_service=giftcard, idempotency_service=idempotency)

    result = await service.process_giftcard_webhook(
        provider_name="sogo",
        event_id="evt-1",
        payload={"reference": "ref-1"},
    )

    assert result == {"status": "duplicate", "provider_name": "sogo"}
    assert idempotency.calls == [{"event_id": "evt-1", "provider_name": "sogo"}]


@pytest.mark.asyncio
async def test_webhook_service_releases_idempotency_after_success():
    idempotency = IdempotencyFake(accepted=True)
    calls = []

    class GiftCardWebhookFake:
        async def process_webhook(self, **kwargs):
            calls.append(kwargs)
            return {"status": "succeeded"}

    service = WebhookService(
        giftcard_service=GiftCardWebhookFake(),
        idempotency_service=idempotency,
    )

    result = await service.process_giftcard_webhook(
        provider_name="sogo",
        event_id="evt-2",
        payload={"reference": "ref-2"},
    )

    assert result["status"] == "succeeded"
    assert calls == [{"provider_name": "sogo", "payload": {"reference": "ref-2"}}]
    assert idempotency.releases == [{"event_id": "evt-2", "provider_name": "sogo"}]


@pytest.mark.asyncio
async def test_webhook_service_clears_idempotency_after_processing_failure():
    idempotency = IdempotencyFake(accepted=True)

    class FailingGiftCardWebhookFake:
        async def process_webhook(self, **kwargs):
            raise ValidationException("invalid gift-card event")

    service = WebhookService(
        giftcard_service=FailingGiftCardWebhookFake(),
        idempotency_service=idempotency,
    )

    with pytest.raises(ValidationException, match="invalid gift-card event"):
        await service.process_giftcard_webhook(
            provider_name="sogo",
            event_id="evt-failed",
            payload={"reference": "ref-failed"},
        )

    assert idempotency.clears == [{"event_id": "evt-failed", "provider_name": "sogo"}]
    assert idempotency.releases == []


class RequestFake:
    def __init__(self, payload, headers):
        self.payload = payload
        self.headers = headers

    async def body(self):
        return json.dumps(self.payload).encode()


class ControllerServiceFake:
    def __init__(self, verified):
        self.verified = verified
        self.processed = False
        self.security_service = None

    async def verify_signature(self, **kwargs):
        return self.verified

    async def process_giftcard_webhook(self, **kwargs):
        self.processed = True
        return {"status": "succeeded"}


@pytest.mark.asyncio
async def test_sogo_giftcard_controller_is_disabled_until_signature_contract_is_verified():
    service = ControllerServiceFake(verified=True)
    controller = WebhookController(service)
    with pytest.raises(HTTPException) as exc_info:
        await controller.handle_sogo_giftcard_webhook(RequestFake({}, {}))

    assert exc_info.value.status_code == 503
    assert "signature contract is verified" in exc_info.value.detail
    assert not service.processed


@pytest.mark.asyncio
async def test_sogo_webhook_uses_authoritative_status_and_payout_not_event_fields():
    transaction = SimpleNamespace(
        reference="internal-ref-1",
        provider_name="Sogo",
        provider_reference="SOGO-REF-1",
        transaction_type="giftcard_sell",
    )

    class TransactionRepositoryFake:
        async def get_by_provider_reference(self, *, provider_name, provider_reference):
            assert provider_name is None
            assert provider_reference == "SOGO-REF-1"
            return transaction

    class SogoIntegrationFake:
        async def get_transaction_status(self, *, provider_reference):
            assert provider_reference == "SOGO-REF-1"
            return {
                "status": "completed",
                "provider_reference": "SOGO-REF-1",
                "payout_amount": 125000,
                "payout_currency": "NGN",
            }

    class TradingServiceFake:
        async def lookup_provider_transaction_status(
            self,
            *,
            provider_reference,
            provider_identifier,
            provider_operation,
        ):
            assert provider_identifier == "sogo"
            return await provider_operation(SimpleNamespace(code="sogo", name="Sogo"))

        async def process_verified_provider_status(self, **kwargs):
            return kwargs

    service = GiftCardService(
        trading_service=TradingServiceFake(),
        valuation_service=SimpleNamespace(),
        pricing_service=SimpleNamespace(),
        settlement_service=SimpleNamespace(),
        reconciliation_service=SimpleNamespace(
            transaction_repository=TransactionRepositoryFake(),
        ),
        provider_integration_builder=lambda _provider: SogoIntegrationFake(),
    )

    result = await service.process_webhook(
        provider_name="sogo",
        payload={
            "event": "transaction.completed",
            "status": "failed",
            "payout_amount": 1,
            "data": {"reference": "SOGO-REF-1", "status": "failed", "payout_amount": 1},
        },
    )

    assert result["reference"] == "internal-ref-1"
    assert result["provider_name"] == "sogo"
    assert result["provider_response"]["status"] == "completed"
    assert result["provider_response"]["payout_amount"] == 125000


@pytest.mark.asyncio
async def test_sogo_webhook_lookup_failure_does_not_apply_event_state():
    transaction = SimpleNamespace(
        reference="internal-ref-2",
        provider_name="Sogo",
        provider_reference="SOGO-REF-2",
        transaction_type="giftcard_sell",
        status="pending",
        credit_applied=False,
    )

    class TransactionRepositoryFake:
        async def get_by_provider_reference(self, *, provider_name, provider_reference):
            return transaction

    class SogoIntegrationFake:
        async def get_transaction_status(self, *, provider_reference):
            raise TimeoutError("provider timeout")

    class TradingServiceFake:
        async def lookup_provider_transaction_status(self, *, provider_reference, provider_identifier, provider_operation):
            return await provider_operation(SimpleNamespace(code="sogo", name="Sogo"))

        async def process_verified_provider_status(self, **kwargs):
            raise AssertionError("an unverified lookup response must not be applied")

    service = GiftCardService(
        trading_service=TradingServiceFake(),
        valuation_service=SimpleNamespace(),
        pricing_service=SimpleNamespace(),
        settlement_service=SimpleNamespace(),
        reconciliation_service=SimpleNamespace(transaction_repository=TransactionRepositoryFake()),
        provider_integration_builder=lambda _provider: SogoIntegrationFake(),
    )

    with pytest.raises(TimeoutError, match="provider timeout"):
        await service.process_webhook(
            provider_name="sogo",
            payload={"data": {"reference": "SOGO-REF-2", "status": "completed", "payout_amount": 999999}},
        )

    assert transaction.status == "pending"
    assert transaction.credit_applied is False


@pytest.mark.asyncio
async def test_generic_giftcard_controller_rejects_sogo_until_signature_contract_is_verified():
    service = ControllerServiceFake(verified=True)
    controller = WebhookController(service)
    request = RequestFake({"provider_name": "SOGO", "reference": "SOGO-REF"}, {})
    with pytest.raises(HTTPException) as exc_info:
        await controller.handle_giftcard_webhook(request)

    assert exc_info.value.status_code == 503
    assert not service.processed


@pytest.mark.asyncio
async def test_giftcard_controller_verifies_signature_before_processing(monkeypatch):
    service = ControllerServiceFake(verified=False)
    controller = WebhookController(service)
    monkeypatch.setattr(
        "app.controllers.webhook_controller.settings",
        SimpleNamespace(aidapay_webhook_secret="configured-secret"),
    )
    request = RequestFake(
        {"provider_name": "aidapay", "reference": "ref-3"},
        {"x-webhook-signature": "bad", "x-webhook-timestamp": "1234567890"},
    )

    with pytest.raises(HTTPException) as exc_info:
        await controller.handle_giftcard_webhook(request)

    assert exc_info.value.status_code == 401
    assert not service.processed
