from __future__ import annotations

import re
from typing import Any

from app.integrations.airtime.exceptions import (
    NoProviderAvailableError,
    ProviderTemporaryFailure,
    ProviderUnavailableError,
)
from app.integrations.airtime.registry import ProviderRegistry, build_vtu_provider_registry


class ProviderManager:
    """Execute VTU operations with automatic provider failover."""

    def __init__(self, *, registry: ProviderRegistry | None = None) -> None:
        self.registry = registry or build_vtu_provider_registry()

    def get_enabled_providers(self) -> list[Any]:
        """Retrieve provider instances that are enabled by credential availability."""
        return self.registry.get_enabled_providers()

    async def execute(
        self,
        operation: str,
        *,
        preferred_provider: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Attempt providers in priority order until one succeeds."""
        providers = self.get_enabled_providers()
        if preferred_provider is not None:
            requested_name = self.normalize_provider_name(preferred_provider)
            providers = [
                provider
                for provider in providers
                if self.normalize_provider_name(provider.name) == requested_name
            ]
        if not providers:
            if preferred_provider is not None:
                raise NoProviderAvailableError(
                    f"Requested provider '{preferred_provider}' is not enabled."
                )
            raise NoProviderAvailableError("No enabled providers are configured.")

        last_error: Exception | None = None

        for provider in providers:
            provider_operation = getattr(provider, operation, None)
            if provider_operation is None:
                continue

            try:
                result = await provider_operation(**kwargs)
                return {"provider": provider.name, "data": result}
            except NotImplementedError:
                # Skip providers that declare the operation but intentionally do not implement it.
                continue
            except (ProviderUnavailableError, ProviderTemporaryFailure) as exc:
                last_error = exc
                continue

        if last_error is not None:
            raise NoProviderAvailableError(str(last_error)) from last_error

        raise NoProviderAvailableError("No enabled provider supports the requested operation.")

    @staticmethod
    def normalize_provider_name(name: str) -> str:
        normalized = re.sub(r"[^a-z0-9]", "", name.casefold())
        if normalized == "clubkonnect":
            return "clubconnect"
        return normalized
