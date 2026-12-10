"""The endpoints of the server a Desktop connection signed in to.

Desktop lends its ID token for one audience only, the API of the server it
signed in to, and says which at ``initialize``
(``PlatformCredentialsCapability.audience``). On another server's API the
token is refused, so a session of that connection calls that API, and reads
its org config from the matching chat host. The endpoints go in each
session's override layer, in memory: ``config.toml`` is shared with Vibe CLI
and with other accounts, and is never written. A CLI connection declares no
audience and keeps its config as it is.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlsplit, urlunsplit

from vibe.core.config import VibeConfigSchema, build_default_orchestrator
from vibe.core.config._defaults import (
    DEFAULT_MISTRAL_API_ENV_KEY,
    DEFAULT_MISTRAL_SERVER_URL,
    DEFAULT_VIBE_BASE_URL,
    PUBLIC_REGIONAL_MISTRAL_API_HOSTS,
)
from vibe.core.config._vibe_base_url import (
    resolve_vibe_base_url,
    vibe_base_url_from_api_base,
)
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.config.layers.overrides import OverridesLayer
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.platform_auth import PlatformCredentialFactory, PlatformCredentialTarget
from vibe.core.types import Backend
from vibe.observability.logging import logger
from vibe.setup.auth._oidc_config import (
    OidcError,
    registered_audience_alias,
    validate_oidc_url,
)

_REASON = "sign-in-endpoints"
_PUBLIC_API_HOSTS = frozenset({
    urlsplit(DEFAULT_MISTRAL_SERVER_URL).netloc,
    *PUBLIC_REGIONAL_MISTRAL_API_HOSTS,
})


@dataclass(frozen=True, slots=True)
class SignInEndpoints:
    """The API origin a sign-in's token is issued for, and the chat origin
    that serves its org config, when the API host names one (``api.X`` gives
    ``chat.X``).
    """

    audience: str
    vibe_base_url: str | None

    @property
    def origin(self) -> str:
        return self.audience.rstrip("/")

    @property
    def api_base(self) -> str:
        return f"{self.origin}/v1"

    @property
    def is_public_api(self) -> bool:
        return _on_public_api(self.api_base)

    def audience_for(self, target: PlatformCredentialTarget) -> str | None:
        """The audience to ask Desktop for on ``target``: this sign-in's, as
        Desktop spelled it, for its API and its chat host; ``None`` for any
        other host, a registered alias (its own rule, with its issuer check,
        comes first), or a target that names its own audience.
        """
        if target.audience is not None:
            return None
        parts = urlsplit(target.base_url)
        host = urlunsplit((parts.scheme, parts.netloc, "", "", ""))
        if host not in {self.origin, self.vibe_base_url}:
            return None
        return None if registered_audience_alias(host) is not None else self.audience

    @classmethod
    def from_audience(cls, audience: str | None) -> SignInEndpoints | None:
        """``None`` for no audience, or one that is not an HTTPS origin (HTTP
        on loopback, as for any OIDC URL).
        """
        if audience is None:
            return None
        origin = audience.rstrip("/")
        try:
            validate_oidc_url(origin)
            path = urlsplit(origin).path
        except (OidcError, ValueError):
            path = None
        if path != "":
            logger.warning("Ignoring the sign-in audience %r: not an origin", audience)
            return None
        # Kept as Desktop spelled it: it lends the token for that exact
        # string only, trailing slash included.
        return cls(audience, vibe_base_url_from_api_base(origin))


@runtime_checkable
class SignedInServer(Protocol):
    """A credential that knows the server its sign-in belongs to."""

    def sign_in_endpoints(self) -> SignInEndpoints | None: ...


def sign_in_endpoints(
    credentials: PlatformCredentialFactory | None,
) -> SignInEndpoints | None:
    """The endpoints of the connection's sign-in; ``None`` without one."""
    if credentials is None:
        return None
    try:
        selected = credentials(DEFAULT_MISTRAL_API_ENV_KEY)
    except Exception:
        logger.debug("No credential to read the sign-in server from", exc_info=True)
        return None
    return (
        selected.sign_in_endpoints() if isinstance(selected, SignedInServer) else None
    )


async def build_session_orchestrator(
    overrides: dict[str, Any] | None = None,
    *,
    harness_files: HarnessFilesManager | None = None,
    credentials: PlatformCredentialFactory | None = None,
) -> ConfigOrchestrator[VibeConfigSchema]:
    """``build_default_orchestrator``, with the endpoints of the connection's
    sign-in in the override layer. Every build a session or a host read keeps
    goes through here, so a cached build has them whoever built it first.
    """
    orchestrator = await build_default_orchestrator(
        overrides, harness_files=harness_files
    )
    await apply_sign_in_endpoints(orchestrator, sign_in_endpoints(credentials))
    return orchestrator


async def apply_sign_in_endpoints(
    orchestrator: ConfigOrchestrator[VibeConfigSchema],
    endpoints: SignInEndpoints | None,
) -> None:
    """Point the Mistral providers still on Mistral's public API, and a chat
    URL still on ``chat.mistral.ai``, at the signed-in server.

    Only Mistral's public endpoints move: a provider or chat URL set to any
    other host, or a provider with ``preserve_api_base``, is the user's
    choice and stays. Writes the session's override layer only.

    A moved provider is copied whole, as the layers merge providers by name:
    an edit to it in ``config.toml`` reaches the sessions built after it, not
    the ones already open.
    """
    if endpoints is None or _on_public_api(endpoints.api_base):
        return
    moved = [
        provider.model_copy(update={"api_base": endpoints.api_base}).model_dump(
            mode="json"
        )
        for provider in orchestrator.config.providers
        if provider.backend is Backend.MISTRAL
        and not provider.preserve_api_base
        and _on_public_api(provider.api_base)
    ]
    failures: list[BaseException] = []
    for provider in moved:
        failures += await orchestrator.upsert_field(
            "/providers",
            key_field="name",
            value=provider,
            reason=_REASON,
            target_layer=OverridesLayer.NAME,
        )
    chat_moved = endpoints.vibe_base_url is not None and _chat_left_on_mistral(
        orchestrator.config, endpoints.vibe_base_url
    )
    if chat_moved and endpoints.vibe_base_url is not None:
        failures += await orchestrator.set_field(
            "/vibe_base_url",
            endpoints.vibe_base_url,
            reason=_REASON,
            target_layer=OverridesLayer.NAME,
        )
    if failures:
        logger.warning(
            "Could not point the session at the signed-in server: %s", failures[0]
        )
    elif moved or chat_moved:
        logger.info(
            "Session endpoints follow the sign-in providers=%s api_base=%s "
            "vibe_base_url=%s",
            [provider["name"] for provider in moved],
            endpoints.api_base,
            resolve_vibe_base_url(orchestrator.config),
        )


def _chat_left_on_mistral(config: VibeConfigSchema, signed_in_chat: str) -> bool:
    """Whether the chat URL still names ``chat.mistral.ai``: resolved, or in
    the raw field that some readers take as is (remote plugins), once the
    moved providers already resolve it to the signed-in server's chat host.
    """
    resolved = resolve_vibe_base_url(config).rstrip("/")
    if resolved == DEFAULT_VIBE_BASE_URL:
        return True
    return (
        resolved == signed_in_chat.rstrip("/")
        and config.vibe_base_url.rstrip("/") == DEFAULT_VIBE_BASE_URL
    )


def _on_public_api(api_base: str) -> bool:
    try:
        parts = urlsplit(api_base.strip())
    except ValueError:
        return False
    netloc = parts.netloc.lower().removesuffix(":443")
    return parts.scheme == "https" and netloc in _PUBLIC_API_HOSTS


__all__ = [
    "SignInEndpoints",
    "SignedInServer",
    "apply_sign_in_endpoints",
    "build_session_orchestrator",
    "sign_in_endpoints",
]
