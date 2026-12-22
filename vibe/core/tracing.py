from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import urlparse, urlsplit

from vibe.core.config import DEFAULT_MISTRAL_SERVER_URL
from vibe.core.config._defaults import PUBLIC_REGIONAL_MISTRAL_API_HOSTS
from vibe.utils.http import get_server_url_from_api_base

if TYPE_CHECKING:
    from vibe.core.config import ProviderConfig

VIBE_AGENT_NAME = "mistral-vibe"
MISTRAL_OTEL_PATH = "/telemetry"
DEFAULT_OTEL_ENDPOINT = f"{DEFAULT_MISTRAL_SERVER_URL}{MISTRAL_OTEL_PATH}"
EXTRA_STRICT_REDACTION_SENSITIVE_KEYS: frozenset[str] = frozenset({
    "gen_ai.system_instructions"
})
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _normalize_url(url: str) -> tuple[str, str, int | None, str] | None:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if not scheme or not host:
        return None
    if port == _DEFAULT_PORTS.get(scheme):
        port = None
    return (scheme, host, port, parts.path.rstrip("/"))


def _url_origin(url: str) -> tuple[str, str, int | None] | None:
    normalized = _normalize_url(url)
    return normalized[:3] if normalized is not None else None


def get_default_otel_server_url(mistral_provider: ProviderConfig | None) -> str:
    if mistral_provider is None:
        return DEFAULT_MISTRAL_SERVER_URL
    server_url = get_server_url_from_api_base(mistral_provider.api_base)
    if server_url is None:
        return DEFAULT_MISTRAL_SERVER_URL
    if urlparse(server_url).hostname in PUBLIC_REGIONAL_MISTRAL_API_HOSTS:
        return DEFAULT_MISTRAL_SERVER_URL
    return server_url
