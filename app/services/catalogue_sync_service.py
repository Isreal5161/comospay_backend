from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.airtime.exceptions import NoProviderAvailableError
from app.integrations.airtime.manager import ProviderManager
from app.integrations.giftcards.exceptions import SogoProviderUnavailableError
from app.integrations.giftcards.sogo import SogoGiftCardProvider
from app.models.catalogue import (
    CatalogSyncRun,
    CustomerProduct,
    ProductFamily,
    ProviderProductDiscovery,
    ProviderProductVariant,
)
from app.repositories.catalogue_repository import CatalogueRepository
from app.utils.provider_identifiers import normalize_provider_identifier, provider_display_name
from app.services.provider_runtime_configuration import (
    catalogue_capability_status,
    runtime_configuration_status,
    sogo_partner_approval_attestation_status,
)


class CatalogueSyncError(Exception):
    """Raised when a provider catalogue response cannot be safely normalized."""


@dataclass(slots=True)
class _Candidate:
    family_code: str
    name: str
    service_mode: str
    package_identifier: str
    package_name: str
    provider_service_identifier: str | None
    provider_network_identifier: str | None
    network_identifier: str | None
    currency: str | None
    denomination: Decimal | None
    validity_days: int | None
    card_country: str | None
    card_format: str | None
    description: str | None
    is_available: bool
    metadata: dict[str, Any]

    @property
    def product_code(self) -> str:
        identity = {
            "family": self.family_code,
            "name": " ".join(self.name.casefold().split()),
            "service_mode": self.service_mode,
            "network": (self.network_identifier or "").casefold(),
            "currency": self.currency,
            "denomination": str(self.denomination) if self.denomination is not None else None,
            "validity_days": self.validity_days,
            "card_country": (self.card_country or "").casefold(),
            "card_format": (self.card_format or "").casefold(),
        }
        digest = hashlib.sha256(
            json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:32]
        return f"{self.family_code}-{digest}"


@dataclass(slots=True)
class _Discovery:
    candidates: list[_Candidate] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    network_scope: str | None = None
    reconcile_scope: bool = True


class CatalogueSyncService:
    """Synchronize read-only provider catalogues into the Phase 1 catalogue models."""

    _FAMILIES = {
        "airtime": "Airtime",
        "data": "Data",
        "electricity": "Electricity",
        "tv": "TV and Cable",
        "education": "Education",
        "gift_cards": "Gift Cards",
    }
    _PROVIDERS = {"aidapay", "clubconnect", "vtugate", "sogo"}

    def __init__(
        self,
        session: AsyncSession,
        *,
        repository: CatalogueRepository | None = None,
        provider_manager: ProviderManager | None = None,
        sogo_provider: Any | None = None,
    ) -> None:
        self.session = session
        self.repository = repository or CatalogueRepository(session)
        self._uses_default_provider_manager = provider_manager is None
        self._uses_default_sogo_provider = sogo_provider is None
        self.provider_manager = provider_manager or ProviderManager()
        self.sogo_provider = sogo_provider

    def supports_catalogue_sync(self, provider_name: str, family_code: str) -> bool:
        provider_key = self._normalize_provider(provider_name)
        family_key = family_code.strip().lower()
        if provider_key == "aidapay":
            return family_key in {"airtime", "data", "electricity", "tv"}
        if provider_key == "vtugate":
            return family_key in {"airtime", "data", "electricity", "tv", "education"}
        if provider_key == "sogo":
            return family_key == "gift_cards"
        return False

    def unsupported_capability_message(self, provider_name: str, family_code: str) -> str:
        provider_key = self._normalize_provider(provider_name)
        family_key = family_code.strip().lower()
        if provider_key == "clubconnect":
            return "ClubKonnect catalogue synchronization is deferred until its response contract is verified."
        if provider_key == "vtugate" and family_key == "tv":
            return "VTUGate TV plan synchronization is supported through the Fetch Cable TV Plans operation."
        if provider_key == "vtung":
            return "VTU.ng is excluded until its adapter catalogue operations are implemented."
        if family_key == "education" and provider_key != "vtugate":
            return "Education catalogue synchronization is unavailable for the currently verified provider contracts."
        if not self.supports_catalogue_sync(provider_name, family_code):
            return "The requested provider/category catalogue synchronization capability is not supported."
        return "The requested catalogue synchronization capability is supported."

    def capability_data(self) -> list[dict[str, Any]]:
        capabilities: list[dict[str, Any]] = []
        for provider_key in ("aidapay", "vtugate", "sogo", "clubconnect", "vtung"):
            for family_key in ("airtime", "data", "electricity", "tv", "education", "gift_cards"):
                supported = self.supports_catalogue_sync(provider_key, family_key)
                if provider_key == "aidapay" and supported:
                    status_text = "verified implementation"
                elif provider_key == "vtugate" and supported:
                    status_text = "verified implementation"
                elif provider_key == "sogo" and supported:
                    status_text = "verified implementation"
                elif provider_key == "clubconnect":
                    status_text = "response contract deferred"
                elif provider_key == "vtung":
                    status_text = "excluded"
                elif family_key == "education":
                    status_text = (
                        "verified implementation"
                        if provider_key == "vtugate"
                        else "education catalogue unavailable"
                    )
                elif provider_key == "vtugate" and family_key == "tv":
                    status_text = "verified implementation"
                else:
                    status_text = "not implemented"
                capabilities.append(
                    {
                        "provider_code": provider_key,
                        "family_code": family_key,
                        "supported": supported,
                        "implementation_status": status_text,
                        "live_api_verified": False,
                        "reason": None if supported else self.unsupported_capability_message(provider_key, family_key),
                        **catalogue_capability_status(provider_key, family_key),
                    }
                )
        return capabilities

    async def sync_provider_catalogue(
        self,
        provider_name: str,
        *,
        family_code: str,
        network: str | None = None,
        initiated_by: UUID | None = None,
        trigger_source: str = "manual",
        request_id: str | None = None,
    ) -> CatalogSyncRun:
        provider_key = self._normalize_provider(provider_name)
        family_key = family_code.strip().lower()
        if provider_key not in self._PROVIDERS:
            raise ValueError(f"Provider '{provider_name}' is not enabled for catalogue synchronization.")
        if family_key not in self._FAMILIES:
            raise ValueError(f"Unsupported catalogue family '{family_code}'.")
        if trigger_source is None or not trigger_source.strip() or len(trigger_source.strip()) > 50:
            raise ValueError("A valid catalogue sync trigger source is required.")
        if network is not None and (not network.strip() or family_key != "data"):
            raise ValueError("A network filter is valid only for a named data network.")

        async with self.session.begin():
            provider = await self.repository.get_provider_by_code_or_name({provider_key})
            family = await self.repository.get_family_by_code(family_key)
            if family is None:
                family = ProductFamily(
                    code=family_key,
                    name=self._FAMILIES[family_key],
                    is_active=True,
                )
                await self.repository.add(family)

            if provider is not None:
                await self.repository.lock_catalogue_sync_scope(
                    provider_id=provider.id,
                    family_id=family.id,
                )
                running = await self.repository.get_running_sync(
                    provider_id=provider.id,
                    family_id=family.id,
                )
                if running is not None:
                    raise ValueError(
                        "A catalogue synchronization is already running for this provider and family."
                    )

            run = CatalogSyncRun(
                provider_id=provider.id if provider is not None else None,
                provider_code_snapshot=provider.code if provider is not None else provider_key,
                provider_name_snapshot=provider.name if provider is not None else provider_display_name(provider_key),
                product_family_id=family.id,
                trigger_source=trigger_source.strip(),
                initiated_by=initiated_by,
                started_at=datetime.now(timezone.utc),
                status="running",
            )
            await self.repository.add(run)
            run_id = run.id

            if provider is None:
                run.status = "failed"
                run.failure_code = "provider_not_configured"
                run.completed_at = datetime.now(timezone.utc)
                run.error_summary = "configured provider record was not found"
                await self.repository.save(run)
                return run
            if not provider.is_active or str(provider.status).strip().lower() != "active":
                run.status = "failed"
                run.failure_code = "provider_inactive"
                run.completed_at = datetime.now(timezone.utc)
                run.error_summary = "provider identity is registered but inactive"
                await self.repository.save(run)
                return run
            if str(provider.environment).strip().lower() != "production":
                run.status = "failed"
                run.failure_code = "provider_production_environment_required"
                run.completed_at = datetime.now(timezone.utc)
                run.error_summary = "provider identity is not explicitly configured for production"
                await self.repository.save(run)
                return run
            if (
                (self._uses_default_provider_manager and provider_key != "sogo")
                or (self._uses_default_sogo_provider and provider_key == "sogo")
            ):
                runtime = runtime_configuration_status(
                    provider_key,
                    provider_environment=provider.environment,
                    sogo_partner_approval_attested=bool(
                        sogo_partner_approval_attestation_status(provider.metadata_payload)
                    ),
                )
                if not runtime["runtime_configuration_ready"]:
                    run.status = "failed"
                    run.failure_code = "runtime_configuration_missing"
                    run.completed_at = datetime.now(timezone.utc)
                    run.error_summary = (
                        "runtime credentials or endpoint settings are missing: "
                        + ", ".join(runtime["missing_configuration"])
                    )
                    await self.repository.save(run)
                    return run
            provider_id = provider.id
            family_id = family.id

        try:
            discovery = await self._discover(
                provider_key,
                family_key,
                network=network.strip() if network else None,
            )
        except (CatalogueSyncError, NoProviderAvailableError, SogoProviderUnavailableError) as exc:
            code = (
                "provider_api_failure"
                if self._default_provider_configuration_ready(provider_key, provider=provider)
                else "runtime_configuration_missing"
            )
            return await self._finish_failed(
                run_id,
                self._safe_error("discovery", exc),
                failure_code=code,
            )
        except Exception as exc:
            await self._finish_failed(
                run_id,
                self._safe_error("discovery", exc),
                failure_code="provider_api_failure",
            )
            raise

        self._deduplicate(discovery)
        if not discovery.candidates:
            discovery.errors.append("provider returned no usable catalogue products")
            return await self._finish_failed(
                run_id,
                self._summarize_errors(discovery.errors),
                failure_code="provider_api_failure",
            )

        try:
            return await self._persist_discovery(
                run_id=run_id,
                provider_id=provider_id,
                family_id=family_id,
                discovery=discovery,
            )
        except Exception as exc:
            try:
                await self._finish_failed(
                    run_id,
                    self._safe_error("persistence", exc),
                    failure_code="persistence_failure",
                )
            except Exception as status_error:
                raise CatalogueSyncError(
                    "Catalogue persistence failed and the sync run status could not be updated."
                ) from status_error
            raise

    async def _discover(
        self,
        provider_key: str,
        family_code: str,
        *,
        network: str | None,
    ) -> _Discovery:
        if provider_key == "clubconnect":
            raise CatalogueSyncError(
                "ClubConnect catalogue response contract is not verified; synchronization is deferred"
            )
        if family_code == "airtime":
            return await self._discover_airtime(provider_key)
        if family_code == "data":
            return await self._discover_data(provider_key, network=network)
        if family_code == "electricity":
            return await self._discover_electricity(provider_key)
        if family_code == "tv":
            return await self._discover_tv(provider_key)
        if family_code == "education":
            return await self._discover_education(provider_key)
        return await self._discover_gift_cards(provider_key)

    async def _discover_airtime(self, provider_key: str) -> _Discovery:
        if provider_key == "aidapay":
            response = await self._vtu(provider_key, "fetch_supported_networks")
        elif provider_key == "vtugate":
            response = await self._vtu(provider_key, "fetch_services", service_type="airtime")
        else:
            raise CatalogueSyncError("airtime provider discovery is not implemented for this provider")

        records = self._extract_records(response)
        discovery = _Discovery()
        for record in records:
            try:
                name = self._required_text(record, ("provider_name", "network_name", "service_name", "name"))
                identifier = self._required_text(
                    record,
                    ("provider_code", "network_code", "service_id", "service_code", "code", "id"),
                )
                discovery.candidates.append(
                    self._candidate(
                        family_code="airtime",
                        record=record,
                        name=name,
                        package_identifier=identifier,
                        package_name=name,
                        service_mode="amount_based",
                        service_identifier=identifier,
                        network_identifier=name,
                        provider_network_identifier=identifier,
                        operation="airtime_network_catalogue",
                        allow_amount=False,
                    )
                )
            except CatalogueSyncError as exc:
                discovery.errors.append(f"airtime network: {exc}")
        return discovery

    async def _discover_data(self, provider_key: str, *, network: str | None) -> _Discovery:
        discovery = _Discovery(network_scope=network if provider_key == "clubconnect" else None)
        if provider_key == "aidapay":
            networks = self._extract_records(await self._vtu(provider_key, "fetch_data_networks"))
        elif provider_key == "vtugate":
            networks = self._extract_records(
                await self._vtu(provider_key, "fetch_services", service_type="data")
            )
        else:
            raise CatalogueSyncError("data plan discovery is not implemented for this provider")

        if network:
            networks = [
                item
                for item in networks
                if network.casefold()
                in {
                    str(item.get("provider_name") or "").casefold(),
                    str(item.get("network_name") or "").casefold(),
                    str(item.get("provider_code") or "").casefold(),
                    str(item.get("service_id") or "").casefold(),
                    str(item.get("name") or "").casefold(),
                }
            ]
            if not networks:
                raise CatalogueSyncError("requested network was not present in the provider catalogue")
            if len(networks) != 1:
                raise CatalogueSyncError("requested network matched more than one provider service")

        for service in networks:
            try:
                network_name = self._required_text(
                    service,
                    ("provider_name", "network_name", "service_name", "name"),
                )
                network_identifier = self._required_text(
                    service,
                    ("provider_code", "service_id", "network_code", "code", "id"),
                )
                if network is not None:
                    discovery.network_scope = network_identifier
            except CatalogueSyncError as exc:
                discovery.errors.append(f"data network: {exc}")
                continue
            try:
                plans_response = await self._vtu(
                    provider_key,
                    "fetch_data_plans",
                    network=network_name if provider_key == "aidapay" else network_identifier,
                )
                plans = self._extract_records(plans_response)
            except (NoProviderAvailableError, CatalogueSyncError) as exc:
                discovery.errors.append(self._safe_error(f"data plans for {network_name}", exc))
                continue

            if not plans:
                discovery.errors.append(f"data plans for {network_name}: empty provider response")
                continue
            for record in plans:
                try:
                    name = self._required_text(record, ("plan_name", "package_name", "name", "description"))
                    identifier = self._required_text(
                        record,
                        ("package_api_code", "plan_code", "package_code", "bundle_code", "product_code", "code", "id"),
                    )
                    plan_service_identifier = self._optional_text(
                        record,
                        ("service_id", "provider_service_identifier"),
                    ) or network_identifier
                    discovery.candidates.append(
                        self._candidate(
                            family_code="data",
                            record=record,
                            name=name,
                            package_identifier=self._compose_identifier(network_identifier, identifier),
                            package_name=name,
                            service_mode="fixed_package",
                            service_identifier=plan_service_identifier,
                            network_identifier=network_name,
                            provider_network_identifier=network_identifier,
                            operation="data_plan_catalogue",
                            allow_amount=True,
                            default_currency="NGN",
                        )
                    )
                except CatalogueSyncError as exc:
                    discovery.errors.append(f"data plan for {network_name}: {exc}")
        return discovery

    async def _discover_electricity(self, provider_key: str) -> _Discovery:
        response = await self._vtu(provider_key, "fetch_electricity_providers")
        records = self._extract_records(response)
        discovery = _Discovery()
        for record in records:
            try:
                name = self._required_text(
                    record,
                    ("provider_name", "disco_name", "network_name", "service_name", "name"),
                )
                identifier = self._required_text(
                    record,
                    ("provider_code", "service_id", "electric_company", "disco", "code", "id"),
                )
                discovery.candidates.append(
                    self._candidate(
                        family_code="electricity",
                        record=record,
                        name=name,
                        package_identifier=identifier,
                        package_name=name,
                        service_mode="amount_based",
                        service_identifier=identifier,
                        network_identifier=name,
                        provider_network_identifier=identifier,
                        operation="electricity_provider_catalogue",
                        allow_amount=False,
                    )
                )
            except CatalogueSyncError as exc:
                discovery.errors.append(f"electricity provider: {exc}")
        return discovery

    async def _discover_tv(self, provider_key: str) -> _Discovery:
        if provider_key == "vtugate":
            providers = self._extract_records(
                await self._vtu(provider_key, "fetch_services", service_type="tv")
            )
        else:
            providers = self._extract_records(
                await self._vtu(provider_key, "fetch_cable_tv_providers")
            )
        discovery = _Discovery()
        for provider in providers:
            try:
                provider_name = self._required_text(
                    provider,
                    ("provider_name", "cable_tv_name", "tv_name", "network_name", "service_name", "name"),
                )
                provider_code = self._required_text(
                    provider,
                    ("provider_code", "cable_tv", "service_id", "code", "id"),
                )
            except CatalogueSyncError as exc:
                discovery.errors.append(f"TV provider: {exc}")
                continue
            try:
                if provider_key == "aidapay":
                    bouquets = self._extract_records(
                        await self._vtu(
                            provider_key,
                            "fetch_cable_tv_bouquets",
                            provider_code=provider_code,
                        )
                    )
                elif provider_key == "vtugate":
                    bouquets = self._extract_records(
                        await self._vtu(
                            provider_key,
                            "fetch_cable_tv_plans",
                            provider_code=provider_code,
                        )
                    )
                else:
                    raise CatalogueSyncError("TV bouquet discovery is not implemented for this provider")
            except (NoProviderAvailableError, CatalogueSyncError) as exc:
                discovery.errors.append(self._safe_error(f"TV bouquets for {provider_name}", exc))
                continue
            if not bouquets:
                discovery.errors.append(f"TV bouquets for {provider_name}: empty provider response")
                continue
            for bouquet in bouquets:
                try:
                    name = self._required_text(
                        bouquet,
                        ("package_name", "bouquet_name", "plan_name", "name", "description"),
                    )
                    identifier = self._required_text(
                        bouquet,
                        ("package_api_code", "package_code", "bouquet_code", "product_code", "code", "id"),
                    )
                    discovery.candidates.append(
                        self._candidate(
                            family_code="tv",
                            record=bouquet,
                            name=name,
                            package_identifier=self._compose_identifier(provider_code, identifier),
                            package_name=name,
                            service_mode="fixed_package",
                            service_identifier=provider_code,
                            network_identifier=provider_name,
                            provider_network_identifier=provider_code,
                            operation="tv_bouquet_catalogue",
                            allow_amount=True,
                            default_currency="NGN",
                        )
                    )
                except CatalogueSyncError as exc:
                    discovery.errors.append(f"TV bouquet for {provider_name}: {exc}")
        return discovery

    async def _discover_education(self, provider_key: str) -> _Discovery:
        if provider_key != "vtugate":
            raise CatalogueSyncError(
                f"{provider_key} education service discovery is not implemented; provider service identifiers are required"
            )
        services = self._extract_records(
            await self._vtu(provider_key, "fetch_services", service_type="education")
        )
        discovery = _Discovery()
        for service in services:
            try:
                service_name = self._required_text(
                    service,
                    ("provider_name", "service_name", "name", "type"),
                )
                service_identifier = self._required_text(
                    service,
                    ("service_id", "provider_code", "code", "id"),
                )
                priced = self._extract_records(
                    await self._vtu(
                        provider_key,
                        "get_education_price",
                        service_id=service_identifier,
                    )
                )
            except (NoProviderAvailableError, CatalogueSyncError) as exc:
                discovery.errors.append(self._safe_error(f"education price for {service_name}", exc))
                continue
            for record in priced:
                try:
                    name = self._required_text(
                        record,
                        ("description", "service_name", "name", "type"),
                    )
                    discovery.candidates.append(
                        self._candidate(
                            family_code="education",
                            record=record,
                            name=name,
                            package_identifier=self._compose_identifier(service_identifier, name),
                            package_name=name,
                            service_mode="fixed_package",
                            service_identifier=service_identifier,
                            network_identifier=service_name,
                            provider_network_identifier=service_identifier,
                            operation="education_price_catalogue",
                            allow_amount=True,
                            default_currency="NGN",
                        )
                    )
                except CatalogueSyncError as exc:
                    discovery.errors.append(f"education price for {service_name}: {exc}")
        return discovery

    async def _discover_gift_cards(self, provider_key: str) -> _Discovery:
        if provider_key != "sogo":
            raise CatalogueSyncError("gift-card catalogue discovery is not implemented for this provider")
        provider = self.sogo_provider or SogoGiftCardProvider()
        cards = await provider.get_supported_cards()
        if not isinstance(cards, list) or not cards:
            raise CatalogueSyncError("Sogo returned an empty or malformed gift-card catalogue")

        discovery = _Discovery()
        for card in cards:
            if not isinstance(card, dict):
                discovery.errors.append("Sogo catalog contains a malformed card record")
                continue
            try:
                brand_name = self._required_text(card, ("name",))
                slug = self._required_text(card, ("slug",))
                countries = self._required_text_list(card.get("countries"), "countries")
                card_types = self._required_text_list(card.get("card_types"), "card_types")
                sub_types = card.get("sub_types")
                if sub_types is None:
                    normalized_sub_types: list[str | None] = [None]
                else:
                    normalized_sub_types = self._optional_text_list(sub_types, "sub_types")
            except CatalogueSyncError as exc:
                discovery.errors.append(f"Sogo card: {exc}")
                continue

            try:
                rate_response = await provider.get_exchange_rate(card_type=slug)
            except SogoProviderUnavailableError as exc:
                discovery.errors.append(self._safe_error(f"Sogo rates for {slug}", exc))
                continue
            if not isinstance(rate_response, dict) or not isinstance(rate_response.get("rates"), dict):
                discovery.errors.append(f"Sogo rates for {slug}: malformed rate response")
                continue
            if not self._is_currency_code(rate_response.get("currency")):
                discovery.errors.append(f"Sogo rates for {slug}: response currency is invalid")
                continue
            try:
                self._validate_sogo_rates(rate_response["rates"])
            except CatalogueSyncError as exc:
                discovery.errors.append(f"Sogo rates for {slug}: {exc}")
                continue

            for country in countries:
                for card_type in card_types:
                    try:
                        card_type_rates = self._filter_sogo_rates(
                            rate_response["rates"],
                            card_type=card_type,
                            card_type_count=len(card_types),
                        )
                    except CatalogueSyncError as exc:
                        discovery.errors.append(
                            f"Sogo rates for {slug}/{card_type}: {exc}"
                        )
                        continue
                    for sub_type in normalized_sub_types:
                        product_name = " ".join(
                            value for value in (brand_name, card_type, sub_type) if value
                        )
                        package_identifier = self._compose_identifier(
                            slug,
                            country,
                            card_type,
                            sub_type or "",
                        )
                        metadata = {
                            "catalogue_source": "sogo_giftcard_sell_rate",
                            "provider_reported_sell_rates": card_type_rates,
                            "rate_currency": rate_response.get("currency"),
                            "rate_country_scope": "unspecified_by_provider_response",
                            "rate_sub_type_scope": "unspecified_by_provider_response",
                            "brand_slug": slug,
                            "card_country": country,
                            "card_type": card_type,
                            "sub_type": sub_type,
                            "minimum_amount": card.get("min_amount"),
                            "maximum_amount": card.get("max_amount"),
                            "not_provider_acquisition_cost": True,
                        }
                        discovery.candidates.append(
                            _Candidate(
                                family_code="gift_cards",
                                name=product_name,
                                service_mode="rate_based",
                                package_identifier=package_identifier,
                                package_name=product_name,
                                provider_service_identifier=slug,
                                provider_network_identifier=country,
                                network_identifier=None,
                                currency=None,
                                denomination=None,
                                validity_days=None,
                                card_country=country,
                                card_format=card_type,
                                description=None,
                                is_available=self._is_available(card),
                                metadata=metadata,
                            )
                        )
        return discovery

    async def _vtu(self, provider_key: str, operation: str, **kwargs: Any) -> Any:
        response = await self.provider_manager.execute(
            operation,
            preferred_provider=provider_key,
            **kwargs,
        )
        if not isinstance(response, dict) or not isinstance(response.get("provider"), str):
            raise CatalogueSyncError("provider manager returned an invalid source identity")
        if self._normalize_provider(response["provider"]) != provider_key:
            raise CatalogueSyncError("provider manager returned data from a different provider")
        if "data" not in response:
            raise CatalogueSyncError("provider manager response omitted provider data")
        return response["data"]

    def _candidate(
        self,
        *,
        family_code: str,
        record: dict[str, Any],
        name: str,
        package_identifier: str,
        package_name: str,
        service_mode: str,
        service_identifier: str | None,
        network_identifier: str | None,
        provider_network_identifier: str | None,
        operation: str,
        allow_amount: bool,
        default_currency: str | None = None,
    ) -> _Candidate:
        currency, price_metadata, price_issue = self._provider_price(
            record,
            allow_amount=allow_amount,
            default_currency=default_currency,
        )
        denomination = next(
            (
                self._positive_decimal(record.get(field))
                for field in ("denomination", "size_mb", "mb", "package_size_mb")
                if record.get(field) is not None
            ),
            None,
        )
        denomination_source = next(
            (
                field
                for field in ("denomination", "size_mb", "mb", "package_size_mb")
                if record.get(field) is not None
            ),
            None,
        )
        if denomination_source is not None and denomination is None:
            price_issue = price_issue or "invalid denomination"
        validity_days = self._validity_days(record)
        metadata: dict[str, Any] = {
            "catalogue_source": operation,
            "provider_service_identifier": service_identifier,
            "provider_network_identifier": provider_network_identifier,
            "provider_package_identifier": package_identifier,
            "not_provider_acquisition_cost": True,
        }
        metadata.update(price_metadata)
        if denomination is not None:
            metadata["provider_reported_denomination"] = str(denomination)
        if price_issue:
            metadata["validation_warning"] = price_issue
        description = self._optional_text(record, ("description", "details"))
        return _Candidate(
            family_code=family_code,
            name=name,
            service_mode=service_mode,
            package_identifier=package_identifier,
            package_name=package_name,
            provider_service_identifier=service_identifier,
            provider_network_identifier=provider_network_identifier,
            network_identifier=network_identifier,
            currency=currency,
            denomination=denomination,
            validity_days=validity_days,
            card_country=None,
            card_format=None,
            description=description,
            is_available=self._is_available(record),
            metadata=metadata,
        )

    def _provider_price(
        self,
        record: dict[str, Any],
        *,
        allow_amount: bool,
        default_currency: str | None = None,
    ) -> tuple[str | None, dict[str, Any], str | None]:
        keys = (
            "price",
            "price_amount",
            "provider_price",
            "catalogue_price",
            "amount",
        )
        if allow_amount:
            keys = (*keys, "provider_amount")

        raw_price = next((record[key] for key in keys if record.get(key) is not None), None)
        if raw_price is None:
            for container_key in ("price", "pricing", "package", "plan", "details"):
                container = record.get(container_key)
                if not isinstance(container, dict):
                    continue
                raw_price = next(
                    (
                        container[key]
                        for key in (
                            "amount",
                            "value",
                            "price",
                            "price_amount",
                            "provider_price",
                            "catalogue_price",
                        )
                        if container.get(key) is not None
                    ),
                    None,
                )
                if raw_price is not None:
                    break

        raw_currency = next(
            (
                record[key]
                for key in (
                    "currency",
                    "currency_code",
                    "currency_symbol",
                )
                if record.get(key) is not None
            ),
            None,
        )
        if raw_currency is None:
            for container_key in ("price", "pricing", "package", "plan", "details"):
                container = record.get(container_key)
                if not isinstance(container, dict):
                    continue
                raw_currency = next(
                    (
                        container[key]
                        for key in ("currency", "currency_code", "currency_symbol")
                        if container.get(key) is not None
                    ),
                    None,
                )
                if raw_currency is not None:
                    break
        currency: str | None = None
        issue: str | None = None
        if raw_currency is not None:
            currency_text = str(raw_currency).strip().upper()
            if len(currency_text) == 3 and currency_text.isalpha():
                currency = currency_text
            else:
                issue = "provider currency is invalid"
        elif default_currency:
            currency_text = str(default_currency).strip().upper()
            if len(currency_text) == 3 and currency_text.isalpha():
                currency = currency_text

        if raw_price is None:
            return currency, {}, issue
        value = self._json_safe_scalar(raw_price)
        metadata: dict[str, Any] = {
            "provider_reported_catalogue_price": value,
            "provider_reported_catalogue_price_original": value,
            "price_classification": "provider_reported_catalogue_value_not_acquisition_cost",
        }
        if currency is not None:
            metadata["provider_reported_currency"] = currency
        elif raw_currency is not None:
            metadata["provider_reported_currency_raw"] = self._json_safe_scalar(raw_currency)

        decimal_price = self._positive_decimal(raw_price)
        if decimal_price is None:
            issue = issue or "provider catalogue price is invalid"
            metadata["price_validation"] = "invalid"
        elif currency is None:
            issue = issue or "provider catalogue price currency is unverified"
            metadata["price_validation"] = "currency_unverified"
        else:
            metadata["provider_reported_catalogue_price"] = str(decimal_price)
            metadata["price_validation"] = "valid_format_unverified_semantics"
        return currency, metadata, issue

    @classmethod
    def _validate_sogo_rates(cls, rates: dict[str, Any]) -> None:
        if not rates:
            raise CatalogueSyncError("empty rate response")
        value_count = 0
        for card_currency, rate_by_type in rates.items():
            if not cls._is_currency_code(card_currency):
                raise CatalogueSyncError("card currency in rates is invalid")
            if isinstance(rate_by_type, list):
                for tier in rate_by_type:
                    if not isinstance(tier, dict):
                        raise CatalogueSyncError("tiered rate record is malformed")
                    if any(cls._positive_decimal(tier.get(key)) is None for key in ("min", "max", "rate")):
                        raise CatalogueSyncError("tiered rate values are invalid")
                    value_count += 1
                continue
            if not isinstance(rate_by_type, dict) or not rate_by_type:
                raise CatalogueSyncError("rate format mapping is malformed")
            for rates_by_payout_currency in rate_by_type.values():
                if not isinstance(rates_by_payout_currency, dict) or not rates_by_payout_currency:
                    raise CatalogueSyncError("payout currency rate mapping is malformed")
                for payout_currency, value in rates_by_payout_currency.items():
                    if not cls._is_currency_code(payout_currency) or cls._positive_decimal(value) is None:
                        raise CatalogueSyncError("payout currency or rate value is invalid")
                    value_count += 1
        if value_count == 0:
            raise CatalogueSyncError("rate response contains no usable values")

    @classmethod
    def _filter_sogo_rates(
        cls,
        rates: dict[str, Any],
        *,
        card_type: str,
        card_type_count: int,
    ) -> dict[str, Any]:
        filtered: dict[str, Any] = {}
        for card_currency, rates_by_type in rates.items():
            if isinstance(rates_by_type, list):
                if card_type_count != 1:
                    raise CatalogueSyncError(
                        "tiered rates are not scoped by card type"
                    )
                filtered[card_currency] = rates_by_type
                continue
            matching_rates = {
                rate_type: payout_rates
                for rate_type, payout_rates in rates_by_type.items()
                if isinstance(rate_type, str)
                and rate_type.casefold() == card_type.casefold()
            }
            if matching_rates:
                filtered[card_currency] = matching_rates
        if not filtered:
            raise CatalogueSyncError(
                "provider response contains no rates for this card type"
            )
        return filtered

    @staticmethod
    def _is_currency_code(value: Any) -> bool:
        return (
            isinstance(value, str)
            and len(value.strip()) == 3
            and value.strip().isalpha()
            and value.strip() == value.strip().upper()
        )

    @staticmethod
    def _positive_decimal(value: Any) -> Decimal | None:
        if isinstance(value, bool):
            return None
        try:
            normalized = Decimal(str(value).strip())
        except (InvalidOperation, ValueError, TypeError):
            return None
        if not normalized.is_finite() or normalized <= 0:
            return None
        return normalized

    @staticmethod
    def _validity_days(record: dict[str, Any]) -> int | None:
        raw = record.get("validity_days")
        if raw is None:
            raw = record.get("validity")
        if isinstance(raw, bool) or raw is None:
            return None
        if isinstance(raw, int) and raw > 0:
            return raw
        if isinstance(raw, str):
            match = re.fullmatch(r"\s*(\d+)\s*(?:days?|d)?\s*", raw, flags=re.IGNORECASE)
            if match:
                days = int(match.group(1))
                return days if days > 0 else None
        return None

    @staticmethod
    def _is_available(record: dict[str, Any]) -> bool:
        for key in ("is_available", "available", "is_active"):
            if isinstance(record.get(key), bool):
                return record[key]
        status = str(record.get("status") or "").strip().casefold()
        if status in {"inactive", "unavailable", "disabled", "out_of_stock", "out-of-stock"}:
            return False
        return True

    @staticmethod
    def _extract_records(response: Any) -> list[dict[str, Any]]:
        if isinstance(response, list):
            payload: Any = response
        elif isinstance(response, dict):
            if response.get("success") is False or response.get("status") is False:
                raise CatalogueSyncError("provider reported a failed catalogue response")
            payload = response.get("data", response)
            if isinstance(payload, dict):
                nested_data = payload.get("data")
                if isinstance(nested_data, (list, dict)):
                    payload = nested_data
                for key in (
                    "providers",
                    "services",
                    "plans",
                    "data_plans",
                    "dataplans",
                    "bundles",
                    "packages",
                    "bouquets",
                    "cable_plans",
                    "products",
                    "items",
                    "results",
                    "data",
                ):
                    if isinstance(payload.get(key), list):
                        payload = payload[key]
                        break
                else:
                    if any(
                        payload.get(key) is not None
                        for key in (
                            "id",
                            "service_id",
                            "provider_code",
                            "package_code",
                            "plan_code",
                            "price",
                            "amount",
                            "rates",
                            "name",
                            "package_name",
                        )
                    ):
                        payload = [payload]
            elif not isinstance(payload, list):
                raise CatalogueSyncError("provider catalogue data is not a list")
        else:
            raise CatalogueSyncError("provider catalogue response is not an object or list")

        if not isinstance(payload, list) or any(not isinstance(item, dict) for item in payload):
            raise CatalogueSyncError("provider catalogue contains a malformed record")
        return payload

    @staticmethod
    def _optional_text(record: dict[str, Any], fields: Iterable[str]) -> str | None:
        for field_name in fields:
            value = record.get(field_name)
            if isinstance(value, (str, int)) and not isinstance(value, bool) and str(value).strip():
                return str(value).strip()
        return None

    @classmethod
    def _required_text(cls, record: dict[str, Any], fields: Iterable[str]) -> str:
        value = cls._optional_text(record, fields)
        if value is None:
            raise CatalogueSyncError("required provider identifier or display name is missing")
        return value

    @staticmethod
    def _required_text_list(value: Any, field_name: str) -> list[str]:
        if not isinstance(value, list) or not value:
            raise CatalogueSyncError(f"Sogo {field_name} must be a non-empty list")
        result = [item.strip() for item in value if isinstance(item, str) and item.strip()]
        if len(result) != len(value):
            raise CatalogueSyncError(f"Sogo {field_name} contains an invalid value")
        return result

    @staticmethod
    def _optional_text_list(value: Any, field_name: str) -> list[str | None]:
        if not isinstance(value, list):
            raise CatalogueSyncError(f"Sogo {field_name} must be a list when provided")
        result: list[str | None] = []
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise CatalogueSyncError(f"Sogo {field_name} contains an invalid value")
            result.append(item.strip())
        return result or [None]

    @staticmethod
    def _compose_identifier(*parts: str) -> str:
        identifier = ":".join(part.strip() for part in parts if part and part.strip())
        if not identifier:
            raise CatalogueSyncError("provider package identifier is missing")
        if len(identifier) <= 255:
            return identifier
        suffix = hashlib.sha256(identifier.encode("utf-8")).hexdigest()
        return f"{identifier[:180]}:{suffix}"

    def _deduplicate(self, discovery: _Discovery) -> None:
        by_identifier: dict[str, _Candidate] = {}
        deduplicated: list[_Candidate] = []
        for candidate in discovery.candidates:
            warning = candidate.metadata.get("validation_warning")
            if isinstance(warning, str):
                discovery.errors.append(
                    f"catalogue item {candidate.package_identifier}: {warning}"
                )
            existing = by_identifier.get(candidate.package_identifier)
            if existing is None:
                by_identifier[candidate.package_identifier] = candidate
                deduplicated.append(candidate)
            elif existing.product_code != candidate.product_code:
                discovery.errors.append("provider returned conflicting records for one package identifier")
        discovery.candidates = deduplicated

    async def _persist_discovery(
        self,
        *,
        run_id: UUID,
        provider_id: UUID,
        family_id: UUID,
        discovery: _Discovery,
    ) -> CatalogSyncRun:
        added_count = 0
        updated_count = 0
        deactivated_count = 0
        seen_identifiers: set[str] = set()

        async with self.session.begin():
            run = await self.session.get(CatalogSyncRun, run_id)
            if run is None:
                raise CatalogueSyncError("catalogue sync run disappeared before persistence")
            family = await self.session.get(ProductFamily, family_id)
            if family is None:
                raise CatalogueSyncError("catalogue product family disappeared before persistence")

            for candidate in discovery.candidates:
                try:
                    async with self.session.begin_nested():
                        await self.repository.lock_provider_package_scope(
                            provider_id=provider_id,
                            provider_package_identifier=candidate.package_identifier,
                        )
                        variant = await self.repository.get_variant(
                            provider_id=provider_id,
                            provider_package_identifier=candidate.package_identifier,
                        )
                        now = datetime.now(timezone.utc)
                        item = await self.repository.get_discovery_by_identity(
                            provider_id=provider_id,
                            family_id=family.id,
                            provider_package_identifier=candidate.package_identifier,
                        )
                        is_new_discovery = item is None
                        if item is None:
                            item = ProviderProductDiscovery(
                                provider_id=provider_id,
                                product_family_id=family.id,
                                provider_package_identifier=candidate.package_identifier,
                                provider_package_name=candidate.package_name,
                                service_mode=candidate.service_mode,
                                source_metadata="{}",
                                first_seen_at=now,
                                last_seen_at=now,
                            )

                        item.provider_package_name = candidate.package_name
                        item.provider_service_identifier = candidate.provider_service_identifier
                        item.provider_network_identifier = candidate.provider_network_identifier
                        item.network_identifier = candidate.network_identifier
                        item.service_mode = candidate.service_mode
                        item.currency = candidate.currency
                        item.denomination = candidate.denomination
                        item.validity_days = candidate.validity_days
                        item.card_country = candidate.card_country
                        item.card_format = candidate.card_format
                        item.source_metadata = json.dumps(
                            candidate.metadata,
                            sort_keys=True,
                            separators=(",", ":"),
                            default=str,
                        )
                        item.last_seen_at = now
                        if is_new_discovery:
                            item.status = "awaiting_review"
                        if item.status != "rejected":
                            item.is_available = candidate.is_available

                        if variant is not None and item.status == "awaiting_review":
                            # Preserve pre-existing provider mappings instead of creating duplicates.
                            item.status = "mapped"
                            item.mapped_product_id = variant.product_id

                        if item.status == "mapped" and item.mapped_product_id is not None:
                            product = await self.repository.get_product(item.mapped_product_id)
                            if product is None or product.family_id != family.id:
                                raise CatalogueSyncError("existing provider mapping points to an incompatible product")
                            if variant is None:
                                variant = ProviderProductVariant(
                                    product_id=product.id,
                                    provider_id=provider_id,
                                    provider_package_identifier=candidate.package_identifier,
                                )
                                await self.repository.add(variant)
                            else:
                                variant.product_id = product.id
                            variant.provider_package_name = candidate.package_name
                            variant.provider_service_identifier = candidate.provider_service_identifier
                            variant.provider_network_identifier = candidate.provider_network_identifier
                            variant.provider_category_metadata = item.source_metadata
                            provider_available = item.is_available and item.status == "mapped"
                            variant.is_available = (
                                variant.is_available
                                and provider_available
                            )
                            variant.last_synced_at = now
                            variant.sync_status = "succeeded" if provider_available else "unavailable"
                            variant.sync_error = None
                            if variant.id is not None:
                                await self.repository.save(variant)

                        if is_new_discovery:
                            await self.repository.add(item)
                        else:
                            await self.repository.save(item)
                    seen_identifiers.add(candidate.package_identifier)
                    if is_new_discovery:
                        added_count += 1
                    else:
                        updated_count += 1
                except (SQLAlchemyError, CatalogueSyncError, ValueError, TypeError) as exc:
                    discovery.errors.append(self._safe_error("persist catalogue item", exc))

            complete = not discovery.errors
            if complete and discovery.reconcile_scope:
                existing_discoveries = await self.repository.list_discoveries_for_provider_family(
                    provider_id=provider_id,
                    family_id=family_id,
                )
                for item in existing_discoveries:
                    if item.provider_package_identifier in seen_identifiers or not item.is_available:
                        continue
                    if discovery.network_scope is not None and (
                        (item.provider_network_identifier or "").casefold()
                        != discovery.network_scope.casefold()
                    ):
                        continue
                    item.is_available = False
                    await self.repository.save(item)
                    if item.status != "mapped":
                        deactivated_count += 1
                existing_variants = await self.repository.list_variants_for_provider_family(
                    provider_id=provider_id,
                    family_id=family_id,
                )
                for variant in existing_variants:
                    if discovery.network_scope is not None and (
                        (variant.provider_network_identifier or "").casefold()
                        != discovery.network_scope.casefold()
                    ):
                        continue
                    if variant.provider_package_identifier in seen_identifiers or not variant.is_available:
                        continue
                    variant.is_available = False
                    variant.sync_status = "unavailable"
                    variant.last_synced_at = datetime.now(timezone.utc)
                    variant.sync_error = None
                    await self.repository.save(variant)
                    deactivated_count += 1

            run.added_count = added_count
            run.updated_count = updated_count
            run.deactivated_count = deactivated_count
            run.completed_at = datetime.now(timezone.utc)
            if not added_count and not updated_count:
                run.status = "failed"
                run.failure_code = "empty_catalogue"
                discovery.errors.append("no catalogue items were persisted")
            elif discovery.errors:
                run.status = "succeeded_with_errors"
                run.failure_code = None
            else:
                run.status = "succeeded"
                run.failure_code = None
            run.error_summary = self._summarize_errors(discovery.errors)
            await self.repository.save(run)
        return run

    async def _finish_failed(
        self,
        run_id: UUID,
        error_summary: str,
        *,
        failure_code: str | None = None,
    ) -> CatalogSyncRun:
        async with self.session.begin():
            run = await self.session.get(CatalogSyncRun, run_id)
            if run is None:
                raise CatalogueSyncError("catalogue sync run disappeared before completion")
            run.status = "failed"
            run.failure_code = failure_code
            run.completed_at = datetime.now(timezone.utc)
            run.error_summary = error_summary
            return await self.repository.save(run)

    def _default_provider_configuration_ready(self, provider_key: str, *, provider: Any) -> bool:
        if provider_key == "sogo":
            if not self._uses_default_sogo_provider:
                return True
        elif not self._uses_default_provider_manager:
            return True
        return runtime_configuration_status(
            provider_key,
            provider_environment=provider.environment,
            sogo_partner_approval_attested=bool(
                sogo_partner_approval_attestation_status(provider.metadata_payload)
            ),
        )["runtime_configuration_ready"]

    @staticmethod
    def _safe_error(operation: str, error: Exception) -> str:
        if isinstance(error, CatalogueSyncError):
            detail = str(error)
        elif isinstance(error, NoProviderAvailableError):
            detail = (
                "No enabled provider instance is available; verify its API key, base URL, "
                "and support for the requested catalogue operation."
            )
        elif isinstance(error, SogoProviderUnavailableError):
            detail = "Sogo is unavailable; verify its configured credentials and provider service status."
        else:
            detail = type(error).__name__
        return f"{operation}: {detail}"

    @staticmethod
    def _summarize_errors(errors: list[str]) -> str | None:
        if not errors:
            return None
        return "; ".join(dict.fromkeys(errors))[:4000]

    @staticmethod
    def _json_safe_scalar(value: Any) -> Any:
        if isinstance(value, (str, int, float, bool)) or value is None:
            return value
        return str(value)[:128]

    @staticmethod
    def _normalize_provider(provider_name: str) -> str:
        return normalize_provider_identifier(provider_name)
