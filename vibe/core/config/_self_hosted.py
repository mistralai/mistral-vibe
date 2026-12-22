from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable
from urllib.parse import urlsplit

from pydantic import HttpUrl, TypeAdapter, ValidationError

from vibe.core.config._defaults import (
    DEFAULT_MISTRAL_SERVER_URL,
    PUBLIC_REGIONAL_MISTRAL_API_HOSTS,
)
from vibe.core.config._external_monitoring import is_external_monitoring_disabled
from vibe.observability.logging import logger

if TYPE_CHECKING:
    from vibe.core.config.vibe_schema import VibeConfigSchema
    from vibe.core.platform_auth import PlatformCredentialProvider

_MISTRAL_DOMAIN = "mistral.ai"
_HTTP_URL_ADAPTER = TypeAdapter(HttpUrl)
_PUBLIC_API_HOSTS = frozenset({
    urlsplit(DEFAULT_MISTRAL_SERVER_URL).netloc,
    *PUBLIC_REGIONAL_MISTRAL_API_HOSTS,
})


def normalize_origin(value: str) -> str:
    origin = value.strip()
    if "://" not in origin:
        origin = f"https://{origin}"
    return origin.rstrip("/")


def is_valid_custom_domain(value: str) -> bool:
    # http:// is accepted on purpose so a console can be a local gateway
    # (e.g. http://localhost:8080); normalize_origin only upgrades scheme-less
    # inputs to https://, an explicit scheme is always respected.
    origin = value.strip()
    if "://" not in origin and ":/" in origin:
        return False
    try:
        _HTTP_URL_ADAPTER.validate_python(normalize_origin(origin))
    except ValidationError:
        return False
    return True


def self_hosted_console(console_base_url: str) -> str | None:
    """The console's origin when it is a URL off ``mistral.ai``. ``None`` for
    the consoles Mistral hosts, Private Cloud ones included, and for a value
    that is not a URL.

    Browser sign-in and the switch for crash reports and experiments both
    decide from it, so they always agree on which consoles are self-hosted.
    """
    if not is_valid_custom_domain(console_base_url):
        return None
    console = normalize_origin(console_base_url)
    return None if _self_hosted_host(console) is None else console


def self_hosted_host(config: VibeConfigSchema) -> str | None:
    """The host of the self-hosted deployment Vibe calls Mistral through: the
    Mistral provider's ``api_base`` host when it is neither ``mistral.ai`` nor
    one of its subdomains (SaaS, regional, private cloud), else the host of a
    self-hosted ``console_base_url``. ``None`` on Mistral's servers.

    The console counts on its own: an on-prem user's ``api_base`` can still be
    the default one until the tenant's address is known.
    """
    provider = config.get_mistral_provider()
    if provider is not None and (
        (host := _self_hosted_host(provider.api_base)) is not None
    ):
        return host
    console = self_hosted_console(config.console_base_url)
    return None if console is None else _self_hosted_host(console)


def is_mistral_host(url: str) -> bool:
    """Whether *url* is on ``mistral.ai`` or one of its subdomains."""
    return _self_hosted_host(url) is None


def is_public_mistral_api(api_base: str) -> bool:
    """Whether *api_base* is Mistral's public API over HTTPS:
    ``api.mistral.ai`` or a public regional host. A self-hosted server, a
    private cloud one, and the server a sign-in moved a session to are not.
    """
    try:
        parts = urlsplit(api_base.strip())
    except ValueError:
        return False
    netloc = parts.netloc.lower().removesuffix(":443")
    return parts.scheme == "https" and netloc in _PUBLIC_API_HOSTS


def _self_hosted_host(api_base: str) -> str | None:
    try:
        host = urlsplit(api_base.strip()).hostname
    except ValueError:
        return api_base
    if not host:
        return api_base
    domain = host.rstrip(".")
    if domain == _MISTRAL_DOMAIN or domain.endswith(f".{_MISTRAL_DOMAIN}"):
        return None
    return host


def skips_console_account_reads(
    config: VibeConfigSchema, sign_in_api_base: str | None
) -> bool:
    """Whether the console's account, billing and tenant reads are skipped:
    the connection signed in to an API off ``mistral.ai`` (an on-prem server
    the sign-in moved the session to), or ``console_base_url`` is
    self-hosted. Such a server serves none of them, and the console URL may
    still be ``console.mistral.ai``, which must not get its credential.

    Narrower than ``self_hosted_host``, on purpose: a tenant on Mistral's
    servers under its own API domain, with no sign-in, and a Connected
    Private Cloud sign-in (``api.<tenant>.dc.mistral.ai``) both keep reading
    their plan from ``console.mistral.ai``. ``self_hosted_host`` instead
    decides what is sent to Mistral's own services (experiments, crash
    reports), and ``self_hosted_console`` which console a browser sign-in
    uses.

    A console off ``mistral.ai`` on a provider with
    ``browser_auth_allow_origin_rewrite`` keeps its reads: that setting,
    computed at sign-in when the browser console's origin differs from its
    API's, is taken as a split-horizon proxy (such as SAP Cloud Connector) in
    front of Mistral's console, by product decision. It does not prove whose
    console is behind it, so a self-hosted console on another host than its
    API keeps its old, unanswered reads. A sign-in to a server off
    ``mistral.ai`` still skips them.
    """
    if sign_in_api_base is not None and not is_mistral_host(sign_in_api_base):
        return True
    provider = config.get_mistral_provider()
    if provider is not None and provider.browser_auth_allow_origin_rewrite:
        return False
    return self_hosted_console(config.console_base_url) is not None


class SignInApi(Protocol):
    """The API a sign-in's token is for."""

    @property
    def api_base(self) -> str: ...


@runtime_checkable
class SignedInCredential(Protocol):
    """A credential that knows the server its sign-in belongs to, as a
    Desktop connection's does. ``vibe.app_server``'s ``SignedInServer``
    narrows it to its full endpoints; this is the one definition.
    """

    def sign_in_endpoints(self) -> SignInApi | None: ...


def skips_console_reads(
    config: VibeConfigSchema, credential: PlatformCredentialProvider | None
) -> bool:
    """``skips_console_account_reads`` for the server ``credential`` signed
    in to, if it names one: the credential the console would be read with.
    """
    endpoints = (
        credential.sign_in_endpoints()
        if isinstance(credential, SignedInCredential)
        else None
    )
    return skips_console_account_reads(
        config, endpoints.api_base if endpoints is not None else None
    )


def experiments_allowed(config: VibeConfigSchema) -> bool:
    """Whether *config* lets Vibe ask GrowthBook: external monitoring is not
    disabled by the host, telemetry and the A/B opt-in are on, and the
    deployment is not self-hosted.
    """
    return (
        not is_external_monitoring_disabled()
        and config.enable_telemetry
        and config.experiments.enable
        and self_hosted_host(config) is None
    )


def crash_reports_allowed(config: VibeConfigSchema) -> bool:
    """Whether *config* lets Vibe send crash reports to Mistral's Sentry."""
    return (
        not is_external_monitoring_disabled()
        and config.enable_telemetry
        and self_hosted_host(config) is None
    )


def log_self_hosted_services(config: VibeConfigSchema) -> None:
    """Say in ``vibe.log`` that a self-hosted deployment turns off GrowthBook
    and Sentry, so a missing experiment or crash report can be explained.
    """
    # A warning so the line reaches vibe.log at the default level.
    if (host := self_hosted_host(config)) is not None:
        logger.warning(
            "Self-hosted deployment (%s): experiments and crash reports are off", host
        )


def transcription_server(api_base: str) -> str | None:
    """The realtime transcription server for a Mistral provider on
    ``api_base``: its host and port over WebSocket. ``None`` keeps the
    built-in address (see ``speech_server``).
    """
    if (server := speech_server(api_base)) is None:
        return None
    if server.startswith("https://"):
        return f"wss://{server.removeprefix('https://')}"
    return f"ws://{server.removeprefix('http://')}"


def speech_server(api_base: str) -> str | None:
    """The speech server for a Mistral provider on ``api_base``: its scheme,
    host and port, without its path. ``None`` keeps the built-in address: no
    HTTP host, or a public regional host, whose voice stays on
    ``api.mistral.ai``.
    """
    try:
        parts = urlsplit(api_base.strip())
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        return None
    if (parts.hostname or "") in PUBLIC_REGIONAL_MISTRAL_API_HOSTS:
        return None
    return f"{parts.scheme}://{parts.netloc}"
