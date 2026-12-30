"""Which platform credential one app-server connection authenticates with.

One provider per connection, decided by who connected and bound when the
connection initializes:

- a client that resolves its own tokens (Desktop) uses them;
- a Desktop connection without its own credential is refused with
  ``credential_unavailable`` — never reading the CLI keyring or an API key;
- a CLI client (``cli``, ``programmatic``, ``acp``) binds the persisted setup
  auth mechanism (``oidc`` or ``api_key``), defaulting to OIDC when an OIDC
  client registration exists and no setup choice has been persisted yet.

Once bound on a connection, another CLI's setup does not silently switch that
connection to a different mechanism. Only an explicit setup action on that
connection rebinds it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Literal, cast

from vibe.app_server._connection_protocol import ClientInfo
from vibe.core.platform_auth import (
    ApiKeyPlatformCredentialProvider,
    AuthTelemetry,
    AuthTelemetryProvider,
    CachedPrincipal,
    KeyringCredential,
    PlatformCredentialIdentity,
    PlatformCredentialProvider,
    PlatformCredentialRequired,
    PlatformCredentialResult,
    PlatformCredentialSnapshot,
    PlatformCredentialTarget,
    TelemetryAuthMechanismSource,
)
from vibe.observability.logging import logger
from vibe.setup.auth._auth_mechanism import (
    AuthMechanism,
    AuthMechanismSource,
    ResolvedAuthMechanism,
    effective_cli_auth_mechanism,
    env_auth_mechanism_override,
    read_persisted_auth_mechanism,
    read_persisted_auth_mechanism_with_source,
    resolve_cli_auth_mechanism,
)
from vibe.setup.auth._oidc_tenant import OidcTenantResolver
from vibe.utils.keyring_reads import after_keyring_reads
from vibe.utils.session_environment import session_variables

if TYPE_CHECKING:
    from vibe.setup.auth._cli_oidc_platform_credentials import (
        CliOidcPlatformCredentialProvider,
    )
from vibe.setup.auth._oidc_config import oidc_enabled

_CLI_ENTRYPOINTS = frozenset({"cli", "programmatic", "acp"})
# How long a CLI connection's ``initialize`` waits for the keyring reads that
# decide its mechanism. The CLI gives the server 30 s to start and answer
# ``initialize`` (vibe-rs ``SPAWN_DEADLINE``, ``shared_server/elect.rs``), then
# runs a private server: this leaves a cold start half of it. Past it, the
# connection binds what a cold keyring answers.
CLI_MECHANISM_WAIT_SECONDS = 15.0
MISTRAL_API_KEY_ENV = "MISTRAL_API_KEY"


@dataclass(frozen=True, slots=True)
class AuthTelemetrySnapshot:
    """The selected auth mechanism and the presence of its actual credential.

    OIDC presence is unknown only when ``oidc_presence_applicable`` is true;
    otherwise the connection has no extension OIDC provider to read.
    """

    telemetry: AuthTelemetry | None
    selected_credential_presence: bool | None
    oidc_credential_presence: bool | None = None
    oidc_presence_applicable: bool = False


def _is_mistral_env_var(api_key_env_var: str) -> bool:
    return (api_key_env_var or MISTRAL_API_KEY_ENV) == MISTRAL_API_KEY_ENV


def uses_cli_oidc(
    client: ClientInfo | None,
    api_key_env_var: str,
    *,
    mechanism: AuthMechanism | None = None,
) -> bool:
    if not _is_cli(client) or not _is_mistral_env_var(api_key_env_var):
        return False
    entrypoint = client.entrypoint if client is not None else None
    resolved = (
        mechanism
        if mechanism is not None
        else effective_cli_auth_mechanism(entrypoint=entrypoint)
    )
    return resolved is AuthMechanism.OIDC


def select_platform_credentials(
    *,
    client: ClientInfo | None,
    connection: PlatformCredentialProvider | None,
    tenants: OidcTenantResolver,
    api_key_env_var: str,
    cli_mechanism: AuthMechanism | None = None,
    cli_mechanism_source: AuthMechanismSource | None = None,
    extension_prefer_oidc: bool | None = None,
) -> PlatformCredentialProvider:
    if connection is not None:
        return connection
    if _uses_extension_credentials(client, api_key_env_var):
        from vibe.setup.auth._cli_oidc_platform_credentials import (
            CliOidcPlatformCredentialProvider,
        )

        # The VS Code extension authenticates with its persisted API key while
        # unmigrated (and always on custom/on-prem consoles or explicit
        # ``VIBE_AUTH_MECHANISM=api_key`` overrides), and prefers its OIDC
        # session first on public Mistral SaaS once ``auth_mechanism.json``
        # records an explicit ``oidc`` choice so a leftover shell or
        # unremovable key cannot hijack a migrated user back to API-key mode.
        return ExtensionCredentialProvider(
            ApiKeyPlatformCredentialProvider(api_key_env_var, bypass_oidc=True),
            CliOidcPlatformCredentialProvider(tenants),
            prefer_oidc=extension_prefer_oidc,
        )
    if client is not None and client.entrypoint == "desktop":
        return DesktopCredentialUnavailable()
    mechanism_source: TelemetryAuthMechanismSource | None = (
        cast(TelemetryAuthMechanismSource, cli_mechanism_source.value)
        if _is_cli(client)
        and _is_mistral_env_var(api_key_env_var)
        and cli_mechanism_source is not None
        else None
    )
    if uses_cli_oidc(client, api_key_env_var, mechanism=cli_mechanism):
        from vibe.setup.auth._cli_oidc_platform_credentials import (
            CliOidcPlatformCredentialProvider,
        )

        return CliOidcPlatformCredentialProvider(
            tenants, mechanism_source=mechanism_source
        )
    # Both CLI connections bound to API-key mode and non-CLI/non-Desktop
    # connections read API-key sources directly (``bypass_oidc=True``) so
    # CLI OIDC mode neither hijacks an API-key CLI connection nor blocks a
    # non-CLI client from reading its own API key, while never touching the
    # CLI OIDC session.
    return ApiKeyPlatformCredentialProvider(
        api_key_env_var,
        bypass_oidc=not _is_cli(client) or cli_mechanism is AuthMechanism.API_KEY,
        mechanism_source=mechanism_source,
    )


def _has_extension_key_fallback(environ: Mapping[str, str] | None = None) -> bool:
    env = session_variables() if environ is None else environ
    raw = env.get("VIBE_EXTENSION_KEY_FALLBACK", "")
    return raw.strip().lower() in {"1", "true"}


def is_vscode_extension_connection(
    client: ClientInfo | None,
    *,
    has_connection_credentials: bool = False,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Whether a connection is the VS Code extension without host-provided
    connection credentials.

    Recognizes both the dedicated ``"vscode"`` entrypoint and the transitional
    ``1.30.x`` ``"desktop"`` + ``VIBE_EXTENSION_KEY_FALLBACK`` pairing.
    Electron Desktop (``"desktop"`` without ``VIBE_EXTENSION_KEY_FALLBACK``)
    is never matched.
    """
    if has_connection_credentials or client is None:
        return False
    if client.entrypoint == "vscode":
        return True
    return client.entrypoint == "desktop" and _has_extension_key_fallback(environ)


def _uses_extension_credentials(
    client: ClientInfo | None, api_key_env_var: str
) -> bool:
    if not _is_mistral_env_var(api_key_env_var) or not oidc_enabled():
        return False
    return is_vscode_extension_connection(client)


def _uses_extension_oidc(api_key_env_var: str) -> bool:
    """A transitional ``desktop`` connection riding the sign-in surface the
    Vibe extension sets up: older extension builds (``1.30.x``) declare
    ``clientInfo.entrypoint: "desktop"`` and spawn their app server with
    ``VIBE_EXTENSION_KEY_FALLBACK``, which nothing else sets. Newer builds
    declare ``clientInfo.entrypoint: "vscode"`` directly.
    """
    if (api_key_env_var or MISTRAL_API_KEY_ENV) != MISTRAL_API_KEY_ENV:
        return False
    return oidc_enabled() and _has_extension_key_fallback()


def _oidc_target_allowed(
    base_url: str | None, *, require_public_saas: bool, check_api_key_override: bool
) -> bool:
    """Whether active OIDC settings and environment permit OIDC for ``base_url``."""
    from vibe.setup.auth._cli_oidc_platform_credentials import destination_allowed
    from vibe.setup.auth._oidc_config import OidcConfig, OidcError
    from vibe.setup.auth.onboarding_context import pinned_console_url_from_env

    env = session_variables()
    if (
        check_api_key_override
        and env_auth_mechanism_override(environ=env) is AuthMechanism.API_KEY
    ) or pinned_console_url_from_env(environ=env) is not None:
        return False
    try:
        oidc_config = OidcConfig.from_env()
    except OidcError:
        return False
    if require_public_saas:
        from vibe.core.config._defaults import DEFAULT_MISTRAL_SERVER_URL

        if oidc_config.audience.rstrip("/") != DEFAULT_MISTRAL_SERVER_URL:
            return False
    if base_url is None:
        return True
    return destination_allowed(oidc_config, base_url)


def _resolve_extension_prefer_oidc(
    *,
    mechanism: AuthMechanism | None = None,
    mechanism_source: AuthMechanismSource | None = None,
) -> bool:
    """Decide once whether a VS Code extension provider prefers OIDC first.

    Honors ``VIBE_AUTH_MECHANISM=api_key`` unconditionally. Otherwise requires
    an explicit ``AuthMechanism.OIDC`` choice — either supplied by an explicit
    rebind on the connection or read once from ``auth_mechanism.json``.
    """
    if env_auth_mechanism_override() is AuthMechanism.API_KEY:
        return False
    if mechanism is not None:
        return mechanism is AuthMechanism.OIDC and (
            mechanism_source is None or mechanism_source is AuthMechanismSource.EXPLICIT
        )
    persisted = read_persisted_auth_mechanism_with_source()
    return (
        persisted is not None
        and persisted.mechanism is AuthMechanism.OIDC
        and persisted.source is AuthMechanismSource.EXPLICIT
    )


class ExtensionCredentialProvider:
    """The VS Code extension's credential provider.

    Precedence (bound once at provider construction so concurrent CLI setup in
    another process never silently flips an open VS Code connection):
    - When bound to explicit OIDC (``auth_mechanism.json`` held explicit
      ``oidc`` at init or this connection explicitly selected OIDC), with no
      ``VIBE_AUTH_MECHANISM=api_key`` override, and the target is public
      Mistral SaaS, OIDC takes precedence so a leftover shell or unremovable
      API key cannot hijack a migrated user back to API-key mode.
    - Otherwise (unmigrated extension users with no explicit persisted
      ``oidc``, explicit ``VIBE_AUTH_MECHANISM=api_key`` overrides, or
      custom/on-prem/MAIS consoles), the persisted API key takes precedence
      with OIDC only as a fallback when no API key resolves.

    Rejections route to whichever provider minted the observed credential.
    """

    def __init__(
        self,
        api_key: ApiKeyPlatformCredentialProvider,
        oidc: CliOidcPlatformCredentialProvider,
        *,
        prefer_oidc: bool | None = None,
    ) -> None:
        self._api_key = api_key
        self._oidc = oidc
        self._prefer_oidc = (
            _resolve_extension_prefer_oidc() if prefer_oidc is None else prefer_oidc
        )

    def _prefers_oidc_first(self, base_url: str | None = None) -> bool:
        if not self._prefer_oidc:
            return False
        return _oidc_target_allowed(
            base_url, require_public_saas=True, check_api_key_override=False
        )

    def _allows_oidc_fallback(self, base_url: str | None = None) -> bool:
        """Whether OIDC fallback is permitted under the active environment and target."""
        return _oidc_target_allowed(
            base_url, require_public_saas=False, check_api_key_override=True
        )

    def prefers_oidc_for(self, base_url: str | None = None) -> bool:
        """Whether OIDC takes precedence over API-key auth for ``base_url``."""
        return self._prefers_oidc_first(base_url)

    async def resolve(
        self, target: PlatformCredentialTarget
    ) -> PlatformCredentialResult:
        if self._prefers_oidc_first(target.base_url):
            return await self._oidc.resolve(target)
        result = await self._api_key.resolve(target)
        if isinstance(result, PlatformCredentialSnapshot) and result.kind == "api_key":
            return result
        if not self._allows_oidc_fallback(target.base_url):
            return result
        return await self._oidc.resolve(target)

    async def reject(
        self,
        target: PlatformCredentialTarget,
        *,
        observed: PlatformCredentialIdentity,
        reason: Literal["http_unauthorized"],
    ) -> PlatformCredentialResult:
        if observed.cache_namespace.startswith("api_key:"):
            return await self._api_key.reject(target, observed=observed, reason=reason)
        return await self._oidc.reject(target, observed=observed, reason=reason)

    def has_credential(self) -> bool:
        if self._prefers_oidc_first():
            return self._oidc.has_credential() or self._api_key.has_credential()
        if self._api_key.has_credential():
            return True
        return self._allows_oidc_fallback() and self._oidc.has_credential()

    def auth_telemetry_snapshot(
        self, base_url: str | None = None
    ) -> AuthTelemetrySnapshot:
        """Describe the credential ``resolve`` would use, not just any fallback."""
        prefers_oidc = self._prefers_oidc_first(base_url)
        allows_oidc = prefers_oidc or self._allows_oidc_fallback(base_url)
        oidc_presence = self._oidc.credential_presence() if allows_oidc else None
        if prefers_oidc:
            selected_presence = oidc_presence
        else:
            api_key_presence = self._api_key.credential_presence()
            if api_key_presence is True:
                selected_presence = True
            elif not allows_oidc:
                selected_presence = api_key_presence
            elif api_key_presence is False:
                selected_presence = oidc_presence
            else:
                selected_presence = True if oidc_presence is True else None
        telemetry = self._auth_telemetry(base_url)
        return AuthTelemetrySnapshot(
            telemetry=telemetry,
            selected_credential_presence=selected_presence,
            oidc_credential_presence=oidc_presence,
            oidc_presence_applicable=allows_oidc,
        )

    def auth_telemetry_for(self, base_url: str) -> AuthTelemetry | None:
        return self._auth_telemetry(base_url)

    def auth_telemetry(self) -> AuthTelemetry | None:
        return self._auth_telemetry(None)

    def _auth_telemetry(self, base_url: str | None) -> AuthTelemetry | None:
        if self._prefers_oidc_first(base_url):
            return AuthTelemetry(
                auth_mechanism="oidc",
                auth_mechanism_source="explicit",
                credential_source="cli_oidc",
            )
        api_key_telemetry = self._api_key.auth_telemetry()
        if api_key_telemetry is not None:
            return api_key_telemetry
        if self._allows_oidc_fallback(base_url) and self._oidc.has_credential():
            return self._oidc.auth_telemetry()
        return None

    def cached_principal_for(self, base_url: str) -> str | None:
        return self._cached_principal(base_url)

    def cached_principal(self) -> str | None:
        return self._cached_principal(None)

    def _cached_principal(self, base_url: str | None) -> str | None:
        if self._prefers_oidc_first(base_url):
            return self._oidc.cached_principal()
        principal = self._api_key.cached_principal()
        if principal is not None:
            return principal
        if not self._allows_oidc_fallback(base_url):
            return None
        return self._oidc.cached_principal()

    def known_oidc_principals(self) -> set[str]:
        return self._oidc.known_principals()

    def invalidate_oidc(self) -> None:
        """Withhold the borrowed OIDC session's tokens on this connection."""
        self._oidc.invalidate()


class DesktopCredentialUnavailable:
    """A Desktop connection that did not offer its sign-in. The API key in the
    environment may be another environment's, so none is sent.
    """

    async def resolve(
        self, target: PlatformCredentialTarget
    ) -> PlatformCredentialResult:
        del target
        return PlatformCredentialRequired(reason="credential_unavailable")

    async def reject(
        self,
        target: PlatformCredentialTarget,
        *,
        observed: PlatformCredentialIdentity,
        reason: Literal["http_unauthorized"],
    ) -> PlatformCredentialResult:
        del target, observed, reason
        return PlatformCredentialRequired(reason="credential_unavailable")

    def has_credential(self) -> bool:
        return False

    def cached_principal(self) -> str | None:
        return None


def _is_cli(client: ClientInfo | None) -> bool:
    return client is not None and client.entrypoint in _CLI_ENTRYPOINTS


def is_cli_connection(
    client: ClientInfo | None, *, has_connection_credentials: bool = False
) -> bool:
    """Whether a connection is CLI-bound (a CLI entrypoint without
    host-provided connection credentials).
    """
    return not has_connection_credentials and _is_cli(client)


async def await_cli_mechanism_reads(
    client: ClientInfo | None, *, has_connection_credentials: bool
) -> None:
    """Before a CLI connection binds its mechanism: await the keyring reads
    deciding it that an app server's loop left to a thread
    (``after_keyring_reads``), so a cold keyring never binds a guess for the
    connection's lifetime; up to ``CLI_MECHANISM_WAIT_SECONDS``. Nothing for
    any other connection.
    """
    if not is_cli_connection(
        client, has_connection_credentials=has_connection_credentials
    ):
        return
    entrypoint = client.entrypoint if client is not None else None
    await after_keyring_reads(
        partial(resolve_cli_auth_mechanism, entrypoint=entrypoint),
        timeout=CLI_MECHANISM_WAIT_SECONDS,
    )


class ConnectionCredentialSelection:
    """One connection's ``PlatformCredentialFactory``.

    Binds the connection's CLI authentication mechanism (``api_key`` or
    ``oidc``) — and, for VS Code extension connections, whether OIDC takes
    precedence over API-key auth — at initialization so rollout flag changes or
    concurrent setup changes in another connection/process never silently
    switch this connection's mechanism.

    The CLI OIDC provider is built once per connection (or per explicit
    rebind) and kept, so tokens the platform refused stay withheld for the
    connection's lifetime instead of one call. The extension's provider is
    kept the same way: its borrowed OIDC session must retain its
    withheld/refreshed state across calls, or a token the platform just
    refused is sent again and the no-re-refresh window never applies. An
    API-key provider is still built afresh on every call, preserving
    operation-scoped key reads and rejection behavior.

    An explicit setup change on this connection calls :meth:`select_mechanism`
    to rebind this connection deliberately without affecting other connections.
    """

    def __init__(
        self,
        *,
        client: ClientInfo | None,
        connection: PlatformCredentialProvider | None,
        tenants: OidcTenantResolver,
        cli_mechanism: AuthMechanism | None = None,
        cli_mechanism_source: AuthMechanismSource | None = None,
    ) -> None:
        self._client = client
        self._connection = connection
        self._tenants = tenants
        self._cli_mechanism: AuthMechanism | None = None
        self._cli_mechanism_source: AuthMechanismSource | None = None
        self._extension_prefer_oidc: bool | None = None
        if is_cli_connection(client, has_connection_credentials=connection is not None):
            if cli_mechanism is not None:
                self._cli_mechanism = cli_mechanism
                self._cli_mechanism_source = cli_mechanism_source
            else:
                entrypoint = client.entrypoint if client is not None else None
                resolved = resolve_cli_auth_mechanism(entrypoint=entrypoint)
                if (
                    resolved.mechanism is AuthMechanism.API_KEY
                    and read_persisted_auth_mechanism() is AuthMechanism.OIDC
                ):
                    logger.info(
                        "Using explicit %s environment variable instead of persisted "
                        "OIDC for this connection",
                        MISTRAL_API_KEY_ENV,
                    )
                self._cli_mechanism = resolved.mechanism
                self._cli_mechanism_source = resolved.source
        elif is_vscode_extension_connection(
            client, has_connection_credentials=connection is not None
        ):
            self._extension_prefer_oidc = _resolve_extension_prefer_oidc()
        self._cli_oidc: PlatformCredentialProvider | None = None
        self._extension: PlatformCredentialProvider | None = None

    @property
    def cli_mechanism(self) -> AuthMechanism | None:
        """The CLI auth mechanism bound to this connection, if it is a CLI connection."""
        return self._cli_mechanism

    @property
    def cli_mechanism_source(self) -> AuthMechanismSource | None:
        """How this CLI connection's bound auth mechanism was decided, if known."""
        return self._cli_mechanism_source

    def uses_cli_oidc(self, api_key_env_var: str = MISTRAL_API_KEY_ENV) -> bool:
        """Whether this connection uses the CLI OIDC mechanism for ``api_key_env_var``."""
        return (
            self._connection is None
            and self._cli_mechanism is AuthMechanism.OIDC
            and _is_mistral_env_var(api_key_env_var)
        )

    def select_mechanism(self, mechanism: AuthMechanism) -> AuthMechanism | None:
        """Deliberately switch this CLI or VS Code connection's auth binding.

        Electron Desktop and host-credentialed connections ignore CLI setup
        mechanism changes: Desktop always keeps its own OIDC credential source.
        VS Code extension connections drop their cached extension provider so
        the updated persisted mechanism takes effect immediately and migration
        cleanup/rollback receives the bound mechanism.
        """
        if is_vscode_extension_connection(
            self._client, has_connection_credentials=self._connection is not None
        ):
            self._extension_prefer_oidc = _resolve_extension_prefer_oidc(
                mechanism=mechanism, mechanism_source=AuthMechanismSource.EXPLICIT
            )
            self._extension = None
            return mechanism
        if not is_cli_connection(
            self._client, has_connection_credentials=self._connection is not None
        ):
            return None
        if (
            self._cli_mechanism is not mechanism
            or self._cli_mechanism_source is not AuthMechanismSource.EXPLICIT
        ):
            self._cli_mechanism = mechanism
            self._cli_mechanism_source = AuthMechanismSource.EXPLICIT
            self._cli_oidc = None
        return self._cli_mechanism

    async def prepare_session_open(self) -> None:
        if self.uses_cli_oidc() or self._uses_extension(MISTRAL_API_KEY_ENV):
            from vibe.setup.auth._oidc_credentials import forget_cached_oidc_sign_out

            await forget_cached_oidc_sign_out()

    def _uses_extension(self, api_key_env_var: str) -> bool:
        """Whether this connection uses ``ExtensionCredentialProvider``."""
        return self._connection is None and _uses_extension_credentials(
            self._client, api_key_env_var
        )

    def rebind_cli_mechanism(
        self, resolved: ResolvedAuthMechanism | None = None
    ) -> AuthMechanism | None:
        """Apply a re-resolved CLI auth mechanism to this connection and drop
        any cached CLI OIDC provider. Callers sharing an ``OidcTenantResolver``
        invalidate it once at the host level.

        Desktop and connection-credentialed clients are unaffected. Returns the
        new bound CLI mechanism, or ``None`` when this connection is not
        CLI-bound.
        """
        if is_vscode_extension_connection(
            self._client, has_connection_credentials=self._connection is not None
        ):
            self._extension_prefer_oidc = (
                _resolve_extension_prefer_oidc(
                    mechanism=resolved.mechanism, mechanism_source=resolved.source
                )
                if resolved is not None
                else _resolve_extension_prefer_oidc()
            )
            self._extension = None
            return None
        if not is_cli_connection(
            self._client, has_connection_credentials=self._connection is not None
        ):
            return None
        entrypoint = self._client.entrypoint if self._client is not None else None
        binding = (
            resolved
            if resolved is not None
            else resolve_cli_auth_mechanism(entrypoint=entrypoint)
        )
        self._cli_mechanism = binding.mechanism
        self._cli_mechanism_source = binding.source
        self._cli_oidc = None
        return self._cli_mechanism

    def __call__(self, api_key_env_var: str) -> PlatformCredentialProvider:
        if self.uses_cli_oidc(api_key_env_var):
            if self._cli_oidc is None:
                self._cli_oidc = self._select(api_key_env_var)
            return self._cli_oidc
        if self._uses_extension(api_key_env_var):
            if self._extension is None:
                self._extension = self._select(api_key_env_var)
            return self._extension
        return self._select(api_key_env_var)

    def known_cli_oidc_principals(self, *, include_unbound: bool = False) -> set[str]:
        from vibe.setup.auth._cli_oidc_platform_credentials import (
            CliOidcPlatformCredentialProvider,
        )

        if isinstance(self._cli_oidc, CliOidcPlatformCredentialProvider):
            return self._cli_oidc.known_principals()
        if isinstance(self._cli_oidc, CachedPrincipal):
            principal = self._cli_oidc.cached_principal()
            return {principal} if principal is not None else set()
        if isinstance(self._extension, ExtensionCredentialProvider):
            return self._extension.known_oidc_principals()
        if self.uses_cli_oidc() or (
            include_unbound
            and (
                is_cli_connection(
                    self._client,
                    has_connection_credentials=self._connection is not None,
                )
                or is_vscode_extension_connection(
                    self._client,
                    has_connection_credentials=self._connection is not None,
                )
            )
        ):
            return CliOidcPlatformCredentialProvider(self._tenants).known_principals()
        return set()

    def current_auth_telemetry(
        self, api_key_env_var: str, base_url: str | None = None
    ) -> AuthTelemetrySnapshot | None:
        """Non-secret auth metadata and presence for the selected credential."""
        selected = self(api_key_env_var)
        if isinstance(selected, ExtensionCredentialProvider):
            return selected.auth_telemetry_snapshot(base_url)
        telemetry = (
            selected.auth_telemetry()
            if isinstance(selected, AuthTelemetryProvider)
            else None
        )
        if isinstance(selected, KeyringCredential):
            presence = selected.credential_presence()
        elif isinstance(selected, CachedPrincipal):
            presence = selected.has_credential()
        else:
            presence = None
        return AuthTelemetrySnapshot(
            telemetry=telemetry, selected_credential_presence=presence
        )

    def invalidate_cli_oidc(self) -> None:
        cached = self._cli_oidc if self._cli_oidc is not None else self._extension
        if cached is None:
            self._tenants.invalidate()
            return
        from vibe.setup.auth._cli_oidc_platform_credentials import (
            CliOidcPlatformCredentialProvider,
        )

        if isinstance(cached, CliOidcPlatformCredentialProvider):
            cached.invalidate()
        elif isinstance(cached, ExtensionCredentialProvider):
            cached.invalidate_oidc()
        else:
            self._tenants.invalidate()

    def _select(self, api_key_env_var: str) -> PlatformCredentialProvider:
        return select_platform_credentials(
            client=self._client,
            connection=self._connection,
            tenants=self._tenants,
            api_key_env_var=api_key_env_var,
            cli_mechanism=self._cli_mechanism,
            cli_mechanism_source=self._cli_mechanism_source,
            extension_prefer_oidc=self._extension_prefer_oidc,
        )


def cli_process_credentials(api_key_env_var: str) -> PlatformCredentialProvider:
    """The selection for a CLI process's own clients (``vibe-acp`` audio),
    which run outside any app-server connection.
    """
    from vibe.core.platform_auth._mistral import default_platform_credentials

    return default_platform_credentials(api_key_env_var)


__all__ = [
    "MISTRAL_API_KEY_ENV",
    "AuthMechanism",
    "AuthMechanismSource",
    "AuthTelemetrySnapshot",
    "ConnectionCredentialSelection",
    "DesktopCredentialUnavailable",
    "ExtensionCredentialProvider",
    "ResolvedAuthMechanism",
    "cli_process_credentials",
    "is_cli_connection",
    "is_vscode_extension_connection",
    "select_platform_credentials",
    "uses_cli_oidc",
]
