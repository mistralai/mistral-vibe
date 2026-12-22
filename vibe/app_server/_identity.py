from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Protocol

from vibe.app_server.models import IdentityEntityView, IdentityView
from vibe.core.config import VibeConfigSchema
from vibe.core.config._self_hosted import skips_console_reads
from vibe.core.identity import (
    HttpIdentityGateway,
    IdentityGateway,
    IdentityGatewayUnauthorized,
    IdentityGatewayUnavailable,
    IdentityResult,
)
from vibe.core.identity_cache import IdentityCache
from vibe.core.platform_auth import (
    CachedPrincipal,
    PlatformCredentialProvider,
    PlatformCredentialSnapshot,
    ResolvedCredentialProvider,
)
from vibe.core.platform_auth._mistral import (
    default_platform_credentials,
    is_user_principal,
    resolve_snapshot,
)
from vibe.observability.logging import logger
from vibe.setup.auth.whoami import (
    AccountGateway,
    SharedAccountGateway,
    WhoAmICache,
    WhoAmIResult,
    credential_principal,
    trusts_identity_tenant,
)

_ACCOUNT_CONTEXT_TIMEOUT_SECONDS = 5.0

__all__ = [
    "HttpIdentityGateway",
    "IdentityController",
    "IdentityGateway",
    "IdentityGatewayUnauthorized",
    "IdentityGatewayUnavailable",
    "IdentityHost",
    "IdentityResult",
]


class IdentityHost(Protocol):
    """What ``IdentityController`` needs of its session. ``AgentLoop`` satisfies
    it as it stands; the Unified backend supplies the same two members from its
    session context, so both backends reach one implementation.
    """

    @property
    def config(self) -> VibeConfigSchema: ...

    @property
    def identity_cache(self) -> IdentityCache: ...


type PlatformCredentialProviderFactory = Callable[[str], PlatformCredentialProvider]


class IdentityController:
    def __init__(
        self,
        agent_loop: IdentityHost,
        gateway: IdentityGateway | None = None,
        credentials: PlatformCredentialProviderFactory | None = None,
        *,
        account_gateway: AccountGateway | None = None,
        whoami_cache: WhoAmICache | None = None,
    ) -> None:
        self._agent_loop = agent_loop
        self._gateway = gateway or HttpIdentityGateway()
        self._credentials = credentials
        self._account_gateway = account_gateway
        self._whoami_cache = whoami_cache
        self._lock = asyncio.Lock()

    async def read(self) -> IdentityView | None:
        async with self._lock:
            return await self._read()

    async def _read(self) -> IdentityView | None:
        # The Mistral identity holds whatever the active model, like /whoami.
        provider = self._agent_loop.config.get_mistral_provider()
        if provider is None:
            return None

        if self._credentials is not None:
            credentials = self._credentials(provider.api_key_env_var)
        else:
            credentials = default_platform_credentials(provider.api_key_env_var)

        result = await self._agent_loop.identity_cache.resolve(
            base_url=provider.api_base, credentials=credentials, gateway=self._gateway
        )
        if result is None:
            return None
        include_tenant = await trusts_identity_tenant(
            credentials, base_url=provider.api_base
        )
        account_context: WhoAmIResult | None = None
        # The tenant's names come from the console's account read, which a
        # self-hosted server does not serve to a token.
        if (
            not include_tenant
            and not skips_console_reads(self._agent_loop.config, credentials)
            and await _is_oidc_credential(credentials, base_url=provider.api_base)
        ):
            account_context = await self._read_oidc_account_context(credentials)
        return _to_view(
            result, include_tenant=include_tenant, account_context=account_context
        )

    async def _read_oidc_account_context(
        self, credentials: PlatformCredentialProvider
    ) -> WhoAmIResult | None:
        try:
            async with asyncio.timeout(_ACCOUNT_CONTEXT_TIMEOUT_SECONDS):
                return await self._fetch_oidc_account_context(credentials)
        except Exception as exc:
            logger.debug(
                "Failed to resolve OIDC account context for identity/read (%s); omitting tenant",
                type(exc).__name__,
            )
            return None

    async def _fetch_oidc_account_context(
        self, credentials: PlatformCredentialProvider
    ) -> WhoAmIResult | None:
        console_base_url = self._agent_loop.config.console_base_url
        if isinstance(self._account_gateway, SharedAccountGateway):
            return await self._account_gateway.resolve_cached(
                base_url=console_base_url,
                credentials=credentials,
                timeout=_ACCOUNT_CONTEXT_TIMEOUT_SECONDS,
            )
        if self._account_gateway is not None:
            if self._whoami_cache is not None:
                return await self._whoami_cache.resolve(
                    base_url=console_base_url,
                    credentials=credentials,
                    gateway=self._account_gateway,
                    timeout=_ACCOUNT_CONTEXT_TIMEOUT_SECONDS,
                )
            return await self._account_gateway.read(
                base_url=console_base_url,
                credentials=credentials,
                timeout=_ACCOUNT_CONTEXT_TIMEOUT_SECONDS,
            )
        if self._whoami_cache is not None:
            principal = await credential_principal(credentials, console_base_url)
            if principal is not None:
                return self._whoami_cache.peek(
                    base_url=console_base_url, principal=principal
                )
        return None


async def _is_oidc_credential(
    credentials: PlatformCredentialProvider, *, base_url: str
) -> bool:
    if isinstance(credentials, ResolvedCredentialProvider):
        return credentials.snapshot.kind == "oidc_id_token"
    if isinstance(credentials, CachedPrincipal):
        principal = credentials.cached_principal()
        if isinstance(principal, str) and is_user_principal(principal):
            return True
    try:
        async with asyncio.timeout(_ACCOUNT_CONTEXT_TIMEOUT_SECONDS):
            snapshot = await resolve_snapshot(credentials, base_url)
    except Exception:
        return False
    return (
        isinstance(snapshot, PlatformCredentialSnapshot)
        and snapshot.kind == "oidc_id_token"
    )


def _entity_view(
    entity_id: str | None, entity_name: str | None
) -> IdentityEntityView | None:
    resolved_id = entity_id.strip() if entity_id else ""
    resolved_name = entity_name.strip() if entity_name else ""
    if not resolved_id or not resolved_name:
        return None
    return IdentityEntityView(id=resolved_id, name=resolved_name)


def _to_view(
    result: IdentityResult,
    *,
    include_tenant: bool = False,
    account_context: WhoAmIResult | None = None,
) -> IdentityView:
    if include_tenant:
        workspace = (
            IdentityEntityView(id=result.workspace.id, name=result.workspace.name)
            if result.workspace
            else None
        )
        organization = (
            IdentityEntityView(id=result.organization.id, name=result.organization.name)
            if result.organization
            else None
        )
    elif account_context is not None:
        workspace = _entity_view(
            account_context.workspace_id, account_context.workspace_name
        )
        organization = _entity_view(
            account_context.organization_id, account_context.organization_name
        )
    else:
        workspace = None
        organization = None
    return IdentityView(
        id=result.id,
        email=result.email,
        first_name=result.first_name,
        last_name=result.last_name,
        workspace=workspace,
        organization=organization,
    )
