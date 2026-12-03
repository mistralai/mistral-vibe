from __future__ import annotations

from vibe.core.identity import IdentityGateway, IdentityResult, fetch_identity
from vibe.core.platform_auth import (
    PlatformCredentialProvider,
    PrincipalInvalidationTracker,
    ScopeKey,
    credential_scope,
)
from vibe.core.utils.keyed_cache import KeyedCache

type _Key = tuple[ScopeKey, str]


class _NoIdentity(Exception):
    """The fetch got no identity: not cached, so a later caller asks again."""


class IdentityCache:
    """The process's cache of the caller's ``/users/me``, per credential principal."""

    def __init__(self) -> None:
        self._identities: KeyedCache[_Key, IdentityResult] = KeyedCache()
        self._invalidations = PrincipalInvalidationTracker()

    def invalidate_principal(self, principal: str | None) -> None:
        self._invalidations.record(principal)
        if principal is None:
            self._identities.invalidate(lambda _key: True)
            return
        self._identities.invalidate(lambda key: key[0].matches_principal(principal))

    async def resolve(
        self,
        *,
        base_url: str,
        credentials: PlatformCredentialProvider,
        gateway: IdentityGateway | None = None,
        timeout: float | None = None,
    ) -> IdentityResult | None:
        started_seq = self._invalidations.seq
        scope = await credential_scope(credentials, base_url)
        if scope is None:
            return None
        if self._invalidations.scope_was_invalidated(scope.key, started_seq):
            return await fetch_identity(
                base_url=base_url,
                credentials=scope.credentials,
                gateway=gateway,
                timeout=timeout,
            )
        # A token refresh changes the revision; the size bound drops old ones.
        key = (scope.key, scope.revision)

        async def fetch() -> IdentityResult:
            result = await fetch_identity(
                base_url=base_url,
                credentials=scope.credentials,
                gateway=gateway,
                timeout=timeout,
            )
            if result is None:
                raise _NoIdentity
            return result

        try:
            return await self._identities.get(key, fetch)
        except _NoIdentity:
            return None
