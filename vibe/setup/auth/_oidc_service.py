from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Mapping
import contextvars
from dataclasses import dataclass, field
import errno
from hashlib import sha256
import math
import secrets
import threading
import time
from typing import Any, Literal, NoReturn, cast
from urllib.parse import urlsplit

from authlib.integrations.base_client.errors import OAuthError
from authlib.integrations.httpx_client import AsyncOAuth2Client
import httpx2

from vibe.core.platform_auth import MistralPlatformHTTPClient, PlatformCredentialTarget
from vibe.observability.logging import logger
from vibe.setup.auth._auth_mechanism import (
    AuthMechanism,
    clear_persisted_auth_mechanism,
    read_persisted_auth_mechanism,
    write_persisted_auth_mechanism,
)
from vibe.setup.auth._oidc_callback import OidcCallback
from vibe.setup.auth._oidc_callback_page import CallbackReturnDestination
from vibe.setup.auth._oidc_client import (
    DeviceAuthorization,
    DeviceFlowUnsupportedError,
    DevicePollWait,
    OidcClient,
    OidcMetadata,
)
from vibe.setup.auth._oidc_config import (
    OidcConfig,
    OidcError,
    OidcErrorReason,
    OidcFlow,
    OidcFlowFallback,
    OidcFlowFallbackReason,
    OidcFlowPreference,
    is_explicit_oidc_flow,
    resolve_oidc_flow,
)
from vibe.setup.auth._oidc_credentials import (
    OidcCredentialStore,
    OidcFallbackReason,
    OidcSaveOutcome,
    OidcSignOutIncompleteError,
    OidcStorageError,
    OidcTokens,
    OidcTokenStoreOutcome,
    bump_oidc_slot_generation,
    jwt_issued_at,
    oidc_session_generation,
)
from vibe.setup.auth._oidc_platform_credentials import OidcPlatformCredentialProvider

REVOCATION_TIMEOUT_SECONDS = 5
_FALLBACK_TELEMETRY_TIMEOUT_SECONDS = 10.0
_MAX_DEFERRED_REFRESH_REJECTED = 5
_refresh_fallback_telemetry_lock = threading.Lock()
_refresh_fallback_telemetry_emitted = False
_refresh_fallback_telemetry_threads: set[threading.Thread] = set()
_deferred_refresh_rejected_lock = threading.Lock()
_deferred_refresh_rejected: deque[OidcRefreshRejectedEvent] = deque(
    maxlen=_MAX_DEFERRED_REFRESH_REJECTED
)
_DEVICE_REQUEST_TIMEOUT_SECONDS = 30
_MAX_DEVICE_FLOW_SECONDS = 1800
# RFC 8628 section 3.5: slow_down increases the polling interval by 5 seconds.
_DEVICE_SLOW_DOWN_INCREMENT_SECONDS = 5.0
_MAX_CONSECUTIVE_DEVICE_POLL_ERRORS = 4
_monotonic = time.monotonic
_TOKEN_EXPIRY_LEEWAY_SECONDS = 30


class _RefreshTokenRejected(Exception):
    """Internal signal that the IdP returned ``invalid_grant`` on refresh."""


def _id_token_revision(tokens: OidcTokens) -> str:
    return sha256(tokens.id_token.get_secret_value().encode()).hexdigest()


def _id_token_is_fresh(expires_at: float | None) -> bool:
    return (
        expires_at is not None
        and math.isfinite(expires_at)
        and expires_at > time.time() + _TOKEN_EXPIRY_LEEWAY_SECONDS
    )


def _is_peer_rotation(current: OidcTokens, expected: OidcTokens) -> bool:
    """Whether ``current`` is a newer token bundle from the same session."""
    return (
        current.same_session(expected)
        and current.model_copy(update={"tenant": expected.tenant}) != expected
    )


def _tokens_are_usable(
    tokens: OidcTokens,
    *,
    require_fresh_id_token: bool = False,
    rejected_id_token_revision: str | None = None,
) -> bool:
    if not (
        math.isfinite(tokens.expires_at)
        and tokens.expires_at > time.time() + _TOKEN_EXPIRY_LEEWAY_SECONDS
    ):
        return False
    if require_fresh_id_token and (
        not tokens.id_token.get_secret_value()
        or not _id_token_is_fresh(tokens.id_token_expires_at)
    ):
        return False
    if (
        rejected_id_token_revision is not None
        and _id_token_revision(tokens) == rejected_id_token_revision
    ):
        return False
    return True


def _clear_persisted_oidc_mechanism() -> None:
    if read_persisted_auth_mechanism() is AuthMechanism.OIDC:
        clear_persisted_auth_mechanism()


async def _persist_oidc_mechanism_on_complete() -> None:
    """Persist ``AuthMechanism.OIDC`` with ``ignore_shell_api_key=True``
    without leaving a detached thread write running past cancellation.

    Every explicit OIDC sign-in records ``ignore_shell_api_key=True`` so
    interactive CLI/ACP sessions stay on OIDC even if ``MISTRAL_API_KEY`` is
    exported in the shell now or added later for other tools (``vibe -p``, CI,
    and ``VIBE_AUTH_MECHANISM=api_key`` continue to honor the shell key).
    """
    write_task = asyncio.create_task(
        asyncio.to_thread(
            write_persisted_auth_mechanism,
            AuthMechanism.OIDC,
            ignore_shell_api_key=True,
        )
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


async def _close_session(
    session: AsyncOAuth2Client | None, *, ignore_errors: bool
) -> None:
    if session is None:
        return
    try:
        await cast(httpx2.AsyncClient, session).aclose()
    except Exception as exc:
        if not ignore_errors:
            raise
        logger.debug(
            "Ignoring OIDC session close error before flow fallback: %s",
            type(exc).__name__,
        )


_WSAEADDRINUSE = 10048


class _CallbackBindError(Exception):
    """Loopback callback listener could not bind its local port."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def _callback_bind_detail(redirect_uri: str, exc: OSError) -> str:
    try:
        port = urlsplit(redirect_uri).port
    except ValueError:
        port = None
    is_busy = (
        exc.errno == errno.EADDRINUSE
        or getattr(exc, "winerror", None) == _WSAEADDRINUSE
    )
    if is_busy:
        subject = (
            f"Port {port} for the local sign-in callback"
            if port
            else "The local sign-in callback port"
        )
        return f"{subject} is already in use; close the program using it and try again"
    return (
        f"Could not open the local sign-in callback on port {port}"
        if port
        else "Could not open the local sign-in callback port"
    )


def _record_attempt_failure(attempt: OidcAttempt, exc: Exception) -> None:
    """Classify a login failure into closed-vocabulary telemetry fields without
    retaining raw OAuth, HTTP, or keyring details.

    Contract: ``OidcStorageError`` messages are user-safe (sanitized at the
    storage boundary, with no backend errors, secrets, or raw paths) and are
    surfaced as-is in ``OidcAttempt.detail``.
    """
    attempt.status = "failed"
    if isinstance(exc, OidcError):
        attempt.detail = str(exc)
        attempt.error_type = "oidc_error"
        attempt.error_reason = exc.reason or "oidc_error"
        return
    attempt.detail = "OIDC sign-in failed; check issuer, client registration, and token storage availability"
    if isinstance(exc, OidcStorageError):
        attempt.detail = str(exc) or attempt.detail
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
        attempt.detail = exc.detail
    else:
        attempt.error_reason = "unexpected_error"


def _record_device_failure(
    attempt: OidcAttempt,
    exc: Exception,
    *,
    callback_bind_error: _CallbackBindError | None,
) -> None:
    _record_attempt_failure(attempt, exc)
    if callback_bind_error is None:
        return
    attempt.flow_fallback_reason = "callback_bind_error"
    if attempt.detail:
        attempt.detail = f"{callback_bind_error.detail}; device sign-in also failed: {attempt.detail}"


@dataclass(frozen=True, slots=True)
class OidcRefreshRejectedEvent:
    """Closed-vocabulary payload emitted when an OIDC refresh token is rejected."""

    error_code: Literal["invalid_grant"]
    token_store: OidcTokenStoreOutcome
    hours_since_last_refresh: float | None

    def to_telemetry_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "error_code": self.error_code,
            "token_store": self.token_store,
            "metadata": {},
        }
        if self.hours_since_last_refresh is not None:
            payload["hours_since_last_refresh"] = self.hours_since_last_refresh
        return payload


def _hours_since_last_refresh(
    tokens: OidcTokens, *, now: float | None = None
) -> float | None:
    """Rounded hours since the ID token's ``iat`` claim (last refresh), if finite."""
    issued_at = jwt_issued_at(tokens.id_token.get_secret_value())
    if issued_at is None:
        return None
    current = time.time() if now is None else now
    age_seconds = current - issued_at
    if not math.isfinite(age_seconds):
        return None
    return round(max(0.0, age_seconds) / 3600.0, 2)


@dataclass(slots=True)
class OidcAttempt:
    attempt_id: str
    flow: OidcFlow = "browser"
    flow_fallback: OidcFlowFallback | None = None
    flow_fallback_reason: OidcFlowFallbackReason | None = None
    authorization_url: str | None = None
    verification_uri: str | None = None
    verification_uri_complete: str | None = None
    user_code: str | None = None
    expires_in: int | None = None
    status: Literal["waiting", "exchanging", "completed", "failed"] = "waiting"
    detail: str | None = None
    error_type: Literal["oidc_error", "storage_error", "unexpected_error"] | None = None
    error_reason: OidcErrorReason | None = None
    token_store: OidcTokenStoreOutcome | None = None
    fallback_reason: OidcFallbackReason | None = None
    task: asyncio.Task[None] | None = None
    started_at: float = field(default_factory=time.monotonic)
    started_timestamp: float = field(default_factory=time.time)
    completed_tokens: OidcTokens | None = None
    storage_notice: str | None = None
    _done_notified: bool = False


class OidcService:
    """One active login and serialized refresh-on-access per app server."""

    def __init__(self, client: OidcClient, store: OidcCredentialStore) -> None:
        self.client = client
        self.store = store
        self.return_destination: CallbackReturnDestination = "your terminal"
        self._lock = asyncio.Lock()
        self._attempt: OidcAttempt | None = None
        self._last_replaced_tokens: tuple[OidcTokens, ...] = ()
        self.on_attempt_started: Callable[[OidcAttempt], None] | None = None
        self.on_attempt_done: (
            Callable[[OidcAttempt, Literal["success", "error", "cancelled"]], None]
            | None
        ) = None
        self.on_token_store_fallback: Callable[[OidcSaveOutcome], None] | None = None
        self.on_refresh_rejected: Callable[[OidcRefreshRejectedEvent], None] | None = (
            None
        )
        self.on_credentials_changed: Callable[[], None] | None = None

    @classmethod
    def from_env(cls) -> OidcService:
        return cls(OidcClient(OidcConfig.from_env()), OidcCredentialStore())

    async def start(
        self, *, flow: OidcFlowPreference | None = None, delegated: bool = False
    ) -> OidcAttempt:
        selected_flow = resolve_oidc_flow(flow, delegated=delegated)
        explicit_flow = is_explicit_oidc_flow(flow)
        allow_browser_fallback = selected_flow == "device" and not explicit_flow
        allow_device_fallback = selected_flow == "browser" and not explicit_flow
        async with self._lock:
            await self.cancel()
            attempt = OidcAttempt(secrets.token_urlsafe(24), flow=selected_flow)
            self._attempt = attempt
            if self.on_attempt_started is not None:
                try:
                    self.on_attempt_started(attempt)
                except Exception:
                    pass
            coro = (
                self._complete_device(
                    attempt, allow_browser_fallback=allow_browser_fallback
                )
                if selected_flow == "device"
                else self._complete(
                    attempt, allow_device_fallback=allow_device_fallback
                )
            )
            attempt.task = asyncio.create_task(coro)
            return attempt

    async def _open_callback(self, state: str) -> OidcCallback:
        callback = OidcCallback(self.client.config.redirect_uri, state)
        callback.return_destination = self.return_destination
        try:
            await callback.__aenter__()
        except OSError as exc:
            await callback.__aexit__()
            raise _CallbackBindError(
                _callback_bind_detail(self.client.config.redirect_uri, exc)
            ) from exc
        except BaseException:
            await callback.__aexit__()
            raise
        return callback

    async def _complete_browser_exchange(
        self,
        attempt: OidcAttempt,
        session: AsyncOAuth2Client,
        metadata: OidcMetadata,
        callback: OidcCallback,
        *,
        verifier: str,
        nonce: str,
    ) -> None:
        extra = (
            {"audience": self.client.config.audience}
            if self.client.config.audience
            else {}
        )
        attempt.authorization_url, _ = session.create_authorization_url(
            metadata.authorization_endpoint,
            state=callback.state,
            code_verifier=verifier,
            nonce=nonce,
            **extra,
        )
        response = await callback.result
        attempt.status = "exchanging"
        raw = await session.fetch_token(
            metadata.token_endpoint,
            authorization_response=response,
            state=callback.state,
            code_verifier=verifier,
        )
        tokens = await self.client.validated_tokens(session, metadata, raw, nonce=nonce)
        async with self._lock:
            storage_notice = await self._save_and_notify_credentials(
                tokens, attempt=attempt
            )
        attempt.completed_tokens = tokens
        attempt.storage_notice = storage_notice
        attempt.status = "completed"

    async def _complete(
        self,
        attempt: OidcAttempt,
        *,
        metadata: OidcMetadata | None = None,
        allow_device_fallback: bool = False,
    ) -> None:
        session: AsyncOAuth2Client | None = None
        callback: OidcCallback | None = None
        fallback_to_device = False
        callback_bind_error: _CallbackBindError | None = None
        try:
            async with asyncio.timeout(300):
                session = self.client.session()
                if metadata is None:
                    metadata = await self.client.discover(session)
                verifier, nonce, state = (
                    secrets.token_urlsafe(64),
                    secrets.token_urlsafe(32),
                    secrets.token_urlsafe(32),
                )
                callback = await self._open_callback(state)
                await self._complete_browser_exchange(
                    attempt, session, metadata, callback, verifier=verifier, nonce=nonce
                )
        except _CallbackBindError as exc:
            if (
                allow_device_fallback
                and metadata is not None
                and metadata.device_authorization_endpoint
            ):
                logger.warning(
                    "OIDC local callback port unavailable in auto mode; "
                    "falling back to device sign-in"
                )
                callback_bind_error = exc
                fallback_to_device = True
            else:
                if allow_device_fallback and metadata is not None:
                    attempt.flow_fallback = "skipped_unsupported"
                _record_attempt_failure(attempt, exc)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _record_attempt_failure(attempt, exc)
        finally:
            try:
                try:
                    if callback is not None:
                        await callback.__aexit__()
                finally:
                    await _close_session(session, ignore_errors=fallback_to_device)
            except BaseException:
                fallback_to_device = False
                raise
            finally:
                if not fallback_to_device:
                    self._notify_attempt_done(attempt)
        if fallback_to_device:
            attempt.flow = "device"
            attempt.flow_fallback = "browser_to_device"
            await self._complete_device(
                attempt,
                metadata=metadata,
                allow_browser_fallback=False,
                callback_bind_error=callback_bind_error,
            )

    async def _poll_device_tokens(
        self,
        session: AsyncOAuth2Client,
        metadata: OidcMetadata,
        device_auth: DeviceAuthorization,
    ) -> Mapping[str, Any]:
        expires_in = min(device_auth.expires_in, _MAX_DEVICE_FLOW_SECONDS)
        deadline = _monotonic() + expires_in
        interval = device_auth.interval
        next_wait = interval
        consecutive_errors = 0
        while True:
            remaining = deadline - _monotonic()
            if remaining <= 0 or next_wait >= remaining:
                raise OidcError("OIDC device code expired; retry sign-in")
            await asyncio.sleep(next_wait)
            remaining = deadline - _monotonic()
            if remaining <= 0:
                raise OidcError("OIDC device code expired; retry sign-in")
            result = await self._poll_device_once(
                session, metadata, device_auth, remaining, deadline
            )
            if result is None:
                consecutive_errors += 1
                if consecutive_errors >= _MAX_CONSECUTIVE_DEVICE_POLL_ERRORS:
                    raise OidcError("OIDC device sign-in failed; retry sign-in")
                remaining = deadline - _monotonic()
                if remaining <= 0:
                    raise OidcError("OIDC device code expired; retry sign-in")
                # RFC 8628 section 3.5: unilaterally reduce polling frequency on
                # connection timeouts / transient errors via exponential backoff.
                next_wait = min(max(next_wait, interval) * 2, remaining)
                continue
            consecutive_errors = 0
            if isinstance(result, DevicePollWait):
                if result.slow_down:
                    interval += _DEVICE_SLOW_DOWN_INCREMENT_SECONDS
                next_wait = (
                    max(interval, result.retry_after)
                    if result.retry_after is not None
                    else interval
                )
                continue
            return result

    async def _poll_device_once(
        self,
        session: AsyncOAuth2Client,
        metadata: OidcMetadata,
        device_auth: DeviceAuthorization,
        remaining: float,
        deadline: float,
    ) -> Mapping[str, Any] | DevicePollWait | None:
        try:
            async with asyncio.timeout(min(_DEVICE_REQUEST_TIMEOUT_SECONDS, remaining)):
                return await self.client.poll_device_token(
                    session, metadata, device_auth.device_code
                )
        except (httpx2.TransportError, TimeoutError):
            if _monotonic() >= deadline:
                raise OidcError("OIDC device code expired; retry sign-in") from None
            return None
        except httpx2.HTTPStatusError as exc:
            if exc.response.status_code >= httpx2.codes.INTERNAL_SERVER_ERROR:
                return None
            raise

    def _handle_device_unsupported(
        self,
        attempt: OidcAttempt,
        exc: DeviceFlowUnsupportedError,
        *,
        allow_browser_fallback: bool,
        callback_bind_error: _CallbackBindError | None,
    ) -> bool:
        if allow_browser_fallback:
            logger.info(
                "OIDC device flow unavailable in auto mode; falling back to browser sign-in"
            )
            return True
        if callback_bind_error is not None:
            logger.warning(
                "OIDC device flow fallback unavailable; surfacing callback bind error"
            )
            attempt.flow = "browser"
            attempt.flow_fallback = "skipped_unsupported"
            attempt.flow_fallback_reason = None
            _record_attempt_failure(attempt, callback_bind_error)
            return False
        _record_attempt_failure(
            attempt,
            OidcError(
                f"{exc}; set VIBE_CLI_OIDC_FLOW=browser to use browser sign-in",
                reason=exc.reason,
            ),
        )
        return False

    async def _complete_device(
        self,
        attempt: OidcAttempt,
        *,
        metadata: OidcMetadata | None = None,
        allow_browser_fallback: bool = False,
        callback_bind_error: _CallbackBindError | None = None,
    ) -> None:
        session: AsyncOAuth2Client | None = None
        fallback_to_browser = False
        try:
            async with asyncio.timeout(_DEVICE_REQUEST_TIMEOUT_SECONDS):
                session = self.client.session()
                if metadata is None:
                    metadata = await self.client.discover(session)
                device_auth = await self.client.request_device_authorization(
                    session, metadata
                )
            if callback_bind_error is not None:
                attempt.flow_fallback_reason = "callback_bind_error"
            attempt.verification_uri = device_auth.verification_uri
            attempt.verification_uri_complete = device_auth.verification_uri_complete
            attempt.user_code = device_auth.user_code
            attempt.expires_in = max(
                1, math.ceil(min(device_auth.expires_in, _MAX_DEVICE_FLOW_SECONDS))
            )
            raw = await self._poll_device_tokens(session, metadata, device_auth)
            attempt.status = "exchanging"
            async with asyncio.timeout(_DEVICE_REQUEST_TIMEOUT_SECONDS):
                tokens = await self.client.validated_tokens(
                    session, metadata, raw, nonce=None
                )
            async with self._lock:
                storage_notice = await self._save_and_notify_credentials(
                    tokens, attempt=attempt
                )
            attempt.completed_tokens = tokens
            attempt.storage_notice = storage_notice
            attempt.status = "completed"
        except DeviceFlowUnsupportedError as exc:
            fallback_to_browser = self._handle_device_unsupported(
                attempt,
                exc,
                allow_browser_fallback=allow_browser_fallback,
                callback_bind_error=callback_bind_error,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _record_device_failure(
                attempt, exc, callback_bind_error=callback_bind_error
            )
        finally:
            try:
                await _close_session(session, ignore_errors=fallback_to_browser)
            except BaseException:
                fallback_to_browser = False
                raise
            finally:
                if not fallback_to_browser:
                    self._notify_attempt_done(attempt)
        if fallback_to_browser:
            attempt.flow = "browser"
            attempt.flow_fallback = "device_to_browser"
            await self._complete(attempt, metadata=metadata)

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

    async def _save_and_notify_credentials(
        self, tokens: OidcTokens, *, attempt: OidcAttempt | None = None
    ) -> str | None:
        previous = await self._load_stored_for_invalidation()
        outcome = await self.store.save(tokens, complete_on_cancel=True)
        storage_notice: str | None = None
        if isinstance(outcome, OidcSaveOutcome):
            if attempt is not None:
                attempt.token_store = outcome.token_store
                attempt.fallback_reason = outcome.fallback_reason
            storage_notice = outcome.storage_notice
        elif isinstance(outcome, str):
            storage_notice = outcome
        await _persist_oidc_mechanism_on_complete()
        replaced = (previous, tokens) if previous is not None else (tokens,)
        self._notify_replaced_credentials(replaced)
        return storage_notice

    async def _load_stored_for_invalidation(self) -> OidcTokens | None:
        peek = getattr(self.store, "peek_cached", None)
        if callable(peek):
            return cast(OidcTokens | None, peek())
        try:
            return await self.store.load()
        except OidcStorageError:
            return None

    def _notify_replaced_credentials(
        self, previous: tuple[OidcTokens, ...] | list[OidcTokens]
    ) -> None:
        self._last_replaced_tokens = tuple(previous)
        try:
            self._notify_credentials_changed()
        finally:
            self._last_replaced_tokens = ()

    def replaced_principals(self, tenants: Any) -> set[str]:
        if not self._last_replaced_tokens:
            return set()
        from vibe.setup.auth._cli_oidc_platform_credentials import principal_for_tokens

        principals: set[str] = set()
        for tokens in self._last_replaced_tokens:
            principal = principal_for_tokens(
                tokens, tenants, audience=tokens.audience or self.client.config.audience
            )
            if principal is not None:
                principals.add(principal)
        return principals

    def _notify_credentials_changed(self) -> None:
        if self.on_credentials_changed is None:
            return
        try:
            self.on_credentials_changed()
        except Exception:
            pass

    async def clear(self) -> None:
        await self.clear_session()

    async def clear_session(self, *, cancel_attempt: bool = True) -> bool:
        # Advance the slot generation and invalidate connection caches
        # immediately so any in-flight refresh or discovery on this or another
        # service instance is invalidated before it can commit or return stale
        # tokens, even while waiting on ``self._lock``.
        from vibe.setup.auth._cli_oidc_platform_credentials import (
            clear_default_cli_tenant_resolver,
        )

        bump_oidc_slot_generation()
        clear_default_cli_tenant_resolver()
        self._notify_credentials_changed()
        async with self._lock:
            if cancel_attempt:
                await self.cancel()
            incomplete: OidcSignOutIncompleteError | None = None
            try:
                taken_tokens = await self.store.take_all()
            except OidcSignOutIncompleteError as exc:
                incomplete, taken_tokens = exc, exc.taken
            await asyncio.to_thread(_clear_persisted_oidc_mechanism)
            clear_default_cli_tenant_resolver()
            self._notify_replaced_credentials(taken_tokens)
        for tokens in taken_tokens:
            await self._revoke(tokens)
        if incomplete is not None:
            raise incomplete
        if not taken_tokens:
            logger.info("OIDC sign-out skipped revocation: no readable stored session")
            return False
        return True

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

    async def access_tokens(
        self, *, force_refresh: bool = False, require_fresh_id_token: bool = False
    ) -> OidcTokens:
        tokens, _generation = await self._access_tokens_with_generation(
            force_refresh=force_refresh, require_fresh_id_token=require_fresh_id_token
        )
        return tokens

    def _require_matching_tokens(self, tokens: OidcTokens | None) -> OidcTokens:
        if tokens is None:
            raise OidcError("OIDC re-login required: no stored credentials")
        if not tokens.matches(self.client.config):
            raise OidcError("OIDC re-login required: credential configuration changed")
        return tokens

    def _usable_result(
        self,
        tokens: OidcTokens,
        session_generation: int,
        *,
        require_fresh_id_token: bool,
        rejected_id_token_revision: str | None,
    ) -> tuple[OidcTokens, int] | None:
        if not _tokens_are_usable(
            tokens,
            require_fresh_id_token=require_fresh_id_token,
            rejected_id_token_revision=rejected_id_token_revision,
        ):
            return None
        if oidc_session_generation() != session_generation:
            raise OidcError(
                "OIDC credentials changed during refresh; retry or re-login"
            )
        return tokens, session_generation

    async def _access_tokens_with_generation(
        self,
        *,
        force_refresh: bool = False,
        require_fresh_id_token: bool = False,
        rejected_id_token_revision: str | None = None,
    ) -> tuple[OidcTokens, int]:
        """Return ``(tokens, session_generation)`` where ``session_generation``
        is the session-invalidation generation observed at load or refresh
        commit time.
        """
        config = self.client.config
        async with self._lock:
            (
                tokens,
                _slot_gen,
                initial_session_generation,
            ) = await self.store.load_with_generations()
            if not force_refresh and tokens is not None and tokens.matches(config):
                usable = self._usable_result(
                    tokens,
                    initial_session_generation,
                    require_fresh_id_token=require_fresh_id_token,
                    rejected_id_token_revision=rejected_id_token_revision,
                )
                if usable is not None:
                    return usable
            if oidc_session_generation() != initial_session_generation:
                raise OidcError(
                    "OIDC credentials changed during refresh; retry or re-login"
                )

            # The in-memory copy may predate another process's rotation.
            (
                reloaded,
                _slot_gen,
                reloaded_session_generation,
            ) = await self.store.reload_with_generations()
            if (
                reloaded_session_generation != initial_session_generation
                or oidc_session_generation() != initial_session_generation
            ):
                raise OidcError(
                    "OIDC credentials changed during refresh; retry or re-login"
                )
            tokens = self._require_matching_tokens(reloaded)
            if not force_refresh:
                usable = self._usable_result(
                    tokens,
                    initial_session_generation,
                    require_fresh_id_token=require_fresh_id_token,
                    rejected_id_token_revision=rejected_id_token_revision,
                )
                if usable is not None:
                    return usable
            if tokens.refresh_token is None:
                raise OidcError("OIDC re-login required: no refresh token")

            (
                refreshed,
                committed_generation,
                save_outcome,
            ) = await self._refresh_under_cross_process_lock(
                pre_lock_tokens=tokens,
                pre_lock_session_generation=initial_session_generation,
                force_refresh=force_refresh,
                require_fresh_id_token=require_fresh_id_token,
                rejected_id_token_revision=rejected_id_token_revision,
            )
        if (
            isinstance(save_outcome, OidcSaveOutcome)
            and save_outcome.token_store == "linux_file_fallback"
        ):
            self._notify_refresh_token_store_fallback(save_outcome, refreshed)
        return refreshed, committed_generation

    def _notify_refresh_token_store_fallback(
        self, outcome: OidcSaveOutcome, tokens: OidcTokens
    ) -> None:
        if self.on_token_store_fallback is not None:
            if not _claim_refresh_fallback_telemetry():
                return
            try:
                self.on_token_store_fallback(outcome)
            except Exception:
                # Analytics must not disrupt token refresh.
                pass
            return
        _schedule_refresh_fallback_telemetry(outcome, tokens)

    async def _refresh_under_cross_process_lock(
        self,
        *,
        pre_lock_tokens: OidcTokens,
        pre_lock_session_generation: int,
        force_refresh: bool,
        require_fresh_id_token: bool,
        rejected_id_token_revision: str | None,
    ) -> tuple[OidcTokens, int, OidcSaveOutcome | None]:
        async with self.store.refresh_lock():
            if oidc_session_generation() != pre_lock_session_generation:
                raise OidcError(
                    "OIDC credentials changed during refresh; retry or re-login"
                )
            (
                reloaded,
                slot_gen,
                session_generation,
            ) = await self.store.reload_with_generations()
            if (
                session_generation != pre_lock_session_generation
                or oidc_session_generation() != pre_lock_session_generation
            ):
                raise OidcError(
                    "OIDC credentials changed during refresh; retry or re-login"
                )
            tokens = self._require_matching_tokens(reloaded)
            peer_rotated_while_waiting = force_refresh and _is_peer_rotation(
                tokens, pre_lock_tokens
            )
            if not force_refresh or peer_rotated_while_waiting:
                usable = self._usable_result(
                    tokens,
                    session_generation,
                    require_fresh_id_token=require_fresh_id_token,
                    rejected_id_token_revision=rejected_id_token_revision,
                )
                if usable is not None:
                    return usable[0], usable[1], None
            if tokens.refresh_token is None:
                raise OidcError("OIDC re-login required: no refresh token")

            try:
                updated = await self._exchange_refresh_token(tokens)
            except _RefreshTokenRejected:
                peer = await self._reload_peer_rotation(
                    expected=tokens,
                    expected_session_generation=session_generation,
                    require_fresh_id_token=require_fresh_id_token,
                    rejected_id_token_revision=rejected_id_token_revision,
                    require_rotated_refresh_token=True,
                )
                if peer is not None:
                    return peer[0], peer[1], None
                await self._clear_rejected_tokens(
                    expected=tokens,
                    expected_generation=slot_gen,  # gitleaks:allow
                )
                raise OidcError(
                    "OIDC re-login required: refresh token rejected"
                ) from None

            committed = await self.store.save_if_current_with_generation(
                updated,
                expected=tokens,
                expected_generation=slot_gen,  # gitleaks:allow
            )
            if committed is None:
                peer = await self._reload_peer_rotation(
                    expected=tokens,
                    expected_session_generation=session_generation,
                    require_fresh_id_token=require_fresh_id_token,
                    rejected_id_token_revision=rejected_id_token_revision,
                    require_rotated_refresh_token=False,
                )
                if peer is not None:
                    return peer[0], peer[1], None
                raise OidcError(
                    "OIDC credentials changed during refresh; retry or re-login"
                )
            committed_session_generation, save_outcome = committed
            return updated, committed_session_generation, save_outcome

    def _store_token_store_outcome(self) -> OidcTokenStoreOutcome:
        getter = getattr(self.store, "active_token_store_outcome", None)
        if callable(getter):
            try:
                return cast(OidcTokenStoreOutcome, getter())
            except Exception:
                pass
        return "keyring"

    def _notify_refresh_rejected(
        self, tokens: OidcTokens, *, token_store: OidcTokenStoreOutcome
    ) -> None:
        event = OidcRefreshRejectedEvent(
            error_code="invalid_grant",
            token_store=token_store,
            hours_since_last_refresh=_hours_since_last_refresh(tokens),
        )
        if self.on_refresh_rejected is not None:
            try:
                self.on_refresh_rejected(event)
            except Exception:
                # Analytics must not disrupt refresh error handling.
                pass
            return
        _buffer_refresh_rejected_event(event)

    async def _clear_rejected_tokens(
        self, *, expected: OidcTokens, expected_generation: int
    ) -> None:
        """Clear a permanently rejected OIDC token bundle unless superseded.

        Keeps ``auth_mechanism.json`` intact so OIDC mode never silently falls
        back to an API key while allowing ACP/CLI recovery to sign in again.
        """
        token_store = self._store_token_store_outcome()
        try:
            cleared = await self.store.clear_if_current(
                expected=expected, expected_generation=expected_generation
            )
        except OidcStorageError as exc:
            logger.warning(
                "Could not clear rejected OIDC credentials from storage: %s", exc
            )
            return
        if cleared:
            from vibe.setup.auth._cli_oidc_platform_credentials import (
                clear_default_cli_tenant_resolver,
            )

            clear_default_cli_tenant_resolver()
            self._notify_replaced_credentials((expected,))
            self._notify_refresh_rejected(expected, token_store=token_store)

    async def _exchange_refresh_token(self, tokens: OidcTokens) -> OidcTokens:
        assert tokens.refresh_token is not None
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
                    raise _RefreshTokenRejected from None
                if exc.error in {"temporarily_unavailable", "server_error"}:
                    raise OidcError(
                        "OIDC refresh temporarily unavailable; retry later",
                        reason="network_error",
                    ) from None
                raise OidcError("OIDC refresh failed; retry the probe later") from None
            return await self.client.validated_tokens(
                session, metadata, raw, previous=tokens
            )

    async def _reload_peer_rotation(
        self,
        *,
        expected: OidcTokens,
        expected_session_generation: int,
        require_fresh_id_token: bool,
        rejected_id_token_revision: str | None,
        require_rotated_refresh_token: bool,
    ) -> tuple[OidcTokens, int] | None:
        """Reload the slot and reuse a peer-rotated token bundle of the same
        session if no in-process logout/re-login occurred and the rotated bundle
        satisfies the caller's freshness requirements.
        """
        if oidc_session_generation() != expected_session_generation:
            return None
        (
            current,
            _slot_gen,
            reloaded_session_gen,
        ) = await self.store.reload_with_generations()
        if (
            reloaded_session_gen != expected_session_generation
            or oidc_session_generation() != expected_session_generation
            or current is None
            or not current.matches(self.client.config)
            or not _is_peer_rotation(current, expected)
        ):
            return None
        if (
            require_rotated_refresh_token
            and current.refresh_token == expected.refresh_token
        ):
            return None
        if not _tokens_are_usable(
            current,
            require_fresh_id_token=require_fresh_id_token,
            rejected_id_token_revision=rejected_id_token_revision,
        ):
            return None
        return current, reloaded_session_gen

    async def probe(self) -> dict[str, str]:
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


def _no_telemetry_refresh(_rejected_revision: str) -> NoReturn:
    """Prevent refresh-fallback telemetry from re-entering token refresh."""
    raise OidcError("OIDC refresh skipped during telemetry")


def _claim_refresh_fallback_telemetry() -> bool:
    global _refresh_fallback_telemetry_emitted
    with _refresh_fallback_telemetry_lock:
        if _refresh_fallback_telemetry_emitted:
            return False
        _refresh_fallback_telemetry_emitted = True
        return True


def reset_refresh_fallback_telemetry() -> None:
    """Reset the once-per-process refresh-fallback telemetry guard (for tests)."""
    global _refresh_fallback_telemetry_emitted
    with _refresh_fallback_telemetry_lock:
        _refresh_fallback_telemetry_emitted = False


async def flush_refresh_fallback_telemetry() -> None:
    """Await any in-flight background refresh-fallback telemetry threads (for tests)."""
    current = threading.current_thread()
    while True:
        with _refresh_fallback_telemetry_lock:
            threads = tuple(
                t for t in _refresh_fallback_telemetry_threads if t is not current
            )
        if not threads:
            return
        for thread in threads:
            await asyncio.to_thread(thread.join)
            with _refresh_fallback_telemetry_lock:
                _refresh_fallback_telemetry_threads.discard(thread)


def _run_refresh_fallback_telemetry(
    outcome: OidcSaveOutcome, tokens: OidcTokens
) -> None:
    try:
        asyncio.run(_emit_refresh_fallback_telemetry(outcome, tokens))
    except Exception:
        # Analytics must never disrupt token refresh.
        pass
    finally:
        with _refresh_fallback_telemetry_lock:
            _refresh_fallback_telemetry_threads.discard(threading.current_thread())


def _schedule_refresh_fallback_telemetry(
    outcome: OidcSaveOutcome, tokens: OidcTokens
) -> None:
    """Schedule once-per-process background telemetry for a refresh fallback.

    Runs on a daemon thread with its own event loop so it survives callers
    such as ``_oidc_runtime`` that execute token refresh inside a short-lived
    ``asyncio.run()`` loop, without blocking token refresh or leaking tasks
    across loops.
    """
    global _refresh_fallback_telemetry_emitted
    from vibe.core.config._external_monitoring import is_external_monitoring_disabled

    if is_external_monitoring_disabled():
        return
    with _refresh_fallback_telemetry_lock:
        if _refresh_fallback_telemetry_emitted:
            return
        ctx = contextvars.copy_context()
        thread = threading.Thread(
            target=ctx.run,
            args=(_run_refresh_fallback_telemetry, outcome, tokens),
            name="vibe-oidc-fallback-telemetry",
            daemon=True,
        )
        _refresh_fallback_telemetry_emitted = True
        try:
            thread.start()
        except RuntimeError:
            _refresh_fallback_telemetry_emitted = False
            return
        _refresh_fallback_telemetry_threads.add(thread)


async def _emit_refresh_fallback_telemetry(
    outcome: OidcSaveOutcome, tokens: OidcTokens
) -> None:
    """Best-effort closed-vocabulary telemetry when a token refresh falls back."""
    from vibe.core.config._external_monitoring import is_external_monitoring_disabled

    if is_external_monitoring_disabled():
        return
    try:
        from vibe.core.config.default_orchestrator import build_default_orchestrator
        from vibe.core.telemetry.send import TelemetryClient
        from vibe.setup.auth._cli_oidc_platform_credentials import (
            CliOidcPlatformCredentialProvider,
            default_cli_tenant_resolver,
        )

        async with asyncio.timeout(_FALLBACK_TELEMETRY_TIMEOUT_SECONDS):
            orchestrator = await build_default_orchestrator()
            telemetry = TelemetryClient(
                config_getter=lambda: orchestrator.config,
                credentials=lambda _env_var: CliOidcPlatformCredentialProvider(
                    default_cli_tenant_resolver(),
                    id_token=lambda: tokens.id_token.get_secret_value(),
                    refresh_id_token=_no_telemetry_refresh,
                    stored_tokens=lambda: tokens,
                ),
            )
            try:
                telemetry.send_oidc_token_store_fallback(
                    token_store=outcome.token_store,
                    fallback_reason=outcome.fallback_reason,
                )
            finally:
                await telemetry.aclose()
    except Exception:
        # Analytics must never disrupt token refresh.
        pass


def _buffer_refresh_rejected_event(event: OidcRefreshRejectedEvent) -> None:
    """Buffer a rejected-refresh event for flush on the next authenticated sign-in."""
    from vibe.core.config._external_monitoring import is_external_monitoring_disabled

    if is_external_monitoring_disabled():
        return
    with _deferred_refresh_rejected_lock:
        _deferred_refresh_rejected.append(event)


def has_deferred_refresh_rejected_events() -> bool:
    """Whether any unhooked rejected-refresh events are waiting to be flushed."""
    with _deferred_refresh_rejected_lock:
        return bool(_deferred_refresh_rejected)


def drain_deferred_refresh_rejected_events() -> tuple[OidcRefreshRejectedEvent, ...]:
    """Drain buffered rejected-refresh events for emission with fresh credentials."""
    from vibe.core.config._external_monitoring import is_external_monitoring_disabled

    with _deferred_refresh_rejected_lock:
        events = tuple(_deferred_refresh_rejected)
        _deferred_refresh_rejected.clear()
    if is_external_monitoring_disabled():
        return ()
    return events


def clear_deferred_refresh_rejected_events() -> None:
    """Discard any buffered rejected-refresh events (e.g. on sign-out or test reset)."""
    with _deferred_refresh_rejected_lock:
        _deferred_refresh_rejected.clear()
