from __future__ import annotations

import asyncio
from hashlib import sha256
import json
import math
import os
import threading
import time

import httpx2
from pydantic import BaseModel

from vibe.core.utils.concurrency import run_sync
from vibe.setup.auth._oidc_config import OidcConfig, OidcError
from vibe.setup.auth._oidc_credentials import (
    OidcCredentialStore,
    OidcStorageError,
    OidcTenant,
    OidcTokens,
    oidc_session_generation,
)
from vibe.setup.auth._oidc_service import OidcService
from vibe.utils.http import VibeAsyncHTTPClient, build_ssl_context
from vibe.utils.oidc_marker import OIDC_API_KEY, OIDC_CACHE_KEY_PREFIX

_WORKSPACE_PAGE_SIZE = 100
_refresh_lock = threading.Lock()
# Serializes workspace discovery, so concurrent requests discover once.
_tenant_lock = threading.Lock()


class _Workspace(BaseModel):
    id: str
    organization_id: str


class _Workspaces(BaseModel):
    workspaces: list[_Workspace]


def _runtime_oidc_config() -> OidcConfig:
    """OIDC configuration for an already-selected OIDC runtime path.

    Does not re-gate on ``VIBE_CLI_OIDC_ENABLED``: once a connection or setup
    has selected OIDC, rollout flag changes must not break token resolution or
    refresh.
    """
    return OidcConfig.from_env(require_flag=False)


def _runtime_oidc_service() -> OidcService:
    """Build ``OidcService`` for runtime token resolution/refresh.

    Calls ``OidcService.from_env`` with ``require_flag=False`` when supported,
    falling back to zero-argument ``OidcService.from_env()`` for test doubles
    that patch ``from_env`` with a zero-arg factory.
    """
    try:
        return OidcService.from_env(require_flag=False)
    except TypeError:
        return OidcService.from_env()


def read_stored_oidc_credential() -> str | None:
    """The marker when a matching session is stored, else None.

    Raises ``OidcStorageError`` when the session cannot be read and
    ``OidcError`` when the configuration is invalid, so a caller that reports
    on the sign-in (``/status``) can tell "cannot tell" from "signed out".
    """
    config = _runtime_oidc_config()
    tokens = OidcCredentialStore()._load()
    if tokens is None or (tokens.issuer, tokens.client_id, tokens.audience) != (
        config.issuer,
        config.client_id,
        config.audience,
    ):
        return None
    return OIDC_API_KEY


def stored_oidc_credential() -> str | None:
    """The marker when a matching session is stored, else None (never raises).

    Unreadable storage or invalid configuration reads as signed out, so callers
    of ``resolve_api_key`` keep their "a key or None" contract and setup can
    still offer browser sign-in.
    """
    try:
        return read_stored_oidc_credential()
    except (OidcError, OidcStorageError):
        return None


def stored_oidc_cache_key() -> str | None:
    """Anonymous identity/tenant key, without token refresh or network discovery.

    An unresolved tenant is not a cache identity: bypass persistent caches until
    explicit overrides or the tenant stored with the session identify it. The
    stored tenant survives token refresh and restarts, so the key does too.
    """
    from vibe.utils.api_keys import uses_cli_oidc_credential

    if not uses_cli_oidc_credential("MISTRAL_API_KEY"):
        return None
    try:
        config = _runtime_oidc_config()
        tokens = OidcCredentialStore()._load()
    except (OidcError, OidcStorageError):
        return None
    if (
        tokens is None
        or not tokens.subject
        or (tokens.issuer, tokens.client_id, tokens.audience)
        != (config.issuer, config.client_id, config.audience)
    ):
        return None
    organization = os.environ.get("VIBE_CLI_OIDC_ORGANIZATION_ID", "")
    workspace = os.environ.get("VIBE_CLI_OIDC_WORKSPACE_ID", "")
    if not organization:
        tenant = _stored_tenant(tokens, workspace)
        if tenant is None:
            return None
        organization, workspace = tenant.organization_id, tenant.workspace_id
    if not organization:
        return None
    material = json.dumps(
        [
            tokens.issuer,
            tokens.client_id,
            tokens.audience,
            tokens.subject,
            organization,
            workspace,
        ],
        separators=(",", ":"),
    )
    return f"{OIDC_CACHE_KEY_PREFIX}{sha256(material.encode()).hexdigest()}"


def _stored_tenant(tokens: OidcTokens, selection: str) -> OidcTenant | None:
    """The tenant stored with ``tokens``, if discovered for this workspace
    override (``""`` for the default).
    """
    tenant = tokens.tenant
    if tenant is None or tenant.selection != selection:
        return None
    return tenant


async def oidc_headers(url: str) -> dict[str, str]:
    config = _runtime_oidc_config()
    destination = httpx2.URL(url)
    audience = httpx2.URL(config.audience)
    origins = {(audience.scheme, audience.host, audience.port)}
    for origin in map(httpx2.URL, config.web_origins):
        origins.add((origin.scheme, origin.host, origin.port))
    scheme = {"wss": "https", "ws": "http"}.get(destination.scheme, destination.scheme)
    if (scheme, destination.host, destination.port) not in origins:
        raise OidcError(
            "OIDC destination does not match the configured issuer/audience"
        )
    token, generation = await asyncio.to_thread(_resolve_id_token_with_generation)
    headers = {"Authorization": f"Bearer {token}"}
    # Albe IdTokenGrant._resolve_membership requires an explicit organization;
    # workspace is optional (albe/services/auth/grants/oidc_id_token.py).
    if not os.environ.get("VIBE_CLI_OIDC_ORGANIZATION_ID"):
        headers.update(
            await asyncio.to_thread(
                _tenant_headers, config, token, expected_generation=generation
            )
        )
    if generation is not None and oidc_session_generation() != generation:
        raise OidcError("OIDC credentials changed during refresh; retry or re-login")
    for suffix, header in (
        ("ORGANIZATION_ID", "x-external-organization-id"),
        ("WORKSPACE_ID", "x-external-workspace-id"),
    ):
        if value := os.environ.get(f"VIBE_CLI_OIDC_{suffix}"):
            headers[header] = value
    return headers


def _tenant_headers(
    config: OidcConfig, token: str, *, expected_generation: int | None = None
) -> dict[str, str]:
    workspace = os.environ.get("VIBE_CLI_OIDC_WORKSPACE_ID", "")
    store = OidcCredentialStore()
    session, generation = _session_for(store, token)
    if expected_generation is not None and generation != expected_generation:
        raise OidcError(
            "OIDC credentials changed during workspace discovery; retry or re-login"
        )
    if session is not None and (tenant := _stored_tenant(session, workspace)):
        return _tenant_header_values(tenant)
    with _tenant_lock:
        # Another request may have discovered it while this one waited.
        session, generation = _session_for(store, token)
        if expected_generation is not None and generation != expected_generation:
            raise OidcError(
                "OIDC credentials changed during workspace discovery; retry or re-login"
            )
        if session is not None and (tenant := _stored_tenant(session, workspace)):
            return _tenant_header_values(tenant)
        try:
            selected = run_sync(_discover_workspace(config, token, workspace))
        except OidcError:
            raise
        except Exception:
            raise OidcError(
                "OIDC workspace discovery failed; retry or set VIBE_CLI_OIDC_ORGANIZATION_ID"
            ) from None
        if oidc_session_generation() != generation:
            raise OidcError(
                "OIDC credentials changed during workspace discovery; retry or re-login"
            )
        tenant = OidcTenant(
            selection=workspace,
            organization_id=selected.organization_id,
            workspace_id=selected.id,
        )
        if session is not None:
            try:
                store.save_tenant(session, tenant, expected_generation=generation)
            except OidcStorageError:
                # Requests still carry the tenant; persistent caches stay
                # bypassed until a later discovery saves it.
                pass
        return _tenant_header_values(tenant)


def _session_for(
    store: OidcCredentialStore, token: str
) -> tuple[OidcTokens | None, int]:
    """The stored session ``token`` belongs to (and its session-invalidation
    generation), or ``None`` when the slot holds another one (a sign-in or
    sign-out since the token was read).
    """
    try:
        tokens, _slot_generation, session_generation = store._load_with_generations()
    except OidcStorageError:
        return None, oidc_session_generation()
    if tokens is None or tokens.id_token.get_secret_value() != token:
        return None, session_generation
    return tokens, session_generation


def _tenant_header_values(tenant: OidcTenant) -> dict[str, str]:
    return {
        "x-external-organization-id": tenant.organization_id,
        "x-external-workspace-id": tenant.workspace_id,
    }


async def _discover_workspace(
    config: OidcConfig, token: str, selected_id: str
) -> _Workspace:
    # Producer: dashboard/users/public/routes.py:list_workspaces populates
    # organization_id from each workspace's organization. The list is ordered.
    async with VibeAsyncHTTPClient(
        verify=build_ssl_context(), follow_redirects=False, timeout=20
    ) as client:
        offset = 0
        while True:
            response = await client.get(
                f"{config.audience.rstrip('/')}/v1/users/me/workspaces",
                params={"limit": _WORKSPACE_PAGE_SIZE, "offset": offset},
                headers={"Authorization": f"Bearer {token}"},
            )
            response.raise_for_status()
            page = _Workspaces.model_validate(response.json())
            for workspace in page.workspaces:
                if not selected_id or workspace.id == selected_id:
                    return workspace
            if len(page.workspaces) < _WORKSPACE_PAGE_SIZE:
                raise OidcError(
                    "No accessible OIDC workspace found; check membership or workspace override"
                )
            offset += _WORKSPACE_PAGE_SIZE


def _resolve_id_token() -> str:
    token, _generation = _resolve_id_token_impl()
    return token


def _resolve_id_token_with_generation() -> tuple[str, int | None]:
    if _resolve_id_token is _DEFAULT_RESOLVE_ID_TOKEN:
        return _resolve_id_token_impl()
    return _resolve_id_token(), None


def _resolve_id_token_impl() -> tuple[str, int]:
    # Sync credential callers and HTTP hooks share refresh-token rotation.
    with _refresh_lock:
        try:
            service = _runtime_oidc_service()
            tokens, committed_generation = _load_access_tokens(service)
            if not _id_token_is_fresh(tokens.id_token_expires_at):
                tokens, committed_generation = _load_access_tokens(
                    service, force_refresh=True
                )
            token = tokens.id_token.get_secret_value()
            if not token or not _id_token_is_fresh(tokens.id_token_expires_at):
                raise OidcError("OIDC re-login required: ID token was not renewed")
            if oidc_session_generation() != committed_generation:
                raise OidcError(
                    "OIDC credentials changed during refresh; retry or re-login"
                )
            return token, committed_generation
        except OidcError:
            raise
        except Exception:
            raise OidcError(
                "OIDC credential resolution failed; explicitly re-login"
            ) from None


_DEFAULT_RESOLVE_ID_TOKEN = _resolve_id_token


def _refresh_id_token(rejected_revision: str) -> str:
    """A new ID token after the platform refused the one whose SHA-256 digest
    is ``rejected_revision``.

    Refreshes only while the store still holds the refused token: a concurrent
    rejection may have refreshed it already. Raises ``OidcError`` when the
    refresh fails, which asks the user to sign in again.
    """
    with _refresh_lock:
        try:
            service = _runtime_oidc_service()
            tokens, committed_generation = _load_access_tokens(service)
            if _revision(tokens) == rejected_revision or not (
                _id_token_is_fresh(tokens.id_token_expires_at)
            ):
                tokens, committed_generation = _load_access_tokens(
                    service, force_refresh=True
                )
            token = tokens.id_token.get_secret_value()
            if (
                not token
                or _revision(tokens) == rejected_revision
                or not _id_token_is_fresh(tokens.id_token_expires_at)
            ):
                raise OidcError("OIDC re-login required: ID token was not renewed")
            if oidc_session_generation() != committed_generation:
                raise OidcError(
                    "OIDC credentials changed during refresh; retry or re-login"
                )
            return token
        except OidcError:
            raise
        except Exception:
            raise OidcError(
                "OIDC credential resolution failed; explicitly re-login"
            ) from None


_DEFAULT_ACCESS_TOKENS = OidcService.access_tokens


def _load_access_tokens(
    service: OidcService, *, force_refresh: bool = False
) -> tuple[OidcTokens, int]:
    """Fetch ``OidcTokens`` together with the session-invalidation generation
    observed at load/commit time.

    Falls back to ``service.access_tokens`` when a test monkeypatches the
    public method directly.
    """
    if type(service).access_tokens is _DEFAULT_ACCESS_TOKENS:
        return run_sync(
            service._access_tokens_with_generation(force_refresh=force_refresh)
        )
    if force_refresh:
        tokens = run_sync(service.access_tokens(force_refresh=True))
    else:
        tokens = run_sync(service.access_tokens())
    return tokens, oidc_session_generation()


def _revision(tokens: OidcTokens) -> str:
    return sha256(tokens.id_token.get_secret_value().encode()).hexdigest()


def _id_token_is_fresh(expires_at: float | None) -> bool:
    return (
        expires_at is not None
        and math.isfinite(expires_at)
        and expires_at > time.time() + 30
    )
