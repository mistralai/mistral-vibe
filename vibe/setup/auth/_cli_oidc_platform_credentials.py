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
import threading
import time
from typing import Literal

from vibe.core.platform_auth import (
    AuthTelemetry,
    PlatformCredentialIdentity,
    PlatformCredentialRequired,
    PlatformCredentialResult,
    PlatformCredentialSnapshot,
    PlatformCredentialTarget,
    TelemetryAuthMechanismSource,
)
from vibe.setup.auth._oidc_config import OidcConfig, OidcError, normalized_origin
from vibe.setup.auth._oidc_credentials import (
    OidcCredentialStore,
    OidcStorageError,
    OidcTenant as StoredOidcTenant,
    OidcTokens,
    oidc_session_generation,
)
from vibe.setup.auth._oidc_tenant import (
    OidcDiscoveryFailed,
    OidcTenant,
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
# Minimum delay between retries of a transiently failed 401 refresh so
# concurrent or back-to-back callers while offline share one attempt instead
# of queuing network timeouts behind ``_reject_lock``.
_PENDING_REFRESH_COOLDOWN_S = 5.0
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
        save_tenant: Callable[[OidcTokens, StoredOidcTenant, int], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        mechanism_source: TelemetryAuthMechanismSource | None = None,
    ) -> None:
        self._tenants = tenants
        self._id_token = id_token or _fresh_id_token
        self._refresh_id_token = refresh_id_token or _refreshed_id_token
        self._stored_tokens = stored_tokens or _stored_tokens
        self._save_tenant: (
            Callable[[OidcTokens, StoredOidcTenant, int], None] | None
        ) = (
            save_tenant
            if save_tenant is not None
            else (_save_stored_tenant if stored_tokens is None else None)
        )
        self._mechanism_source: TelemetryAuthMechanismSource | None = mechanism_source
        # Tokens the platform refused, by destination or across all targets when
        # refused right after a refresh, and what to answer instead of sending
        # them again.
        self._withheld: OrderedDict[tuple[PlatformCredentialTarget, str], _Withheld] = (
            OrderedDict()
        )
        self._withheld_after_refresh: OrderedDict[str, None] = OrderedDict()
        # Revisions rejected with 401 whose refresh failed transiently (sleep /
        # offline), keyed per destination like ``_withheld`` and storing the
        # timestamp of the last failed attempt: retried on a later ``resolve()``
        # once the cooldown passes instead of permanently withholding the token,
        # returning the refused revision unchanged, or queuing concurrent retries.
        self._pending_refresh: OrderedDict[
            tuple[PlatformCredentialTarget, str], float
        ] = OrderedDict()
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
        self._last_principal: str | None = None
        # Serializes 401 rejection handling so concurrent 401s for the same
        # revision trigger at most one refresh and cannot race on _refreshed.
        self._reject_lock = asyncio.Lock()

    def _sync_session_generation(self) -> None:
        generation = oidc_session_generation()
        if generation != self._session_generation:
            self._session_generation = generation
            self._withheld.clear()
            self._withheld_after_refresh.clear()
            self._pending_refresh.clear()
            self._refreshed = None
            self._last_principal = None
            if self._tenants is _default_tenant_resolver:
                _sync_default_tenant_resolver(generation)
                self._last_user = None
            elif self._last_user is not None:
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

    def _remember_pending_refresh(
        self, target: PlatformCredentialTarget, revision: str
    ) -> None:
        key = (target, revision)
        self._pending_refresh[key] = self._clock()
        self._pending_refresh.move_to_end(key)
        while len(self._pending_refresh) > _MAX_WITHHELD_REVISIONS:
            self._pending_refresh.popitem(last=False)

    def _pending_refresh_recent(
        self, key: tuple[PlatformCredentialTarget, str], *, waited_since: float
    ) -> bool:
        last_attempt = self._pending_refresh.get(key)
        if last_attempt is None:
            return False
        # Skip refreshing if another caller already tried while we waited for
        # ``_reject_lock`` or if the last failed attempt was within the cooldown.
        return (
            last_attempt >= waited_since
            or self._clock() < last_attempt + _PENDING_REFRESH_COOLDOWN_S
        )

    async def resolve(
        self, target: PlatformCredentialTarget
    ) -> PlatformCredentialResult:
        self._sync_session_generation()
        resolved = await self._resolve_snapshot(
            target, allow_unauthorized_recovery=True
        )
        if (
            isinstance(resolved, PlatformCredentialSnapshot)
            and (target, resolved.revision) in self._pending_refresh
        ):
            return await self._retry_pending_refresh(target, resolved.revision)
        return resolved

    async def _resolve_snapshot(
        self, target: PlatformCredentialTarget, *, allow_unauthorized_recovery: bool
    ) -> PlatformCredentialResult:
        try:
            config = OidcConfig.from_env(require_flag=False)
        except OidcError:
            return PlatformCredentialRequired(reason="invalid")
        if not destination_allowed(config, target.base_url):
            return PlatformCredentialRequired(reason="invalid")
        try:
            snapshot = await self._snapshot(
                config, allow_unauthorized_recovery=allow_unauthorized_recovery
            )
        except OidcError as exc:
            return PlatformCredentialRequired(
                reason=(
                    "transient"
                    if _is_transient_oidc_failure(exc)
                    else "reauthentication_required"
                )
            )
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
        user switched account or signed in again while discovery was in flight)
        or the same session switched its persisted tenant, return ``None`` so
        callers see ``transient`` and retry with the new session/tenant instead
        of reporting "Your Mistral sign-in has expired". If the slot is empty
        or still holds the exact same session and tenant (e.g.
        ``OidcService.clear()`` bumped the generation before ``take()`` deleted
        the keyring entry), return ``reauthentication_required``.
        """
        current = await asyncio.to_thread(self._stored_tokens)
        if current is not None and (
            not current.same_session(expected) or current.tenant != expected.tenant
        ):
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
        selection = TenantSelection.from_env()
        tenant = self._tenants.cached(config.audience, user, selection)
        if tenant is None:
            tenant = _stored_tenant(stored, selection)
        discovered = tenant is None
        if tenant is None:
            try:
                tenant = await self._tenants.resolve(
                    config.audience, user, token, selection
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
        if (
            discovered
            and not selection.organization_id
            and not selection.workspace_id
            and self._save_tenant is not None
        ):
            persisted = StoredOidcTenant(
                selection="",
                organization_id=tenant.organization_id,
                workspace_id=tenant.workspace_id or "",
            )
            await asyncio.to_thread(self._save_tenant, stored, persisted, generation)
        principal = (
            tenant_principal(
                issuer=stored.issuer,
                client_id=stored.client_id,
                audience=stored.audience,
                subject=stored.subject,
                tenant=tenant,
            )
            if stored.subject
            else None
        )
        if principal is not None:
            self._last_principal = principal
        return PlatformCredentialSnapshot(
            kind="oidc_id_token",
            headers={"Authorization": f"Bearer {token}", **tenant.headers},
            cache_namespace=_NAMESPACE,
            revision=revision,
            source=_SOURCE,
            principal=principal,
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
        key = (target, observed.revision)
        waited_since = self._clock()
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
            if self._pending_refresh_recent(key, waited_since=waited_since):
                return PlatformCredentialRequired(
                    reason="transient", observed_revision=observed.revision
                )
            current = await self._resolve_without_discovery_recovery(target)
            if (
                isinstance(current, PlatformCredentialSnapshot)
                and current.revision != observed.revision
            ):
                self._pending_refresh.pop(key, None)
                return current
            if isinstance(current, PlatformCredentialRequired) and (
                current.reason == "unauthorized_after_refresh"
                or (
                    current.reason == "rejected"
                    and current.observed_revision == observed.revision
                    and key in self._withheld
                )
            ):
                return current
            return await self._refresh_for_rejection(target, observed.revision)

    async def _retry_pending_refresh(
        self, target: PlatformCredentialTarget, revision: str
    ) -> PlatformCredentialResult:
        """Retry a 401 refresh that previously failed transiently."""
        key = (target, revision)
        waited_since = self._clock()
        async with self._reject_lock:
            self._sync_session_generation()
            if key not in self._pending_refresh:
                return await self._resolve_without_discovery_recovery(target)
            if self._pending_refresh_recent(key, waited_since=waited_since):
                return PlatformCredentialRequired(
                    reason="transient", observed_revision=revision
                )
            current = await self._resolve_without_discovery_recovery(target)
            if (
                isinstance(current, PlatformCredentialSnapshot)
                and current.revision != revision
            ):
                self._pending_refresh.pop(key, None)
                return current
            if isinstance(current, PlatformCredentialRequired):
                return current
            return await self._refresh_for_rejection(target, revision)

    async def _refresh_for_rejection(
        self, target: PlatformCredentialTarget, revision: str
    ) -> PlatformCredentialResult:
        """Refresh a 401-refused revision while already holding ``_reject_lock``."""
        key = (target, revision)
        try:
            await self._refresh(revision)
        except OidcError as exc:
            if _is_transient_oidc_failure(exc):
                # Refresh could not reach the issuer (sleep / offline): mark as
                # pending refresh so the next ``resolve()`` retries refresh and
                # reports ``transient`` while offline instead of permanently
                # withholding the token or returning it unchanged.
                self._remember_pending_refresh(target, revision)
                return PlatformCredentialRequired(
                    reason="transient", observed_revision=revision
                )
            # Expired session or revoked refresh token: withhold and ask to sign
            # in again.
            self._pending_refresh.pop(key, None)
            self._remember_withheld(target, revision, "rejected")
            return PlatformCredentialRequired(
                reason="rejected", observed_revision=revision
            )
        self._pending_refresh.pop(key, None)
        self._remember_withheld(target, revision, "rejected")
        return await self._resolve_without_discovery_recovery(target)

    async def _resolve_without_discovery_recovery(
        self, target: PlatformCredentialTarget
    ) -> PlatformCredentialResult:
        """Resolve while already holding ``_reject_lock`` so a discovery 401
        cannot deadlock trying to re-acquire it.
        """
        return await self._resolve_snapshot(target, allow_unauthorized_recovery=False)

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
        self._pending_refresh.clear()
        self._refreshed = None
        self._last_user = None
        self._last_principal = None
        self._tenants.invalidate(user)

    def _just_refreshed(self, revision: str) -> bool:
        return (
            self._refreshed is not None
            and self._refreshed[0] == revision
            and self._clock() < self._refreshed[1] + _JUST_REFRESHED_S
        )

    def read_stored_tokens(self) -> OidcTokens | None:
        """Read the stored OIDC session, propagating storage/config errors."""
        return self._stored_tokens()

    def has_credential(self) -> bool:
        try:
            return self.read_stored_tokens() is not None
        except (OidcError, OidcStorageError):
            return False

    def credential_presence(self) -> bool | None:
        # One read: a second could see a keyring that answered in between.
        # A session stored for other OIDC settings is no sign-in for these:
        # ``False``. Settings that cannot be read (a typo in one shell's
        # ``VIBE_CLI_OIDC_*``) and a session not read yet on the loop
        # (``OidcSessionUnreadError``) or unreadable cannot tell: ``None``.
        try:
            return self.read_stored_tokens() is not None
        except (OidcError, OidcStorageError):
            return None

    def auth_telemetry(self) -> AuthTelemetry:
        return AuthTelemetry(
            auth_mechanism="oidc",
            auth_mechanism_source=self._mechanism_source,
            credential_source="cli_oidc",
        )

    def cached_principal(self) -> str | None:
        """The principal without refresh or discovery, for cache-only readers."""
        self._sync_session_generation()
        principal = self._stored_principal()
        if principal is not None:
            self._last_principal = principal
        return principal

    def known_principals(self) -> set[str]:
        principals: set[str] = set()
        if self._last_principal is not None:
            principals.add(self._last_principal)
        if (stored := self._stored_principal()) is not None:
            principals.add(stored)
        return principals

    def _stored_principal(self) -> str | None:
        try:
            config = OidcConfig.from_env(require_flag=False)
            stored = self._stored_tokens()
        except (OidcError, OidcStorageError):
            return None
        if stored is None:
            return None
        return principal_for_tokens(stored, self._tenants, audience=config.audience)


def principal_for_tokens(
    stored: OidcTokens, tenants: OidcTenantResolver, *, audience: str | None = None
) -> str | None:
    if not stored.subject:
        return None
    if audience is None:
        try:
            audience = OidcConfig.from_env(require_flag=False).audience
        except OidcError:
            audience = stored.audience
    selection = TenantSelection.from_env()
    tenant = tenants.cached(audience, _user(stored), selection)
    if tenant is None:
        tenant = _stored_tenant(stored, selection)
    if tenant is None:
        return None
    return tenant_principal(
        issuer=stored.issuer,
        client_id=stored.client_id,
        audience=stored.audience,
        subject=stored.subject,
        tenant=tenant,
    )


def _is_transient_oidc_failure(exc: OidcError) -> bool:
    """Whether an ``OidcError`` indicates a transient network/outage failure
    (sleep, offline, timeout, 5xx/429) rather than a revoked or expired sign-in.
    """
    return isinstance(exc, OidcDiscoveryFailed) or exc.reason in {
        "network_error",
        "timeout",
    }


def destination_allowed(config: OidcConfig, url: str) -> bool:
    """Whether ``url`` is the audience, a registered regional API origin, or a
    registered first-party web origin.
    """
    destination = normalized_origin(url, bare_origin=False, allow_websocket=True)
    if destination is None:
        return False
    allowed = {
        origin
        for raw in (config.audience, *config.regional_api_origins, *config.web_origins)
        if (origin := normalized_origin(raw, bare_origin=False)) is not None
    }
    return destination in allowed


def _user(tokens: OidcTokens) -> str:
    return f"{tokens.issuer}\0{tokens.client_id}\0{tokens.subject}"


def _fresh_id_token() -> str:
    from vibe.setup.auth import _oidc_runtime

    return _oidc_runtime._resolve_id_token()


_DEFAULT_FRESH_ID_TOKEN = _fresh_id_token


def _refreshed_id_token(rejected_revision: str) -> str:
    from vibe.setup.auth import _oidc_runtime

    return _oidc_runtime._refresh_id_token(rejected_revision)


def _stored_tenant(tokens: OidcTokens, selection: TenantSelection) -> OidcTenant | None:
    """The tenant persisted with ``tokens``, if it matches ``selection``."""
    stored = tokens.tenant
    if (
        stored is None
        or not stored.organization_id
        or stored.selection != selection.workspace_id
    ):
        return None
    return OidcTenant(stored.organization_id, stored.workspace_id or None)


def _save_stored_tenant(
    tokens: OidcTokens, tenant: StoredOidcTenant, expected_generation: int
) -> None:
    try:
        OidcCredentialStore().save_tenant(
            tokens, tenant, expected_generation=expected_generation
        )
    except OidcStorageError:
        # Requests still carry the tenant; persistent caches stay bypassed
        # until a later discovery saves it.
        pass


def _stored_tokens() -> OidcTokens | None:
    from vibe.setup.auth._oidc_runtime import read_stored_oidc_tokens

    return read_stored_oidc_tokens()


_default_tenant_resolver = OidcTenantResolver()
_default_tenant_resolver_lock = threading.Lock()
_default_tenant_resolver_generation = 0


def _sync_default_tenant_resolver(generation: int) -> None:
    global _default_tenant_resolver_generation
    with _default_tenant_resolver_lock:
        if generation != _default_tenant_resolver_generation:
            _default_tenant_resolver_generation = generation
            _default_tenant_resolver.invalidate()


def default_cli_tenant_resolver() -> OidcTenantResolver:
    """Shared CLI tenant resolver for callers outside an app-server connection."""
    _sync_default_tenant_resolver(oidc_session_generation())
    return _default_tenant_resolver


def clear_default_cli_tenant_resolver() -> None:
    """Drop the shared CLI tenant resolver cache."""
    global _default_tenant_resolver_generation
    with _default_tenant_resolver_lock:
        _default_tenant_resolver_generation = oidc_session_generation()
        _default_tenant_resolver.invalidate()


__all__ = [
    "CliOidcPlatformCredentialProvider",
    "clear_default_cli_tenant_resolver",
    "default_cli_tenant_resolver",
    "destination_allowed",
]
