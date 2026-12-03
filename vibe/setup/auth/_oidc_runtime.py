from __future__ import annotations

import threading

from vibe.core.utils.concurrency import run_sync
from vibe.setup.auth._oidc_config import OidcConfig, OidcError
from vibe.setup.auth._oidc_credentials import (
    OidcCredentialStore,
    OidcStorageError,
    OidcTokens,
    oidc_session_generation,
)
from vibe.setup.auth._oidc_service import (
    OidcService,
    _id_token_is_fresh,
    _id_token_revision,
)
from vibe.setup.auth._oidc_tenant import is_transient_oidc_error

_refresh_lock = threading.Lock()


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


def read_stored_oidc_tokens() -> OidcTokens | None:
    """The matching stored OIDC session, or ``None`` when signed out.

    Raises ``OidcStorageError`` when the session cannot be read and
    ``OidcError`` when the configuration is invalid, so a caller that reports
    on the sign-in (``/status``) can tell "cannot tell" from "signed out".
    """
    config = _runtime_oidc_config()
    tokens = OidcCredentialStore()._load()
    if tokens is None or not tokens.matches(config):
        return None
    return tokens


def has_stored_oidc_session() -> bool:
    """Whether a matching OIDC session is stored (never raises).

    Unreadable storage or invalid configuration reads as signed out, so setup
    and pre-flight checks keep working cleanly.
    """
    try:
        return read_stored_oidc_tokens() is not None
    except (OidcError, OidcStorageError):
        return False


def _resolve_id_token() -> str:
    token, _generation = _resolve_id_token_impl()
    return token


def _resolve_id_token_with_generation() -> tuple[str, int | None]:
    if _resolve_id_token is _DEFAULT_RESOLVE_ID_TOKEN:
        return _resolve_id_token_impl()
    return _resolve_id_token(), None


def _resolve_id_token_impl(*, rejected_revision: str | None = None) -> tuple[str, int]:
    # Sync credential callers and HTTP hooks share refresh-token rotation.
    with _refresh_lock:
        try:
            service = _runtime_oidc_service()
            if _uses_default_access_tokens(service):
                tokens, committed_generation = run_sync(
                    service._access_tokens_with_generation(
                        require_fresh_id_token=True,
                        rejected_id_token_revision=rejected_revision,
                    )
                )
            else:
                tokens, committed_generation = _load_access_tokens(service)
                if (
                    rejected_revision is not None
                    and _id_token_revision(tokens) == rejected_revision
                ) or not _id_token_is_fresh(tokens.id_token_expires_at):
                    tokens, committed_generation = _load_access_tokens(
                        service, force_refresh=True
                    )
            token = tokens.id_token.get_secret_value()
            if (
                not token
                or (
                    rejected_revision is not None
                    and _id_token_revision(tokens) == rejected_revision
                )
                or not _id_token_is_fresh(tokens.id_token_expires_at)
            ):
                raise OidcError("OIDC re-login required: ID token was not renewed")
            if oidc_session_generation() != committed_generation:
                raise OidcError(
                    "OIDC credentials changed during refresh; retry or re-login"
                )
            return token, committed_generation
        except OidcError:
            raise
        except Exception as exc:
            if is_transient_oidc_error(exc):
                raise OidcError(
                    "OIDC credential resolution temporarily unavailable; retry later",
                    reason="network_error",
                ) from None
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
    token, _generation = _resolve_id_token_impl(rejected_revision=rejected_revision)
    return token


_DEFAULT_ACCESS_TOKENS = OidcService.access_tokens
_DEFAULT_ACCESS_TOKENS_WITH_GENERATION = OidcService._access_tokens_with_generation


def _uses_default_access_tokens(service: OidcService) -> bool:
    return (
        type(service).access_tokens is _DEFAULT_ACCESS_TOKENS
        and type(service)._access_tokens_with_generation
        is _DEFAULT_ACCESS_TOKENS_WITH_GENERATION
    )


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
