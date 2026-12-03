from __future__ import annotations

import re


_PROVIDER_ALIASES = {
    "clubkonnect": "clubconnect",
}

_PROVIDER_DISPLAY_NAMES = {
    "aidapay": "AidaPay",
    "clubconnect": "ClubKonnect",
    "sogo": "Sogo",
    "vtugate": "VTUGate",
    "vtung": "VTU.ng",
}


def normalize_provider_identifier(value: str) -> str:
    normalized = re.sub(r"[^a-z0-9]", "", value.casefold())
    return _PROVIDER_ALIASES.get(normalized, normalized)


def provider_display_name(value: str) -> str:
    normalized = normalize_provider_identifier(value)
    return _PROVIDER_DISPLAY_NAMES.get(normalized, value.strip())
