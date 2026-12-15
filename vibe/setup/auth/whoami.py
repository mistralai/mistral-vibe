"""Account plan and tenant-domain discovery primitives.

API keys read ``/api/vibe/whoami``; OIDC sessions read
``/api/vibe/account-context``, the only one accepting an ID token. Both map
onto ``WhoAmIResult``.

Lives under ``setup/auth`` (not ``app_server``) because onboarding and the ACP
auth controller both need it before an app server exists. ``AccountController``
in ``vibe.app_server._account`` re-imports these types for its runtime plan
lookups.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import json
import os
import time
from typing import Any, Final, Protocol
from urllib.parse import urlparse

import httpx2
from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

from vibe.app_server.models import AccountPlanKind
from vibe.core.config import ProviderConfig
from vibe.core.paths import WHOAMI_CACHE_FILE
from vibe.core.platform_auth import (
    ApiKeyPlatformCredentialProvider,
    AuthTelemetry,
    AuthTelemetryProvider,
    CachedPrincipal,
    PlatformCredentialProvider,
    PlatformCredentialRequired,
    PlatformCredentialSnapshot,
    PlatformCredentialUnavailable,
    PrincipalInvalidationTracker,
    ScopeKey,
    credential_scope,
)
from vibe.core.platform_auth._mistral import (
    credential_request,
    is_user_principal,
    resolve_snapshot,
)
from vibe.core.utils.keyed_cache import KeyedCache
from vibe.observability.logging import logger

_PRINCIPAL_TIMEOUT_SECONDS = 5.0
_WHOAMI_PATH = "/api/vibe/whoami"
_ACCOUNT_CONTEXT_PATH = "/api/vibe/account-context"
# /whoami reports the key's access scope; /account-context reports the boolean.
_PRIVATE_ACCESS_BY_SCOPE: Final = {"shared_only": False, "personal_and_shared": True}

# Sentinel for plan fields (user_plan, planName, planType) when there is no
# Mistral provider configured at all — the user is not one of ours, so there
# is nothing to look up. This is an *expected* absence.
#
# It is deliberately distinct from ``None``: ``None`` is reserved for the case
# where a Mistral credential exists and we tried to populate the fields but the
# lookup failed (missing key / whoami timeout / network / unmapped plan). In
# other words ``None`` signals a problem in *our* system worth alerting on,
# whereas ``NO_PLAN_DATA`` is the benign "not our user" state.
#
# Note: whether the active model is Mistral is NOT what gates this — a user on
# a third-party model who still has a Mistral provider configured gets their
# real plan. Only the render layer gates on the active backend.
NO_PLAN_DATA = "NO_PLAN_DATA"

# Fail-closed sentinel for a present-but-malformed (non-string) api_key_scope
# wire value. Distinct from None, which means the field was absent, null, or
# blank (e.g. an older backend without api_key_scope, per ADR 0014).
UNKNOWN_API_KEY_SCOPE: Final = "unknown"


class WhoAmIResult(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    plan_type: AccountPlanKind
    plan_name: str
    prompt_switching_to_pro_plan: bool = False
    organization_id: str | None = None
    organization_name: str | None = None
    workspace_id: str | None = None
    workspace_name: str | None = None
    organization_kind: str | None = None
    customer_id: str | None = None
    api_base: str | None = None
    vibe_base: str | None = None
    has_paid_vibe_entitlement: bool = False
    can_access_private_resources: bool | None = None
    api_key_scope: str | None = None

    @field_validator("plan_type", mode="before")
    @classmethod
    def parse_plan_type(cls, value: object) -> AccountPlanKind:
        if not isinstance(value, str):
            raise ValueError("plan_type must be a string")
        try:
            return AccountPlanKind(value.strip().lower())
        except ValueError as exc:
            raise ValueError(f"Unsupported plan_type: {value}") from exc

    @field_validator("api_key_scope", mode="before")
    @classmethod
    def parse_api_key_scope(cls, value: object) -> str | None:
        """Normalize optional ``api_key_scope`` from backend responses.

        ``None`` and blank strings normalize to ``None`` (absent / older backend
        that does not emit ``api_key_scope``). Present non-string malformed
        values map to ``UNKNOWN_API_KEY_SCOPE`` so eligibility gates fail closed
        instead of falling back to ``plan_type``.
        """
        if value is None:
            return None
        if not isinstance(value, str):
            return UNKNOWN_API_KEY_SCOPE
        normalized = value.strip().lower()
        return normalized or None

    @classmethod
    def from_whoami(cls, payload: object) -> WhoAmIResult:
        if not isinstance(payload, dict):
            raise ValueError("whoami response must be an object")
        scope = payload.get("primitive_access_scope")
        can_access_private_resources = (
            _PRIVATE_ACCESS_BY_SCOPE.get(scope) if isinstance(scope, str) else None
        )
        return cls.model_validate({
            **payload,
            "can_access_private_resources": can_access_private_resources,
        })


class AccountGatewayUnauthorized(Exception):
    pass


class AccountGatewayForbidden(AccountGatewayUnauthorized):
    """HTTP 403: the request/account was refused, not the credential itself."""


class AccountGatewayUnavailable(Exception):
    pass


class AccountGateway(Protocol):
    async def read(
        self,
        *,
        base_url: str,
        credentials: PlatformCredentialProvider,
        timeout: float | None = None,
    ) -> WhoAmIResult: ...


class HttpAccountGateway:
    async def read(
        self,
        *,
        base_url: str,
        credentials: PlatformCredentialProvider,
        timeout: float | None = None,
    ) -> WhoAmIResult:
        # The endpoint follows the credential: only /account-context takes a
        # user token. Resolved for the origin, then sent to the chosen path.
        snapshot = await resolve_snapshot(credentials, base_url)
        if isinstance(snapshot, PlatformCredentialRequired):
            if snapshot.reason == "rejected":
                raise AccountGatewayUnauthorized()
            raise AccountGatewayUnavailable(f"No credential ({snapshot.reason})")
        api_key = snapshot.kind == "api_key"
        path = _WHOAMI_PATH if api_key else _ACCOUNT_CONTEXT_PATH
        try:
            response = await credential_request(
                credentials, "GET", f"{base_url.rstrip('/')}{path}", timeout=timeout
            )
        except (httpx2.RequestError, PlatformCredentialUnavailable) as exc:
            raise AccountGatewayUnavailable() from exc

        if response.status_code == httpx2.codes.UNAUTHORIZED:
            raise AccountGatewayUnauthorized()
        if response.status_code == httpx2.codes.FORBIDDEN:
            raise AccountGatewayForbidden()
        if not response.is_success:
            raise AccountGatewayUnavailable(
                f"Unexpected account response status {response.status_code}"
            )

        try:
            payload = response.json()
            if api_key:
                return WhoAmIResult.from_whoami(payload)
            return WhoAmIResult.model_validate(payload)
        except (ValueError, ValidationError) as exc:
            raise AccountGatewayUnavailable("Invalid account response") from exc


# Long enough for every session a burst of clients opens to read one answer.
_SHARED_READ_REUSE_SECONDS = 10.0


class _WhoAmINotFoundError(Exception):
    pass


class _WhoAmIPrincipalChangedError(Exception):
    pass


class SharedAccountGateway:
    """``AccountGateway`` sharing reads per origin and principal for a few seconds; failures are not reused."""

    def __init__(
        self,
        gateway: AccountGateway,
        *,
        reuse_seconds: float = _SHARED_READ_REUSE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self._gateway = gateway
        self._clock = clock
        self._wall_clock = wall_clock
        self._reads: KeyedCache[ScopeKey, WhoAmIResult] = KeyedCache(
            reuse_seconds, clock=clock
        )
        self._whoami_reads: KeyedCache[tuple[str, str], WhoAmIResult] = KeyedCache(
            _WHOAMI_CACHE_TTL_SECONDS, clock=clock
        )
        self._whoami_failed_at: dict[tuple[str, str], float] = {}
        self._whoami_evicted_at: dict[str, float] = {}
        self._whoami_evicted_all_at: float | None = None
        self._whoami_refreshed_since_all: set[str] = set()
        self._invalidations = PrincipalInvalidationTracker()

    def invalidate_principal(self, principal: str | None) -> None:
        self._invalidations.record(principal)
        now = self._wall_clock()
        if principal is None:
            self._whoami_evicted_all_at = now
            self._whoami_refreshed_since_all.clear()
            self._reads.invalidate(lambda _key: True)
            self._whoami_reads.invalidate(lambda _key: True)
            self._whoami_failed_at.clear()
            return
        self._whoami_evicted_at[principal] = now
        self._whoami_refreshed_since_all.discard(principal)
        self._reads.invalidate(lambda key: key.matches_principal(principal))
        self._whoami_reads.invalidate(lambda key: key[1] == principal)
        for key in [k for k in self._whoami_failed_at if k[1] == principal]:
            del self._whoami_failed_at[key]

    def _clear_whoami_eviction(self, principal: str) -> None:
        self._whoami_evicted_at.pop(principal, None)
        if self._whoami_evicted_all_at is not None:
            self._whoami_refreshed_since_all.add(principal)

    def _load_fresh_disk_whoami(
        self, principal: str
    ) -> tuple[WhoAmIResult, float] | None:
        now = self._wall_clock()
        record = load_cached_whoami_record(principal, now=now)
        if record is None:
            return None
        result, stored_at = record
        evicted_all = (
            None
            if principal in self._whoami_refreshed_since_all
            else self._whoami_evicted_all_at
        )
        evicted_principal = self._whoami_evicted_at.get(principal)
        cutoff = (
            evicted_principal
            if evicted_all is None
            else (
                evicted_all
                if evicted_principal is None
                else max(evicted_all, evicted_principal)
            )
        )
        if cutoff is not None and stored_at <= int(cutoff):
            return None
        remaining_ttl = (stored_at + _WHOAMI_CACHE_TTL_SECONDS) - now
        if remaining_ttl <= 0:
            return None
        return result, remaining_ttl

    async def read(
        self,
        *,
        base_url: str,
        credentials: PlatformCredentialProvider,
        timeout: float | None = None,
    ) -> WhoAmIResult:
        started_seq = self._invalidations.seq
        scope = await credential_scope(credentials, base_url)
        if scope is None:
            return await self._gateway.read(
                base_url=base_url, credentials=credentials, timeout=timeout
            )
        if self._invalidations.scope_was_invalidated(scope.key, started_seq):
            return await self._gateway.read(
                base_url=base_url, credentials=scope.credentials, timeout=timeout
            )
        return await self._reads.get(
            scope.key,
            lambda: self._gateway.read(
                base_url=base_url, credentials=scope.credentials, timeout=timeout
            ),
        )

    async def _read_uncached_whoami(
        self,
        *,
        base_url: str,
        credentials: PlatformCredentialProvider,
        timeout: float | None,
        started_seq: int,
    ) -> WhoAmIResult | None:
        try:
            result = await self.read(
                base_url=base_url, credentials=credentials, timeout=timeout
            )
        except (AccountGatewayUnauthorized, AccountGatewayUnavailable):
            return None
        resolved_principal = await credential_principal(credentials, base_url)
        if self._invalidations.was_invalidated(resolved_principal, started_seq):
            return None
        return result

    async def resolve_cached(
        self,
        *,
        base_url: str,
        credentials: PlatformCredentialProvider,
        timeout: float | None = None,
        retry_after_s: float = 0.0,
    ) -> WhoAmIResult | None:
        started_seq = self._invalidations.seq
        principal = await credential_principal(credentials, base_url)
        if self._invalidations.was_invalidated(principal, started_seq):
            return None
        if principal is None:
            return await self._read_uncached_whoami(
                base_url=base_url,
                credentials=credentials,
                timeout=timeout,
                started_seq=started_seq,
            )
        key = (base_url, principal)
        failed_at = self._whoami_failed_at.get(key)
        if (
            retry_after_s > 0
            and failed_at is not None
            and self._clock() - failed_at < retry_after_s
        ):
            disk_entry = self._load_fresh_disk_whoami(principal)
            if disk_entry is not None:
                self._whoami_failed_at.pop(key, None)
            return disk_entry[0] if disk_entry is not None else None

        async def fetch() -> tuple[WhoAmIResult, float]:
            if (disk_entry := self._load_fresh_disk_whoami(principal)) is not None:
                return disk_entry
            try:
                result = await self.read(
                    base_url=base_url, credentials=credentials, timeout=timeout
                )
            except (AccountGatewayUnauthorized, AccountGatewayUnavailable) as exc:
                logger.info(
                    "Failed to fetch /whoami for cache (%s), skipping",
                    type(exc).__name__,
                )
                raise _WhoAmINotFoundError from exc
            resolved_after = await credential_principal(credentials, base_url)
            if self._invalidations.was_invalidated(principal, started_seq):
                raise _WhoAmINotFoundError
            if principal != resolved_after:
                raise _WhoAmIPrincipalChangedError
            store_cached_whoami(principal, result, stored_at=int(self._wall_clock()))
            self._clear_whoami_eviction(principal)
            return result, _WHOAMI_CACHE_TTL_SECONDS

        try:
            whoami: WhoAmIResult | None = await self._whoami_reads.get_with_ttl(
                key, fetch
            )
        except _WhoAmIPrincipalChangedError:
            whoami = None
        except _WhoAmINotFoundError:
            if (
                not self._invalidations.was_invalidated(principal, started_seq)
                and retry_after_s > 0
            ):
                self._whoami_failed_at[key] = self._clock()
            whoami = None
        if whoami is None or self._invalidations.was_invalidated(
            principal, started_seq
        ):
            return None
        self._whoami_failed_at.pop(key, None)
        return whoami


async def fetch_whoami(
    base_url: str,
    credentials: PlatformCredentialProvider,
    *,
    timeout: float | None = None,
) -> WhoAmIResult | None:
    """Fetch /whoami without raising — returns None on any failure.

    Intended for onboarding-time discovery where a missing/misbehaving endpoint
    should degrade gracefully rather than block the sign-in.
    """
    try:
        return await HttpAccountGateway().read(
            base_url=base_url, credentials=credentials, timeout=timeout
        )
    except (AccountGatewayUnauthorized, AccountGatewayUnavailable) as exc:
        logger.info("Failed to fetch /whoami (%s), skipping", type(exc).__name__)
        return None


_WHOAMI_CACHE_TTL_SECONDS: Final = 6 * 60 * 60
# Bump when WhoAmIResult gains a field that older entries would silently default.
_WHOAMI_CACHE_FORMAT: Final = 4


def load_cached_whoami_record(
    principal: str, *, now: float | None = None
) -> tuple[WhoAmIResult, int] | None:
    entry = _read_whoami_entries().get(principal)
    if not isinstance(entry, dict) or entry.get("format") != _WHOAMI_CACHE_FORMAT:
        return None
    stored_at = entry.get("stored_at_timestamp")
    payload = entry.get("payload")
    if not isinstance(stored_at, int) or not isinstance(payload, dict):
        return None
    current_time = time.time() if now is None else now
    if stored_at <= int(current_time) - _WHOAMI_CACHE_TTL_SECONDS:
        return None
    try:
        return WhoAmIResult.model_validate(payload), stored_at
    except (ValueError, ValidationError):
        return None


def load_cached_whoami(principal: str) -> WhoAmIResult | None:
    """Return the cached /whoami result for ``principal`` if still fresh, else None.

    The cache is user-scoped (keyed by the credential's anonymous principal:
    the hashed API key, or the OIDC user and tenant) and shared across
    sessions/processes, so plan/org/customer data is neither re-fetched on every
    launch nor duplicated into each session's ``meta.json``. Fails open: any
    read/parse error, missing entry, or stale entry yields None so the caller
    refetches.
    """
    record = load_cached_whoami_record(principal)
    return record[0] if record is not None else None


def store_cached_whoami(
    principal: str, result: WhoAmIResult, *, stored_at: int | None = None
) -> None:
    """Persist a /whoami result under ``principal``. Best-effort."""
    entries = _read_whoami_entries()
    entries[principal] = {
        "format": _WHOAMI_CACHE_FORMAT,
        "stored_at_timestamp": int(time.time()) if stored_at is None else stored_at,
        "payload": result.model_dump(mode="json"),
    }
    _write_whoami_entries(entries)


def clear_cached_whoami(principal: str) -> None:
    """Drop the cached /whoami entry for ``principal`` (e.g. after a 401/403).

    A rejected credential means any cached plan is untrustworthy, so it must not
    keep being served for the TTL. Best-effort; no-op when nothing is cached.
    """
    entries = _read_whoami_entries()
    if entries.pop(principal, None) is not None:
        _write_whoami_entries(entries)


def clear_all_cached_whoami() -> bool:
    """Remove the on-disk /whoami cache file if present (e.g. on sign-out)."""
    cache_path = WHOAMI_CACHE_FILE.path
    try:
        cache_path.unlink()
    except FileNotFoundError:
        return False
    except OSError:
        logger.debug("Failed to remove whoami cache file %s", cache_path, exc_info=True)
        return False
    return True


async def credential_principal(
    credentials: PlatformCredentialProvider, base_url: str
) -> str | None:
    """The cache identity of ``credentials``; ``None`` when not known in time."""
    if isinstance(credentials, CachedPrincipal):
        if (principal := credentials.cached_principal()) is not None:
            return principal
    try:
        async with asyncio.timeout(_PRINCIPAL_TIMEOUT_SECONDS):
            snapshot = await resolve_snapshot(credentials, base_url)
    except Exception:
        return None
    if isinstance(snapshot, PlatformCredentialRequired):
        return None
    return snapshot.principal


def _read_whoami_entries() -> dict[str, Any]:
    try:
        with WHOAMI_CACHE_FILE.path.open(encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_whoami_entries(entries: dict[str, Any]) -> None:
    cache_path = WHOAMI_CACHE_FILE.path
    tmp_path = cache_path.with_name(f".{cache_path.name}.{os.getpid()}.tmp")
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        with tmp_path.open("w", encoding="utf-8") as f:
            json.dump(entries, f, separators=(",", ":"))
        os.replace(tmp_path, cache_path)
    except (OSError, TypeError):
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        logger.debug("Failed to write whoami cache file %s", cache_path, exc_info=True)


class WhoAmICache:
    """In-memory /whoami cache backed by a cross-session on-disk cache.

    Fetches once per ``(base_url, principal)`` and caches successes so
    experiment init and ``AccountController`` share a single round-trip. On an
    in-memory miss it consults the user-scoped on-disk cache
    (:func:`load_cached_whoami`) before hitting the network, and persists every
    network success back to disk. Failures are not cached so a later caller can
    retry. A credential whose principal is unknown is fetched but never cached.

    Use :meth:`resolve` to fetch-or-return-cached.
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._cache: dict[tuple[str, str], WhoAmIResult] = {}
        self._invalidation_seq = 0
        self._invalidated_all_seq = 0
        self._principal_invalidated_seq: dict[str, int] = {}

    def peek(self, *, base_url: str, principal: str) -> WhoAmIResult | None:
        """Return an already-fetched result for reuse, without fetching."""
        return self._cache.get((base_url, principal))

    def populate(self, *, base_url: str, principal: str, result: WhoAmIResult) -> None:
        """Store a known result without fetching, for callers that already have one."""
        self._cache[(base_url, principal)] = result

    def evict(self, principal: str | None) -> None:
        self._invalidation_seq += 1
        if principal is None:
            self._invalidated_all_seq = self._invalidation_seq
            self._cache.clear()
            return
        self._principal_invalidated_seq[principal] = self._invalidation_seq
        for key in [k for k in self._cache if k[1] == principal]:
            del self._cache[key]

    def invalidate(self, principal: str) -> None:
        """Evict every in-memory entry for ``principal`` and drop its disk entry.

        Called after a rejected credential (401/403) so neither this process nor
        a later session serves a stale plan for it.
        """
        self.evict(principal)
        clear_cached_whoami(principal)

    async def resolve(
        self,
        *,
        base_url: str,
        credentials: PlatformCredentialProvider,
        gateway: AccountGateway | None = None,
        timeout: float | None = None,
    ) -> WhoAmIResult | None:
        """Fetch /whoami once per ``(base_url, principal)`` and cache successes.

        Read-through: an in-memory hit is returned first, then the cross-session
        on-disk cache (:func:`load_cached_whoami`); only on a miss do we hit the
        network, persisting a success to both caches. Single-flight so
        concurrent callers coalesce onto one request; failures are not cached so
        a later caller can retry.
        """
        async with self._lock:
            started_seq = self._invalidation_seq
            principal = await credential_principal(credentials, base_url)
            key = (base_url, principal) if principal is not None else None
            if key is not None and (cached := self._cache.get(key)) is not None:
                return cached
            if principal is not None and (disk := load_cached_whoami(principal)):
                self._cache[(base_url, principal)] = disk
                return disk
            gw = gateway or HttpAccountGateway()
            try:
                result = await gw.read(
                    base_url=base_url, credentials=credentials, timeout=timeout
                )
            except (AccountGatewayUnauthorized, AccountGatewayUnavailable) as exc:
                logger.info(
                    "Failed to fetch /whoami for cache (%s), skipping",
                    type(exc).__name__,
                )
                return None
            evicted = self._invalidated_all_seq > started_seq or (
                principal is not None
                and self._principal_invalidated_seq.get(principal, 0) > started_seq
            )
            if evicted:
                return None
            # Re-read: a sign-in during the fetch makes it another account's.
            if principal is not None and principal == await credential_principal(
                credentials, base_url
            ):
                self._cache[(base_url, principal)] = result
                store_cached_whoami(principal, result)
            return result


def resolve_user_plan(
    plan_type: AccountPlanKind | str | None, plan_name: str | None
) -> str | None:
    """Map a plan type + name to the ``user_plan`` display label.

    Single source of truth for the label, shared by the account controller, the
    experiments init path, and the emit-time derivation from the attribute
    snapshot (``AgentLoop.user_plan``). ``NO_PLAN_DATA`` passes through unchanged
    (the benign "not our user" sentinel); returns ``None`` for a missing plan or
    one not in the known mapping.
    """
    if NO_PLAN_DATA in {plan_type, plan_name}:
        return NO_PLAN_DATA
    if plan_type is None:
        return None
    try:
        kind = AccountPlanKind(plan_type)
    except ValueError:
        return None
    name = (plan_name or "").strip().upper()
    if kind is AccountPlanKind.CHAT:
        return {
            "FREE": "Free",
            "INDIVIDUAL": "Pro",
            "EDU": "Student",
            "TEAM": "Team",
        }.get(name)
    if kind is AccountPlanKind.MISTRAL_CODE:
        return {"F": "Free Codestral", "E": "Code Enterprise"}.get(name)
    # API: an empty name is unmapped (null), never a guessed label.
    return ("Free API" if "FREE" in name else "PAYG API") if name else None


def derive_user_plan(result: WhoAmIResult | None) -> str | None:
    """Map a /whoami result to the ``user_plan`` display label.

    Thin wrapper over :func:`resolve_user_plan` so the account controller and the
    experiments init path populate ``user_plan`` before the early
    ``vibe.new_session`` / ``vibe.ready`` events and on surfaces that never call
    ``account/read`` (ACP, programmatic). Returns ``None`` when whoami is
    unavailable.
    """
    if result is None:
        return None
    return resolve_user_plan(result.plan_type, result.plan_name)


async def trusts_identity_tenant(
    credentials: PlatformCredentialProvider,
    *,
    base_url: str,
    principal: str | None = None,
) -> bool:
    """Whether ``/v1/users/me`` tenant IDs can be trusted as a fallback when
    ``whoami`` / ``account-context`` is unavailable.

    API keys are bound to a single org/workspace, so ``/v1/users/me`` reports
    the key's own tenant. OIDC user tokens are not tenant-bound on
    ``/v1/users/me`` (which returns the browser session's org, INC-2085), so
    OIDC sessions must never fall back to identity tenant IDs.
    """
    if isinstance(credentials, ApiKeyPlatformCredentialProvider):
        return True
    if isinstance(credentials, AuthTelemetryProvider):
        telemetry = credentials.auth_telemetry()
        if isinstance(telemetry, AuthTelemetry):
            return telemetry.auth_mechanism != "oidc"
    resolved_principal = (
        principal
        if isinstance(principal, str)
        else (
            credentials.cached_principal()
            if isinstance(credentials, CachedPrincipal)
            else None
        )
    )
    if isinstance(resolved_principal, str):
        return not is_user_principal(resolved_principal)
    try:
        snapshot = await resolve_snapshot(credentials, base_url)
    except Exception:
        return True
    return (
        snapshot.kind == "api_key"
        if isinstance(snapshot, PlatformCredentialSnapshot)
        else True
    )


def resolve_tenant_ids(
    whoami: WhoAmIResult | None,
    *,
    fallback_organization_id: str | None = None,
    fallback_workspace_id: str | None = None,
) -> tuple[str | None, str | None]:
    """Resolve ``(organization_id, workspace_id)`` preferring ``whoami`` over a
    fallback source without ever pairing one tenant's org with another's
    workspace.
    """
    whoami_org = (whoami.organization_id or None) if whoami is not None else None
    whoami_ws = (whoami.workspace_id or None) if whoami is not None else None
    fallback_org = fallback_organization_id or None
    fallback_ws = fallback_workspace_id or None
    if whoami_org and whoami_ws:
        return whoami_org, whoami_ws
    if whoami_org:
        return whoami_org, (fallback_ws if fallback_org == whoami_org else None)
    if whoami_ws:
        return (fallback_org if fallback_ws == whoami_ws else None), whoami_ws
    return fallback_org, fallback_ws


def _sanitize_tenant_url(candidate: str, *, field: str) -> str | None:
    """Trust boundary: the tenant's /whoami dictates future API/chat traffic
    destinations. Reject anything not clearly an HTTPS origin so a compromised
    or misconfigured console cannot downgrade traffic or point it at a
    lookalike path (e.g. ``https://good.corp/../evil.corp``).
    """
    stripped = candidate.rstrip("/")
    try:
        parsed = urlparse(stripped)
    except ValueError:
        logger.warning("Rejecting tenant %s URL: unparsable value %r", field, candidate)
        return None
    if parsed.scheme != "https" or not parsed.netloc:
        logger.warning(
            "Rejecting tenant %s URL: expected https origin, got %r", field, candidate
        )
        return None
    if ".." in parsed.path:
        logger.warning(
            "Rejecting tenant %s URL: path contains '..' (%r)", field, candidate
        )
        return None
    return stripped


async def resolve_tenant_domains(
    provider: ProviderConfig,
    console_base_url: str,
    api_key: str,
    current_vibe_base_url: str,
) -> tuple[ProviderConfig, str]:
    """Fetch /whoami and return ``(provider, vibe_base_url)`` updated with any
    tenant-advertised domains.

    Callers pass in the current values and receive replacements only for the
    fields whoami declared. When the fetch fails or the response omits
    ``api_base``/``vibe_base``, the inputs are returned unchanged.

    /whoami is the source of truth for tenant domains on every sign-in,
    including split-horizon deployments. The ``browser_auth_allow_origin_rewrite``
    flag only re-homes the browser sign-in URL in the gateway; it must not
    suppress tenant resolution.

    Server contract — the dashboard handler at
    ``dashboard/users/code/vibe_routes.py`` (``GET /api/vibe/whoami``) populates
    ``api_base``/``vibe_base`` from the org's dedicated-deployment routing
    (``SubscriptionHandler.custom_domains``), falling back to the deployment's
    ``public_api_url`` / ``LE_CHAT_URL`` for SaaS. The handler reads no
    connector or reverse-proxy headers — the returned hosts are the tenant's
    own API/chat hosts, not a public default. Adopting them is therefore the
    right default in every topology: skipping adoption casually discards real
    tenant data (regression fixed in this change). Reachability of the returned
    hosts is the deployment's responsibility, not the CLI's.

    The one intentional exception is the provider's ``preserve_api_base``
    flag: when an operator sets it, the configured ``api_base`` is kept
    verbatim even when whoami advertises a different one (split-horizon
    deployments where the CLI reaches the API through a proxy whose URL
    differs from the tenant's public host). ``vibe_base`` (chat URL)
    adoption is unaffected.
    """
    whoami = await fetch_whoami(
        console_base_url, ApiKeyPlatformCredentialProvider.from_api_key(api_key)
    )
    if whoami is None or (whoami.api_base is None and whoami.vibe_base is None):
        return provider, current_vibe_base_url
    vibe_base_url = current_vibe_base_url
    if whoami.api_base and not provider.preserve_api_base:
        sanitized = _sanitize_tenant_url(whoami.api_base, field="api")
        if sanitized is not None:
            provider = provider.model_copy(update={"api_base": f"{sanitized}/v1"})
    if whoami.vibe_base:
        sanitized = _sanitize_tenant_url(whoami.vibe_base, field="vibe_base")
        if sanitized is not None:
            vibe_base_url = sanitized
    return provider, vibe_base_url
