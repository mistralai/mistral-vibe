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
import os
from typing import TYPE_CHECKING, Literal, cast

from vibe.app_server._connection_protocol import ClientInfo
from vibe.core.platform_auth import (
    ApiKeyPlatformCredentialProvider,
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
    read_persisted_auth_mechanism,
    resolve_cli_auth_mechanism,
)
from vibe.setup.auth._oidc_tenant import OidcTenantResolver
from vibe.utils.keyring_reads import after_keyring_reads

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
        if _uses_extension_oidc(api_key_env_var):
            from vibe.setup.auth._cli_oidc_platform_credentials import (
                CliOidcPlatformCredentialProvider,
            )

            # The extension authenticates with its own persisted API key —
            # exactly the method the old ACP agent used — and only falls to
            # the borrowed OIDC session when no key resolves. Its key
            # provider bypasses the CLI OIDC refusal so the persisted key
            # always wins over the OIDC session.
            return ExtensionCredentialProvider(
                ApiKeyPlatformCredentialProvider(api_key_env_var, bypass_oidc=True),
                CliOidcPlatformCredentialProvider(tenants),
            )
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


def _uses_extension_oidc(api_key_env_var: str) -> bool:
    """A desktop connection riding the sign-in surface the Vibe extension sets
    up: the extension spawns its app server with the CLI OIDC flag on and its
    own key-fallback gate, a pair nothing else sets, and its delegated sign-in
    persists its tokens in the OIDC store this provider reads. The key
    fallback covers an OIDC session that is missing or expired beyond refresh,
    not just an empty store.

    Detection keys on that spawned-process env pair, never on the machine's
    persisted CLI mechanism: the legacy probe infers ``api_key`` from a
    ``MISTRAL_API_KEY`` in ``.env`` — exactly the extension's own setup, test
    harness included — and that must not flip the extension's app server to
    ``DesktopCredentialUnavailable``, refusing the very key the extension
    persists. The OIDC flag alone does not qualify: leaked into another
    desktop client's environment it must not turn the CLI user's token into
    that client's credential.

    The pair is the interim identity: the extension declares
    ``clientInfo.entrypoint: "desktop"`` (not ``"acp"``, whose credential
    rules it must avoid), so recognition keys on the spawn env pair until
    VEXT-412 gives the extension its own ``"vscode"`` entrypoint, after
    which ``clientInfo`` replaces this environment sniffing.
    """
    if (api_key_env_var or MISTRAL_API_KEY_ENV) != MISTRAL_API_KEY_ENV:
        return False
    return oidc_enabled() and (
        os.environ.get("VIBE_EXTENSION_KEY_FALLBACK", "").lower() in {"1", "true"}
    )


class ExtensionCredentialProvider:
    """The extension's connection: its own persisted API key first — the auth
    method the old ACP agent used — with the borrowed CLI OIDC session only
    when no key resolves (an OIDC-only sign-in).

    A key that exists always wins over the OIDC session, so a stale or
    rotated OIDC snapshot can never shadow the working key. Rejections route
    to whichever provider minted the observed credential.
    """

    def __init__(
        self,
        api_key: ApiKeyPlatformCredentialProvider,
        oidc: CliOidcPlatformCredentialProvider,
    ) -> None:
        self._api_key = api_key
        self._oidc = oidc

    async def resolve(
        self, target: PlatformCredentialTarget
    ) -> PlatformCredentialResult:
        result = await self._api_key.resolve(target)
        if isinstance(result, PlatformCredentialSnapshot) and result.kind == "api_key":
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
        return self._api_key.has_credential() or self._oidc.has_credential()

    def cached_principal(self) -> str | None:
        principal = self._api_key.cached_principal()
        return principal if principal is not None else self._oidc.cached_principal()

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
    ``oidc``) at initialization so rollout flag changes or concurrent setup
    changes in another connection/process never silently switch this
    connection's mechanism.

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

    def _uses_extension(self, api_key_env_var: str) -> bool:
        """Whether this connection is the extension's env-pair desktop one."""
        return (
            self._connection is None
            and self._client is not None
            and self._client.entrypoint == "desktop"
            and _uses_extension_oidc(api_key_env_var)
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
