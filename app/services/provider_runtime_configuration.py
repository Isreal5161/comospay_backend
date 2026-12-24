from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

from pydantic import SecretStr

from app.config.settings import Settings, settings
from app.utils.provider_identifiers import normalize_provider_identifier


_REQUIREMENTS: dict[str, tuple[tuple[str, str], ...]] = {
    "aidapay": (
        ("AIDAPAY_API_KEY", "aidapay_api_key"),
        ("AIDAPAY_BASE_URL", "aidapay_base_url"),
        ("AIDAPAY_ACCOUNT_PIN", "aidapay_account_pin"),
    ),
    "vtugate": (
        ("VTUGATE_API_KEY", "vtugate_api_key"),
        ("VTUGATE_BASE_URL", "vtugate_base_url"),
    ),
    "sogo": (
        ("SOGO_API_KEY", "sogo_api_key"),
    ),
    "clubconnect": (
        ("CLUBKONNECT_API_KEY", "clubconnect_api_key"),
        ("CLUBKONNECT_USER_ID", "clubconnect_user_id"),
        ("CLUBKONNECT_BASE_URL", "clubconnect_base_url"),
    ),
}

_SUPPORTED_CATEGORIES = {
    "aidapay": ["airtime", "data", "electricity", "tv"],
    "vtugate": ["airtime", "data", "electricity"],
    "sogo": ["gift_cards"],
    "clubconnect": [],
}


def _valid_http_url(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    parsed = urlparse(value.strip())
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _configured(value: Any) -> bool:
    if isinstance(value, SecretStr):
        return bool(value.get_secret_value().strip())
    return isinstance(value, str) and bool(value.strip())


def runtime_configuration_status(
    provider_identifier: str,
    *,
    settings_obj: Settings = settings,
) -> dict[str, Any]:
    code = normalize_provider_identifier(provider_identifier)
    if code == "clubkonnect":
        code = "clubconnect"
    requirements = _REQUIREMENTS.get(code)
    if requirements is None:
        return {
            "runtime_configuration_ready": False,
            "missing_configuration": ["Unsupported provider runtime configuration."],
            "configuration_notes": [],
        }

    missing: list[str] = []
    for label, attribute in requirements:
        value = getattr(settings_obj, attribute, None)
        if attribute == "clubconnect_api_key" and not _configured(value):
            value = getattr(settings_obj, "clubkonnect_api_key", None)
        elif attribute == "clubconnect_user_id" and not _configured(value):
            value = getattr(settings_obj, "clubkonnect_user_id", None)
        elif attribute == "clubconnect_base_url" and not _configured(value):
            value = getattr(settings_obj, "clubkonnect_base_url", None)
        if attribute == "sogo_api_key":
            configured_url = getattr(settings_obj, "sogo_api_base_url", None)
            if configured_url and configured_url not in {
                "https://api.sogo.africa/v1",
                "https://sandbox.sogo.africa/v1",
            }:
                missing.append("SOGO_API_BASE_URL (must be the documented live or sandbox endpoint)")
        elif attribute.endswith("_base_url") and value and not _valid_http_url(value):
            missing.append(label + " (must be an HTTP(S) URL)")
        elif not _configured(value):
            missing.append(label)

    notes: list[str] = [
        "The recorded environment must match the deployment-configured provider endpoint and credentials."
    ]
    if code == "sogo" and not _configured(getattr(settings_obj, "sogo_api_base_url", None)):
        notes.append("Sogo uses its existing sandbox base URL default when no URL is configured.")
    if code == "clubconnect":
        notes.append("ClubKonnect catalogue synchronization remains deferred.")
    return {
        "runtime_configuration_ready": not missing,
        "missing_configuration": missing,
        "configuration_notes": notes,
    }


def catalogue_capability_status(
    provider_identifier: str,
    family_code: str,
    *,
    settings_obj: Settings = settings,
) -> dict[str, Any]:
    code = normalize_provider_identifier(provider_identifier)
    if code == "clubkonnect":
        code = "clubconnect"
    family = family_code.strip().lower()
    runtime = runtime_configuration_status(code, settings_obj=settings_obj)
    supported = family in _SUPPORTED_CATEGORIES.get(code, [])
    return {
        **runtime,
        "supported_categories": list(_SUPPORTED_CATEGORIES.get(code, [])),
        "supported": supported,
    }
