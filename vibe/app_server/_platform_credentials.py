"""Desktop-owned platform credentials, resolved over the connection.

Desktop advertises one kind. An OAuth access token is sent as is; an OIDC ID
token names a user, not a tenant, so it is sent with the organization and
workspace headers the shared ``OidcTenantResolver`` reads with it.
"""

from __future__ import annotations

import asyncio
import base64
from collections import Counter, OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
import json
import time
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit
import uuid

from vibe.app_server._connection_protocol import (
    PlatformCredentialsKind,
    PlatformCredentialsRegistration,
    PlatformCredentialsResolveParams,
    PlatformCredentialsResolveResponse,
    PlatformCredentialsSnapshot,
)
from vibe.app_server._sign_in_endpoints import SignInEndpoints
from vibe.core.platform_auth import (
    AuthTelemetry,
    PlatformCredentialIdentity,
    PlatformCredentialRequired,
    PlatformCredentialResult,
    PlatformCredentialSnapshot,
    PlatformCredentialTarget,
)
from vibe.observability.logging import logger
from vibe.setup.auth._oidc_config import (
    AudienceAliases,
    OidcError,
    RegisteredAudienceAlias,
    declared_audience_aliases as _declared_audience_aliases,
    is_registered_console_origin,
    is_registered_primary_audience,
    normalized_origin,
    registered_audience_alias,
)
from vibe.setup.auth._oidc_tenant import (
    OidcDiscoveryFailed,
    OidcTenantResolver,
    OidcUnauthorized,
    TenantSelection,
    tenant_principal,
)

_MINIMUM_VALIDITY_MS = 60_000
_MAX_WITHHELD_REVISIONS = 64
# Matches Desktop's ``JUST_REFRESHED_MS`` cooldown window: bounds a local
# guard when a non-compliant broker keeps rotating instead of answering
# ``unauthorized_after_refresh`` itself.
_LOCAL_LOOP_GUARD_S = 120.0


@dataclass(frozen=True, slots=True)
class SnapshotOwner:
    revision: str
    # As the client named it; None when it named none.
    organization_id: str | None
    # Issuer, client and subject of the ID token.
    user: str


_SOURCE = "the Desktop OIDC session"

type PlatformCredentialsResolver = Callable[
    [PlatformCredentialsResolveParams], Awaitable[PlatformCredentialsResolveResponse]
]


class ConnectionPlatformCredentialProvider:
    """Resolve Desktop-owned tokens without owning refresh material."""

    def __init__(
        self,
        resolver: PlatformCredentialsResolver,
        *,
        tenants: OidcTenantResolver,
        kind: PlatformCredentialsKind = "oauth_access_token",
        audience: str | None = None,
        clock: Callable[[], float] = time.monotonic,
        declared_aliases: AudienceAliases | None = None,
    ) -> None:
        self._resolver = resolver
        self._kind: PlatformCredentialsKind = kind
        # Alias origins the client declared for an issuer with no registration
        # built in (``aliases_from_declaration``); its token goes there only
        # when its ``iss`` is that issuer (``_resolve``).
        self._declared_aliases: AudienceAliases = dict(declared_aliases or {})
        # The server Desktop signed in to, when it named one: its API is the
        # token's audience, and its chat host accepts the same token.
        self._sign_in = SignInEndpoints.from_audience(audience)
        self._namespace = f"{kind}:desktop_connection"
        self._tenants = tenants
        self._clock = clock
        self._generation = 0
        self._principal: str | None = None
        # The last ID-token snapshot's revision, the organization the client
        # named with it and the user it names: what another session borrowing
        # it checks against its own account.
        self._issued: SnapshotOwner | None = None
        # Latest issued snapshot per audience (any kind), together with the
        # monotonic epoch at which it was recorded. Only used to answer stale
        # delayed 401s for revisions explicitly known to have been superseded
        # (never for an arbitrary concurrent revision), so an out-of-order
        # resolve can never mask a genuine 401 for the current revision.
        self._latest_snapshots_by_audience: dict[str, PlatformCredentialSnapshot] = {}
        # Revisions superseded by a newer revision for the same audience
        # (recorded whenever a rotation replaces an older revision, whether
        # via ``reject()`` or via Desktop rotating on a plain ``resolve()``).
        # Bounded per provider instance; cleared on ``invalidate()``.
        self._superseded_revisions: OrderedDict[tuple[str, str], None] = OrderedDict()
        # Revisions Desktop refused to replace (returned the same revision or
        # reported ``unauthorized_after_refresh``), withheld locally so a
        # non-compliant or racing broker cannot loop.
        self._withheld: OrderedDict[
            str, Literal["rejected", "unauthorized_after_refresh"]
        ] = OrderedDict()
        # Time-bounded local guard only for a non-compliant broker that keeps
        # minting fresh revisions during discovery instead of answering
        # ``unauthorized_after_refresh`` itself. Never set when Desktop cleanly
        # reports ``unauthorized_after_refresh``, because Desktop owns that
        # cooldown window and recovers without emitting ``invalidated``.
        self._local_loop_guard: tuple[PlatformCredentialRequired, float] | None = None
        # Serializes 401 rejection handling so concurrent 401s for the same
        # revision forward at most one refresh request to Desktop.
        self._reject_lock = asyncio.Lock()
        self._user: str | None = None
        # Reference count of in-flight discoveries per user, before commit to
        # ``_user``. Logout during that wait must drop every in-flight user's
        # cached tenant entry (even if another concurrent discovery for the
        # same user already finished).
        self._discovery_users: Counter[str] = Counter()

    def invalidate(self) -> None:
        self._generation += 1
        self._principal = None
        # A logout or account switch may change the user's memberships.
        stale = set(self._discovery_users)
        if self._user is not None:
            stale.add(self._user)
        self._user = None
        self._discovery_users.clear()
        self._issued = None
        self._latest_snapshots_by_audience.clear()
        self._superseded_revisions.clear()
        self._withheld.clear()
        self._local_loop_guard = None
        for user in stale:
            self._tenants.invalidate(user)

    def sign_in_endpoints(self) -> SignInEndpoints | None:
        return self._sign_in

    def owner_of(self, revision: str) -> SnapshotOwner | None:
        """Who snapshot ``revision`` belongs to, when it is the last one."""
        issued = self._issued
        return issued if issued is not None and issued.revision == revision else None

    def has_credential(self) -> bool:
        # Desktop owns the session: only a resolution can tell.
        return True

    def auth_telemetry(self) -> AuthTelemetry | None:
        if self._kind in {"oidc_id_token", "oauth_access_token"}:
            return AuthTelemetry(
                auth_mechanism="oidc", credential_source="desktop_oidc"
            )
        return None

    def cached_principal(self) -> str | None:
        """The principal of the last snapshot, until Desktop invalidates it."""
        return self._principal

    def _remember_withheld(
        self, revision: str, reason: Literal["rejected", "unauthorized_after_refresh"]
    ) -> None:
        self._withheld[revision] = reason
        self._withheld.move_to_end(revision)
        while len(self._withheld) > _MAX_WITHHELD_REVISIONS:
            self._withheld.popitem(last=False)

    def _remember_superseded(self, audience: str, revision: str) -> None:
        key = (audience, revision)
        self._superseded_revisions[key] = None
        self._superseded_revisions.move_to_end(key)
        while len(self._superseded_revisions) > _MAX_WITHHELD_REVISIONS:
            self._superseded_revisions.popitem(last=False)

    def _active_local_loop_guard(self) -> PlatformCredentialRequired | None:
        guard = self._local_loop_guard
        if guard is None:
            return None
        refusal, expires_at = guard
        if self._clock() >= expires_at:
            self._local_loop_guard = None
            return None
        return refusal

    def _latch_local_loop_guard(
        self,
        *,
        observed_revision: str | None = None,
        withhold_revision: str | None = None,
    ) -> PlatformCredentialRequired:
        if withhold_revision is not None:
            self._remember_withheld(withhold_revision, "unauthorized_after_refresh")
        refusal = PlatformCredentialRequired(
            reason="unauthorized_after_refresh", observed_revision=observed_revision
        )
        self._local_loop_guard = (refusal, self._clock() + _LOCAL_LOOP_GUARD_S)
        return refusal

    def blocks_target(self, target: PlatformCredentialTarget) -> bool:
        """Whether this connection's dedicated sign-in server forbids sending
        its token to ``target``.

        On a Connected Private Cloud or custom home server, Desktop may still
        lend its SaaS ID token for ``https://api.mistral.ai`` so
        ``console.mistral.ai`` reads keep working. Refusing Mistral's public
        API, regional API, and public chat hosts here ensures calls that miss
        endpoint routing fail closed instead of leaking to public SaaS.
        """
        if (
            self._kind != "oidc_id_token"
            or self._sign_in is None
            or self._sign_in.is_public_api
        ):
            return False
        origin = _audience_from_base_url(target.base_url)
        target_origin = normalized_origin(origin)
        sign_in_origin = normalized_origin(self._sign_in.origin)
        sign_in_chat = (
            normalized_origin(self._sign_in.vibe_base_url)
            if self._sign_in.vibe_base_url is not None
            else None
        )
        if target_origin is not None and target_origin in {
            sign_in_origin,
            sign_in_chat,
        }:
            return False
        alias = registered_audience_alias(origin, self._declared_aliases)
        if alias is not None and normalized_origin(alias.audience) == sign_in_origin:
            return False
        if is_registered_console_origin(origin):
            return False
        return is_registered_primary_audience(origin) or alias is not None

    async def resolve(
        self, target: PlatformCredentialTarget
    ) -> PlatformCredentialResult:
        if self.blocks_target(target):
            return PlatformCredentialRequired(reason="invalid")
        if (refusal := self._active_local_loop_guard()) is not None:
            return refusal
        return await self._resolve(target)

    def _resolve_audience(
        self, target: PlatformCredentialTarget
    ) -> tuple[str, RegisteredAudienceAlias | None]:
        audience = target.audience or _audience_from_base_url(target.base_url)
        # Desktop lends its ID token for the API audience only. A registered
        # first-party alias origin (chat, console, regional API) accepts
        # that same token, so it is asked for the primary audience and sent
        # there by this server's rule.
        alias = (
            registered_audience_alias(audience, self._declared_aliases)
            if self._kind == "oidc_id_token" and target.audience is None
            else None
        )
        if alias is not None:
            audience = alias.audience
        elif (
            self._kind == "oidc_id_token"
            and self._sign_in is not None
            and (signed_in := self._sign_in.audience_for(target)) is not None
        ):
            # The signed-in server's API, asked for as Desktop spelled it (it
            # compares the exact string), and its chat host, as a registered
            # alias is for Mistral's own: the token is for its API.
            audience = signed_in
        return audience, alias

    async def reject(
        self,
        target: PlatformCredentialTarget,
        *,
        observed: PlatformCredentialIdentity,
        reason: Literal["http_unauthorized"],
    ) -> PlatformCredentialResult:
        del reason
        if (
            self.blocks_target(target)
            or observed.kind != self._kind
            or observed.cache_namespace != self._namespace
        ):
            return PlatformCredentialRequired(reason="invalid")
        audience, _ = self._resolve_audience(target)
        async with self._reject_lock:
            if (refusal := self._active_local_loop_guard()) is not None:
                return refusal
            if (withheld := self._withheld.get(observed.revision)) is not None:
                return PlatformCredentialRequired(
                    reason=withheld, observed_revision=observed.revision
                )
            latest_snapshot = self._latest_snapshots_by_audience.get(audience)
            if (
                (audience, observed.revision) in self._superseded_revisions
                and latest_snapshot is not None
                and latest_snapshot.revision != observed.revision
            ):
                if (
                    latest_withheld := self._withheld.get(latest_snapshot.revision)
                ) is not None:
                    return PlatformCredentialRequired(
                        reason=latest_withheld,
                        observed_revision=latest_snapshot.revision,
                    )
                # ``observed.revision`` was explicitly superseded by a newer,
                # non-withheld revision for this audience: answer stale delayed
                # 401s directly from the latest known snapshot without asking
                # Desktop to resolve or refresh again.
                return latest_snapshot
            generation = self._generation
            result = await self._resolve(target, rejected_revision=observed.revision)
            if generation == self._generation:
                if (
                    isinstance(result, PlatformCredentialSnapshot)
                    and result.revision != observed.revision
                ):
                    self._remember_superseded(audience, observed.revision)
                    self._latest_snapshots_by_audience[audience] = result
                elif isinstance(result, PlatformCredentialRequired):
                    if result.reason == "rejected":
                        self._remember_withheld(observed.revision, "rejected")
                    elif result.reason == "unauthorized_after_refresh":
                        self._remember_withheld(
                            observed.revision, "unauthorized_after_refresh"
                        )
            return result

    def _validate_resolved_snapshot(
        self,
        resolved: PlatformCredentialsSnapshot,
        *,
        audience: str,
        alias_issuer: str | None,
        rejected_revision: str | None,
        discovery_rejected: bool,
        forbid_discovery_retry: bool,
    ) -> PlatformCredentialRequired | None:
        if (
            resolved.audience != audience
            or resolved.kind != self._kind
            # Another issuer's token: the registered alias origins are not its own.
            or (
                alias_issuer is not None
                and _unverified_claims(resolved.token).get("iss") != alias_issuer
            )
        ):
            return PlatformCredentialRequired(reason="invalid")
        if rejected_revision is not None and resolved.revision == rejected_revision:
            # Guard against a non-compliant or racing Desktop broker returning
            # the exact revision we just reported as rejected.
            if discovery_rejected:
                return self._latch_local_loop_guard(
                    observed_revision=resolved.revision,
                    withhold_revision=resolved.revision,
                )
            self._remember_withheld(resolved.revision, "rejected")
            return PlatformCredentialRequired(
                reason="rejected", observed_revision=resolved.revision
            )
        if (withheld := self._withheld.get(resolved.revision)) is not None:
            return PlatformCredentialRequired(
                reason=withheld, observed_revision=resolved.revision
            )
        if forbid_discovery_retry:
            # Desktop was already told the refreshed discovery token was
            # refused, yet returned another snapshot instead of an error.
            # Never loop into a third discovery attempt.
            return self._latch_local_loop_guard(
                observed_revision=resolved.revision, withhold_revision=resolved.revision
            )
        return None

    async def _resolve(
        self,
        target: PlatformCredentialTarget,
        *,
        rejected_revision: str | None = None,
        _discovery_rejected_revisions: frozenset[str] = frozenset(),
        _forbid_discovery_retry: bool = False,
    ) -> PlatformCredentialResult:
        audience, alias = self._resolve_audience(target)
        generation = self._generation
        try:
            resolved = await self._resolver(
                PlatformCredentialsResolveParams(
                    audience=audience,
                    minimum_validity_ms=_MINIMUM_VALIDITY_MS,
                    rejected_revision=rejected_revision,
                )
            )
        except Exception:
            return PlatformCredentialRequired(reason="transient")
        if generation != self._generation:
            return PlatformCredentialRequired(reason="reauthentication_required")
        if not isinstance(resolved, PlatformCredentialsSnapshot):
            if (
                rejected_revision is not None
                and resolved.reason == "unauthorized_after_refresh"
            ):
                # Withhold only the rejected revision; Desktop itself owns the
                # ``JUST_REFRESHED`` window and will recover without emitting
                # ``invalidated`` once a fresh revision is minted.
                self._remember_withheld(rejected_revision, "unauthorized_after_refresh")
            return PlatformCredentialRequired(reason=resolved.reason)
        if (
            refusal := self._validate_resolved_snapshot(
                resolved,
                audience=audience,
                alias_issuer=alias.issuer if alias is not None else None,
                rejected_revision=rejected_revision,
                discovery_rejected=bool(_discovery_rejected_revisions),
                forbid_discovery_retry=_forbid_discovery_retry,
            )
        ) is not None:
            return refusal
        tenant = await self._tenant(audience, resolved.token, generation, resolved)
        if not isinstance(tenant, tuple):
            prior_rejected = (
                _discovery_rejected_revisions | {rejected_revision}
                if rejected_revision is not None
                else _discovery_rejected_revisions
            )
            return await self._without_tenant(
                tenant,
                target,
                resolved.revision,
                generation=generation,
                rejected_revisions=prior_rejected,
            )
        tenant_headers, principal = tenant
        snapshot = PlatformCredentialSnapshot(
            kind=self._kind,
            headers={"Authorization": f"Bearer {resolved.token}", **tenant_headers},
            cache_namespace=self._namespace,
            revision=resolved.revision,
            expires_at=datetime.fromtimestamp(resolved.expires_at / 1000, tz=UTC),
            source=_SOURCE,
            principal=principal,
        )
        if generation == self._generation:
            if (audience, snapshot.revision) not in self._superseded_revisions:
                self._latest_snapshots_by_audience[audience] = snapshot
        return snapshot

    async def _without_tenant(
        self,
        failure: PlatformCredentialRequired | Literal["unauthorized"],
        target: PlatformCredentialTarget,
        revision: str,
        *,
        generation: int,
        rejected_revisions: frozenset[str],
    ) -> PlatformCredentialResult:
        """Why the token cannot be sent. When workspace discovery refused it,
        Desktop decides: it refreshes the token once, and answers
        ``unauthorized_after_refresh`` when the refreshed one is refused.
        """
        if failure != "unauthorized":
            return failure
        if generation != self._generation:
            return PlatformCredentialRequired(reason="reauthentication_required")
        if revision in rejected_revisions:
            return self._latch_local_loop_guard(
                observed_revision=revision, withhold_revision=revision
            )
        if len(rejected_revisions) >= 1:
            # Desktop refreshed once during discovery and the replacement was
            # also refused: tell Desktop about the refused replacement (so it
            # can record/return ``unauthorized_after_refresh``), and stop
            # locally if it still keeps returning a token instead of an error.
            return await self._resolve(
                target,
                rejected_revision=revision,
                _discovery_rejected_revisions=rejected_revisions | {revision},
                _forbid_discovery_retry=True,
            )
        return await self._resolve(
            target,
            rejected_revision=revision,
            _discovery_rejected_revisions=rejected_revisions | {revision},
        )

    async def _tenant(
        self,
        audience: str,
        id_token: str,
        generation: int,
        resolved: PlatformCredentialsSnapshot,
    ) -> (
        tuple[dict[str, str], str | None]
        | PlatformCredentialRequired
        | Literal["unauthorized"]
    ):
        """An ID token's tenant headers and principal; none for an access token.
        ``"unauthorized"`` when the platform refused the token itself.
        """
        if self._kind != "oidc_id_token":
            return {}, None
        claims = _unverified_claims(id_token)
        issuer, client_id, subject = (
            claims.get("iss"),
            _client_id(claims.get("aud")),
            claims.get("sub"),
        )
        selection = _tenant_selection(resolved)
        if not (
            isinstance(issuer, str)
            and isinstance(subject, str)
            and client_id
            and subject
        ):
            return PlatformCredentialRequired(reason="invalid")
        # Keep one stable tenant discovery and principal per connection even
        # when a Connected Private Cloud connection lends its SaaS ID token to
        # both its tenant API (``self._sign_in.audience``) and
        # ``console.mistral.ai`` (``https://api.mistral.ai``), so discovery
        # always hits the tenant API and process caches do not thrash or miss
        # invalidation on sign-out.
        principal_audience = (
            self._sign_in.audience if self._sign_in is not None else audience
        )
        user = f"{issuer}\0{client_id}\0{subject}"
        self._discovery_users[user] += 1
        try:
            tenant = await self._tenants.resolve(
                principal_audience, user, id_token, selection
            )
        except OidcUnauthorized:
            return "unauthorized"
        except OidcError as exc:
            # Discovery that got no answer is not a refusal: the network may be
            # down, or the computer just woke. Signing in again would not help.
            return PlatformCredentialRequired(
                reason=(
                    "transient"
                    if isinstance(exc, OidcDiscoveryFailed)
                    else "reauthentication_required"
                )
            )
        finally:
            if generation == self._generation:
                remaining = self._discovery_users.get(user, 0) - 1
                if remaining > 0:
                    self._discovery_users[user] = remaining
                else:
                    self._discovery_users.pop(user, None)
        # A logout during discovery does not cache the answer, but still
        # returns it to whoever was waiting, including a caller that joined
        # after the logout. That answer belongs to the previous session.
        if generation != self._generation or (
            not selection.organization_id
            and self._tenants.cached(principal_audience, user, selection) is None
        ):
            return PlatformCredentialRequired(reason="reauthentication_required")
        self._user = user
        self._issued = SnapshotOwner(
            revision=resolved.revision,
            organization_id=normalized_uuid(resolved.organization_id),
            user=user,
        )
        self._principal = tenant_principal(
            issuer=issuer,
            client_id=client_id,
            audience=principal_audience,
            subject=subject,
            tenant=tenant,
        )
        return tenant.headers, self._principal


def _tenant_selection(resolved: PlatformCredentialsSnapshot) -> TenantSelection:
    """Which tenant ID-token requests belong to, most explicit first.

    An operator's env override wins -- any component of it: a workspace-only
    override goes to discovery filtered to that workspace, so its own
    organization answers and the pair cannot disagree. Then the tenant the
    Desktop named from its own session, unless it is malformed, in which case
    the override or discovery decides rather than failing the session.
    Without an override or a named tenant, the resolver's discovery picks one
    -- which for a user in more than one organization is the first workspace in
    the list, not necessarily the organization they work in.
    """
    override = TenantSelection.from_env()
    if (
        override.organization_id
        or override.workspace_id
        or resolved.organization_id is None
    ):
        if (override.organization_id or override.workspace_id) and (
            resolved.organization_id is not None
        ):
            logger.warning(
                "OIDC tenant override (organization=%r, workspace=%r) shadows "
                "the tenant the Desktop named (organization=%r)",
                override.organization_id,
                override.workspace_id,
                resolved.organization_id,
            )
        else:
            logger.debug(
                "OIDC tenant selection from the environment override "
                "(organization=%r, workspace=%r)",
                override.organization_id,
                override.workspace_id,
            )
        return override
    try:
        organization_id = str(uuid.UUID(resolved.organization_id))
    except ValueError:
        logger.warning(
            "Desktop named organization %r, which is not a UUID; "
            "falling back to workspace discovery",
            resolved.organization_id,
        )
        return override
    workspace_id = ""
    if resolved.workspace_id:
        try:
            workspace_id = str(uuid.UUID(resolved.workspace_id))
        except ValueError:
            logger.warning(
                "Desktop named workspace %r, which is not a UUID; "
                "keeping the organization alone",
                resolved.workspace_id,
            )
    logger.debug(
        "OIDC tenant selection from the Desktop-named session "
        "(organization=%s, workspace=%r)",
        organization_id,
        workspace_id,
    )
    return TenantSelection(organization_id=organization_id, workspace_id=workspace_id)


def normalized_uuid(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return value


def aliases_from_declaration(
    registration: PlatformCredentialsRegistration | None,
) -> AudienceAliases:
    """The alias origins a client declared for its own OIDC registration.

    A declaration for an issuer built in, with a URL that is not HTTPS, or
    claiming a built-in origin is logged and dropped rather than failing the
    connection (the strict check, which raises, is ``_declared_audience_aliases``).
    """
    if registration is None:
        return {}
    try:
        return _declared_audience_aliases(
            registration.issuer,
            registration.audience,
            [*registration.web_origins, *registration.regional_api_origins],
        )
    except OidcError as exc:
        logger.warning("Ignoring the declared OIDC registration: %s", exc)
        return {}


def _unverified_claims(token: str) -> dict[str, Any]:
    """The payload of a JWT Desktop just issued us; it is not a trust decision:
    the platform verifies the token, these claims only key the tenant cache.
    """
    try:
        payload = token.split(".")[1]
        decoded = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        claims = json.loads(decoded)
    except (IndexError, ValueError):
        return {}
    return claims if isinstance(claims, dict) else {}


def _client_id(audience: object) -> str | None:
    if isinstance(audience, str):
        return audience or None
    if isinstance(audience, list) and audience and isinstance(audience[0], str):
        return audience[0]
    return None


def _audience_from_base_url(base_url: str) -> str:
    # PlatformCredentialTarget already validated and normalized the URL.
    parsed = urlsplit(base_url)
    return urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))


__all__ = [
    "ConnectionPlatformCredentialProvider",
    "PlatformCredentialsResolver",
    "SnapshotOwner",
    "aliases_from_declaration",
    "normalized_uuid",
]
