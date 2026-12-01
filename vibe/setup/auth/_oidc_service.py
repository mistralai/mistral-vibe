from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
import secrets
import time
from typing import Literal, cast

from authlib.integrations.base_client.errors import OAuthError
from authlib.integrations.httpx_client import AsyncOAuth2Client
import httpx2

from vibe.core.platform_auth import MistralPlatformHTTPClient, PlatformCredentialTarget
from vibe.observability.logging import logger
from vibe.setup.auth._auth_mechanism import (
    AuthMechanism,
    clear_persisted_auth_mechanism,
    effective_cli_auth_mechanism,
    read_persisted_auth_mechanism,
    write_persisted_auth_mechanism,
)
from vibe.setup.auth._oidc_callback import OidcCallback
from vibe.setup.auth._oidc_client import OidcClient
from vibe.setup.auth._oidc_config import (
    OidcConfig,
    OidcError,
    OidcErrorReason,
    OidcFlow,
    oidc_enabled,
    require_oidc_enabled,
)
from vibe.setup.auth._oidc_credentials import (
    OidcCredentialStore,
    OidcStorageError,
    OidcTokens,
    bump_oidc_slot_generation,
    oidc_session_generation,
)
from vibe.setup.auth._oidc_platform_credentials import OidcPlatformCredentialProvider

REVOCATION_TIMEOUT_SECONDS = 5


def _clear_persisted_oidc_mechanism() -> None:
    if read_persisted_auth_mechanism() is AuthMechanism.OIDC:
        clear_persisted_auth_mechanism()


async def _persist_oidc_mechanism_on_complete() -> None:
    """Persist ``AuthMechanism.OIDC`` without leaving a detached thread write
    running past cancellation.
    """
    write_task = asyncio.create_task(
        asyncio.to_thread(write_persisted_auth_mechanism, AuthMechanism.OIDC)
    )
    try:
        await asyncio.shield(write_task)
    except asyncio.CancelledError:
        while not write_task.done():
            try:
                await asyncio.shield(write_task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not write_task.cancelled():
            write_task.exception()
        raise
    except OSError as exc:
        logger.warning("Could not persist OIDC authentication mechanism: %s", exc)


class _CallbackBindError(Exception):
    """Loopback callback listener could not bind its local port."""


def _record_attempt_failure(attempt: OidcAttempt, exc: Exception) -> None:
    """Classify a login failure into closed-vocabulary telemetry fields without
    retaining raw OAuth, HTTP, or keyring details.
    """
    attempt.status = "failed"
    if isinstance(exc, OidcError):
        attempt.detail = str(exc)
        attempt.error_type = "oidc_error"
        attempt.error_reason = exc.reason or "oidc_error"
        return
    attempt.detail = "OIDC sign-in failed; check issuer, client registration and KeyRing availability"
    if isinstance(exc, OidcStorageError):
        attempt.error_type = "storage_error"
        attempt.error_reason = "storage_error"
        return
    attempt.error_type = "unexpected_error"
    if isinstance(exc, httpx2.TimeoutException):
        attempt.error_reason = "timeout"
    elif isinstance(exc, TimeoutError):
        attempt.error_reason = (
            "browser_timeout" if attempt.authorization_url is not None else "timeout"
        )
    elif isinstance(exc, OAuthError):
        attempt.error_reason = "provider_error"
    elif isinstance(exc, httpx2.HTTPError):
        attempt.error_reason = "network_error"
    elif isinstance(exc, _CallbackBindError):
        attempt.error_reason = "callback_bind_error"
    else:
        attempt.error_reason = "unexpected_error"


@dataclass(slots=True)
class OidcAttempt:
    attempt_id: str
    flow: OidcFlow = "browser"
    authorization_url: str | None = None
    status: Literal["waiting", "exchanging", "completed", "failed"] = "waiting"
    detail: str | None = None
    error_type: Literal["oidc_error", "storage_error", "unexpected_error"] | None = None
    error_reason: OidcErrorReason | None = None
    task: asyncio.Task[None] | None = None
    started_at: float = field(default_factory=time.monotonic)
    started_timestamp: float = field(default_factory=time.time)
    _done_notified: bool = False


class OidcService:
    """One active login and serialized refresh-on-access per app server."""

    def __init__(
        self,
        client: OidcClient,
        store: OidcCredentialStore,
        *,
        require_flag: bool = True,
    ) -> None:
        self.client = client
        self.store = store
        self._require_flag = require_flag
        self._lock = asyncio.Lock()
        self._attempt: OidcAttempt | None = None
        self.on_attempt_started: Callable[[OidcAttempt], None] | None = None
        self.on_attempt_done: (
            Callable[[OidcAttempt, Literal["success", "error", "cancelled"]], None]
            | None
        ) = None
        self.on_credentials_changed: Callable[[], None] | None = None

    @classmethod
    def from_env(cls, *, require_flag: bool = True) -> OidcService:
        return cls(
            OidcClient(OidcConfig.from_env(require_flag=require_flag)),
            OidcCredentialStore(),
            require_flag=require_flag,
        )

    def _check_enabled(self) -> None:
        if self._require_flag:
            require_oidc_enabled()

    async def start(self) -> OidcAttempt:
        require_oidc_enabled()
        async with self._lock:
            await self.cancel()
            attempt = OidcAttempt(secrets.token_urlsafe(24))
            self._attempt = attempt
            if self.on_attempt_started is not None:
                try:
                    self.on_attempt_started(attempt)
                except Exception:
                    pass
            attempt.task = asyncio.create_task(self._complete(attempt))
            return attempt

    async def _complete(self, attempt: OidcAttempt) -> None:
        session: AsyncOAuth2Client | None = None
        callback: OidcCallback | None = None
        try:
            async with asyncio.timeout(300):
                require_oidc_enabled()
                session = self.client.session()
                metadata = await self.client.discover(session)
                require_oidc_enabled()
                verifier, nonce, state = (
                    secrets.token_urlsafe(64),
                    secrets.token_urlsafe(32),
                    secrets.token_urlsafe(32),
                )
                callback = OidcCallback(self.client.config.redirect_uri, state)
                try:
                    await callback.__aenter__()
                except OSError as exc:
                    raise _CallbackBindError from exc
                extra = (
                    {"audience": self.client.config.audience}
                    if self.client.config.audience
                    else {}
                )
                attempt.authorization_url, _ = session.create_authorization_url(
                    metadata.authorization_endpoint,
                    state=state,
                    code_verifier=verifier,
                    nonce=nonce,
                    **extra,
                )
                response = await callback.result
                require_oidc_enabled()
                attempt.status = "exchanging"
                raw = await session.fetch_token(
                    metadata.token_endpoint,
                    authorization_response=response,
                    state=callback.state,
                    code_verifier=verifier,
                )
                tokens = await self.client.validated_tokens(
                    session, metadata, raw, nonce=nonce
                )
                async with self._lock:
                    require_oidc_enabled()
                    await self.store.save(tokens, complete_on_cancel=True)
                    await _persist_oidc_mechanism_on_complete()
                    self._notify_credentials_changed()
                attempt.status = "completed"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _record_attempt_failure(attempt, exc)
        finally:
            self._notify_attempt_done(attempt)
            try:
                if callback is not None:
                    await callback.__aexit__()
            finally:
                if session is not None:
                    await cast(httpx2.AsyncClient, session).aclose()

    def _notify_attempt_done(self, attempt: OidcAttempt) -> None:
        if self.on_attempt_done is None or attempt._done_notified:
            return
        attempt._done_notified = True
        status = (
            "success"
            if attempt.status == "completed"
            else "error"
            if attempt.status == "failed"
            else "cancelled"
        )
        try:
            self.on_attempt_done(attempt, status)
        except Exception:
            # Analytics must not change authentication or resource cleanup.
            pass

    def poll(self, attempt_id: str) -> OidcAttempt:
        require_oidc_enabled()
        if self._attempt is None or self._attempt.attempt_id != attempt_id:
            raise OidcError("Unknown OIDC sign-in attempt")
        return self._attempt

    async def cancel(self, attempt_id: str | None = None) -> None:
        attempt = self._attempt
        if attempt is None or (
            attempt_id is not None and attempt.attempt_id != attempt_id
        ):
            return
        self._attempt = None
        if attempt.task is not None:
            attempt.task.cancel()
            await asyncio.gather(attempt.task, return_exceptions=True)
        self._notify_attempt_done(attempt)

    def _notify_credentials_changed(self) -> None:
        if self.on_credentials_changed is None:
            return
        try:
            self.on_credentials_changed()
        except Exception:
            pass

    async def clear(self) -> None:
        if self._require_flag and not oidc_enabled():
            if effective_cli_auth_mechanism() is not AuthMechanism.OIDC:
                require_oidc_enabled()
        # Advance the slot generation and invalidate connection caches
        # immediately so any in-flight refresh or discovery on this or another
        # service instance is invalidated before it can commit or return stale
        # tokens, even while waiting on ``self._lock``.
        bump_oidc_slot_generation()
        self._notify_credentials_changed()
        async with self._lock:
            await self.cancel()
            tokens = await self.store.take()
            await asyncio.to_thread(_clear_persisted_oidc_mechanism)
            self._notify_credentials_changed()
        if tokens is None:
            logger.info("OIDC sign-out skipped revocation: no readable stored session")
            return
        await self._revoke(tokens)

    async def _revoke(self, tokens: OidcTokens) -> None:
        """Best-effort RFC 7009 revocation once the local session is gone."""
        config = self.client.config
        if tokens.refresh_token is None:
            logger.info("OIDC sign-out skipped revocation: no refresh token")
            return
        # The audience does not matter here: only the issuer and client that
        # issued the refresh token can revoke it.
        if (tokens.issuer, tokens.client_id) != (config.issuer, config.client_id):
            logger.info("OIDC sign-out skipped revocation: issuer or client changed")
            return
        try:
            async with asyncio.timeout(REVOCATION_TIMEOUT_SECONDS):
                session = self.client.session()
                async with cast(httpx2.AsyncClient, session):
                    metadata = await self.client.discover(session)
                    await self.client.revoke_refresh_token(
                        session, metadata, tokens.refresh_token
                    )
        except Exception as exc:
            # Only the error type and status: library messages may echo request
            # details.
            reason = type(exc).__name__
            if isinstance(exc, httpx2.HTTPStatusError):
                reason = f"{reason} {exc.response.status_code}"
            logger.warning(
                "OIDC refresh token revocation failed (%s); signed out locally", reason
            )

    async def access_tokens(self, *, force_refresh: bool = False) -> OidcTokens:
        tokens, _generation = await self._access_tokens_with_generation(
            force_refresh=force_refresh
        )
        return tokens

    async def _access_tokens_with_generation(
        self, *, force_refresh: bool = False
    ) -> tuple[OidcTokens, int]:
        """Return ``(tokens, session_generation)`` where ``session_generation``
        is the session-invalidation generation observed at load or refresh
        commit time.
        """
        self._check_enabled()
        async with self._lock:
            (
                tokens,
                slot_gen,
                session_generation,
            ) = await self.store.load_with_generations()
            if force_refresh or tokens is None or tokens.expires_at <= time.time() + 30:
                # The in-memory copy may predate another process's rotation.
                (
                    tokens,
                    slot_gen,
                    session_generation,
                ) = await self.store.reload_with_generations()
            config = self.client.config
            if tokens is None:
                raise OidcError("OIDC re-login required: no stored credentials")
            if (tokens.issuer, tokens.client_id, tokens.audience) != (
                config.issuer,
                config.client_id,
                config.audience,
            ):
                raise OidcError(
                    "OIDC re-login required: credential configuration changed"
                )
            if not force_refresh and tokens.expires_at > time.time() + 30:
                if oidc_session_generation() != session_generation:
                    raise OidcError(
                        "OIDC credentials changed during refresh; retry or re-login"
                    )
                return tokens, session_generation
            if tokens.refresh_token is None:
                raise OidcError("OIDC re-login required: no refresh token")
            session = self.client.session()
            async with cast(httpx2.AsyncClient, session):
                metadata = await self.client.discover(session)
                try:
                    raw = await session.refresh_token(
                        metadata.token_endpoint,
                        refresh_token=tokens.refresh_token.get_secret_value(),
                        scope=None,
                    )
                except OAuthError as exc:
                    if exc.error == "invalid_grant":
                        raise OidcError(
                            "OIDC re-login required: refresh token rejected"
                        ) from None
                    raise OidcError(
                        "OIDC refresh failed; retry the probe later"
                    ) from None
                updated = await self.client.validated_tokens(
                    session, metadata, raw, previous=tokens
                )
            self._check_enabled()
            committed_session_generation = (
                await self.store.save_if_current_with_generation(
                    updated,
                    expected=tokens,
                    expected_generation=slot_gen,  # gitleaks:allow
                )
            )
            if committed_session_generation is None:
                raise OidcError(
                    "OIDC credentials changed during refresh; retry or re-login"
                )
            return updated, committed_session_generation

    async def probe(self) -> dict[str, str]:
        require_oidc_enabled()
        session = self.client.session()
        async with cast(httpx2.AsyncClient, session):
            metadata = await self.client.discover(session)
        if metadata.userinfo_endpoint is None:
            raise OidcError("OIDC issuer does not advertise a userinfo endpoint")
        # OpenID Connect Core 1.0 section 5.3: UserInfo uses the access token.
        target = PlatformCredentialTarget(
            base_url=metadata.userinfo_endpoint, audience=self.client.config.audience
        )
        credentials = OidcPlatformCredentialProvider(
            target, self.access_tokens, config=self.client.config
        )
        async with MistralPlatformHTTPClient(
            base_url=target.base_url,
            audience=target.audience,
            credentials=credentials,
            timeout=20,
        ) as client:
            response = await client.get(metadata.userinfo_endpoint)
        if response.status_code == httpx2.codes.UNAUTHORIZED:
            raise OidcError("OIDC access token rejected; re-login required")
        response.raise_for_status()
        identity = response.json()
        if identity.get("sub") != credentials.subject:
            raise OidcError("OIDC UserInfo subject mismatch")
        return {
            "issuer": self.client.config.issuer,
            "subject": credentials.subject or "",
        }
