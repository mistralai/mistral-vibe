from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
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
    shell_api_key_preserved,
    stored_keys_match_process_env,
    validate_select_tenant_params,
)
from vibe.app_server.protocol import ClientInfo, ProtocolErrorCode
from vibe.core.telemetry.send import TelemetryClient
from vibe.observability.logging import logger
from vibe.setup.auth._auth_mechanism import (
    AuthMechanism,
    has_configured_cli_oidc,
    has_explicit_shell_api_key,
    read_persisted_auth_mechanism_with_source,
)
from vibe.setup.auth._oidc_config import (
    OidcError,
    OidcErrorReason,
    OidcErrorType,
    OidcFlowPreference,
    require_oidc_enabled,
)

if TYPE_CHECKING:
    from vibe.setup.auth._oidc_credentials import OidcTokens
    from vibe.setup.auth._oidc_migration import OidcMigrationEligibility
    from vibe.setup.auth._oidc_service import OidcAttempt, OidcService

__all__ = [
    "OidcAttemptParams",
    "OidcCancelResponse",
    "OidcListTenantsResponse",
    "OidcPollResponse",
    "OidcProbeResponse",
    "OidcSelectTenantParams",
    "OidcSelectTenantResponse",
    "OidcStartParams",
    "OidcStartResponse",
    "OidcTenantOptionView",
    "OidcTenantRef",
    "SetupOidcHandler",
    "StoredApiKeyRemoval",
]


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
    cli_auth_mechanism: CliAuthMechanism | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    stored_api_key_removal: StoredApiKeyRemoval | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    shell_api_key_preserved: bool = Field(
        default=False, exclude_if=lambda value: not value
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


class OidcProbeResponse(ProtocolModel):
    issuer: str
    subject: str


_MAX_DEFERRED_ATTEMPTS = 5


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
    ) -> None:
        self._service: OidcService | None = None
        self._telemetry_factory = telemetry_factory
        self._on_auth_mechanism_selected = on_auth_mechanism_selected
        self._on_credentials_changed = on_credentials_changed
        self._on_api_key_migrated = on_api_key_migrated
        self._check_migration_eligibility = check_migration_eligibility
        self._fetch_oidc_customer_id = fetch_oidc_customer_id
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
        self._starting_migration_attempt: bool = False
        self._migration_attempt_ids: set[str] = set()

    async def cancel_in_flight(self) -> None:
        """Cancel any in-flight OIDC attempt (e.g. switching to API-key setup)."""
        if self._service is not None:
            await self._service.cancel()
        self._rebound_attempt_id = None
        self._rebound_mechanism = None
        self._migration = None
        self._latest_attempt_id = None
        self._completed_attempt_tokens = None

    async def clear_for_logout(self) -> bool:
        """Cancel any in-flight OIDC sign-in and clear/revoke stored CLI OIDC tokens."""
        from vibe.setup.auth.sign_out import clear_cli_oidc_for_logout

        await self.cancel_in_flight()
        self._deferred_attempts.clear()
        self._migration_attempt_ids.clear()
        return await clear_cli_oidc_for_logout(
            service_factory=lambda: self._ensure_service(allow_flag_off=True),
            on_credentials_changed=self._on_credentials_changed,
        )

    async def close(self) -> None:
        try:
            if self._service is not None:
                await self._service.cancel()
        finally:
            if self._telemetry is not None:
                await self._telemetry.aclose()
            self._telemetry = None
            self._buffered_start = None
            self._deferred_attempts.clear()
            self._migration = None
            self._cleaned_up = None
            self._latest_attempt_id = None
            self._completed_attempt_tokens = None
            self._migration_attempt_ids.clear()

    async def _configure_service_hooks(self, client_info: ClientInfo | None) -> None:
        service = self._service
        if service is None:
            return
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
        except Exception:
            pass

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
        if attempt.attempt_id in self._migration_attempt_ids:
            properties["trigger"] = "migration"
        return properties

    def _attempt_started(self, attempt: OidcAttempt) -> None:
        if self._starting_migration_attempt:
            self._migration_attempt_ids.add(attempt.attempt_id)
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
        buffered = self._buffered_start
        self._buffered_start = None
        if self._telemetry is None:
            self._migration_attempt_ids.discard(attempt.attempt_id)
            return
        events: list[tuple[str, dict[str, Any]]] = []
        if buffered is not None and buffered["attempt_id"] == attempt.attempt_id:
            events.append(("vibe.onboarding_sign_in.started", buffered))
        properties = self._properties(attempt) | {
            "status": status,
            "duration_ms": max(0, int((time.monotonic() - attempt.started_at) * 1000)),
        }
        self._migration_attempt_ids.discard(attempt.attempt_id)
        if status != "success":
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
        if self._telemetry is None or not self._deferred_attempts:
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

    def replaced_principals(self, tenants: Any) -> set[str]:
        if self._service is None:
            return set()
        getter = getattr(self._service, "replaced_principals", None)
        if not callable(getter):
            return set()
        result = getter(tenants)
        return (
            {p for p in result if isinstance(p, str)}
            if isinstance(result, set)
            else set()
        )

    def _ensure_service(self, *, allow_flag_off: bool) -> OidcService:
        if self._service is not None:
            return self._service
        from vibe.setup.auth._oidc_service import OidcService

        if allow_flag_off:
            try:
                service = OidcService.from_env(require_flag=False)
            except TypeError:
                service = OidcService.from_env()
        else:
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
            and client_info.entrypoint == "cli"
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
        self._starting_migration_attempt = is_migration_request
        try:
            start_kwargs: dict[str, Any] = {}
            if params.flow is not None:
                start_kwargs["flow"] = params.flow
            if params.delegated:
                start_kwargs["delegated"] = True
            attempt = await service.start(**start_kwargs)
        finally:
            self._starting_migration_attempt = False
        self._latest_attempt_id = attempt.attempt_id
        if (
            self._completed_attempt_tokens is not None
            and self._completed_attempt_tokens[0] != attempt.attempt_id
        ):
            self._completed_attempt_tokens = None
        if is_migration_request:
            self._migration_attempt_ids.add(attempt.attempt_id)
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
            cli_auth_mechanism=bound,
            stored_api_key_removal=removal,
            shell_api_key_preserved=shell_preserved,
        )

    async def _handle_cancel(
        self, service: OidcService, raw_params: dict[str, Any]
    ) -> OidcCancelResponse:
        params = validate_params(OidcAttemptParams, raw_params)
        already_completed = False
        try:
            already_completed = service.poll(params.attempt_id).status == "completed"
        except OidcError:
            pass
        await service.cancel(params.attempt_id)
        if already_completed or self._rebound_attempt_id == params.attempt_id:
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
            return OidcCancelResponse(
                cli_auth_mechanism=bound,
                stored_api_key_removal=removal,
                shell_api_key_preserved=shell_preserved,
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
        self, service: OidcService, raw_params: dict[str, Any]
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

    async def _allow_flag_off(self, method: str) -> bool:
        if method == "setup/oidc-clear":
            if has_configured_cli_oidc():
                return True
            from vibe.setup.auth._oidc_credentials import OidcCredentialStore

            return await asyncio.to_thread(OidcCredentialStore().has_any_stored_session)
        if method in {"setup/oidc-list-tenants", "setup/oidc-select-tenant"}:
            return has_configured_cli_oidc()
        return False

    async def dispatch(
        self,
        method: str,
        raw_params: dict[str, Any],
        *,
        client_info: ClientInfo | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> ProtocolModel:
        try:
            allow_flag_off = await self._allow_flag_off(method)
            if not allow_flag_off:
                require_oidc_enabled()
            service = self._ensure_service(allow_flag_off=allow_flag_off)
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
                    await service.clear()
                    self._deferred_attempts.clear()
                    self._rebound_attempt_id = None
                    self._rebound_mechanism = None
                    self._migration = None
                    self._cleaned_up = None
                    self._latest_attempt_id = None
                    self._completed_attempt_tokens = None
                    result = ProtocolModel()
                case "setup/oidc-list-tenants":
                    result = await self._handle_list_tenants(service, raw_params)
                case "setup/oidc-select-tenant":
                    result = await self._handle_select_tenant(service, raw_params)
                case _:
                    raise method_not_found(method)
            return result
        except RequestFailure:
            raise
        except OidcError as exc:
            raise RequestFailure(ProtocolErrorCode.INVALID_PARAMS, str(exc)) from None
        except Exception as exc:
            from vibe.setup.auth._oidc_credentials import OidcStorageError

            # Its fixed messages carry no secrets and may say to sign out again.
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
