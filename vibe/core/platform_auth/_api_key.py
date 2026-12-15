from __future__ import annotations

import asyncio
from hashlib import sha256
from typing import Literal

from vibe.core.platform_auth._credentials_port import (
    AuthTelemetry,
    PlatformCredentialIdentity,
    PlatformCredentialRequired,
    PlatformCredentialResult,
    PlatformCredentialSnapshot,
    PlatformCredentialTarget,
    TelemetryAuthMechanismSource,
    TelemetryCredentialSource,
)
from vibe.utils.api_keys import (
    ApiKeySource,
    keyring_read_problem,
    resolve_api_key_with_origin,
)


class ApiKeyPlatformCredentialProvider:
    """Resolve the current platform API key without freezing it into a client."""

    def __init__(
        self,
        env_var: str,
        *,
        bypass_oidc: bool = False,
        mechanism_source: TelemetryAuthMechanismSource | None = None,
    ) -> None:
        self._env_var = env_var
        # When True (a CLI connection bound to API-key mode), read API-key
        # sources directly even if the ambient CLI flag or persisted mechanism
        # is OIDC. When False, never read an API key while CLI OIDC is active.
        self._bypass_oidc = bypass_oidc
        self._mechanism_source: TelemetryAuthMechanismSource | None = mechanism_source
        self._fixed_api_key: str | None = None
        self._rejected: dict[PlatformCredentialTarget, PlatformCredentialIdentity] = {}
        self._lock = asyncio.Lock()

    @classmethod
    def from_api_key(
        cls,
        api_key: str,
        *,
        mechanism_source: TelemetryAuthMechanismSource | None = None,
    ) -> ApiKeyPlatformCredentialProvider:
        provider = cls("", mechanism_source=mechanism_source)
        provider._fixed_api_key = api_key
        return provider

    def pinned(self) -> ApiKeyPlatformCredentialProvider:
        """This provider fixed to the key it resolves now: for a caller that
        keys state on the key and must fetch with that same key later, whatever
        the environment holds by then.
        """
        if self._fixed_api_key is not None:
            return self
        resolved = resolve_api_key_with_origin(
            self._env_var, allow_oidc=not self._bypass_oidc
        )
        return ApiKeyPlatformCredentialProvider.from_api_key(
            resolved[0] if resolved is not None else "",
            mechanism_source=self._mechanism_source,
        )

    async def resolve(
        self, target: PlatformCredentialTarget
    ) -> PlatformCredentialResult:
        snapshot = await asyncio.to_thread(self._resolve_snapshot)
        if snapshot is None:
            return PlatformCredentialRequired(reason="missing")
        if not _sendable(snapshot):
            return PlatformCredentialRequired(
                reason="rejected", observed_revision=snapshot.revision
            )
        async with self._lock:
            if self._rejected.get(target) == snapshot.identity:
                return PlatformCredentialRequired(
                    reason="rejected", observed_revision=snapshot.revision
                )
        return snapshot

    async def reject(
        self,
        target: PlatformCredentialTarget,
        *,
        observed: PlatformCredentialIdentity,
        reason: Literal["http_unauthorized"],
    ) -> PlatformCredentialResult:
        del reason
        async with self._lock:
            current = await asyncio.to_thread(self._resolve_snapshot)
            if (
                current is not None
                and current.identity != observed
                and _sendable(current)
            ):
                return current
            self._rejected[target] = observed
            return PlatformCredentialRequired(
                reason="rejected", observed_revision=observed.revision
            )

    def has_credential(self) -> bool:
        return self._resolve_snapshot() is not None

    def credential_presence(self) -> bool | None:
        if self._resolve_snapshot() is not None:
            return True
        if self._fixed_api_key is not None:
            return False
        # A look reads the keyring when its cache holds no answer (not read
        # yet, a failure expired, a save emptied it): on the loop it only
        # starts that read. So "no key" stands only once a look found none
        # and no read is pending or failed after it; then the reads a look
        # started have filled the cache, and one more look answers from it.
        for _ in range(2):
            if keyring_read_problem(self._env_var):
                return None
            if self._resolve_snapshot() is not None:
                return True
        return None if keyring_read_problem(self._env_var) else False

    def current_api_key(self) -> str | None:
        if self._fixed_api_key is not None:
            return self._fixed_api_key or None
        resolved = resolve_api_key_with_origin(
            self._env_var, allow_oidc=not self._bypass_oidc
        )
        return resolved[0] if resolved is not None else None

    def auth_telemetry(self) -> AuthTelemetry | None:
        if self._fixed_api_key is not None:
            if not self._fixed_api_key:
                return None
            return AuthTelemetry(
                auth_mechanism="api_key", auth_mechanism_source=self._mechanism_source
            )
        resolved = resolve_api_key_with_origin(
            self._env_var, allow_oidc=not self._bypass_oidc
        )
        if resolved is None:
            return None
        _api_key, origin = resolved
        credential_source: TelemetryCredentialSource
        match origin.source:
            case ApiKeySource.SESSION:
                credential_source = "session"
            case ApiKeySource.ENVIRONMENT | ApiKeySource.HELD:
                # A key setup holds in this process reports as the process's
                # own, as ``/status`` shows it: the wire has no separate kind.
                credential_source = "process_env"
            case ApiKeySource.ENV_FILE:
                credential_source = "vibe_home_env_file"
            case ApiKeySource.KEYRING:
                credential_source = "os_keyring"
        return AuthTelemetry(
            auth_mechanism="api_key",
            auth_mechanism_source=self._mechanism_source,
            credential_source=credential_source,
        )

    def cached_principal(self) -> str | None:
        snapshot = self._resolve_snapshot()
        return snapshot.principal if snapshot is not None else None

    def _resolve_snapshot(self) -> PlatformCredentialSnapshot | None:
        if self._fixed_api_key is not None:
            if not self._fixed_api_key:
                return None
            return _snapshot(
                self._fixed_api_key,
                cache_namespace="api_key:fixed",
                source="the provided credential",
            )
        return _resolve_api_key_snapshot(
            self._env_var, allow_oidc=not self._bypass_oidc
        )


def _resolve_api_key_snapshot(
    env_var: str, *, allow_oidc: bool
) -> PlatformCredentialSnapshot | None:
    resolved = resolve_api_key_with_origin(env_var, allow_oidc=allow_oidc)
    if resolved is None:
        return None
    api_key, origin = resolved
    return _snapshot(
        api_key, cache_namespace=f"api_key:{env_var}", source=origin.describe()
    )


def _snapshot(
    api_key: str, *, cache_namespace: str, source: str
) -> PlatformCredentialSnapshot:
    return PlatformCredentialSnapshot(
        kind="api_key",
        headers={"Authorization": f"Bearer {api_key}"},
        cache_namespace=cache_namespace,
        revision=f"api_key:{sha256(api_key.encode()).hexdigest()}",
        source=source,
        principal=api_key_principal(api_key),
    )


def _sendable(snapshot: PlatformCredentialSnapshot) -> bool:
    # HTTP header values are ASCII: no server could accept a key that is not.
    return all(value.isascii() for value in snapshot.headers.values())


def api_key_principal(api_key: str) -> str:
    """The anonymous per-key cache identity the on-disk caches already use
    (``vibe.core.experiments.manager.hash_api_key``).
    """
    return sha256(api_key.encode("utf-8")).hexdigest()[:32]


__all__ = ["ApiKeyPlatformCredentialProvider", "api_key_principal"]
