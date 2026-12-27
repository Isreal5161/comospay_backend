from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any
from urllib.parse import urlparse
from uuid import UUID

from pydantic import SecretStr

from app.config.settings import Settings, settings
from app.utils.provider_identifiers import normalize_provider_identifier


_REQUIREMENTS: dict[str, tuple[tuple[str, str], ...]] = {
    "flutterwave": (
        ("FLUTTERWAVE_SECRET_KEY", "flutterwave_secret_key"),
    ),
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
        ("CLUBCONNECT_API_KEY", "clubconnect_api_key"),
        ("CLUBCONNECT_USER_ID", "clubconnect_user_id"),
        ("CLUBCONNECT_BASE_URL", "clubconnect_base_url"),
    ),
    "vtung": (
        ("VTUNG_API_KEY", "vtung_api_key"),
        ("VTUNG_BASE_URL", "vtung_base_url"),
    ),
}

_SUPPORTED_CATEGORIES = {
    "flutterwave": ["payment"],
    "aidapay": ["airtime", "data", "electricity", "tv"],
    "vtugate": ["airtime", "data", "electricity"],
    "sogo": ["gift_cards"],
    "clubconnect": [],
    "vtung": [],
}

_SERVICE_INTEGRATIONS: tuple[dict[str, Any], ...] = (
    {
        "code": "flutterwave",
        "name": "Flutterwave",
        "area": "Payments",
        "implementation_status": "implemented",
        "catalogue_retrieval_supported": False,
        "required_configuration": (("FLUTTERWAVE_SECRET_KEY", ("flutterwave_secret_key",)),),
        "capabilities": (
            "Payment initialization and verification",
            "Virtual-account provisioning",
            "Bank operations and transfers",
            "Payment and virtual-account webhooks",
        ),
        "unavailable_capabilities": (),
        "connection_test_supported": True,
        "configuration_notes": (
            "Configuration presence does not verify authentication or provider reachability.",
            "Webhook verification may require its separately configured webhook secret.",
        ),
    },
    {
        "code": "smtp",
        "name": "SMTP",
        "area": "Email",
        "implementation_status": "implemented",
        "catalogue_retrieval_supported": False,
        "required_configuration": (
            ("SMTP_HOST", ("smtp_host",)),
            ("SMTP_FROM_EMAIL or SMTP_USERNAME", ("smtp_from_email", "smtp_username")),
        ),
        "capabilities": ("Email delivery",),
        "unavailable_capabilities": (),
        "connection_test_supported": True,
        "configuration_notes": (
            "Configuration presence does not verify authentication or SMTP server reachability.",
            "The connection check uses STARTTLS and NOOP, authenticates when SMTP credentials are configured, and does not send email.",
        ),
    },
    {
        "code": "cloudinary",
        "name": "Cloudinary",
        "area": "Media storage",
        "implementation_status": "implemented",
        "catalogue_retrieval_supported": False,
        "required_configuration": (
            ("CLOUDINARY_CLOUD_NAME", ("cloudinary_cloud_name",)),
            ("CLOUDINARY_API_KEY", ("cloudinary_api_key",)),
            ("CLOUDINARY_API_SECRET", ("cloudinary_api_secret",)),
        ),
        "capabilities": ("Profile image upload", "Profile image deletion"),
        "unavailable_capabilities": (),
        "configuration_notes": (
            "Configuration presence does not verify authentication or Cloudinary reachability.",
        ),
    },
    {
        "code": "paystack",
        "name": "Paystack",
        "area": "Payments",
        "implementation_status": "unavailable",
        "required_configuration": (("PAYSTACK_SECRET_KEY", ("paystack_secret_key",)),),
        "capabilities": (),
        "unavailable_capabilities": ("Payment provider operations",),
        "configuration_notes": ("Configuration fields exist, but no Paystack adapter is wired into the backend.",),
    },
    {
        "code": "monnify",
        "name": "Monnify",
        "area": "Payments",
        "implementation_status": "unavailable",
        "required_configuration": (
            ("MONNIFY_API_KEY", ("monnify_api_key",)),
            ("MONNIFY_SECRET_KEY", ("monnify_secret_key",)),
        ),
        "capabilities": (),
        "unavailable_capabilities": ("Payment provider operations",),
        "configuration_notes": ("Configuration fields exist, but no Monnify adapter is wired into the backend.",),
    },
    {
        "code": "korapay",
        "name": "KoraPay",
        "area": "Payments",
        "implementation_status": "unavailable",
        "required_configuration": (("KORAPAY_SECRET_KEY", ("korapay_secret_key",)),),
        "capabilities": (),
        "unavailable_capabilities": ("Payment provider operations",),
        "configuration_notes": ("Configuration fields exist, but no KoraPay adapter is wired into the backend.",),
    },
    {
        "code": "termii",
        "name": "Termii",
        "area": "SMS",
        "implementation_status": "unavailable",
        "required_configuration": (("TERMII_API_KEY", ("termii_api_key",)),),
        "capabilities": (),
        "unavailable_capabilities": ("SMS delivery",),
        "configuration_notes": ("The backend has an SMS orchestration contract but no concrete Termii adapter.",),
    },
    {
        "code": "twilio",
        "name": "Twilio",
        "area": "SMS",
        "implementation_status": "unavailable",
        "required_configuration": (
            ("TWILIO_ACCOUNT_SID", ("twilio_account_sid",)),
            ("TWILIO_AUTH_TOKEN", ("twilio_auth_token",)),
        ),
        "capabilities": (),
        "unavailable_capabilities": ("SMS delivery",),
        "configuration_notes": ("The backend has an SMS orchestration contract but no concrete Twilio adapter.",),
    },
)


def _valid_http_url(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    parsed = urlparse(value.strip())
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _configured(value: Any) -> bool:
    if isinstance(value, SecretStr):
        return bool(value.get_secret_value().strip())
    return isinstance(value, str) and bool(value.strip())


def _secret_value(value: Any) -> str:
    if isinstance(value, SecretStr):
        return value.get_secret_value()
    return str(value).strip() if isinstance(value, str) else ""


def _normalized_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().rstrip("/")
    return normalized or None


def sogo_partner_approval_attestation_status(metadata_payload: str | None) -> dict[str, str]:
    if not isinstance(metadata_payload, str) or not metadata_payload.strip():
        return {}
    try:
        metadata = json.loads(metadata_payload)
    except json.JSONDecodeError:
        return {}
    if not isinstance(metadata, dict):
        return {}
    legacy_format = "sogo_partner_sell_approval_attestation" not in metadata
    if legacy_format:
        approval = metadata.get("sogo_partner_sell_approval")
    else:
        approval = metadata["sogo_partner_sell_approval_attestation"]
    if not isinstance(approval, dict):
        return {}
    attested_by = approval.get("attested_by") if not legacy_format else approval.get("confirmed_by")
    attested_at = approval.get("attested_at") if not legacy_format else approval.get("confirmed_at")
    evidence_reference = approval.get("evidence_reference")
    if not all(isinstance(value, str) and value.strip() for value in (
        attested_by,
        attested_at,
        evidence_reference,
    )):
        return {}
    try:
        UUID(attested_by)
        timestamp = datetime.fromisoformat(attested_at.replace("Z", "+00:00"))
    except ValueError:
        return {}
    if timestamp.tzinfo is None:
        return {}
    return {
        "attested_by": attested_by,
        "attested_at": attested_at,
        "evidence_reference": evidence_reference,
    }


def production_configuration_fingerprint(
    provider_identifier: str,
    *,
    settings_obj: Settings = settings,
) -> str:
    code = normalize_provider_identifier(provider_identifier)
    if code == "clubkonnect":
        code = "clubconnect"
    values: dict[str, str] = {}
    if code == "aidapay":
        values = {
            "endpoint": _normalized_url(settings_obj.aidapay_base_url) or "",
            "api_key": _secret_value(settings_obj.aidapay_api_key),
            "account_pin": _secret_value(settings_obj.aidapay_account_pin),
        }
    elif code == "vtugate":
        values = {
            "endpoint": _normalized_url(settings_obj.vtugate_base_url) or "",
            "api_key": _secret_value(settings_obj.vtugate_api_key),
        }
    elif code == "sogo":
        values = {
            "endpoint": _normalized_url(settings_obj.sogo_api_base_url) or "",
            "api_key": _secret_value(settings_obj.sogo_api_key),
        }
    elif code == "clubconnect":
        values = {
            "endpoint": _normalized_url(
                settings_obj.clubconnect_base_url
                or settings_obj.clubkonnect_base_url
            )
            or "",
            "api_key": _secret_value(
                settings_obj.clubconnect_api_key or settings_obj.clubkonnect_api_key
            ),
            "user_id": str(
                settings_obj.clubconnect_user_id or settings_obj.clubkonnect_user_id or ""
            ),
        }
    elif code == "smtp":
        values = {
            "host": str(settings_obj.smtp_host or "").strip(),
            "port": str(settings_obj.smtp_port),
            "username": str(settings_obj.smtp_username or "").strip(),
            "password": _secret_value(settings_obj.smtp_password),
            "from_email": str(settings_obj.smtp_from_email or "").strip(),
        }
    elif code == "flutterwave":
        base_url = settings_obj.flutterwave_base_url or settings_obj.flutterwave_api_url
        values = {
            "endpoint": _normalized_url(base_url) or "https://api.flutterwave.com/v3",
            "secret_key": _secret_value(settings_obj.flutterwave_secret_key),
        }
    payload = json.dumps({"provider": code, "values": values}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def service_integration_statuses(
    *,
    settings_obj: Settings = settings,
) -> list[dict[str, Any]]:
    statuses: list[dict[str, Any]] = []
    for integration in _SERVICE_INTEGRATIONS:
        missing = [
            label
            for label, attributes in integration["required_configuration"]
            if not any(_configured(getattr(settings_obj, attribute, None)) for attribute in attributes)
        ]
        if integration["code"] == "smtp":
            smtp_port = getattr(settings_obj, "smtp_port", None)
            if not isinstance(smtp_port, int) or smtp_port <= 0:
                missing.append("SMTP_PORT")
            username_configured = _configured(getattr(settings_obj, "smtp_username", None))
            password_configured = _configured(getattr(settings_obj, "smtp_password", None))
            if username_configured and not password_configured:
                missing.append("SMTP_PASSWORD")
            elif password_configured and not username_configured:
                missing.append("SMTP_USERNAME")
        if integration["code"] == "flutterwave":
            runtime = runtime_configuration_status(
                "flutterwave",
                settings_obj=settings_obj,
                provider_environment="production",
            )
            missing = runtime["missing_configuration"]

        statuses.append(
            {
                "code": integration["code"],
                "name": integration["name"],
                "area": integration["area"],
                "implementation_status": integration["implementation_status"],
                "configuration_ready": not missing,
                "catalogue_retrieval_supported": bool(
                    integration.get("catalogue_retrieval_supported", False)
                ),
                "missing_configuration": missing,
                "capabilities": list(integration["capabilities"]),
                "unavailable_capabilities": list(integration["unavailable_capabilities"]),
                "connection_test_supported": bool(integration.get("connection_test_supported", False)),
                "configuration_notes": list(integration["configuration_notes"]),
            }
        )
    return statuses


def runtime_configuration_status(
    provider_identifier: str,
    *,
    settings_obj: Settings = settings,
    provider_environment: str | None = None,
    sogo_partner_approval_attested: bool = False,
) -> dict[str, Any]:
    code = normalize_provider_identifier(provider_identifier)
    if code == "clubkonnect":
        code = "clubconnect"
    if code == "smtp":
        smtp_status = next(
            item for item in service_integration_statuses(settings_obj=settings_obj)
            if item["code"] == "smtp"
        )
        return {
            "runtime_configuration_ready": smtp_status["configuration_ready"],
            "production_endpoint_validated": (
                provider_environment != "sandbox" and smtp_status["configuration_ready"]
            ),
            "production_readiness_ready": (
                provider_environment == "production" and smtp_status["configuration_ready"]
            ),
            "provider_environment": provider_environment,
            "partner_approval_required": False,
            "sogo_partner_approval_attested": False,
            "missing_configuration": smtp_status["missing_configuration"],
            "configuration_notes": smtp_status["configuration_notes"],
            "sandbox_fallback_blocked": False,
            "unsupported_integration": False,
        }
    if code == "vtung":
        return {
            "runtime_configuration_ready": False,
            "production_endpoint_validated": False,
            "production_readiness_ready": False,
            "provider_environment": provider_environment,
            "partner_approval_required": False,
            "sogo_partner_approval_attested": False,
            "missing_configuration": [],
            "configuration_notes": [
                "VTU.ng is a placeholder; health-check and catalogue implementations are not available.",
            ],
            "sandbox_fallback_blocked": True,
            "unsupported_integration": True,
        }
    if code == "clubconnect":
        return {
            "runtime_configuration_ready": False,
            "production_endpoint_validated": False,
            "production_readiness_ready": False,
            "provider_environment": provider_environment,
            "partner_approval_required": False,
            "sogo_partner_approval_attested": False,
            "missing_configuration": ["CLUBCONNECT_REST_V1_CONTRACT"],
            "configuration_notes": [
                "ClubKonnect is unsupported until the official documented REST v1 contract is reconciled.",
                "CLUBCONNECT_* is canonical; legacy CLUBKONNECT_* endpoint and credential names are accepted, but do not enable the unverified adapter.",
            ],
            "sandbox_fallback_blocked": True,
            "unsupported_integration": True,
        }
    requirements = _REQUIREMENTS.get(code)
    if requirements is None:
        return {
            "runtime_configuration_ready": False,
            "production_endpoint_validated": False,
            "production_readiness_ready": False,
            "provider_environment": provider_environment,
            "partner_approval_required": False,
            "sogo_partner_approval_attested": False,
            "missing_configuration": ["Unsupported provider runtime configuration."],
            "configuration_notes": [],
            "sandbox_fallback_blocked": True,
            "unsupported_integration": True,
        }

    missing: list[str] = []
    endpoint_validated = True
    partner_approval_required = False
    sandbox_fallback_blocked = False
    for label, attribute in requirements:
        value = getattr(settings_obj, attribute, None)
        if attribute == "sogo_api_key":
            if not _configured(value):
                missing.append(label)
            configured_url = _normalized_url(getattr(settings_obj, "sogo_api_base_url", None))
            expected_url = (
                "https://sandbox.sogo.africa/v1"
                if provider_environment == "sandbox"
                else "https://api.sogo.africa/v1"
            )
            if configured_url is None:
                missing.append("SOGO_API_BASE_URL (must explicitly match the selected Sogo environment)")
                endpoint_validated = False
                sandbox_fallback_blocked = True
            elif configured_url != expected_url:
                missing.append("SOGO_API_BASE_URL (must match the selected Sogo environment)")
                endpoint_validated = False
                sandbox_fallback_blocked = True
            secret = _secret_value(value)
            expected_key_prefix = (
                "sogo_sk_test_"
                if provider_environment == "sandbox"
                else "sogo_sk_live_"
            )
            if secret and not secret.startswith(expected_key_prefix):
                environment_label = "sandbox" if provider_environment == "sandbox" else "live"
                missing.append(f"SOGO_API_KEY (must use the {environment_label} key prefix)")
                sandbox_fallback_blocked = True
            partner_approval_required = True
            if not sogo_partner_approval_attested:
                missing.append("SOGO_SELL_PARTNER_APPROVAL_ATTESTATION")
        elif code == "aidapay" and attribute == "aidapay_base_url":
            configured_url = _normalized_url(value)
            if configured_url is None:
                missing.append("AIDAPAY_BASE_URL")
                endpoint_validated = False
            elif configured_url != "https://aidapay.ng/api/v1":
                missing.append("AIDAPAY_BASE_URL (must match the documented apex production endpoint)")
                endpoint_validated = False
        elif code == "vtugate" and attribute == "vtugate_base_url":
            configured_url = _normalized_url(value)
            if configured_url is None:
                missing.append("VTUGATE_BASE_URL")
                endpoint_validated = False
            elif configured_url != "https://api.vtugate.com":
                missing.append("VTUGATE_BASE_URL (must match the documented production endpoint)")
                endpoint_validated = False
        elif code == "flutterwave" and attribute == "flutterwave_secret_key":
            secret = _secret_value(value)
            if not secret:
                missing.append(label)
            elif provider_environment == "sandbox" and "TEST" not in secret.upper():
                missing.append("FLUTTERWAVE_SECRET_KEY (must be a test secret key)")
            elif provider_environment != "sandbox" and "TEST" in secret.upper():
                missing.append("FLUTTERWAVE_SECRET_KEY (must be a live secret key)")
        elif attribute.endswith("_base_url") and value and not _valid_http_url(value):
            missing.append(label + " (must be an HTTP(S) URL)")
        elif not _configured(value):
            missing.append(label)

    if code == "flutterwave":
        configured_base = _normalized_url(
            getattr(settings_obj, "flutterwave_base_url", None)
            or getattr(settings_obj, "flutterwave_api_url", None)
        )
        if configured_base is not None and configured_base not in {
            "https://api.flutterwave.com",
            "https://api.flutterwave.com/v3",
        }:
            missing.append("FLUTTERWAVE_BASE_URL/FLUTTERWAVE_API_URL (must match the documented production host)")
            endpoint_validated = False
    if code in {"aidapay", "vtugate"} and provider_environment == "sandbox":
        missing.append("Sandbox endpoint configuration is not validated for this provider.")
        endpoint_validated = False

    notes: list[str] = [
        "The recorded environment must match the deployment-configured provider endpoint and credentials.",
    ]
    if code == "flutterwave":
        notes.append("The connection check uses the read-only bank-list endpoint and does not test payment or transfer operations.")
    elif code == "sogo":
        notes.append("The endpoint and API key must explicitly match the recorded environment; production never falls back to sandbox.")
        notes.append(
            "Sogo Sell API access requires an administrator attestation based on externally obtained partner approval; CosMozPay does not independently verify the evidence reference."
        )
        if sandbox_fallback_blocked:
            notes.append("Sandbox fallback is blocked for production readiness.")
    elif code == "aidapay":
        notes.append("The production endpoint must use the aidapay.ng apex host, not the www host.")
    elif code == "vtugate":
        notes.append("TV bouquet catalogue synchronization is not implemented.")
    if code in {"aidapay", "vtugate"} and provider_environment == "sandbox":
        notes.append("No sandbox endpoint contract is configured for this provider; production endpoints are not accepted as sandbox evidence.")
    return {
        "runtime_configuration_ready": not missing,
        "production_endpoint_validated": (
            endpoint_validated and provider_environment != "sandbox"
        ),
        "production_readiness_ready": (
            provider_environment == "production"
            and endpoint_validated
            and not missing
        ),
        "provider_environment": provider_environment,
        "missing_configuration": missing,
        "configuration_notes": notes,
        "partner_approval_required": partner_approval_required,
        "sogo_partner_approval_attested": (
            partner_approval_required and sogo_partner_approval_attested
        ),
        "sandbox_fallback_blocked": sandbox_fallback_blocked,
        "unsupported_integration": False,
    }


def catalogue_capability_status(
    provider_identifier: str,
    family_code: str,
    *,
    settings_obj: Settings = settings,
    provider_environment: str | None = None,
) -> dict[str, Any]:
    code = normalize_provider_identifier(provider_identifier)
    if code == "clubkonnect":
        code = "clubconnect"
    family = family_code.strip().lower()
    runtime = runtime_configuration_status(
        code,
        settings_obj=settings_obj,
        provider_environment=provider_environment,
    )
    supported = family in _SUPPORTED_CATEGORIES.get(code, [])
    return {
        **runtime,
        "supported_categories": list(_SUPPORTED_CATEGORIES.get(code, [])),
        "supported": supported,
    }
