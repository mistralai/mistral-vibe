"""Which platform credential one app-server connection authenticates with.

One provider per connection, decided by who connected and bound when the
connection initializes:

- a client that resolves its own tokens (Desktop) uses them;
- a Desktop connection without its own credential is refused with
  ``credential_unavailable`` — never reading the CLI keyring or an API key;
- a CLI client (``cli``, ``programmatic``, ``acp``) binds the persisted setup
  auth mechanism (``oidc`` or ``api_key``), falling back to the rollout flag
  when no setup choice has been persisted yet.

Once bound on a connection, rollout flag changes or another CLI's setup do not
silently switch that connection to a different mechanism. Only an explicit
setup action on that connection rebinds it.
"""

from __future__ import annotations

from functools import partial
from typing import Literal, cast

from vibe.app_server._connection_protocol import ClientInfo
from vibe.core.platform_auth import (
    ApiKeyPlatformCredentialProvider,
    PlatformCredentialIdentity,
    PlatformCredentialProvider,
    PlatformCredentialRequired,
    PlatformCredentialResult,
    PlatformCredentialTarget,
    TelemetryAuthMechanismSource,
)
from vibe.observability.logging import logger
from vibe.setup.auth._auth_mechanism import (
    AuthMechanism,
    AuthMechanismSource,
    ResolvedAuthMechanism,
    effective_cli_auth_mechanism,
    read_persisted_auth_mechanism,
    resolve_cli_auth_mechanism,
)
from vibe.setup.auth._oidc_tenant import OidcTenantResolver
from vibe.utils.keyring_reads import after_keyring_reads

_CLI_ENTRYPOINTS = frozenset({"cli", "programmatic", "acp"})
# How long a CLI connection's ``initialize`` waits for the keyring reads that
# decide its mechanism. The CLI gives the server 30 s to start and answer
# ``initialize`` (vibe-rs ``SPAWN_DEADLINE``, ``shared_server/elect.rs``), then
# runs a private server: this leaves a cold start half of it. Past it, the
# connection binds what a cold keyring answers.
CLI_MECHANISM_WAIT_SECONDS = 15.0
MISTRAL_API_KEY_ENV = "MISTRAL_API_KEY"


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
) -> PlatformCredentialProvider:
    if connection is not None:
        return connection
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
    ``oidc``) at initialization so rollout flag changes or concurrent setup
    changes in another connection/process never silently switch this
    connection's mechanism.

    The CLI OIDC provider is built once per connection (or per explicit
    rebind) and kept, so tokens the platform refused stay withheld for the
    connection's lifetime instead of one call. An API-key provider is still
    built afresh on every call, preserving operation-scoped key reads and
    rejection behavior.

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
        self._cli_oidc: PlatformCredentialProvider | None = None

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
        """Deliberately switch this CLI connection's bound authentication mechanism.

        Desktop and non-CLI connections ignore CLI setup mechanism changes:
        Desktop always keeps its own OIDC credential source. Returns the
        connection's bound CLI mechanism, or ``None`` when this connection is
        not CLI-bound.
        """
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
        return self._select(api_key_env_var)

    def known_cli_oidc_principals(self, *, include_unbound: bool = False) -> set[str]:
        from vibe.core.platform_auth import CachedPrincipal
        from vibe.setup.auth._cli_oidc_platform_credentials import (
            CliOidcPlatformCredentialProvider,
        )

        if isinstance(self._cli_oidc, CliOidcPlatformCredentialProvider):
            return self._cli_oidc.known_principals()
        if isinstance(self._cli_oidc, CachedPrincipal):
            principal = self._cli_oidc.cached_principal()
            return {principal} if principal is not None else set()
        if self.uses_cli_oidc() or (
            include_unbound
            and is_cli_connection(
                self._client, has_connection_credentials=self._connection is not None
            )
        ):
            return CliOidcPlatformCredentialProvider(self._tenants).known_principals()
        return set()

    def invalidate_cli_oidc(self) -> None:
        if self._cli_oidc is None:
            self._tenants.invalidate()
            return
        from vibe.setup.auth._cli_oidc_platform_credentials import (
            CliOidcPlatformCredentialProvider,
        )

        if isinstance(self._cli_oidc, CliOidcPlatformCredentialProvider):
            self._cli_oidc.invalidate()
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
    "ConnectionCredentialSelection",
    "DesktopCredentialUnavailable",
    "ResolvedAuthMechanism",
    "cli_process_credentials",
    "is_cli_connection",
    "select_platform_credentials",
    "uses_cli_oidc",
]
