from __future__ import annotations

from collections import deque
from collections.abc import Awaitable, Callable, Mapping
import inspect
import sys
import time
from typing import TYPE_CHECKING, Any, Literal, cast

from pydantic import Field

from vibe.app_server._connection_protocol import CliAuthMechanism
from vibe.app_server._dispatch import RequestFailure, method_not_found, validate_params
from vibe.app_server._model import ProtocolModel
from vibe.app_server._setup_oidc_migration import (
    CleanedUpMigration,
    MigrationAttemptState,
    OidcListTenantsResponse,
    OidcSelectTenantParams,
    OidcSelectTenantResponse,
    OidcTenantOptionView,
    OidcTenantRef,
    StoredApiKeyRemoval,
    cleanup_migrated_api_key,
    clear_mismatched_oidc_session,
    list_oidc_tenants_response,
    persist_selected_oidc_tenant,
    restore_auth_mechanism_after_mismatch,
    rollback_persisted_oidc_tenant,
    shell_api_key_preserved,
    stored_keys_match_process_env,
    validate_select_tenant_params,
)
from vibe.app_server.protocol import ClientInfo, ProtocolErrorCode
from vibe.core.telemetry.send import TelemetryClient
from vibe.observability.logging import logger
from vibe.setup.auth._auth_mechanism import (
    AuthMechanism,
    has_explicit_shell_api_key,
    read_persisted_auth_mechanism_with_source,
)
from vibe.setup.auth._oidc_config import (
    OidcError,
    OidcErrorReason,
    OidcErrorType,
    OidcFlowFallbackReason,
    OidcFlowPreference,
)

if TYPE_CHECKING:
    from vibe.setup.auth._oidc_credentials import (
        OidcSaveOutcome,
        OidcTenant as StoredOidcTenant,
        OidcTokens,
    )
    from vibe.setup.auth._oidc_migration import OidcMigrationEligibility
    from vibe.setup.auth._oidc_service import (
        OidcAttempt,
        OidcRefreshRejectedEvent,
        OidcService,
    )

__all__ = [
    "OidcAttemptParams",
    "OidcCancelResponse",
    "OidcListTenantsResponse",
    "OidcPollResponse",
    "OidcProbeResponse",
    "OidcSelectTenantParams",
    "OidcSelectTenantResponse",
    "OidcSignOutIncompleteFailure",
    "OidcStartParams",
    "OidcStartResponse",
    "OidcTenantOptionView",
    "OidcTenantRef",
    "SetupOidcHandler",
    "StoredApiKeyRemoval",
]


class OidcSignOutIncompleteFailure(RequestFailure):
    """Primary local OIDC tokens were removed, but a leftover store failed."""


type OidcStartTrigger = Literal["migration", "recovery", "login"]


class OidcStartParams(ProtocolModel):
    flow: OidcFlowPreference | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    delegated: bool = Field(default=False, exclude_if=lambda value: not value)
    remove_stored_api_key: bool = Field(
        default=False, exclude_if=lambda value: not value
    )
    defer_api_key_cleanup: bool = Field(
        default=False, exclude_if=lambda value: not value
    )
    trigger: OidcStartTrigger | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class OidcStartResponse(ProtocolModel):
    attempt_id: str
    # Present only when the RFC 8628 device flow is selected; omitted otherwise.
    flow: Literal["device"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class OidcAttemptParams(ProtocolModel):
    attempt_id: str


class OidcPollResponse(ProtocolModel):
    status: Literal["waiting", "exchanging", "completed", "failed"]
    authorization_url: str | None = None
    detail: str | None = None
    error_type: OidcErrorType | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    error_reason: OidcErrorReason | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    verification_uri: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    verification_uri_complete: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    user_code: str | None = Field(default=None, exclude_if=lambda value: value is None)
    expires_in: int | None = Field(default=None, exclude_if=lambda value: value is None)
    fallback_reason: OidcFlowFallbackReason | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    cli_auth_mechanism: CliAuthMechanism | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    stored_api_key_removal: StoredApiKeyRemoval | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    shell_api_key_preserved: bool = Field(
        default=False, exclude_if=lambda value: not value
    )
    storage_notice: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class OidcCancelResponse(ProtocolModel):
    cli_auth_mechanism: CliAuthMechanism | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    stored_api_key_removal: StoredApiKeyRemoval | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    shell_api_key_preserved: bool = Field(
        default=False, exclude_if=lambda value: not value
    )
    storage_notice: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class OidcProbeResponse(ProtocolModel):
    issuer: str
    subject: str


_MAX_DEFERRED_ATTEMPTS = 5


def _has_deferred_refresh_rejected_events() -> bool:
    mod = sys.modules.get("vibe.setup.auth._oidc_service")
    checker = getattr(mod, "has_deferred_refresh_rejected_events", None)
    return bool(checker()) if callable(checker) else False


def _drain_deferred_refresh_rejected_events() -> tuple[OidcRefreshRejectedEvent, ...]:
    mod = sys.modules.get("vibe.setup.auth._oidc_service")
    drainer = getattr(mod, "drain_deferred_refresh_rejected_events", None)
    if not callable(drainer):
        return ()
    return cast("tuple[OidcRefreshRejectedEvent, ...]", drainer())


def _clear_deferred_refresh_rejected_events() -> None:
    mod = sys.modules.get("vibe.setup.auth._oidc_service")
    clearer = getattr(mod, "clear_deferred_refresh_rejected_events", None)
    if callable(clearer):
        clearer()


class OidcHeadersParams(ProtocolModel):
    url: str


class OidcHeadersResponse(ProtocolModel):
    headers: dict[str, str]


class SetupOidcHandler:
    """Connection-owned OIDC setup and best-effort onboarding analytics."""

    _stored_keys_match_process_env = staticmethod(stored_keys_match_process_env)

    def __init__(
        self,
        telemetry_factory: Callable[[ClientInfo], Awaitable[TelemetryClient]]
        | None = None,
        on_auth_mechanism_selected: Callable[[AuthMechanism], AuthMechanism | None]
        | None = None,
        *,
        on_credentials_changed: Callable[[], None] | None = None,
        on_api_key_migrated: Callable[[str | None], None] | None = None,
        check_migration_eligibility: Callable[
            [ClientInfo], Awaitable[OidcMigrationEligibility]
        ]
        | None = None,
        fetch_oidc_customer_id: Callable[[], Awaitable[str | None]] | None = None,
        check_login_supported: Callable[
            [ClientInfo | None, Mapping[str, str] | None],
            str | None | Awaitable[str | None],
        ]
        | None = None,
    ) -> None:
        self._service: OidcService | None = None
        self._telemetry_factory = telemetry_factory
        self._on_auth_mechanism_selected = on_auth_mechanism_selected
        self._on_credentials_changed = on_credentials_changed
        self._on_api_key_migrated = on_api_key_migrated
        self._check_migration_eligibility = check_migration_eligibility
        self._fetch_oidc_customer_id = fetch_oidc_customer_id
        self._check_login_supported = check_login_supported
        self._telemetry: TelemetryClient | None = None
        self._buffered_start: dict[str, Any] | None = None
        self._deferred_attempts: deque[tuple[tuple[str, dict[str, Any]], ...]] = deque(
            maxlen=_MAX_DEFERRED_ATTEMPTS
        )
        self._rebound_attempt_id: str | None = None
        self._rebound_mechanism: AuthMechanism | None = None
        self._migration: MigrationAttemptState | None = None
        self._cleaned_up: CleanedUpMigration | None = None
        self._latest_attempt_id: str | None = None
        self._completed_attempt_tokens: tuple[str, OidcTokens] | None = None
        self._completed_attempt_storage_notice: tuple[str, str | None] | None = None
        self._replaced_tokens: tuple[OidcTokens, ...] = ()
        self._starting_attempt_trigger: OidcStartTrigger | None = None
        self._attempt_triggers: dict[str, OidcStartTrigger] = {}

    async def cancel_in_flight(self) -> None:
        """Cancel any in-flight OIDC attempt (e.g. switching to API-key setup)."""
        if self._service is not None:
            await self._service.cancel()
        self._rebound_attempt_id = None
        self._rebound_mechanism = None
        self._migration = None
        self._latest_attempt_id = None
        self._completed_attempt_tokens = None
        self._completed_attempt_storage_notice = None

    def _reset_cleared_session_state(self) -> None:
        """Drop per-connection sign-in/migration bookkeeping after OIDC clear."""
        self._deferred_attempts.clear()
        _clear_deferred_refresh_rejected_events()
        self._attempt_triggers.clear()
        self._rebound_attempt_id = None
        self._rebound_mechanism = None
        self._migration = None
        self._cleaned_up = None
        self._latest_attempt_id = None
        self._completed_attempt_tokens = None
        self._completed_attempt_storage_notice = None

    async def clear_for_logout(self) -> bool:
        """Cancel any in-flight OIDC sign-in and clear/revoke stored CLI OIDC tokens."""
        from vibe.setup.auth._oidc_credentials import OidcSignOutIncompleteError
        from vibe.setup.auth.sign_out import clear_cli_oidc_for_logout

        await self.cancel_in_flight()
        try:
            cleared = await clear_cli_oidc_for_logout(
                service_factory=self._ensure_service,
                on_credentials_changed=self._on_credentials_changed,
            )
        except OidcSignOutIncompleteError:
            self._reset_cleared_session_state()
            raise
        self._reset_cleared_session_state()
        return cleared

    async def close(self) -> None:
        try:
            if self._service is not None:
                await self._service.cancel()
        finally:
            if (
                self._service is not None
                and getattr(self._service, "on_token_store_fallback", None)
                == self._token_store_fallback
            ):
                self._service.on_token_store_fallback = None
            if (
                self._service is not None
                and getattr(self._service, "on_refresh_rejected", None)
                == self._refresh_rejected
            ):
                self._service.on_refresh_rejected = None
            telemetry = self._telemetry
            self._telemetry = None
            self._buffered_start = None
            self._deferred_attempts.clear()
            self._migration = None
            self._cleaned_up = None
            self._latest_attempt_id = None
            self._completed_attempt_tokens = None
            self._completed_attempt_storage_notice = None
            self._attempt_triggers.clear()
            if telemetry is not None:
                await telemetry.aclose()

    async def _configure_service_hooks(self, client_info: ClientInfo | None) -> None:
        from vibe.setup.auth._oidc_migration import is_vscode_migration_entrypoint

        service = self._service
        if service is None:
            return
        is_vscode = client_info is not None and is_vscode_migration_entrypoint(
            client_info.entrypoint
        )
        service.return_destination = "VS Code" if is_vscode else "your terminal"
        if self._on_auth_mechanism_selected is not None:
            service.on_attempt_done = self._attempt_done
        if (
            self._telemetry is not None
            or self._telemetry_factory is None
            or client_info is None
        ):
            return
        try:
            self._telemetry = await self._telemetry_factory(client_info)
            service.on_attempt_started = self._attempt_started
            service.on_attempt_done = self._attempt_done
            service.on_token_store_fallback = self._token_store_fallback
            service.on_refresh_rejected = self._refresh_rejected
        except Exception:
            pass

    def _token_store_fallback(self, outcome: OidcSaveOutcome) -> None:
        if self._telemetry is None:
            return
        self._telemetry.send_oidc_token_store_fallback(
            token_store=outcome.token_store, fallback_reason=outcome.fallback_reason
        )

    def _refresh_rejected(self, event: OidcRefreshRejectedEvent) -> None:
        from vibe.core.config._external_monitoring import (
            is_external_monitoring_disabled,
        )

        if self._telemetry is None or is_external_monitoring_disabled():
            return
        if self._telemetry.current_auth_telemetry() is not None:
            self._telemetry.send_oidc_refresh_rejected(
                error_code=event.error_code,
                token_store=event.token_store,
                hours_since_last_refresh=event.hours_since_last_refresh,
            )
            return
        self._deferred_attempts.append((
            ("vibe.oidc_refresh.rejected", event.to_telemetry_payload()),
        ))

    def _properties(self, attempt: OidcAttempt) -> dict[str, Any]:
        properties: dict[str, Any] = {
            "attempt_id": attempt.attempt_id,
            "auth_method": "oidc",
            "oidc_flow": attempt.flow,
            "credential_source": "cli_oidc",
            "started_timestamp": attempt.started_timestamp,
            "call_source": "vibe_code",
            "is_main_call": False,
            "metadata": {},
        }
        trigger = self._attempt_triggers.get(attempt.attempt_id)
        if trigger is not None:
            properties["trigger"] = trigger
        return properties

    def _attempt_started(self, attempt: OidcAttempt) -> None:
        if self._starting_attempt_trigger is not None:
            self._attempt_triggers[attempt.attempt_id] = self._starting_attempt_trigger
        self._buffered_start = self._properties(attempt)

    def _rebind_for_attempt(self, attempt_id: str) -> AuthMechanism | None:
        if self._on_auth_mechanism_selected is None:
            return None
        if self._rebound_attempt_id != attempt_id:
            self._rebound_attempt_id = attempt_id
            self._rebound_mechanism = self._on_auth_mechanism_selected(
                AuthMechanism.OIDC
            )
        return self._rebound_mechanism

    def _record_completed_attempt_tokens(
        self, attempt: OidcAttempt, *, allow_cache_fallback: bool
    ) -> bool:
        if (
            self._completed_attempt_tokens is not None
            and self._completed_attempt_tokens[0] == attempt.attempt_id
        ):
            return True
        tokens = getattr(attempt, "completed_tokens", None)
        if tokens is None and allow_cache_fallback:
            store = getattr(self._service, "store", None)
            peek = getattr(store, "peek_cached", None)
            if callable(peek):
                tokens = peek()
        if tokens is not None:
            self._completed_attempt_tokens = (
                attempt.attempt_id,
                cast("OidcTokens", tokens),
            )
            return True
        return False

    def _attempt_done(
        self, attempt: OidcAttempt, status: Literal["success", "error", "cancelled"]
    ) -> None:
        if status == "success":
            self._rebind_for_attempt(attempt.attempt_id)
            self._record_completed_attempt_tokens(attempt, allow_cache_fallback=True)
            self._completed_attempt_storage_notice = (
                attempt.attempt_id,
                attempt.storage_notice,
            )
        buffered = self._buffered_start
        self._buffered_start = None
        if self._telemetry is None:
            self._attempt_triggers.pop(attempt.attempt_id, None)
            return
        events: list[tuple[str, dict[str, Any]]] = []
        if buffered is not None and buffered["attempt_id"] == attempt.attempt_id:
            events.append(("vibe.onboarding_sign_in.started", buffered))
        properties = self._properties(attempt) | {
            "status": status,
            "duration_ms": max(0, int((time.monotonic() - attempt.started_at) * 1000)),
        }
        flow_fallback = getattr(attempt, "flow_fallback", None)
        if flow_fallback is not None:
            properties["flow_fallback"] = flow_fallback
        self._attempt_triggers.pop(attempt.attempt_id, None)
        if status == "success":
            token_store = getattr(attempt, "token_store", None)
            if token_store is not None:
                properties["token_store"] = token_store
            fallback_reason = getattr(attempt, "fallback_reason", None)
            if fallback_reason is not None:
                properties["fallback_reason"] = fallback_reason
        else:
            properties["error_type"] = (
                "cancelled" if status == "cancelled" else attempt.error_type
            )
            properties["error_reason"] = (
                "cancelled"
                if status == "cancelled"
                else (attempt.error_reason or attempt.error_type)
            )
        events.append(("vibe.onboarding_sign_in.done", properties))
        current_auth = self._telemetry.current_auth_telemetry()
        can_emit = current_auth is not None and (
            status != "success" or current_auth.auth_mechanism == "oidc"
        )
        if not can_emit:
            if status != "success":
                self._deferred_attempts.append(tuple(events))
            return
        self._flush_deferred_attempts_with_telemetry(self._telemetry)
        for event_name, event_properties in events:
            self._telemetry.send_telemetry_event(event_name, event_properties)

    def flush_deferred_attempts(self) -> None:
        """Flush buffered pre-auth OIDC failures once any auth mechanism is active."""
        if self._telemetry is None:
            return
        if not self._deferred_attempts and not _has_deferred_refresh_rejected_events():
            return
        if self._telemetry.current_auth_telemetry() is None:
            return
        self._flush_deferred_attempts_with_telemetry(self._telemetry)

    def _flush_deferred_attempts_with_telemetry(
        self, telemetry: TelemetryClient
    ) -> None:
        while self._deferred_attempts:
            for event_name, event_properties in self._deferred_attempts.popleft():
                telemetry.send_telemetry_event(event_name, event_properties)
        for event in _drain_deferred_refresh_rejected_events():
            telemetry.send_telemetry_event(
                "vibe.oidc_refresh.rejected", event.to_telemetry_payload()
            )

    def _notify_replaced_tokens(self, tokens: OidcTokens) -> None:
        if self._on_credentials_changed is None:
            return
        self._replaced_tokens = (tokens,)
        try:
            self._on_credentials_changed()
        finally:
            self._replaced_tokens = ()

    def replaced_principals(self, tenants: Any) -> set[str]:
        principals: set[str] = set()
        if self._service is not None:
            getter = getattr(self._service, "replaced_principals", None)
            if callable(getter):
                result = getter(tenants)
                if isinstance(result, set):
                    principals.update(p for p in result if isinstance(p, str))
        if self._replaced_tokens:
            from vibe.setup.auth._cli_oidc_platform_credentials import (
                principal_for_tokens,
            )

            for tokens in self._replaced_tokens:
                principal = principal_for_tokens(
                    tokens, tenants, audience=tokens.audience
                )
                if principal is not None:
                    principals.add(principal)
        return principals

    def _ensure_service(self) -> OidcService:
        # Keep Authlib and JOSE out of the unflagged startup/import path.
        if self._service is not None:
            return self._service
        from vibe.setup.auth._oidc_service import OidcService

        service = OidcService.from_env()
        if self._on_credentials_changed is not None:
            service.on_credentials_changed = self._on_credentials_changed
        self._service = service
        return service

    async def _maybe_cleanup_migrated_api_key(
        self, attempt_id: str, *, bound: AuthMechanism | None
    ) -> tuple[StoredApiKeyRemoval | None, bool, AuthMechanism | None]:
        if self._cleaned_up is not None and self._cleaned_up.attempt_id == attempt_id:
            return (
                self._cleaned_up.removal,
                self._cleaned_up.shell_api_key_preserved,
                self._cleaned_up.bound,
            )
        state = self._migration
        if state is None or state.attempt_id != attempt_id:
            return None, False, bound
        if state.disarmed:
            preserved = bound is AuthMechanism.OIDC and shell_api_key_preserved(
                state, attempt_id
            )
            result: StoredApiKeyRemoval | None = (
                "skipped" if bound is AuthMechanism.OIDC else None
            )
            self._migration = None
            self._cleaned_up = CleanedUpMigration(attempt_id, result, preserved, bound)
            return result, preserved, bound
        if not state.armed:
            preserved = bound is AuthMechanism.OIDC and shell_api_key_preserved(
                state, attempt_id
            )
            return None, preserved, bound

        self._migration = None
        result, shell_preserved = await cleanup_migrated_api_key(
            bound=bound,
            expected_customer_id=state.expected_customer_id,
            fetch_oidc_customer_id=self._fetch_oidc_customer_id,
            on_api_key_migrated=self._on_api_key_migrated,
            is_process_env=state.is_process_env,
            had_shell_api_key=state.had_shell_api_key,
            client_environ=state.client_environ,
        )
        effective_bound = bound
        if result == "account_mismatch":
            await restore_auth_mechanism_after_mismatch(
                prior_auth_mechanism=state.prior_auth_mechanism,
                is_process_env=state.is_process_env,
            )
            await clear_mismatched_oidc_session(
                self._service, self._on_credentials_changed
            )
            if self._on_auth_mechanism_selected is not None:
                effective_bound = self._on_auth_mechanism_selected(
                    AuthMechanism.API_KEY
                )
                self._rebound_attempt_id = attempt_id
                self._rebound_mechanism = effective_bound
            else:
                effective_bound = None
            shell_preserved = False
        self._cleaned_up = CleanedUpMigration(
            attempt_id, result, shell_preserved, effective_bound
        )
        return result, shell_preserved, effective_bound

    async def _capture_completed_attempt_tokens(
        self, service: OidcService, attempt: OidcAttempt
    ) -> None:
        if self._record_completed_attempt_tokens(attempt, allow_cache_fallback=False):
            return
        store = getattr(service, "store", None)
        if store is None:
            return
        try:
            tokens = await store.reload()
        except Exception:
            return
        if tokens is None:
            return
        if (
            self._latest_attempt_id is not None
            and self._latest_attempt_id != attempt.attempt_id
        ):
            return
        if (
            self._completed_attempt_tokens is not None
            and self._completed_attempt_tokens[0] == attempt.attempt_id
        ):
            return
        self._completed_attempt_tokens = (attempt.attempt_id, tokens)

    def _attempt_completed(self, service: OidcService, attempt_id: str) -> bool:
        if (
            self._cleaned_up is not None and self._cleaned_up.attempt_id == attempt_id
        ) or self._rebound_attempt_id == attempt_id:
            return True
        try:
            return service.poll(attempt_id).status == "completed"
        except (AttributeError, OidcError):
            return False

    async def _finalize_pending_deferred_migration(self, service: OidcService) -> None:
        prev = self._migration
        if (
            prev is None
            or not prev.defer_cleanup
            or not self._attempt_completed(service, prev.attempt_id)
        ):
            return
        prev.defer_cleanup = False
        bound = self._rebind_for_attempt(prev.attempt_id)
        await self._maybe_cleanup_migrated_api_key(prev.attempt_id, bound=bound)

    async def _handle_start(
        self,
        service: OidcService,
        raw_params: dict[str, Any],
        client_info: ClientInfo | None,
        *,
        environ: Mapping[str, str] | None = None,
    ) -> OidcStartResponse:
        from vibe.core.config._defaults import DEFAULT_MISTRAL_API_ENV_KEY
        from vibe.setup.auth._oidc_migration import is_vscode_migration_entrypoint
        from vibe.utils.session_environment import current_session_environment

        params = validate_params(OidcStartParams, raw_params)
        await self._configure_service_hooks(client_info)
        await self._finalize_pending_deferred_migration(service)
        session_env = current_session_environment()
        client_environ = (
            environ
            if environ is not None
            else (None if session_env is None else session_env.vars)
        )
        had_shell_api_key = has_explicit_shell_api_key(
            DEFAULT_MISTRAL_API_ENV_KEY, environ=client_environ
        )
        is_migration_request = (
            params.remove_stored_api_key
            and client_info is not None
            and (
                client_info.entrypoint == "cli"
                or is_vscode_migration_entrypoint(
                    client_info.entrypoint, environ=client_environ
                )
            )
        )
        prior_auth_mechanism = (
            read_persisted_auth_mechanism_with_source()
            if is_migration_request
            else None
        )
        eligibility: OidcMigrationEligibility | None = None
        if (
            is_migration_request
            and client_info is not None
            and self._check_migration_eligibility is not None
        ):
            try:
                eligibility = await self._check_migration_eligibility(client_info)
            except Exception as exc:
                logger.warning(
                    "Could not verify OIDC migration eligibility on "
                    "setup/oidc-start (%s)",
                    type(exc).__name__,
                )
        self._completed_attempt_tokens = None
        self._completed_attempt_storage_notice = None
        attempt_trigger: OidcStartTrigger | None = (
            "migration"
            if is_migration_request
            else (
                params.trigger
                if params.trigger in {"recovery", "login"}
                and client_info is not None
                and client_info.entrypoint == "cli"
                else None
            )
        )
        self._starting_attempt_trigger = attempt_trigger
        try:
            start_kwargs: dict[str, Any] = {}
            if params.flow is not None:
                start_kwargs["flow"] = params.flow
            if params.delegated:
                start_kwargs["delegated"] = True
            attempt = await service.start(**start_kwargs)
        finally:
            self._starting_attempt_trigger = None
        self._latest_attempt_id = attempt.attempt_id
        if (
            self._completed_attempt_tokens is not None
            and self._completed_attempt_tokens[0] != attempt.attempt_id
        ):
            self._completed_attempt_tokens = None
        if (
            self._completed_attempt_storage_notice is not None
            and self._completed_attempt_storage_notice[0] != attempt.attempt_id
        ):
            self._completed_attempt_storage_notice = None
        if attempt_trigger is not None:
            self._attempt_triggers[attempt.attempt_id] = attempt_trigger
        if eligibility is not None and eligibility.eligible:
            self._migration = MigrationAttemptState(
                attempt_id=attempt.attempt_id,
                armed=True,
                defer_cleanup=params.defer_api_key_cleanup,
                expected_customer_id=eligibility.expected_customer_id,
                expected_organization_id=eligibility.expected_organization_id,
                expected_workspace_id=eligibility.expected_workspace_id,
                is_process_env=eligibility.is_process_env,
                prior_auth_mechanism=prior_auth_mechanism,
                had_shell_api_key=had_shell_api_key,
                client_environ=client_environ,
            )
        else:
            self._migration = MigrationAttemptState(
                attempt_id=attempt.attempt_id,
                defer_cleanup=is_migration_request and params.defer_api_key_cleanup,
                disarmed=is_migration_request,
                had_shell_api_key=had_shell_api_key,
                client_environ=client_environ,
            )
        return OidcStartResponse(
            attempt_id=attempt.attempt_id,
            flow="device" if getattr(attempt, "flow", None) == "device" else None,
        )

    async def _handle_poll(
        self, service: OidcService, raw_params: dict[str, Any]
    ) -> OidcPollResponse:
        params = validate_params(OidcAttemptParams, raw_params)
        attempt = service.poll(params.attempt_id)
        if attempt.status == "completed":
            await self._capture_completed_attempt_tokens(service, attempt)
            self._completed_attempt_storage_notice = (
                attempt.attempt_id,
                attempt.storage_notice,
            )
        bound = (
            self._rebind_for_attempt(attempt.attempt_id)
            if attempt.status == "completed"
            else None
        )
        deferred = (
            self._migration is not None
            and self._migration.attempt_id == attempt.attempt_id
            and self._migration.defer_cleanup
        )
        if attempt.status == "completed" and not deferred:
            (
                removal,
                shell_preserved,
                bound,
            ) = await self._maybe_cleanup_migrated_api_key(
                attempt.attempt_id, bound=bound
            )
        else:
            removal, shell_preserved = None, False
        failed = attempt.status == "failed"
        error_type = getattr(attempt, "error_type", None) if failed else None
        error_reason = (
            (getattr(attempt, "error_reason", None) or error_type) if failed else None
        )
        return OidcPollResponse(
            status=attempt.status,
            authorization_url=attempt.authorization_url,
            detail=attempt.detail,
            error_type=error_type,
            error_reason=error_reason,
            verification_uri=getattr(attempt, "verification_uri", None),
            verification_uri_complete=getattr(
                attempt, "verification_uri_complete", None
            ),
            user_code=getattr(attempt, "user_code", None),
            expires_in=getattr(attempt, "expires_in", None),
            fallback_reason=getattr(attempt, "flow_fallback_reason", None),
            cli_auth_mechanism=bound,
            stored_api_key_removal=removal,
            shell_api_key_preserved=shell_preserved,
            storage_notice=(
                attempt.storage_notice
                if attempt.status == "completed" and removal != "account_mismatch"
                else None
            ),
        )

    def _completed_storage_notice(
        self, service: OidcService, attempt_id: str, polled: OidcAttempt | None
    ) -> str | None:
        if (
            self._completed_attempt_storage_notice is not None
            and self._completed_attempt_storage_notice[0] == attempt_id
        ):
            return self._completed_attempt_storage_notice[1]
        if polled is not None and polled.status == "completed":
            return polled.storage_notice
        try:
            repolled = service.poll(attempt_id)
        except OidcError:
            return None
        return repolled.storage_notice if repolled.status == "completed" else None

    async def _handle_cancel(
        self, service: OidcService, raw_params: dict[str, Any]
    ) -> OidcCancelResponse:
        params = validate_params(OidcAttemptParams, raw_params)
        polled: OidcAttempt | None = None
        already_completed = False
        try:
            polled = service.poll(params.attempt_id)
            already_completed = polled.status == "completed"
        except OidcError:
            pass
        await service.cancel(params.attempt_id)
        if (
            already_completed
            or (polled is not None and polled.status == "completed")
            or self._rebound_attempt_id == params.attempt_id
        ):
            if (
                self._migration is not None
                and self._migration.attempt_id == params.attempt_id
            ):
                self._migration.defer_cleanup = False
            bound = self._rebind_for_attempt(params.attempt_id)
            (
                removal,
                shell_preserved,
                bound,
            ) = await self._maybe_cleanup_migrated_api_key(
                params.attempt_id, bound=bound
            )
            storage_notice = (
                None
                if removal == "account_mismatch"
                else self._completed_storage_notice(service, params.attempt_id, polled)
            )
            return OidcCancelResponse(
                cli_auth_mechanism=bound,
                stored_api_key_removal=removal,
                shell_api_key_preserved=shell_preserved,
                storage_notice=storage_notice,
            )
        if (
            self._migration is not None
            and self._migration.attempt_id == params.attempt_id
        ):
            self._migration = None
        return OidcCancelResponse()

    async def _handle_list_tenants(
        self, service: OidcService, raw_params: dict[str, Any]
    ) -> OidcListTenantsResponse:
        validate_params(ProtocolModel, raw_params)
        return await list_oidc_tenants_response(service, self._migration)

    async def _handle_select_tenant(
        self,
        service: OidcService,
        raw_params: dict[str, Any],
        *,
        on_tenant_persisted: Callable[[OidcTokens, StoredOidcTenant, int], None]
        | None = None,
    ) -> OidcSelectTenantResponse:
        params = validate_params(OidcSelectTenantParams, raw_params)
        org_id, ws_id = validate_select_tenant_params(params)
        if params.attempt_id is not None:
            if (
                self._latest_attempt_id is not None
                and params.attempt_id != self._latest_attempt_id
            ):
                raise RequestFailure(
                    ProtocolErrorCode.INVALID_PARAMS,
                    "OIDC sign-in attempt is no longer active",
                )
            if (
                self._cleaned_up is not None
                and self._cleaned_up.attempt_id == params.attempt_id
                and self._cleaned_up.removal == "account_mismatch"
            ):
                return OidcSelectTenantResponse(
                    organization_id=org_id,
                    workspace_id=ws_id,
                    cli_auth_mechanism=self._cleaned_up.bound,
                    stored_api_key_removal=self._cleaned_up.removal,
                    shell_api_key_preserved=self._cleaned_up.shell_api_key_preserved,
                )
            if not self._attempt_completed(service, params.attempt_id):
                raise RequestFailure(
                    ProtocolErrorCode.INVALID_PARAMS,
                    "OIDC sign-in attempt has not completed",
                )
            if (
                self._completed_attempt_tokens is None
                or self._completed_attempt_tokens[0] != params.attempt_id
            ):
                try:
                    polled = service.poll(params.attempt_id)
                except (AttributeError, OidcError):
                    polled = None
                if polled is not None and polled.status == "completed":
                    self._record_completed_attempt_tokens(
                        polled, allow_cache_fallback=False
                    )
        expected_tokens = (
            self._completed_attempt_tokens[1]
            if (
                params.attempt_id is not None
                and self._completed_attempt_tokens is not None
                and self._completed_attempt_tokens[0] == params.attempt_id
            )
            else None
        )
        org_id, ws_id = await persist_selected_oidc_tenant(
            service,
            params,
            self._on_credentials_changed,
            expected_tokens=expected_tokens,
            on_tokens_replaced=self._notify_replaced_tokens,
            on_tenant_persisted=on_tenant_persisted,
        )
        if params.attempt_id is not None:
            if (
                self._migration is not None
                and self._migration.attempt_id == params.attempt_id
            ):
                self._migration.defer_cleanup = False
            bound = self._rebind_for_attempt(params.attempt_id)
            (
                removal,
                shell_preserved,
                effective_bound,
            ) = await self._maybe_cleanup_migrated_api_key(
                params.attempt_id, bound=bound
            )
            return OidcSelectTenantResponse(
                organization_id=org_id,
                workspace_id=ws_id,
                cli_auth_mechanism=effective_bound,
                stored_api_key_removal=removal,
                shell_api_key_preserved=shell_preserved,
            )
        return OidcSelectTenantResponse(organization_id=org_id, workspace_id=ws_id)

    async def rollback_tenant_switch(
        self,
        previous_tokens: OidcTokens,
        *,
        expected_generation: int,
        persisted_tenant: StoredOidcTenant | None = None,
    ) -> bool:
        if self._service is None:
            return False
        return await rollback_persisted_oidc_tenant(
            self._service,
            previous_tokens,
            expected_generation=expected_generation,
            persisted_tenant=persisted_tenant,
            on_credentials_changed=self._on_credentials_changed,
            on_tokens_replaced=self._notify_replaced_tokens,
        )

    async def _ensure_login_supported(
        self,
        method: str,
        raw_params: Mapping[str, Any],
        client_info: ClientInfo | None,
        environ: Mapping[str, str] | None,
    ) -> None:
        if method != "setup/oidc-start" or self._check_login_supported is None:
            return
        trigger = raw_params.get("trigger")
        remove_stored = bool(
            raw_params.get("removeStoredApiKey")
            or raw_params.get("remove_stored_api_key")
        )
        if trigger not in {"login", "migration", "recovery"} and not remove_stored:
            return
        result = self._check_login_supported(client_info, environ)
        reason = await result if inspect.isawaitable(result) else result
        if reason is not None:
            raise RequestFailure(ProtocolErrorCode.INVALID_PARAMS, reason)

    async def dispatch(
        self,
        method: str,
        raw_params: dict[str, Any],
        *,
        client_info: ClientInfo | None = None,
        environ: Mapping[str, str] | None = None,
        on_tenant_persisted: Callable[[OidcTokens, StoredOidcTenant, int], None]
        | None = None,
    ) -> ProtocolModel:
        try:
            await self._ensure_login_supported(method, raw_params, client_info, environ)
            if method == "setup/oidc-headers":
                params = validate_params(OidcHeadersParams, raw_params)
                from vibe.setup.auth._oidc_runtime import oidc_headers

                return OidcHeadersResponse(headers=await oidc_headers(params.url))
            service = self._ensure_service()
            match method:
                case "setup/oidc-start":
                    result: ProtocolModel = await self._handle_start(
                        service, raw_params, client_info, environ=environ
                    )
                case "setup/oidc-poll":
                    result = await self._handle_poll(service, raw_params)
                case "setup/oidc-cancel":
                    result = await self._handle_cancel(service, raw_params)
                case "setup/oidc-probe":
                    validate_params(ProtocolModel, raw_params)
                    result = OidcProbeResponse(**await service.probe())
                case "setup/oidc-clear":
                    validate_params(ProtocolModel, raw_params)
                    from vibe.setup.auth._oidc_credentials import (
                        OidcSignOutIncompleteError,
                    )

                    try:
                        await service.clear()
                    except OidcSignOutIncompleteError:
                        self._reset_cleared_session_state()
                        raise
                    self._reset_cleared_session_state()
                    result = ProtocolModel()
                case "setup/oidc-list-tenants":
                    result = await self._handle_list_tenants(service, raw_params)
                case "setup/oidc-select-tenant":
                    result = await self._handle_select_tenant(
                        service, raw_params, on_tenant_persisted=on_tenant_persisted
                    )
                case _:
                    raise method_not_found(method)
            return result
        except RequestFailure:
            raise
        except OidcError as exc:
            raise RequestFailure(ProtocolErrorCode.INVALID_PARAMS, str(exc)) from None
        except Exception as exc:
            from vibe.setup.auth._oidc_credentials import (
                OidcSignOutIncompleteError,
                OidcStorageError,
            )

            # Its fixed messages carry no secrets and may say to sign out again.
            if isinstance(exc, OidcSignOutIncompleteError):
                raise OidcSignOutIncompleteFailure(
                    ProtocolErrorCode.INTERNAL_ERROR, str(exc)
                ) from None
            if isinstance(exc, OidcStorageError):
                raise RequestFailure(
                    ProtocolErrorCode.INTERNAL_ERROR, str(exc)
                ) from None
            # Raw OAuth, validation and keyring errors may contain secrets.
            raise RequestFailure(
                ProtocolErrorCode.INVALID_PARAMS,
                "CLI OIDC authentication failed; check configuration, client registration, "
                "KeyRing availability, or explicitly re-login",
            ) from None
