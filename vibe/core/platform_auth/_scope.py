from __future__ import annotations

from dataclasses import dataclass, field

from vibe.core.platform_auth._credentials_port import (
    PlatformCredentialProvider,
    PlatformCredentialRequired,
    PlatformCredentialTarget,
    ResolvedCredentialProvider,
)


@dataclass(frozen=True, slots=True)
class ScopeKey:
    """What a cache shared across sessions keys a first-party read on."""

    base_url: str
    # The snapshot's cache_key: its namespace with its principal, else its revision.
    cache_key: str
    principal: str | None = field(default=None, compare=False)

    def matches_principal(self, principal: str) -> bool:
        if self.principal is not None:
            return self.principal == principal
        return self.cache_key.endswith(f":{principal}")


@dataclass(frozen=True, slots=True)
class CredentialScope:
    key: ScopeKey
    revision: str
    # Sends the credential the key was taken from, whatever signs in meanwhile.
    credentials: PlatformCredentialProvider


async def credential_scope(
    credentials: PlatformCredentialProvider, base_url: str
) -> CredentialScope | None:
    """The key and pinned credential for a cached read of ``base_url``; ``None`` when it cannot be cached."""
    try:
        # Strict: a configured URL carrying a query or credentials is not a platform target.
        target = PlatformCredentialTarget(base_url)
    except ValueError:
        return None
    snapshot = await credentials.resolve(target)
    if isinstance(snapshot, PlatformCredentialRequired):
        return None
    return CredentialScope(
        key=ScopeKey(target.base_url, snapshot.cache_key, principal=snapshot.principal),
        revision=snapshot.revision,
        credentials=ResolvedCredentialProvider(
            target=target, snapshot=snapshot, source=credentials
        ),
    )


class PrincipalInvalidationTracker:
    def __init__(self) -> None:
        self._seq = 0
        self._all_seq = 0
        self._by_principal: dict[str, int] = {}

    @property
    def seq(self) -> int:
        return self._seq

    def record(self, principal: str | None) -> None:
        self._seq += 1
        if principal is None:
            self._all_seq = self._seq
            return
        self._by_principal[principal] = self._seq

    def was_invalidated(self, principal: str | None, started_seq: int) -> bool:
        if self._all_seq > started_seq:
            return True
        return (
            principal is not None and self._by_principal.get(principal, 0) > started_seq
        )

    def scope_was_invalidated(self, scope_key: ScopeKey, started_seq: int) -> bool:
        if self._all_seq > started_seq:
            return True
        return any(
            seq > started_seq and scope_key.matches_principal(principal)
            for principal, seq in self._by_principal.items()
        )


__all__ = [
    "CredentialScope",
    "PrincipalInvalidationTracker",
    "ScopeKey",
    "credential_scope",
]
