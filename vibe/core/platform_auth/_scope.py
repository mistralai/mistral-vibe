from __future__ import annotations

from dataclasses import dataclass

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
        key=ScopeKey(target.base_url, snapshot.cache_key),
        revision=snapshot.revision,
        credentials=ResolvedCredentialProvider(
            target=target, snapshot=snapshot, source=credentials
        ),
    )


__all__ = ["CredentialScope", "ScopeKey", "credential_scope"]
