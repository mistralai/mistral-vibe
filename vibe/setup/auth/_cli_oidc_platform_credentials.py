"""The CLI's own OIDC session as a platform credential.

The app server owns these tokens (keyring, refresh in ``OidcService``). It
sends the ID token with the tenant headers the platform gateway requires
(albe ``IdTokenGrant``), only to the audience and the registered web origins.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Callable
from hashlib import sha256
import time
from typing import Literal

import httpx2

from vibe.core.platform_auth import (
    AuthTelemetry,
    PlatformCredentialIdentity,
    PlatformCredentialRequired,
    PlatformCredentialResult,
    PlatformCredentialSnapshot,
    PlatformCredentialTarget,
    TelemetryAuthMechanismSource,
)
from vibe.setup.auth._oidc_config import OidcConfig, OidcError
from vibe.setup.auth._oidc_credentials import (
    OidcCredentialStore,
    OidcStorageError,
    OidcTokens,
    oidc_session_generation,
)
from vibe.setup.auth._oidc_tenant import (
    OidcTenantResolver,
    OidcUnauthorized,
    TenantSelection,
    tenant_principal,
)

_NAMESPACE = "oidc_id_token:cli"
_SOURCE = "the CLI OIDC session"
# How long a refreshed token counts as "just refreshed": refused within this
# window, it is not refreshed again. Later, a 401 is an ordinary one.
_JUST_REFRESHED_S = 120.0
_MAX_WITHHELD_REVISIONS = 64

type _Withheld = Literal["rejected", "unauthorized_after_refresh"]


class CliOidcPlatformCredentialProvider:
    def __init__(
        self,
        tenants: OidcTenantResolver,
        *,
        id_token: Callable[[], str] | None = None,
        refresh_id_token: Callable[[str], str] | None = None,
        stored_tokens: Callable[[], OidcTokens | None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        mechanism_source: TelemetryAuthMechanismSource | None = None,
    ) -> None:
        self._tenants = tenants
        self._id_token = id_token or _fresh_id_token
        self._refresh_id_token = refresh_id_token or _refreshed_id_token
        self._stored_tokens = stored_tokens or _stored_tokens
        self._mechanism_source: TelemetryAuthMechanismSource | None = mechanism_source
        # Tokens the platform refused, by destination or across all targets when
        # refused right after a refresh, and what to answer instead of sending
        # them again.
        self._withheld: OrderedDict[tuple[PlatformCredentialTarget, str], _Withheld] = (
            OrderedDict()
        )
        self._withheld_after_refresh: OrderedDict[str, None] = OrderedDict()
        self._clock = clock
        # The revision the last refresh minted to replace a refused token, and
        # when: refused in turn right after, it is not refreshed again.
        self._refreshed: tuple[str, float] | None = None
        # Track session-invalidation generation and the last CLI user whose
        # tenant this provider resolved so standalone instances auto-clear
        # stale withholding and only that CLI user's cached tenant after a
        # sign-out or new sign-in (without wiping unrelated Desktop users on
        # a shared ``OidcTenantResolver``).
        self._session_generation = oidc_session_generation()
        self._last_user: str | None = None
        # Serializes 401 rejection handling so concurrent 401s for the same
        # revision trigger at most one refresh and cannot race on _refreshed.
        self._reject_lock = asyncio.Lock()

    def _sync_session_generation(self) -> None:
        generation = oidc_session_generation()
        if generation != self._session_generation:
            self._session_generation = generation
            self._withheld.clear()
            self._withheld_after_refresh.clear()
            self._refreshed = None
            if self._last_user is not None:
                self._tenants.invalidate(self._last_user)
                self._last_user = None

    def _remember_withheld(
        self, target: PlatformCredentialTarget, revision: str, reason: _Withheld
    ) -> None:
        key = (target, revision)
        self._withheld[key] = reason
        self._withheld.move_to_end(key)
        while len(self._withheld) > _MAX_WITHHELD_REVISIONS:
            self._withheld.popitem(last=False)

    def _remember_withheld_after_refresh(self, revision: str) -> None:
        self._withheld_after_refresh[revision] = None
        self._withheld_after_refresh.move_to_end(revision)
        while len(self._withheld_after_refresh) > _MAX_WITHHELD_REVISIONS:
            self._withheld_after_refresh.popitem(last=False)

    async def resolve(
        self, target: PlatformCredentialTarget
    ) -> PlatformCredentialResult:
        self._sync_session_generation()
        try:
            config = OidcConfig.from_env(require_flag=False)
        except OidcError:
            return PlatformCredentialRequired(reason="invalid")
        if not destination_allowed(config, target.base_url):
            return PlatformCredentialRequired(reason="invalid")
        try:
            snapshot = await self._snapshot(config)
        except OidcError:
            return PlatformCredentialRequired(reason="reauthentication_required")
        except OidcStorageError:
            return PlatformCredentialRequired(reason="missing")
        if not isinstance(snapshot, PlatformCredentialSnapshot):
            # None: a login or logout replaced the bundle between both reads.
            return snapshot or PlatformCredentialRequired(reason="transient")
        return self._unless_withheld(target, snapshot)

    def _unless_withheld(
        self, target: PlatformCredentialTarget, snapshot: PlatformCredentialSnapshot
    ) -> PlatformCredentialResult:
        if snapshot.revision in self._withheld_after_refresh:
            return PlatformCredentialRequired(
                reason="unauthorized_after_refresh", observed_revision=snapshot.revision
            )
        withheld = self._withheld.get((target, snapshot.revision))
        if withheld is None:
            return snapshot
        return PlatformCredentialRequired(
            reason=withheld, observed_revision=snapshot.revision
        )

    async def _generation_changed(
        self, expected: OidcTokens
    ) -> PlatformCredentialRequired | None:
        """Classify a session-generation change during ``_snapshot`` or
        ``_recover_unauthorized``.

        Re-reads the stored bundle: if a *different* session is now stored (the
        user switched account or signed in again while discovery was in flight),
        return ``None`` so callers see ``transient`` and retry with the new
        session instead of reporting "Your Mistral sign-in has expired" right
        after a successful sign-in. If the slot is empty or still holds the
        same session (e.g. ``OidcService.clear()`` bumped the generation before
        ``take()`` deleted the keyring entry), return
        ``reauthentication_required``.
        """
        current = await asyncio.to_thread(self._stored_tokens)
        if current is not None and not current.same_session(expected):
            return None
        return PlatformCredentialRequired(reason="reauthentication_required")

    async def _snapshot(
        self, config: OidcConfig, *, allow_unauthorized_recovery: bool = True
    ) -> PlatformCredentialSnapshot | PlatformCredentialRequired | None:
        token, generation = await asyncio.to_thread(self._resolve_token)
        stored = await asyncio.to_thread(self._stored_tokens)
        if stored is None or stored.id_token.get_secret_value() != token:
            return None
        if oidc_session_generation() != generation:
            return await self._generation_changed(stored)
        revision = sha256(token.encode()).hexdigest()
        user = _user(stored)
        self._last_user = user
        try:
            tenant = await self._tenants.resolve(
                config.audience, user, token, TenantSelection.from_env()
            )
        except OidcUnauthorized:
            if not allow_unauthorized_recovery:
                return self._withhold_discovery_unauthorized(revision)
            return await self._recover_unauthorized(
                config, revision, generation, stored
            )
        # Logout or a newer sign-in during workspace discovery makes this
        # snapshot obsolete even if storage has not finished clearing yet.
        # Benign same-session refreshes do not bump ``oidc_session_generation``.
        if oidc_session_generation() != generation:
            return await self._generation_changed(stored)
        return PlatformCredentialSnapshot(
            kind="oidc_id_token",
            headers={"Authorization": f"Bearer {token}", **tenant.headers},
            cache_namespace=_NAMESPACE,
            revision=revision,
            source=_SOURCE,
            principal=tenant_principal(
                issuer=stored.issuer,
                client_id=stored.client_id,
                audience=stored.audience,
                subject=stored.subject,
                tenant=tenant,
            ),
        )

    def _withhold_discovery_unauthorized(
        self, revision: str
    ) -> PlatformCredentialRequired:
        if self._just_refreshed(revision):
            self._remember_withheld_after_refresh(revision)
            return PlatformCredentialRequired(
                reason="unauthorized_after_refresh", observed_revision=revision
            )
        return PlatformCredentialRequired(reason="rejected", observed_revision=revision)

    async def _recover_unauthorized(
        self, config: OidcConfig, revision: str, generation: int, stored: OidcTokens
    ) -> PlatformCredentialSnapshot | PlatformCredentialRequired | None:
        if oidc_session_generation() != generation:
            return await self._generation_changed(stored)
        # Workspace discovery is the first request a session sends.
        async with self._reject_lock:
            self._sync_session_generation()
            if oidc_session_generation() != generation:
                return await self._generation_changed(stored)
            if revision in self._withheld_after_refresh or self._just_refreshed(
                revision
            ):
                self._remember_withheld_after_refresh(revision)
                return PlatformCredentialRequired(
                    reason="unauthorized_after_refresh", observed_revision=revision
                )
            current = await asyncio.to_thread(self._stored_tokens)
            if (
                current is None
                or sha256(current.id_token.get_secret_value().encode()).hexdigest()
                == revision
            ):
                await self._refresh(revision)
        return await self._snapshot(config)

    def _resolve_token(self) -> tuple[str, int]:
        """Resolve the ID token together with the session-invalidation
        generation it belongs to.

        On the production path, ``_resolve_id_token_impl`` returns the exact
        session generation observed at load/commit time; when a custom
        ``id_token`` hook is supplied (or ``_fresh_id_token`` is monkeypatched
        in tests), capture the session generation before calling it.
        """
        if self._id_token is _DEFAULT_FRESH_ID_TOKEN:
            from vibe.setup.auth import _oidc_runtime

            token, generation = _oidc_runtime._resolve_id_token_with_generation()
            return (
                token,
                generation if generation is not None else oidc_session_generation(),
            )
        generation = oidc_session_generation()
        return self._id_token(), generation

    async def reject(
        self,
        target: PlatformCredentialTarget,
        *,
        observed: PlatformCredentialIdentity,
        reason: Literal["http_unauthorized"],
    ) -> PlatformCredentialResult:
        del reason
        if observed.cache_namespace != _NAMESPACE:
            return PlatformCredentialRequired(reason="invalid")
        async with self._reject_lock:
            self._sync_session_generation()
            if (
                observed.revision in self._withheld_after_refresh
                or self._just_refreshed(observed.revision)
            ):
                # Refused again right after a successful refresh: no other refresh,
                # and withhold this revision across all platform targets.
                self._remember_withheld_after_refresh(observed.revision)
                self._remember_withheld(
                    target, observed.revision, "unauthorized_after_refresh"
                )
                return PlatformCredentialRequired(
                    reason="unauthorized_after_refresh",
                    observed_revision=observed.revision,
                )
            current = await self._resolve_without_discovery_recovery(target)
            if (
                isinstance(current, PlatformCredentialSnapshot)
                and current.revision != observed.revision
            ):
                return current
            if isinstance(current, PlatformCredentialRequired) and (
                current.reason == "unauthorized_after_refresh"
                or (
                    current.reason == "rejected"
                    and current.observed_revision == observed.revision
                    and (target, observed.revision) in self._withheld
                )
            ):
                return current
            self._remember_withheld(target, observed.revision, "rejected")
            try:
                await self._refresh(observed.revision)
            except OidcError:
                # Expired session or revoked refresh token: sign in again.
                return PlatformCredentialRequired(
                    reason="rejected", observed_revision=observed.revision
                )
            return await self._resolve_without_discovery_recovery(target)

    async def _resolve_without_discovery_recovery(
        self, target: PlatformCredentialTarget
    ) -> PlatformCredentialResult:
        """Resolve while already holding ``_reject_lock`` so a discovery 401
        cannot deadlock trying to re-acquire it.
        """
        try:
            config = OidcConfig.from_env(require_flag=False)
        except OidcError:
            return PlatformCredentialRequired(reason="invalid")
        if not destination_allowed(config, target.base_url):
            return PlatformCredentialRequired(reason="invalid")
        try:
            snapshot = await self._snapshot(config, allow_unauthorized_recovery=False)
        except OidcError:
            return PlatformCredentialRequired(reason="reauthentication_required")
        except OidcStorageError:
            return PlatformCredentialRequired(reason="missing")
        if not isinstance(snapshot, PlatformCredentialSnapshot):
            return snapshot or PlatformCredentialRequired(reason="transient")
        return self._unless_withheld(target, snapshot)

    async def _refresh(self, rejected_revision: str) -> None:
        """Replace the refused token; raises ``OidcError`` when refresh fails."""
        token = await asyncio.to_thread(self._refresh_id_token, rejected_revision)
        self._refreshed = (sha256(token.encode()).hexdigest(), self._clock())

    def invalidate(self, *, user: str | None = None) -> None:
        """Drop per-connection withholding and refresh state after sign-out or
        a new sign-in so stale bookkeeping cannot leak into the next session.
        """
        self._session_generation = oidc_session_generation()
        self._withheld.clear()
        self._withheld_after_refresh.clear()
        self._refreshed = None
        self._last_user = None
        self._tenants.invalidate(user)

    def _just_refreshed(self, revision: str) -> bool:
        return (
            self._refreshed is not None
            and self._refreshed[0] == revision
            and self._clock() < self._refreshed[1] + _JUST_REFRESHED_S
        )

    def has_credential(self) -> bool:
        try:
            return self._stored_tokens() is not None
        except (OidcError, OidcStorageError):
            return False

    def auth_telemetry(self) -> AuthTelemetry:
        return AuthTelemetry(
            auth_mechanism="oidc",
            auth_mechanism_source=self._mechanism_source,
            credential_source="cli_oidc",
        )

    def cached_principal(self) -> str | None:
        """The principal without refresh or discovery, for cache-only readers."""
        try:
            config = OidcConfig.from_env(require_flag=False)
            stored = self._stored_tokens()
        except (OidcError, OidcStorageError):
            return None
        if stored is None or not stored.subject:
            return None
        tenant = self._tenants.cached(
            config.audience, _user(stored), TenantSelection.from_env()
        )
        if tenant is None:
            return None
        return tenant_principal(
            issuer=stored.issuer,
            client_id=stored.client_id,
            audience=stored.audience,
            subject=stored.subject,
            tenant=tenant,
        )


def destination_allowed(config: OidcConfig, url: str) -> bool:
    """Whether ``url`` is the audience or a registered first-party web origin."""
    destination = httpx2.URL(url)
    scheme = {"wss": "https", "ws": "http"}.get(destination.scheme, destination.scheme)
    allowed = {
        _origin(httpx2.URL(origin)) for origin in (config.audience, *config.web_origins)
    }
    return _origin(destination.copy_with(scheme=scheme)) in allowed


def _origin(url: httpx2.URL) -> tuple[str, str | None, int | None]:
    default_port = {"http": 80, "https": 443}.get(url.scheme)
    return url.scheme, url.host, url.port if url.port is not None else default_port


def _user(tokens: OidcTokens) -> str:
    return f"{tokens.issuer}\0{tokens.client_id}\0{tokens.subject}"


def _fresh_id_token() -> str:
    from vibe.setup.auth import _oidc_runtime

    return _oidc_runtime._resolve_id_token()


_DEFAULT_FRESH_ID_TOKEN = _fresh_id_token


def _refreshed_id_token(rejected_revision: str) -> str:
    from vibe.setup.auth import _oidc_runtime

    return _oidc_runtime._refresh_id_token(rejected_revision)


def _stored_tokens() -> OidcTokens | None:
    config = OidcConfig.from_env(require_flag=False)
    tokens = OidcCredentialStore()._load()
    if tokens is None or (tokens.issuer, tokens.client_id, tokens.audience) != (
        config.issuer,
        config.client_id,
        config.audience,
    ):
        return None
    return tokens


__all__ = ["CliOidcPlatformCredentialProvider", "destination_allowed"]
