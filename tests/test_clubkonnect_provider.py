from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from app.integrations.airtime.clubkonnect import ClubConnectProvider
from app.integrations.airtime.exceptions import ProviderUnavailableError


class _FakeResponse:
    status_code = 200

    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    def json(self) -> dict[str, Any]:
        return self.payload


class _FakeAsyncClient:
    calls: list[dict[str, Any]] = []
    payload: dict[str, Any] = {"data": []}

    def __init__(self, *, timeout: float) -> None:
        self.timeout = timeout

    async def __aenter__(self) -> "_FakeAsyncClient":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False

    async def get(self, *, url: str, params: dict[str, str], headers: dict[str, str]) -> _FakeResponse:
        self.calls.append({"url": url, "params": params, "headers": headers, "timeout": self.timeout})
        return _FakeResponse(self.payload)


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> ClubConnectProvider:
    _FakeAsyncClient.calls = []
    _FakeAsyncClient.payload = {"data": [{"Package": "1GB", "PackageCode": "D1"}]}
    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    instance = ClubConnectProvider(api_key="test-key", base_url="https://provider.example")
    instance._user_id = "test-user"
    instance._api_key = "test-key"
    return instance


@pytest.mark.asyncio
async def test_data_plan_discovery_sends_requested_network(provider: ClubConnectProvider) -> None:
    result = await provider.fetch_data_plans(network=" MTN ")

    assert result == {"data": [{"Package": "1GB", "PackageCode": "D1"}]}
    assert _FakeAsyncClient.calls[0]["url"].endswith("/APIDatabundlePlansV2.asp")
    assert _FakeAsyncClient.calls[0]["params"] == {"UserID": "test-user", "MobileNetwork": "MTN"}


@pytest.mark.asyncio
async def test_data_plan_discovery_rejects_empty_network(provider: ClubConnectProvider) -> None:
    with pytest.raises(ProviderUnavailableError, match="MobileNetwork"):
        await provider.fetch_data_plans(network=" ")

    assert _FakeAsyncClient.calls == []


@pytest.mark.asyncio
async def test_tv_bouquet_discovery_sends_requested_provider(provider: ClubConnectProvider) -> None:
    result = await provider.fetch_cable_tv_bouquets(provider_code=" DSTV ")

    assert result["data"][0]["PackageCode"] == "D1"
    assert _FakeAsyncClient.calls[0]["url"].endswith("/APICableTVPackagesV2.asp")
    assert _FakeAsyncClient.calls[0]["params"] == {"UserID": "test-user", "CableTV": "DSTV"}


@pytest.mark.asyncio
async def test_tv_bouquet_discovery_rejects_empty_provider(provider: ClubConnectProvider) -> None:
    with pytest.raises(ProviderUnavailableError, match="CableTV"):
        await provider.fetch_cable_tv_bouquets(provider_code=" ")

    assert _FakeAsyncClient.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("quantity", [0, 2, -1])
async def test_education_purchase_rejects_unsupported_quantity(
    provider: ClubConnectProvider,
    quantity: int,
) -> None:
    provider._callback_url = "https://callback.example"
    provider._request = AsyncMock()

    with pytest.raises(ProviderUnavailableError, match="quantity=1"):
        await provider.buy_education_pins(
            service_id="waec",
            phone="08000000000",
            quantity=quantity,
            product_code="standard",
        )

    provider._request.assert_not_awaited()


@pytest.mark.asyncio
async def test_education_purchase_keeps_single_pin_request_contract(provider: ClubConnectProvider) -> None:
    provider._callback_url = "https://callback.example"
    provider._request = AsyncMock(return_value={"status": "ok"})

    result = await provider.buy_education_pins(
        service_id="waec",
        phone="08000000000",
        quantity=1,
        product_code="standard",
    )

    assert result == {"status": "ok"}
    provider._request.assert_awaited_once()
    request = provider._request.await_args.kwargs
    assert request["path"] == "APIWAECV1.asp"
    assert request["params"]["ExamType"] == "standard"
    assert "Quantity" not in request["params"]
