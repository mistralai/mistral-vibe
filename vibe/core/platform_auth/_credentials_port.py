from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import Literal, Protocol, runtime_checkable
from urllib.parse import unquote_to_bytes, urlsplit, urlunsplit

type PlatformCredentialKind = Literal["api_key", "oauth_access_token", "oidc_id_token"]
type TelemetryAuthMechanism = Literal["oidc", "api_key"]
type TelemetryAuthMechanismSource = Literal[
    "explicit", "inferred", "default", "unknown"
]
type TelemetryCredentialSource = Literal[
    "cli_oidc",
    "desktop_oidc",
    "os_keyring",
    "vibe_home_env_file",
    "process_env",
    "session",
]


@dataclass(frozen=True, slots=True)
class AuthTelemetry:
    """Non-secret authentication metadata attached to telemetry events."""

    auth_mechanism: TelemetryAuthMechanism
    auth_mechanism_source: TelemetryAuthMechanismSource | None = None
    credential_source: TelemetryCredentialSource | None = None


@runtime_checkable
class AuthTelemetryProvider(Protocol):
    """Optional non-secret auth telemetry snapshot on a credential provider."""

    def auth_telemetry(self) -> AuthTelemetry | None: ...


# A user token refused again right after a successful refresh. The platform
# answers the same bare 401 when the client's sign-in is retired (update Vibe)
# and when the user lost access (sign in again), so the message offers both.
UNAUTHORIZED_AFTER_REFRESH_MESSAGE = (
    "Vibe couldn't authenticate you. Update Vibe or sign in again."
)


class ConflictingAuthMechanismError(ValueError):
    """A per-run Mistral API key was supplied while the connection uses OIDC."""

    def __init__(self, env_var: str) -> None:
        self.env_var = env_var
        super().__init__(
            f"Conflicting authentication configuration: per-run credential {env_var} "
            "cannot be used while OIDC authentication is active. Remove the per-run "
            "API key or switch authentication setup to API-key mode."
        )


def is_mistral_platform_host(api_base: str) -> bool:
    """Whether ``api_base`` targets a Mistral-owned host (``*.mistral.ai`` or
    the configured OIDC audience / first-party web origins such as staging).
    """
    from vibe.core.config._self_hosted import _self_hosted_host

    if _self_hosted_host(api_base) is None:
        return True
    from vibe.setup.auth._cli_oidc_platform_credentials import destination_allowed
    from vibe.setup.auth._oidc_config import OidcConfig, OidcError

    try:
        config = OidcConfig.from_env()
    except OidcError:
        return False
    return destination_allowed(config, api_base)


def conflicting_oidc_api_key(
    env_var: str,
    *,
    selected: PlatformCredentialProvider,
    run_keys: Mapping[str, str] | None,
) -> ConflictingAuthMechanismError | None:
    """Return ``ConflictingAuthMechanismError`` when an explicit per-run
    Mistral key conflicts with an OIDC-configured connection, else ``None``.

    Shared by session start (``_runtime.py``) and model credential resolution
    (``_provider_credentials.py``) so both layers agree on what counts as a
    conflict: any non-API-key (OIDC) connection rejects an explicit per-run
    ``credentials`` override for the Mistral key. An explicit shell/editor
    ``MISTRAL_API_KEY`` env var instead overrides persisted OIDC at CLI/ACP
    mechanism resolution time (``effective_cli_auth_mechanism``), while Desktop
    and already OIDC-bound connections ignore ambient shell env.
    """
    from vibe.core.platform_auth._api_key import ApiKeyPlatformCredentialProvider

    if isinstance(selected, ApiKeyPlatformCredentialProvider):
        return None
    conflict_env_var = env_var or "MISTRAL_API_KEY"
    if run_keys and run_keys.get(conflict_env_var):
        return ConflictingAuthMechanismError(conflict_env_var)
    return None


@dataclass(frozen=True, slots=True)
class PlatformCredentialIdentity:
    """Non-secret identity of one resolved credential snapshot."""

    kind: PlatformCredentialKind
    cache_namespace: str
    revision: str


@dataclass(frozen=True, slots=True)
class PlatformCredentialTarget:
    """The first-party platform destination a credential may authorize."""

    base_url: str
    audience: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "base_url", _normalize_base_url(self.base_url))


@dataclass(frozen=True, slots=True)
class PlatformCredentialSnapshot:
    """Immutable authorization material resolved for one outbound request.

    ``cache_namespace`` is a stable, non-secret provider identity. ``revision``
    is opaque to consumers, collision-resistant within that namespace, and must
    change whenever the effective credential changes. ``principal`` is a
    non-secret key for the account and tenant the credential acts for: stable
    across token refreshes, so caches key on it instead of on the token.
    """

    kind: PlatformCredentialKind
    headers: Mapping[str, str] = field(repr=False)
    cache_namespace: str
    revision: str
    expires_at: datetime | None = None
    source: str | None = None
    principal: str | None = None

    def __post_init__(self) -> None:
        if not self.cache_namespace:
            raise ValueError("Credential cache namespace must not be empty")
        if not self.revision:
            raise ValueError("Credential revision must not be empty")
        object.__setattr__(self, "headers", MappingProxyType(dict(self.headers)))

    @property
    def identity(self) -> PlatformCredentialIdentity:
        return PlatformCredentialIdentity(
            kind=self.kind, cache_namespace=self.cache_namespace, revision=self.revision
        )

    @property
    def cache_key(self) -> str:
        """What a credential-keyed cache uses: the principal, else the revision."""
        return f"{self.cache_namespace}:{self.principal or self.revision}"

    @property
    def follows_redirects(self) -> bool:
        """Only API keys may follow a redirect; a user token stays on its origin."""
        return self.kind == "api_key"


@dataclass(frozen=True, slots=True)
class PlatformCredentialRequired:
    reason: Literal[
        "missing",
        "expired",
        "rejected",
        "invalid",
        "reauthentication_required",
        "transient",
        # A user token was refused again right after a successful refresh.
        "unauthorized_after_refresh",
        # The client owns the sign-in but lent none to this connection.
        "credential_unavailable",
    ]
    observed_revision: str | None = None


type PlatformCredentialResult = PlatformCredentialSnapshot | PlatformCredentialRequired


class PlatformCredentialProvider(Protocol):
    async def resolve(
        self, target: PlatformCredentialTarget
    ) -> PlatformCredentialResult: ...

    async def reject(
        self,
        target: PlatformCredentialTarget,
        *,
        observed: PlatformCredentialIdentity,
        reason: Literal["http_unauthorized"],
    ) -> PlatformCredentialResult: ...


@dataclass(frozen=True, slots=True)
class ResolvedCredentialProvider:
    """Pin cache lookup and request send to the same resolved credential."""

    target: PlatformCredentialTarget
    snapshot: PlatformCredentialSnapshot
    source: PlatformCredentialProvider

    async def resolve(
        self, target: PlatformCredentialTarget
    ) -> PlatformCredentialResult:
        # A request under the pinned URL carries its credential; base URLs end in "/".
        if target.audience != self.target.audience or not target.base_url.startswith(
            self.target.base_url
        ):
            return PlatformCredentialRequired(reason="invalid")
        return self.snapshot

    async def reject(
        self,
        target: PlatformCredentialTarget,
        *,
        observed: PlatformCredentialIdentity,
        reason: Literal["http_unauthorized"],
    ) -> PlatformCredentialResult:
        return await self.source.reject(target, observed=observed, reason=reason)

    def auth_telemetry(self) -> AuthTelemetry | None:
        return auth_telemetry_for(self.source, self.target.base_url)


@runtime_checkable
class CachedPrincipal(Protocol):
    """What a provider knows without network or refresh, for hot paths."""

    def has_credential(self) -> bool:
        """Whether a credential is held at all (a key, a stored sign-in)."""
        ...

    def cached_principal(self) -> str | None:
        """The principal ``resolve`` would report; ``None`` when not known
        yet, and the caller then reads and writes no cache.
        """
        ...


@runtime_checkable
class TargetCachedPrincipal(Protocol):
    """A ``CachedPrincipal`` whose principal depends on the target URL."""

    def cached_principal_for(self, base_url: str) -> str | None: ...


@runtime_checkable
class TargetAuthTelemetryProvider(Protocol):
    """An ``AuthTelemetryProvider`` whose metadata depends on the target URL."""

    def auth_telemetry_for(self, base_url: str) -> AuthTelemetry | None: ...


def cached_principal_for(
    credentials: PlatformCredentialProvider, base_url: str
) -> str | None:
    """Cached principal for ``base_url``, preferring target-aware providers."""
    if isinstance(credentials, TargetCachedPrincipal):
        return credentials.cached_principal_for(base_url)
    if isinstance(credentials, CachedPrincipal):
        return credentials.cached_principal()
    return None


def auth_telemetry_for(
    credentials: PlatformCredentialProvider, base_url: str
) -> AuthTelemetry | None:
    """Auth telemetry for ``base_url``, preferring target-aware providers."""
    if isinstance(credentials, TargetAuthTelemetryProvider):
        return credentials.auth_telemetry_for(base_url)
    if isinstance(credentials, AuthTelemetryProvider):
        return credentials.auth_telemetry()
    return None


@runtime_checkable
class KeyringCredential(Protocol):
    """A ``CachedPrincipal`` whose credential is read from the OS keyring,
    which may not tell whether one is stored.
    """

    def credential_presence(self) -> bool | None:
        """``has_credential``, but ``None`` when it cannot be told: the
        keyring's read has not answered yet (an app server's loop leaves it
        to a thread) or failed, or the settings that say which credential to
        read are invalid. ``False`` only when none is stored for the current
        settings, for a caller that acts on a sign-out.
        """
        ...


type PlatformCredentialFactory = Callable[[str], PlatformCredentialProvider]
"""The provider for a Mistral provider's ``api_key_env_var``."""


def _normalize_base_url(value: str) -> str:
    # ProviderConfig.api_base is intentionally a plain string, so validate its
    # trust boundary here before it can select where authorization is attached.
    parsed = urlsplit(value)
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("Platform base URL has an invalid port") from exc
    if parsed.scheme not in {"http", "https"} or parsed.hostname is None:
        raise ValueError("Platform base URL must be an HTTP(S) origin and path")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Platform base URL must be an HTTP(S) origin and path")
    if parsed.query or parsed.fragment:
        raise ValueError("Platform base URL must be an HTTP(S) origin and path")
    if _path_has_ambiguous_segments(parsed.path):
        raise ValueError("Platform base URL contains an ambiguous path")
    path = f"{parsed.path.rstrip('/')}/"
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def _path_has_ambiguous_segments(raw_path: str | bytes) -> bool:
    """Reject path spellings intermediaries may decode into another route."""
    path_bytes = raw_path if isinstance(raw_path, bytes) else raw_path.encode()
    for raw_segment in path_bytes.split(b"/"):
        segment = unquote_to_bytes(raw_segment)
        while True:
            if segment in {b".", b".."} or b"/" in segment or b"\\" in segment:
                return True
            decoded = unquote_to_bytes(segment)
            if decoded == segment:
                break
            segment = decoded
    return False


__all__ = [
    "UNAUTHORIZED_AFTER_REFRESH_MESSAGE",
    "AuthTelemetry",
    "AuthTelemetryProvider",
    "CachedPrincipal",
    "ConflictingAuthMechanismError",
    "KeyringCredential",
    "PlatformCredentialFactory",
    "PlatformCredentialIdentity",
    "PlatformCredentialKind",
    "PlatformCredentialProvider",
    "PlatformCredentialRequired",
    "PlatformCredentialResult",
    "PlatformCredentialSnapshot",
    "PlatformCredentialTarget",
    "TargetAuthTelemetryProvider",
    "TargetCachedPrincipal",
    "TelemetryAuthMechanism",
    "TelemetryAuthMechanismSource",
    "TelemetryCredentialSource",
    "auth_telemetry_for",
    "cached_principal_for",
    "conflicting_oidc_api_key",
    "is_mistral_platform_host",
]
